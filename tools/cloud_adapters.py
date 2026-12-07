"""正式アダプター境界と Linux 上の隔離実装。"""
from collections import Counter
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
from typing import Protocol

from cloud_sync import validate_names
from cloud_shared import LocalShared, SharedAdapter
from sync_lab import inspect_handoff
from sync_lab_storage import read, require, save


@dataclass(frozen=True)
class Area:
    path: Path
    medium_id: str
    free_bytes: int
    readable: bool
    writable: bool
    persistent: bool
    atomic_replace_on_same_medium: bool
    failure_domain: str


class StorageAdapter(Protocol):
    def areas(self) -> dict[str, Area]: ...


class LabStorage:
    def __init__(self, root, device):
        self.root = root
        self.device = root / "devices" / device

    def areas(self):
        paths = {"management": self.device, "game": self.device / "files",
                 "staging": self.root / "staging", "archive": self.device / "transactions",
                 "shared": self.root / "cloud", "evidence": self.root / "evidence"}
        result = {}
        for name, path in paths.items():
            medium = f"linux:{path.stat().st_dev}"
            result[name] = Area(path, medium, shutil.disk_usage(path).free,
                                os.access(path, os.R_OK), os.access(path, os.W_OK),
                                True, True, medium)
        return result


class MockDrive(LocalShared):
    """OAuth・通信を行わず、共有端点で起きる応答を再現する。"""

    def __init__(self, root, group, scope_id):
        super().__init__(root / "cloud")
        self.root = root
        self.root_id = f"mock:{group}:{scope_id}"
        binding = root / "mock-root"
        if not binding.exists():
            save(binding, self.root_id)
        self.auth = "valid"
        self.fault = None
        self.quota_available = None
        self.page_size = 2

    def access(self):
        require(read(self.root / "mock-root") == self.root_id, "drive_root_changed")
        require(self.auth == "valid", "drive_auth_" + self.auth)

    def head(self):
        self.access()
        return super().head()

    def listing(self, head):
        return self.inspect(self.cloud, head)

    def inspect(self, cloud, head):
        self.access()
        pairs = sorted(head["snapshot"]["files"].items())
        if self.fault == "duplicate" and pairs:
            pairs.append(pairs[0])
        result = []
        for start in range(0, len(pairs), self.page_size):
            result.extend({"name": name, "object_id": f"{self.root_id}:{content}", "sha256": content}
                          for name, content in pairs[start:start + self.page_size])
        require(self.fault != "incomplete", "drive_list_incomplete")
        require(all(count == 1 for count in Counter(item["name"] for item in result).values()),
                "drive_duplicate_name")
        validate_names({item["name"] for item in result})
        return {"root_id": self.root_id, "generation": head["snapshot"]["generation"],
                "complete": True, "objects": result}

    def begin_transfer(self, record, publishes):
        self.before_transfer(self.cloud, record)
        if publishes:
            self.before_publish(self.cloud, record)

    def before_transfer(self, cloud, record):
        self.access()
        require(self.fault != "disconnect" or record["plan"]["winners"] != record["head"]["files"],
                "drive_interrupted")

    def before_publish(self, cloud, record):
        self.access()
        require(self.head() == {"snapshot": record["head"], "pending": None},
                "drive_generation_changed")
        required = record["capacity"]["required"]["shared"]
        require(self.quota_available is None or required <= self.quota_available,
                f"drive_quota:{required}")

    def object_source(self, content):
        self.access()
        return super().object_source(content)

    def store_manifest(self, snapshot):
        self.access()
        return super().store_manifest(snapshot)

    def transfer(self, content, source):
        self.access()
        copied = super().transfer(content, source)
        if copied:
            require(self.fault != "disconnect", "drive_interrupted")
        return copied

    def publish(self, expected, snapshot, operation, checkpoint):
        self.access()
        super().publish(expected, snapshot, operation, checkpoint)
        require(self.fault != "unknown", "drive_publication_unknown")

    def handoff(self):
        self.access()
        return inspect_handoff(self.root, details=True)
