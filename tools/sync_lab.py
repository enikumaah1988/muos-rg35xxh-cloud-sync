"""架空データ専用の永続同期エンジン。一つの隔離ルートは一つの同期範囲。"""
import os
from pathlib import Path
import re
import subprocess
from uuid import uuid4

from cloud_sync import SyncError, choose_version, validate_names
from sync_lab_storage import (
    directory, expected_bytes, inventory, lock, new_dir, read, require, save, write_tree,
)

SCHEMA = 1
EMPTY = {"generation": 0, "transaction": None, "files": {}}
TERMINAL = {"complete", "stale", "deferred"}
PHASES = (
    "preflight", "planned", "archived", "staged", "cloud_published",
    "local_published", "verified", "baseline_committed", "complete",
)


def checked_root(root, *, exists=True):
    absolute = Path(os.path.abspath(root))
    require(absolute == absolute.resolve(strict=exists), "linked_root")
    directory(absolute if exists else absolute.parent)
    return absolute


def create_lab(root):
    root = checked_root(root, exists=False)
    new_dir(root)
    save(root / "LAB", SCHEMA)
    new_dir(root / "devices")
    new_dir(root / "staging")
    cloud = new_dir(root / "cloud")
    new_dir(cloud / "generations")
    (cloud / "gate").touch()
    save(cloud / "head", {"snapshot": EMPTY, "pending": None})


def device_path(root, name, *, registering=False):
    root = checked_root(root)
    require(read(root / "LAB") == SCHEMA, "invalid_lab")
    require(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", name), "invalid_device")
    for folder in ("devices", "cloud", "staging"):
        directory(root / folder)
    device = root / "devices" / name
    if not registering:
        directory(device)
        directory(device / "files")
        directory(device / "transactions")
    return device


def register(root, name):
    device = new_dir(device_path(root, name, registering=True))
    for folder in ("files", "transactions"):
        new_dir(device / folder)
    (device / "gate").touch()
    save(device / "baseline", EMPTY)
    save(device / "pending", None)
    save(device / "policy", {"enabled": True})
    save(device / "game", {"settled": True, "unsent": False})


def cloud_head(cloud):
    return read(cloud / "head")


def cloud_files(cloud, snapshot):
    operation = snapshot["transaction"]
    require(isinstance(operation, str) and re.fullmatch(r"[0-9a-f]{32}", operation),
            "invalid_generation")
    return directory(directory(cloud / "generations") / operation) / "files"


def check_snapshot(cloud, snapshot):
    if snapshot != EMPTY:
        require(inventory(cloud_files(cloud, snapshot)) == snapshot["files"], "cloud_integrity")


def journals(device):
    pending = read(device / "pending")
    active = (None, None)
    for transaction in sorted((device / "transactions").iterdir()):
        require(transaction.is_dir() and not transaction.is_symlink(), "invalid_transaction")
        record = read(transaction / "journal")
        valid = (re.fullmatch(r"[0-9a-f]{32}", transaction.name)
                 and record.get("id") == transaction.name and record.get("schema") == SCHEMA
                 and record.get("phase") in {*PHASES, *TERMINAL})
        require(valid, "invalid_journal")
        if transaction.name == pending:
            active = (transaction, record)
        else:
            require(record["phase"] in TERMINAL and record.get("finalized"), "orphan_journal")
    require(pending is None or active[0] is not None, "journal_missing")
    return active


def plan(before):
    local, remote, base = (before[key] for key in ("local", "remote", "baseline"))
    validate_names(local, remote, base)
    winners, conflicts, keep = {}, {}, {}
    for name in sorted(local.keys() | remote.keys() | base.keys()):
        left, right, old = local.get(name), remote.get(name), base.get(name)
        winner, conflict = choose_version(left, right, old)
        if conflict:
            conflicts[name] = {"local": left, "remote": right}
        winners[name] = winner
        for side, version in (("local", left), ("remote", right), ("baseline", old)):
            if version is None:
                continue
            category = "official" if version == winner else "archive"
            if name in conflicts and version in conflicts[name].values():
                category = "conflict"
            keep.setdefault(name, {})[side] = {"sha256": version, "category": category}
    return {"winners": winners, "conflicts": conflicts, "keep": keep}


def phase(transaction, record, value, **fields):
    record.update(phase=value, **fields)
    save(transaction / "journal", record)


def snapshot(record):
    return {"generation": record["head"]["generation"] + 1,
            "transaction": record["id"], "files": record["plan"]["winners"]}


def prepare(root, name, *, online=True, checkpoint=lambda _: None):
    if not online:
        return "offline"
    device = device_path(root, name)
    cloud = device.parent.parent / "cloud"
    with lock(device / "gate"), lock(cloud / "gate"):
        if not read(device / "policy")["enabled"]:
            return "disabled"
        require(read(device / "game")["settled"], "save_unsettled")
        require(journals(device)[0] is None, "recovery_required")
        head = cloud_head(cloud)
        require(head["pending"] is None, "cloud_recovery_required")
        shared = head["snapshot"]
        baseline = read(device / "baseline")
        check_snapshot(cloud, shared)
        check_snapshot(cloud, baseline)
        before = {"local": inventory(device / "files"), "remote": shared["files"],
                  "baseline": baseline["files"]}
        operation = uuid4().hex
        save(device / "pending", operation)
        transaction = new_dir(device / "transactions" / operation)
        record = {"id": transaction.name, "schema": SCHEMA,
                  "mode": "initial" if baseline == EMPTY else "normal",
                  "head": shared, "baseline_before": baseline, "before": before,
                  "error": None, "finalized": False}
        phase(transaction, record, "preflight")
        checkpoint("preflight")
        phase(transaction, record, "planned", plan=plan(before))
        checkpoint("planned")
        return transaction.name


def allowed_local(device, record, *, published):
    current = inventory(device / "files")
    before = record["before"]["local"]
    winners = record["plan"]["winners"]
    if not published:
        require(current == before, "local_changed")
        return
    require(before.keys() <= current.keys() <= winners.keys(), "local_changed")
    for name, content in current.items():
        require(content in (before.get(name), winners[name]), "local_changed")


def archive_versions(device, cloud, transaction, record, limit, checkpoint):
    path = transaction / "archive"
    if not path.exists():
        new_dir(path)
    directory(path)
    sources = {"local": device / "files"}
    for side, key in (("remote", "head"), ("baseline", "baseline_before")):
        if record[key] != EMPTY:
            sources[side] = cloud_files(cloud, record[key])
    total = 0
    seen = set()
    for side, entries in record["before"].items():
        for name, content in sorted(entries.items()):
            if content in seen:
                continue
            seen.add(content)
            data = expected_bytes(sources[side] / name, content)
            total += len(data)
            require(limit is None or total <= limit, "archive_full")
            archived = path / content
            if archived.exists():
                expected_bytes(archived, content)
            else:
                write_tree(path, content, data)
                checkpoint("archive_file")


def stage(staging, transaction, record, rclone, limit, checkpoint, pass_fds):
    directory = new_dir(staging / uuid4().hex)
    left, right = (new_dir(directory / side) for side in ("left", "right"))
    work = new_dir(directory / "work")
    config = directory / "empty.conf"
    config.touch()
    total = 0
    for name, content in record["plan"]["winners"].items():
        data = expected_bytes(transaction / "archive" / content, content)
        total += 2 * len(data)
        require(limit is None or total <= limit, "stage_full")
        origin = left if record["before"]["local"].get(name) == content else right
        write_tree(origin, name, data)
        checkpoint("stage_file")
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("RCLONE_")}
    result = subprocess.run(
        [str(rclone.resolve(strict=True)), "--config", str(config), "--cache-dir",
         str(directory / "cache"), "bisync", str(left), str(right), "--workdir",
         str(work), "--compare", "size,checksum", "--resync"],
        env=env, cwd=directory, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, pass_fds=pass_fds,
    )
    require(result.returncode == 0, "bisync_failed")
    require(inventory(left) == inventory(right) == record["plan"]["winners"], "stage_integrity")
    return directory.name


def verify_preservation(transaction, record):
    winners = record["plan"]["winners"]
    keep = record["plan"]["keep"]
    archive = directory(transaction / "archive")
    for side, manifest in record["before"].items():
        for name, content in manifest.items():
            entry = keep.get(name, {}).get(side)
            require(entry and entry["sha256"] == content, "unexplained_loss")
            category = entry["category"]
            expected_bytes(archive / content, content)
            if category == "official":
                require(winners.get(name) == content, "unexplained_loss")
            else:
                require(category in {"archive", "conflict"}, "unexplained_loss")


def publish_cloud(cloud, transaction, record, stage_root):
    next_snapshot = snapshot(record)
    generation = directory(cloud / "generations") / transaction.name
    if not generation.exists():
        new_dir(generation)
    files = directory(generation) / "files"
    if not files.exists():
        new_dir(files)
    for name, content in next_snapshot["files"].items():
        write_tree(files, name, expected_bytes(stage_root / name, content))
    check_snapshot(cloud, next_snapshot)
    save(cloud / "head", {"snapshot": next_snapshot, "pending": transaction.name})


def clear_cloud_pending(cloud, transaction):
    head = cloud_head(cloud)
    if head["pending"] == transaction.name:
        save(cloud / "head", {**head, "pending": None})


def advance(root, name, rclone, *, recover=False, archive_limit=None, stage_limit=None,
            checkpoint=lambda _: None, transaction_id=None):
    device = device_path(root, name)
    cloud = device.parent.parent / "cloud"
    with lock(device / "gate") as device_fd, lock(cloud / "gate") as cloud_fd:
        require(read(device / "game")["settled"], "save_unsettled")
        transaction, record = journals(device)
        if transaction_id is not None:
            require(re.fullmatch(r"[0-9a-f]{32}", transaction_id), "invalid_transaction")
            if transaction is None or transaction.name != transaction_id:
                previous = device / "transactions" / transaction_id
                completed = read(previous / "journal")
                require(recover and completed["phase"] == "complete" and completed["finalized"],
                        "wrong_transaction")
                check_snapshot(cloud, snapshot(completed))
                verify_preservation(previous, completed)
                return "ok"
        require(transaction is not None, "no_transaction")
        require(recover or record["phase"] == "planned" and not record.get("started"),
                "recovery_required")
        if record["phase"] in {"stale", "deferred"}:
            require(recover and record["finalized"], "recovery_required")
            save(device / "pending", None)
            return "replan" if record["phase"] == "stale" else "deferred"
        if not read(device / "policy")["enabled"]:
            return "disabled"
        phase(transaction, record, record["phase"], started=True)
        try:
            return resume(device, cloud, transaction, record, rclone, archive_limit,
                          stage_limit, checkpoint, (device_fd, cloud_fd))
        except (SyncError, OSError) as error:
            record["error"] = str(error) if isinstance(error, SyncError) else "filesystem_error"
            try:
                save(transaction / "journal", record)
            except OSError:
                error.add_note("復旧理由を記録できませんでした。保留印を維持します。")
            raise


def resume(device, cloud, transaction, record, rclone, archive_limit, stage_limit,
           checkpoint, pass_fds):
    current_phase = record["phase"]
    head = cloud_head(cloud)
    require(current_phase == "complete" or head["pending"] in (None, transaction.name),
            "cloud_recovery_required")
    if current_phase == "preflight":
        phase(transaction, record, "planned", plan=plan(record["before"]))
    require(record["plan"] == plan(record["before"]), "invalid_plan")
    expected = snapshot(record)
    before_publication = current_phase in {"preflight", "planned", "archived", "staged"}
    if before_publication and head["snapshot"] not in (record["head"], expected):
        require(head["pending"] != transaction.name, "cloud_state_unknown")
        allowed_local(device, record, published=False)
        phase(transaction, record, "stale", finalized=True, error="generation_changed")
        save(device / "pending", None)
        return "replan"
    if current_phase != "complete":
        require(head["snapshot"] in (record["head"], expected), "cloud_state_unknown")
        require(head["snapshot"] != expected or head["pending"] == transaction.name,
                "cloud_state_unknown")
        require(head["snapshot"] == expected or before_publication, "cloud_state_unknown")
    baseline = read(device / "baseline")
    require(baseline == record["baseline_before"] or (
        current_phase in {"verified", "baseline_committed", "complete"} and baseline == expected
    ), "baseline_changed")
    if head["snapshot"] == record["head"] and before_publication:
        allowed_local(device, record, published=False)
        check_snapshot(cloud, record["head"])
        check_snapshot(cloud, record["baseline_before"])
        archive_versions(device, cloud, transaction, record, archive_limit, checkpoint)
        verify_preservation(transaction, record)
        phase(transaction, record, "archived")
        staging = cloud.parent / "staging"
        stage_name = stage(staging, transaction, record, rclone, stage_limit, checkpoint, pass_fds)
        phase(transaction, record, "staged", stage=stage_name)
        publish_cloud(cloud, transaction, record, staging / stage_name / "left")
        checkpoint("after_cloud")
    check_snapshot(cloud, expected)
    verify_preservation(transaction, record)
    if current_phase == "complete":
        require(baseline == expected and inventory(device / "files") == expected["files"],
                "completed_state_changed")
    else:
        if before_publication or current_phase in {"cloud_published", "local_published"}:
            phase(transaction, record, "cloud_published")
            allowed_local(device, record, published=True)
            for name, content in expected["files"].items():
                write_tree(device / "files", name, expected_bytes(cloud_files(cloud, expected) / name, content))
                checkpoint("local_file")
            phase(transaction, record, "local_published")
        require(inventory(device / "files") == expected["files"], "local_integrity")
        phase(transaction, record, "verified")
        checkpoint("before_baseline")
        save(device / "baseline", expected)
        checkpoint("after_baseline")
        phase(transaction, record, "baseline_committed")
        save(device / "game", {"settled": True, "unsent": False})
        phase(transaction, record, "complete", error=None)
        checkpoint("after_complete")
    clear_cloud_pending(cloud, transaction)
    phase(transaction, record, "complete", error=None, finalized=True)
    save(device / "pending", None)
    return "ok"


def defer_before_publication(root, name):
    """ゲームの起動枠を返す。公開済みまたは不明な操作は明示復旧に残す。"""
    device = device_path(root, name)
    cloud = device.parent.parent / "cloud"
    with lock(device / "gate"), lock(cloud / "gate"):
        transaction, record = journals(device)
        if transaction is None:
            return "idle"
        head = cloud_head(cloud)
        require(record["phase"] in {"preflight", "planned", "archived", "staged"}
                and head["pending"] != transaction.name
                and head["snapshot"]["transaction"] != transaction.name
                and read(device / "baseline") == record["baseline_before"], "recovery_required")
        require(inventory(device / "files") == record["before"]["local"], "local_changed")
        phase(transaction, record, "deferred", finalized=True)
        save(device / "pending", None)
        return "deferred"
