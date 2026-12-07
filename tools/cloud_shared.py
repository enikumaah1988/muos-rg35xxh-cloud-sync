"""共有ヘッド・内容・予約を扱う隔離ファイルシステム実装。"""
import re
from typing import Protocol

from cloud_sync import SyncError, validate_names
from sync_lab_safety import preserve_evidence, verify_evidence
from sync_lab_storage import check_file, copy_tree, directory, read, require, save


class SharedAdapter(Protocol):
    def head(self): ...
    def listing(self, head): ...
    def object_source(self, content): ...
    def transfer(self, content, source): ...
    def has_object(self, content): ...
    def has_manifest(self, operation): ...
    def begin_transfer(self, record, publishes): ...
    def verify_snapshot(self, snapshot): ...
    def store_manifest(self, snapshot): ...
    def publish(self, expected, snapshot, operation, checkpoint): ...
    def reconcile(self, snapshot, operation): ...
    def release(self, operation): ...
    def preserve(self, device, transaction, record, expected, checkpoint): ...
    def evidence(self, operation, expected): ...


def listed_head(shared):
    head = shared.head()
    listing = shared.listing(head)
    require(listing.get("complete") is True
            and listing.get("generation") == head["snapshot"]["generation"], "drive_list_incomplete")
    entries = {}
    for item in listing["objects"]:
        name = item["name"]
        require(name not in entries, "drive_duplicate_name")
        require(isinstance(item.get("object_id"), str) and bool(item["object_id"]), "drive_list_incomplete")
        entries[name] = item["sha256"]
    require(entries == head["snapshot"]["files"], "drive_list_mismatch")
    return head


class LocalShared:
    """呼出元が共有ゲートを保持する。Drive の条件付き更新は別契約。"""

    def __init__(self, cloud):
        self.cloud = cloud

    def head(self):
        return read(self.cloud / "head")

    def listing(self, head):
        files = head["snapshot"]["files"]
        validate_names(files)
        return {"generation": head["snapshot"]["generation"], "complete": True,
                "objects": [{"name": name, "object_id": content, "sha256": content}
                            for name, content in sorted(files.items())]}

    def object_path(self, content):
        require(re.fullmatch(r"[0-9a-f]{64}", content), "invalid_digest")
        return directory(self.cloud / "objects") / content

    def object_source(self, content):
        path = self.object_path(content)
        check_file(path, content)
        return path

    def has_object(self, content):
        return self.object_path(content).exists()

    def has_manifest(self, operation):
        return self.manifest_path(operation).exists()

    def begin_transfer(self, record, publishes):
        pass

    def transfer(self, content, source):
        target = self.object_path(content)
        if target.exists():
            check_file(target, content)
            return 0
        return copy_tree(target.parent, content, source, content)

    def manifest_path(self, operation):
        require(re.fullmatch(r"[0-9a-f]{32}", operation), "invalid_generation")
        return directory(self.cloud / "generations") / operation

    def verify_snapshot(self, snapshot):
        if snapshot == {"generation": 0, "transaction": None, "files": {}}:
            return
        require(read(self.manifest_path(snapshot["transaction"])) == snapshot, "cloud_integrity")
        for content in set(snapshot["files"].values()):
            try:
                self.object_source(content)
            except (SyncError, OSError) as error:
                raise SyncError("cloud_integrity") from error

    def store_manifest(self, snapshot):
        path = self.manifest_path(snapshot["transaction"])
        if path.exists():
            require(read(path) == snapshot, "manifest_mismatch")
        else:
            save(path, snapshot)

    def publish(self, expected, snapshot, operation, checkpoint):
        require(self.head() == {"snapshot": expected, "pending": None}, "drive_generation_changed")
        require(snapshot["transaction"] == operation
                and snapshot["generation"] == expected["generation"] + 1, "manifest_mismatch")
        self.verify_snapshot(snapshot)
        save(self.cloud / "head", {"snapshot": snapshot, "pending": operation})
        checkpoint("after_cloud")

    def reconcile(self, snapshot, operation):
        if self.head() != {"snapshot": snapshot, "pending": operation}:
            return False
        self.verify_snapshot(snapshot)
        return True

    def release(self, operation):
        head = self.head()
        if head["pending"] == operation:
            require(head["snapshot"]["transaction"] == operation, "cloud_state_unknown")
            save(self.cloud / "head", {**head, "pending": None})

    def preserve(self, device, transaction, record, expected, checkpoint):
        return preserve_evidence(device, transaction, record, expected, checkpoint)

    def evidence(self, operation, expected):
        return verify_evidence(self.cloud.parent, operation, expected)
