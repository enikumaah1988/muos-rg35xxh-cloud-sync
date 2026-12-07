"""競合の採用・旧版復元の明示確認と永続索引。"""
from datetime import datetime, timezone
import re

from cloud_sync import SyncError, validate_names
from sync_lab_storage import canonical, check_file, digest, read, require, save


def indexed(device):
    outcome = read(device / "outcome")
    require(isinstance(outcome, dict) and isinstance(outcome.get("conflicts"), dict),
            "invalid_outcome")
    return outcome


def find_archive(device, origin, name, content):
    require(re.fullmatch(r"[0-9a-f]{32}", origin) and re.fullmatch(r"[0-9a-f]{64}", content),
            "invalid_archive_id")
    folder = device / "transactions" / origin
    record = read(folder / "journal")
    require(record.get("id") == origin and record.get("phase") == "complete"
            and record.get("finalized"), "archive_not_committed")
    entries = record["plan"]["keep"].get(name, {}).values()
    require(any(entry["sha256"] == content and entry["category"] in {"archive", "conflict"}
                for entry in entries), "unknown_archive")
    path = folder / "archive" / content
    check_file(path, content)
    return path


def action_details(device, request, head, baseline, local):
    kind = request["kind"]
    conflict = None
    if kind == "resolve":
        conflict = indexed(device)["conflicts"].get(request["id"])
        require(conflict is not None, "unknown_conflict")
        require(request["choice"] in {"local", "remote", "defer"}, "invalid_choice")
        name, origin = conflict["name"], conflict["origin"]
        for value in conflict["versions"].values():
            find_archive(device, origin, name, value)
        content = conflict["versions"].get(request["choice"])
    else:
        require(kind == "restore", "invalid_action")
        name, origin, content = (request[key] for key in ("name", "origin", "sha256"))
        validate_names({name})
        require(all(item["name"] != name for item in indexed(device)["conflicts"].values()),
                "unresolved_conflict")
        find_archive(device, origin, name, content)
    require(name in local or name in head["files"], "current_version_missing")
    if content is not None:
        require(all(local.get(other) == head["files"].get(other)
                    for other in local.keys() | head["files"].keys() if other != name),
                "sync_other_files_first")
    return {"request": request, "name": name, "origin": origin, "sha256": content,
            "conflict": conflict,
            "shared_generation": head["generation"], "shared_id": head["transaction"],
            "baseline_id": baseline["transaction"], "current_local": local.get(name),
            "current_remote": head["files"].get(name)}


def confirmation(details):
    return digest(canonical(details))


def apply_choice(plan, action):
    if action is None:
        return plan
    name = action["name"]
    plan["winners"][name] = action["sha256"]
    plan["conflicts"].pop(name, None)
    for entry in plan["keep"].get(name, {}).values():
        # 選択前の現行版も独立して復元できる形で保持する。
        entry["category"] = "archive"
    return plan


def fingerprint(root):
    """状態照会用のメタデータ。内容照合の代用にはしない。"""
    result = {}
    for path in root.rglob("*"):
        if path.is_symlink():
            raise SyncError("invalid_entry")
        if path.is_file():
            stat = path.stat()
            result[path.relative_to(root).as_posix()] = [
                stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]
    return result


def conflict_details(device, adapter, transaction, record):
    scope = record["scope"]
    shared = record["head"]["transaction"]
    source = None
    if shared:
        try:
            source = adapter.evidence(shared, record["head"])
        except (SyncError, OSError):
            # 取得元を証明できない場合は未取得とする。
            pass
    result = {}
    for name, versions in record["plan"]["conflicts"].items():
        key = digest(canonical([record["id"], name]))
        metadata = {}
        for side, content in versions.items():
            archived = transaction / "archive" / content
            check_file(archived, content)
            observed = device.name if side == "local" else None
            if side == "remote" and source and (
                source["before"]["local"].get(name) == content
                and source["before"]["remote"].get(name) != content
                and source["published"]["files"].get(name) == content
            ):
                observed = source["owner"]
            metadata[side] = {"sha256": content, "size": archived.stat().st_size,
                              "observed_device": observed, "observed_at": record["observed_at"],
                              "archive_verified": True,
                              "matches_published": record["plan"]["winners"][name] == content}
        result[key] = {"id": key, "origin": record["id"], "name": name, "versions": versions,
                       "device": device.name, "game": scope.get("game_id"), "scope": scope,
                       "game_title": scope.get("title"), "generation": record["head"]["generation"],
                       "version_details": metadata}
    return result


def finalize_outcome(device, record, expected, latest, *, inventory_stamp):
    outcome = indexed(device)
    if outcome["last"] is None or outcome["last"]["id"] != record["id"]:
        action = record.get("action")
        if action and action["request"]["kind"] == "resolve":
            key = action["request"]["id"]
            require(key in outcome["conflicts"], "conflict_index_mismatch")
            del outcome["conflicts"][key]
        outcome["conflicts"].update(record.get("conflict_details", {}))
        outcome["last"] = {"id": record["id"], "generation": expected["generation"],
                           "snapshot": expected["transaction"],
                           "finished_at": datetime.now(timezone.utc).isoformat()}
    outcome.update(inventory=inventory_stamp, resync=expected != latest)
    save(device / "outcome", outcome)


def conflict_history(device):
    result = {}
    for folder in sorted((device / "transactions").iterdir()):
        record = read(folder / "journal")
        if record["phase"] != "complete" or not record["finalized"]:
            continue
        for key, details in record.get("conflict_details", {}).items():
            result.setdefault(key, {}).update(details)
        action = record.get("action")
        if action and action["request"]["kind"] == "resolve":
            result.setdefault(action["request"]["id"], {}).update(
                adopted=action["request"]["choice"], sha256=action["sha256"], resolved_by=record["id"])
    return [{**item, "state": "resolved" if "resolved_by" in item else "unresolved"}
            for item in result.values()]
