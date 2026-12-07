"""架空データ専用の永続同期エンジン。一つの隔離ルートは一つの同期範囲。"""
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shutil
import subprocess
from uuid import uuid4

from cloud_sync import SyncError, choose_version, validate_names
from sync_lab_actions import (
    action_details, apply_choice, confirmation, conflict_details, finalize_outcome, find_archive, indexed, fingerprint,
)
from sync_lab_safety import capacity_plan, checked_areas, evidence_record
from cloud_shared import LocalShared, listed_head
from sync_transfer import run_supervised
from sync_lab_storage import (
    check_file, copy_tree, directory, flush_dir, inventory, lock, new_dir, read, require, save,
)

SCHEMA = 5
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
    new_dir(root / "evidence")
    cloud = new_dir(root / "cloud")
    new_dir(cloud / "generations")
    new_dir(cloud / "objects")
    (cloud / "gate").touch()
    save(cloud / "transfer", None)
    save(cloud / "head", {"snapshot": EMPTY, "pending": None})


def device_path(root, name, *, registering=False):
    root = checked_root(root)
    require(read(root / "LAB") == SCHEMA, "invalid_lab")
    require(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", name), "invalid_device")
    for folder in ("devices", "cloud", "staging", "evidence"):
        directory(root / folder)
    device = root / "devices" / name
    if not registering:
        directory(device)
        directory(device / "files")
        directory(device / "transactions")
    return device


def register(root, name, *, scope=None):
    device = new_dir(device_path(root, name, registering=True))
    for folder in ("files", "transactions"):
        new_dir(device / folder)
    (device / "gate").touch()
    save(device / "baseline", EMPTY)
    save(device / "scope", scope or {"id": "dummy-scope", "core": "dummy-core", "kind": "save"})
    save(device / "outcome", {"last": None, "conflicts": {}, "inventory": {}, "resync": False})
    save(device / "pending", None)
    save(device / "transfer", None)
    save(device / "start", None)
    write_guard(device, None)
    save(device / "policy", {"enabled": True})
    save(device / "game", {"settled": True, "unsent": False})


def cloud_head(cloud):
    return LocalShared(cloud).head()


def object_path(cloud, content):
    return LocalShared(cloud).object_path(content)


def check_snapshot(cloud, snapshot):
    LocalShared(cloud).verify_snapshot(snapshot)


def directory_stamp(device):
    status = directory(device / "transactions").stat()
    return [status.st_dev, status.st_ino, status.st_mtime_ns, status.st_ctime_ns]


def write_guard(device, operation):
    save(device / "guard", {"operation": operation, "directory": directory_stamp(device)})


def read_guard(device):
    guard = read(device / "guard")
    require(isinstance(guard, dict) and set(guard) == {"operation", "directory"}
            and isinstance(guard["directory"], list) and len(guard["directory"]) == 4
            and all(type(value) is int for value in guard["directory"])
            and (guard["operation"] is None or isinstance(guard["operation"], str)
                 and re.fullmatch(r"[0-9a-f]{32}", guard["operation"])), "invalid_guard")
    return guard


def guard_pending(device):
    require(read(device / "transfer") is None, "transfer_unconfirmed")
    guard = read_guard(device)
    pending = read(device / "pending")
    require(not read(device / "start"), "start_recovery_required")
    require(guard["directory"] == directory_stamp(device), "journal_missing_or_directory_changed")
    require(pending is None or isinstance(pending, str) and re.fullmatch(r"[0-9a-f]{32}", pending),
            "invalid_transaction")
    if guard["operation"] != pending:
        # 完了済みのガード解除と保留解除の間だけ再開を許す。
        require(guard["operation"] is None and pending is not None, "journal_missing")
        require(read(device / "transactions" / pending / "journal")["finalized"],
                "orphan_journal")
    if pending is not None:
        record = read(device / "transactions" / pending / "journal")
        require(record.get("id") == pending and record.get("schema") == SCHEMA, "invalid_journal")
    return pending


def release_pending(device, checkpoint=lambda _: None):
    write_guard(device, None)
    checkpoint("after_guard_clear")
    save(device / "pending", None)


def journals(device):
    pending = guard_pending(device)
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


def plan(before, action=None):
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
    return apply_choice({"winners": winners, "conflicts": conflicts, "keep": keep}, action)


def phase(transaction, record, value, **fields):
    record.update(phase=value, **fields)
    save(transaction / "journal", record)


def snapshot(record):
    winners = record["plan"]["winners"]
    if winners == record["head"]["files"]:
        return record["head"]
    return {"generation": record["head"]["generation"] + 1,
            "transaction": record["id"], "files": winners}


def finish_start(device, cloud, intent, checkpoint, transaction_id=None, shared=None):
    shared = shared or LocalShared(cloud)
    require(isinstance(intent, dict) and isinstance(intent.get("record"), dict)
            and isinstance(intent.get("sealed"), bool), "invalid_start")
    record = intent["record"]
    operation = record.get("id")
    require(isinstance(operation, str) and re.fullmatch(r"[0-9a-f]{32}", operation)
            and record.get("schema") == SCHEMA and record.get("phase") == "preflight",
            "invalid_start")
    require(transaction_id in (None, operation), "wrong_transaction")
    folder = device / "transactions" / operation
    guard = read_guard(device)
    require(guard["operation"] in (None, operation), "invalid_guard")
    pending = read(device / "pending")
    require(pending in (None, operation), "start_pending_mismatch")
    head = shared.head()
    require(head["pending"] != operation and head["snapshot"]["transaction"] != operation
            and not shared.has_manifest(operation), "start_publication_unknown")
    require(head["pending"] is None, "cloud_recovery_required")
    require(read(device / "baseline") == record["baseline_before"], "baseline_changed")
    shared.verify_snapshot(head["snapshot"])
    if head["snapshot"] != record["head"]:
        require(head["snapshot"]["generation"] > record["head"]["generation"], "start_generation_changed")
        shared.verify_snapshot(record["head"])
    shared.verify_snapshot(record["baseline_before"])
    require(inventory(device / "files") == record["before"]["local"], "start_local_changed")
    if pending is None:
        save(device / "pending", operation)
        checkpoint("start_pending")
    if not os.path.lexists(folder):
        require(not intent["sealed"], "journal_missing")
        new_dir(folder)
        checkpoint("start_directory")
    directory(folder)
    journal = folder / "journal"
    require(all(path.name == "journal" or path.name.startswith(".sync-tmp-")
                for path in folder.iterdir()), "start_artifacts_unknown")
    if os.path.lexists(journal):
        require(read(journal) == record, "start_journal_mismatch")
    else:
        require(not intent["sealed"], "journal_missing")
        save(journal, record, hook=lambda step: checkpoint("start_journal_" + step))
    flush_dir(folder)
    save(device / "start", {**intent, "sealed": True})
    checkpoint("start_sealed")
    write_guard(device, operation)
    save(device / "start", None)
    return folder, record


def prepare(root, name, *, online=True, checkpoint=lambda _: None, request=None, confirm=None, transport=None, authorize=None):
    if not online:
        return "offline"
    device = device_path(root, name)
    cloud = device.parent.parent / "cloud"
    with lock(device / "gate"), lock(cloud / "gate"):
        require(read(cloud / "transfer") is None, "transfer_unconfirmed")
        if not read(device / "policy")["enabled"]:
            return "disabled"
        require(read(device / "game")["settled"], "save_unsettled")
        require(guard_pending(device) is None, "recovery_required")
        scope = read(device / "scope")
        approval_required = bool(authorize or scope.get("host_managed"))
        if approval_required:
            require(authorize is not None, "approval_required")
            authorize()
        adapter = transport or LocalShared(cloud)
        head = listed_head(adapter)
        require(head["pending"] is None, "cloud_recovery_required")
        shared = head["snapshot"]
        baseline = read(device / "baseline")
        adapter.verify_snapshot(shared)
        if baseline != shared:
            adapter.verify_snapshot(baseline)
        before = {"local": inventory(device / "files"), "remote": shared["files"],
                  "baseline": baseline["files"]}
        action = None
        if request is not None:
            action = action_details(device, request, shared, baseline, before["local"])
            token = confirmation(action)
            if confirm is None:
                return {**action, "confirmation": token}
            require(confirm == token, "reconfirmation_required")
            if action["sha256"] is None:
                return "deferred"
        if action is None and baseline == shared and before["local"] == shared["files"] and indexed(device)["last"]:
            game = read(device / "game")
            outcome = indexed(device)
            stamp = fingerprint(device / "files")
            if outcome["resync"] or outcome["inventory"] != stamp:
                save(device / "outcome", {**outcome, "inventory": stamp, "resync": False})
            if game["unsent"]:
                save(device / "game", {"settled": True, "unsent": False})
            return "noop"
        operation = uuid4().hex
        record = {"id": operation, "schema": SCHEMA, "phase": "preflight",
                  "mode": "initial" if baseline == EMPTY else "normal",
                  "head": shared, "baseline_before": baseline, "before": before, "action": action,
                  "scope": scope, "approval_required": approval_required, "observed_at": datetime.now(timezone.utc).isoformat(),
                  "error": None, "finalized": False}
        intent = {"record": record, "sealed": False}
        save(device / "start", intent, hook=lambda step: checkpoint("start_intent_" + step))
        checkpoint("start_intent")
        transaction, record = finish_start(device, cloud, intent, checkpoint, shared=adapter)
        checkpoint("preflight")
        phase(transaction, record, "planned", plan=plan(before, action))
        checkpoint("planned")
        return operation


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


def source_for(device, shared, record, name, content):
    if content in (record["before"]["remote"].get(name), record["before"]["baseline"].get(name)):
        return shared.object_source(content)
    if content == record["before"]["local"].get(name):
        return device / "files" / name
    action = record.get("action")
    require(action and (name, content) == (action["name"], action["sha256"]), "missing_source")
    return find_archive(device, action["origin"], name, content)


def archive_versions(device, shared, transaction, record, limit, checkpoint):
    path = transaction / "archive"
    total, copied = 0, 0
    seen = set()
    for name, entries in record["plan"]["keep"].items():
        for entry in entries.values():
            content = entry["sha256"]
            if entry["category"] == "official" or content in seen:
                continue
            seen.add(content)
            source = source_for(device, shared, record, name, content)
            total += source.stat().st_size
            require(limit is None or total <= limit, "archive_full")
            if not path.exists():
                new_dir(path)
            archived = directory(path) / content
            if archived.exists():
                check_file(archived, content)
            else:
                copied += copy_tree(path, content, source, content)
                checkpoint("archive_file")
    return copied


def changes(record):
    before = record["before"]
    return {name: content for name, content in record["plan"]["winners"].items()
            if content != before["local"].get(name) or content != before["remote"].get(name)}


def stage(device, cloud, shared, transaction, record, rclone, limit, checkpoint, pass_fds, transfer_observer, cancel):
    delta = changes(record)
    if not delta:
        return None, 0
    stage_id = uuid4().hex
    phase(transaction, record, "archived", attempts=[*record.get("attempts", []), stage_id])
    folder = new_dir(cloud.parent / "staging" / stage_id)
    left, right = (new_dir(folder / side) for side in ("left", "right"))
    work = new_dir(folder / "work")
    config = folder / "empty.conf"
    config.touch()
    total = 0
    for name, content in delta.items():
        source = source_for(device, shared, record, name, content)
        total += 2 * source.stat().st_size
        require(limit is None or total <= limit, "stage_full")
        origin = left if record["before"]["local"].get(name) == content else right
        copy_tree(origin, name, source, content)
        checkpoint("stage_file")
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("RCLONE_")}
    command = [str(rclone.resolve(strict=True)), "--config", str(config), "--cache-dir",
               str(folder / "cache"), "bisync", str(left), str(right), "--workdir",
               str(work), "--compare", "size,checksum", "--resync"]
    if cancel is not None:
        run_supervised(command, env=env, folder=folder, pass_fds=pass_fds, fence=device / "transfer",
                       shared_fence=cloud / "transfer", operation=transaction.name, cancel=cancel, observer=transfer_observer)
    else:
        with subprocess.Popen(command, env=env, cwd=folder, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, pass_fds=pass_fds) as process:
            if transfer_observer:
                transfer_observer(process.pid)
            try:
                require(process.wait() == 0, "bisync_failed")
            finally:
                if transfer_observer:
                    transfer_observer(None)
    require(inventory(left) == inventory(right) == delta, "stage_integrity")
    checkpoint("stage_verified")
    return folder / "left", total


def verify_preservation(transaction, record):
    winners = record["plan"]["winners"]
    keep = record["plan"]["keep"]
    for side, manifest in record["before"].items():
        for name, content in manifest.items():
            entry = keep.get(name, {}).get(side)
            require(entry and entry["sha256"] == content, "unexplained_loss")
            category = entry["category"]
            if category == "official":
                require(winners.get(name) == content, "unexplained_loss")
            else:
                require(category in {"archive", "conflict"}, "unexplained_loss")
                check_file(directory(transaction / "archive") / content, content)


def publish_cloud(shared, transaction, record, stage_root, checkpoint, authorize):
    next_snapshot = snapshot(record)
    if next_snapshot == record["head"]:
        return 0
    copied = 0
    for name, content in next_snapshot["files"].items():
        # 共有に存在する内容は照合する。存在しない内容だけを転送する。
        size = shared.transfer(content, stage_root / name)
        copied += size
        if size:
            checkpoint("generation_object")
    shared.store_manifest(next_snapshot)
    checkpoint("generation_manifest")
    if authorize:
        authorize()
    shared.publish(record["head"], next_snapshot, transaction.name, checkpoint)
    return copied


def clean_staging(cloud, record):
    staging = directory(cloud.parent / "staging")
    for attempt in record.get("attempts", []):
        require(re.fullmatch(r"[0-9a-f]{32}", attempt), "invalid_stage")
        path = staging / attempt
        if path.exists():
            shutil.rmtree(directory(path))
            flush_dir(staging)


def advance(root, name, rclone, *, recover=False, archive_limit=None, stage_limit=None,
            checkpoint=lambda _: None, transaction_id=None, capacity_limits=None, transfer_observer=None,
            online=True, transport=None, storage=None, authorize=None, cancel=None):
    if not online:
        return "offline"
    device = device_path(root, name)
    cloud = device.parent.parent / "cloud"
    with lock(device / "gate") as device_fd, lock(cloud / "gate") as cloud_fd:
        checked_areas(device, cloud, storage)
        require(read(device / "transfer") is None and read(cloud / "transfer") is None, "transfer_unconfirmed")
        require(read(device / "game")["settled"], "save_unsettled")
        shared = transport or LocalShared(cloud)
        listed_head(shared)
        intent = read(device / "start")
        if intent is not None:
            require(recover, "start_recovery_required")
            finish_start(device, cloud, intent, checkpoint, transaction_id, shared)
        transaction, record = journals(device)
        if transaction_id is not None:
            require(re.fullmatch(r"[0-9a-f]{32}", transaction_id), "invalid_transaction")
            if transaction is None or transaction.name != transaction_id:
                previous = device / "transactions" / transaction_id
                completed = read(previous / "journal")
                require(recover and completed["phase"] == "complete" and completed["finalized"],
                        "wrong_transaction")
                expected = snapshot(completed)
                shared.verify_snapshot(expected)
                require(shared.evidence(completed["id"], expected)
                        == evidence_record(device, completed, expected), "evidence_mismatch")
                verify_preservation(previous, completed)
                if snapshot(completed) == shared.head()["snapshot"]:
                    return "already_complete"
                return "historical_complete"
        require(transaction is not None, "no_transaction")
        require(recover or record["phase"] == "planned" and not record.get("started"),
                "recovery_required")
        if record["phase"] in {"stale", "deferred"}:
            require(recover and record["finalized"], "recovery_required")
            clean_staging(cloud, record)
            release_pending(device)
            if record["phase"] == "deferred":
                return "deferred"
            return "reconfirmation_required" if record.get("action") else "replan"
        if not read(device / "policy")["enabled"]:
            return "disabled"
        phase(transaction, record, record["phase"], started=True)
        try:
            return resume(device, cloud, transaction, record, rclone, archive_limit,
                          stage_limit, checkpoint, (device_fd, cloud_fd), capacity_limits,
                          transfer_observer, shared, storage, authorize, cancel)
        except (SyncError, OSError) as error:
            record["error"] = str(error) if isinstance(error, SyncError) else "filesystem_error"
            try:
                save(transaction / "journal", record)
            except OSError:
                error.add_note("復旧理由を記録できませんでした。保留印を維持します。")
            raise


def resume(device, cloud, transaction, record, rclone, archive_limit, stage_limit,
           checkpoint, pass_fds, capacity_limits, transfer_observer, shared, storage, authorize, cancel):
    current_phase = record["phase"]
    head = shared.head()
    if current_phase == "preflight":
        phase(transaction, record, "planned", plan=plan(record["before"], record.get("action")))
    require(record["plan"] == plan(record["before"], record.get("action")), "invalid_plan")
    expected = snapshot(record)
    shared_changed = expected != record["head"]
    before_publication = current_phase in {"preflight", "planned", "archived", "staged"}
    already_published = shared_changed and shared.reconcile(expected, transaction.name)
    require(current_phase == "complete" or not shared_changed and not before_publication
            or head["pending"] in (None, transaction.name), "cloud_recovery_required")
    baseline = read(device / "baseline")
    require(baseline == record["baseline_before"] or (
        current_phase in {"verified", "baseline_committed", "complete"} and baseline == expected
    ), "baseline_changed")
    if before_publication and head["snapshot"] != record["head"] and not already_published:
        require(head["snapshot"]["generation"] > record["head"]["generation"], "cloud_state_unknown")
        shared.verify_snapshot(head["snapshot"])
        allowed_local(device, record, published=False)
        phase(transaction, record, "stale", finalized=True, error="generation_changed")
        clean_staging(cloud, record)
        release_pending(device)
        return "reconfirmation_required" if record.get("action") else "replan"
    if shared_changed and current_phase != "complete":
        require(already_published or before_publication and head["snapshot"] == record["head"],
                "cloud_state_unknown")
    def authorize_new_work():
        if record.get("approval_required") or record["scope"].get("host_managed"):
            require(authorize is not None, "approval_required")
        if authorize:
            authorize()

    if before_publication and not already_published:
        authorize_new_work()
        action = record.get("action")
        if action:
            require(action_details(device, action["request"], record["head"], record["baseline_before"],
                                   record["before"]["local"]) == action, "reconfirmation_required")
        allowed_local(device, record, published=False)
        shared.verify_snapshot(record["head"])
        shared.verify_snapshot(record["baseline_before"])
        capacity = capacity_plan(device, cloud, transaction, record, expected,
                                 lambda name, content: source_for(device, shared, record, name, content),
                                 shared, capacity_limits, archive_limit, stage_limit, storage)
        phase(transaction, record, record["phase"], capacity=capacity)
        archived = archive_versions(device, shared, transaction, record, archive_limit, checkpoint)
        verify_preservation(transaction, record)
        phase(transaction, record, "archived", archived_bytes=archived,
              conflict_details=conflict_details(device, shared, transaction, record))
        stage_root, staged = stage(device, cloud, shared, transaction, record, rclone, stage_limit,
                                  checkpoint, pass_fds, transfer_observer, cancel)
        protected = shared.preserve(device, transaction, record, expected, checkpoint)
        phase(transaction, record, "staged", staged_bytes=staged, evidence_bytes=protected)
        shared.begin_transfer(record, expected != record["head"])
        authorize_new_work()
        copied = publish_cloud(shared, transaction, record, stage_root, checkpoint, authorize_new_work)
        phase(transaction, record, "cloud_published", shared_bytes=copied)
    shared.verify_snapshot(expected)
    require(shared.evidence(record["id"], expected)
            == evidence_record(device, record, expected), "evidence_mismatch")
    verify_preservation(transaction, record)
    if current_phase == "complete":
        require(baseline == expected and inventory(device / "files") == expected["files"],
                "completed_state_changed")
    else:
        if before_publication or current_phase in {"cloud_published", "local_published"}:
            phase(transaction, record, "cloud_published")
            allowed_local(device, record, published=True)
            existing = inventory(device / "files")
            if not shared_changed and existing == record["before"]["local"] and existing != expected["files"]:
                authorize_new_work()
            copied = 0
            for name, content in expected["files"].items():
                if existing.get(name) != content:
                    copied += copy_tree(device / "files", name, shared.object_source(content), content)
                    checkpoint("local_file")
            phase(transaction, record, "local_published", local_bytes=copied)
        require(inventory(device / "files") == expected["files"], "local_integrity")
        phase(transaction, record, "verified")
        checkpoint("before_baseline")
        save(device / "baseline", expected)
        checkpoint("after_baseline")
        phase(transaction, record, "baseline_committed")
        save(device / "game", {"settled": True, "unsent": False})
        phase(transaction, record, "complete", error=None)
        checkpoint("after_complete")
    latest = shared.head()["snapshot"]
    require(latest == expected or latest["generation"] > expected["generation"], "cloud_state_unknown")
    finalize_outcome(device, record, expected, latest, inventory_stamp=fingerprint(device / "files"))
    shared.release(transaction.name)
    checkpoint("after_shared_clear")
    clean_staging(cloud, record)
    phase(transaction, record, "complete", error=None, finalized=True)
    checkpoint("before_local_clear")
    release_pending(device, checkpoint)
    return "ok" if expected == latest else "resync_required"


def defer_before_publication(root, name, *, transport=None):
    """ゲームの起動枠を返す。公開済みまたは不明な操作は明示復旧に残す。"""
    device = device_path(root, name)
    cloud = device.parent.parent / "cloud"
    with lock(device / "gate"), lock(cloud / "gate"):
        require(read(cloud / "transfer") is None, "transfer_unconfirmed")
        transaction, record = journals(device)
        if transaction is None:
            return "idle"
        shared = transport or LocalShared(cloud)
        head = listed_head(shared)
        shared.verify_snapshot(head["snapshot"])
        require(record["phase"] in {"preflight", "planned", "archived", "staged"}
                and head["pending"] != transaction.name
                and head["snapshot"]["transaction"] != transaction.name
                and read(device / "baseline") == record["baseline_before"], "recovery_required")
        require(inventory(device / "files") == record["before"]["local"], "local_changed")
        phase(transaction, record, "deferred", finalized=True)
        clean_staging(cloud, record)
        release_pending(device)
        return "deferred"


def inspect_handoff(root, *, details=False):
    """共有側の事実を照合する。旧所有端末の権限を変更しない。"""
    cloud = checked_root(root) / "cloud"
    directory(cloud)
    with lock(cloud / "gate"):
        head = cloud_head(cloud)
        check_snapshot(cloud, head["snapshot"])
        owner = head["pending"]
        require(owner is None or owner == head["snapshot"]["transaction"], "cloud_state_unknown")
        evidence = None
        if owner:
            evidence = LocalShared(cloud).evidence(owner, head["snapshot"])
            require(evidence["plan"] == plan(evidence["before"], evidence["action"])
                    and evidence["plan"]["winners"] == head["snapshot"]["files"],
                    "evidence_plan_mismatch")
        result = {"generation": head["snapshot"]["generation"], "operation": owner,
                  "status": "owner_recovery_required" if owner else "idle"}
        if details:
            result["evidence"] = evidence
        return result
