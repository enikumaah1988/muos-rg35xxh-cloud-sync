"""容量計画と、所有端末から独立して照合する公開前資料。"""
from collections import defaultdict
import os
import shutil

from sync_lab_storage import canonical, check_file, copy_tree, directory, new_dir, read, require, save


def retained_versions(record):
    return {entry["sha256"]: name for name, entries in record["plan"]["keep"].items()
            for entry in entries.values() if entry["category"] != "official"}


def storage_paths(device, cloud):
    return {"management": device, "game": device / "files", "archive": device / "transactions",
            "staging": cloud.parent / "staging", "shared": cloud, "evidence": cloud.parent / "evidence"}


def checked_areas(device, cloud, storage):
    if storage is None:
        return None
    areas = storage.areas()
    for role, path in storage_paths(device, cloud).items():
        require(role in areas, "storage_layout_mismatch")
        area = areas[role]
        require(area.path == path and area.medium_id == f"linux:{path.stat().st_dev}",
                "storage_layout_mismatch")
        require(area.readable and area.writable and area.persistent
                and area.atomic_replace_on_same_medium, "storage_unavailable")
    return areas


def capacity_plan(device, cloud, transaction, record, expected, source_for, shared,
                  limits=None, archive_limit=None, stage_limit=None, storage=None):
    local = record["before"]["local"]
    remote = record["before"]["remote"]
    versions = retained_versions(record)
    sizes = {content: source_for(name, content).stat().st_size
             for content, name in versions.items()}
    archived = sum(sizes.values())
    stage = local_writes = 0
    new_objects = {}
    for name, content in expected["files"].items():
        if local.get(name) == remote.get(name) == content:
            continue
        size = source_for(name, content).stat().st_size
        stage += 2 * size
        if local.get(name) != content:
            local_writes += size
        if not shared.has_object(content):
            new_objects[content] = size
    require(archive_limit is None or archived <= archive_limit, "archive_full")
    require(stage_limit is None or stage <= stage_limit, "stage_full")
    # 置換時の旧ファイルは空き容量に含まれない。新ファイル一式とメタデータを予約する。
    metadata = max(65536, 8 * (len(canonical(record)) + len(canonical(expected))
                               + len(canonical(read(device / "outcome")))))
    evidence = cloud.parent / "evidence" / record["id"]
    residual_paths = [transaction, evidence]
    residual = 0
    for attempt in record.get("attempts", []):
        folder = cloud.parent / "staging" / attempt
        if folder.exists():
            residual += sum(path.stat().st_size for path in folder.rglob("*") if path.is_file())
    already_allocated = residual + sum(path.stat().st_size for folder in residual_paths
                                      for path in folder.rglob("*") if path.is_file())
    need = {"local": local_writes + archived + metadata,
            "work": stage + metadata,
            "shared": sum(new_objects.values()) + metadata,
            "evidence": archived + metadata}
    demands = {"management": metadata, "game": local_writes, "archive": archived,
               "staging": need["work"], "shared": need["shared"], "evidence": need["evidence"]}
    areas = checked_areas(device, cloud, storage)
    volumes = defaultdict(int)
    free = {}
    for role, path in storage_paths(device, cloud).items():
        filesystem = path.stat().st_dev
        available = shutil.disk_usage(path).free
        if areas is not None:
            area = areas[role]
            available = min(available, area.free_bytes)
        volumes[filesystem] += demands[role]
        free[filesystem] = min(free.get(filesystem, available), available)
    for role, required in need.items():
        if limits is not None and role in limits:
            require(required <= limits[role], "capacity_" + role)
    for filesystem, bytes_needed in volumes.items():
        require(bytes_needed <= free[filesystem], f"capacity_filesystem:{bytes_needed}:{free[filesystem]}")
    return {"required": need, "free_by_filesystem": {str(key): value for key, value in free.items()},
            "retained_stage_bytes": residual, "incomplete_allocated_bytes": already_allocated,
            "test_limits": limits,
            "details": {"archive": archived, "staging": stage, "new_objects": sum(new_objects.values()),
                        "replacement": local_writes, "metadata_reserve_per_area": metadata}}


def evidence_record(device, record, expected):
    return {"id": record["id"], "owner": device.name, "before": record["before"],
            "base": record["baseline_before"], "head": record["head"], "published": expected,
            "plan": record["plan"], "action": record.get("action"),
            "verification": {"algorithm": "sha256", "preservation": "verified"},
            "archive_sha256": sorted(retained_versions(record))}


def verify_evidence(root, operation, expected=None):
    folder = directory(root / "evidence" / operation)
    record = read(folder / "manifest")
    require(record["id"] == operation and (expected is None or record["published"] == expected),
            "evidence_mismatch")
    require(record["verification"] == {"algorithm": "sha256", "preservation": "verified"}
            and record["archive_sha256"] == sorted(retained_versions(record)), "evidence_plan_mismatch")
    for content in record["archive_sha256"]:
        check_file(directory(folder / "objects") / content, content)
    return record


def preserve_evidence(device, transaction, record, expected, checkpoint):
    root = device.parent.parent
    folder = root / "evidence" / record["id"]
    if not os.path.lexists(folder):
        new_dir(folder)
    directory(folder)
    objects = folder / "objects"
    if not os.path.lexists(objects):
        new_dir(objects)
    payload = evidence_record(device, record, expected)
    copied = 0
    for content in payload["archive_sha256"]:
        target = directory(objects) / content
        if os.path.lexists(target):
            check_file(target, content)
        else:
            copied += copy_tree(objects, content, transaction / "archive" / content, content)
    manifest = folder / "manifest"
    if not os.path.lexists(manifest):
        save(manifest, payload)
    require(verify_evidence(root, record["id"], expected) == payload, "evidence_mismatch")
    checkpoint("evidence_verified")
    return copied
