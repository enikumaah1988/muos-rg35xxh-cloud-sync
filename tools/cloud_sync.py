"""架空データ用の同期計画と、通信を行わない Drive の模擬実装。"""
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import PurePosixPath
import re
from threading import Lock
import unicodedata

KINDS = frozenset({"rom", "save", "state", "settings", "metadata"})


def check_id(value):
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", value):
        raise ValueError("同期識別子が不正です")


@dataclass(frozen=True)
class Scope:
    system: str
    core: str
    kind: str
    compatibility: str = ""

    def __post_init__(self):
        check_id(self.system)
        check_id(self.core)
        if self.kind not in KINDS:
            raise ValueError("同期種別が不正です")
        if self.kind == "state" or self.compatibility:
            check_id(self.compatibility)


@dataclass(frozen=True)
class Profile:
    device: str
    model: str
    enabled: frozenset[Scope]

    def __post_init__(self):
        check_id(self.device)
        check_id(self.model)
        if self.model == "rg35xxh" and any(
            scope.kind == "rom" and scope.system in {"ps2", "nds"} for scope in self.enabled
        ):
            raise ValueError("この端末ではPS2・DSのROM同期を選べません")


class SyncError(RuntimeError):
    pass


def validate_names(*inventories):
    spellings = {}
    names = set().union(*inventories)
    for name in names:
        path = PurePosixPath(name)
        if (path.is_absolute() or path.as_posix() != name or path == PurePosixPath(".")
                or any(part == ".." or part.endswith((".", " ")) for part in path.parts)
                or any(ord(char) < 32 or char in '\\:*?"<>|' for char in name)):
            raise SyncError("invalid_path")
        if any(parent.as_posix() in names for parent in path.parents):
            raise SyncError("ambiguous_name")
        for prefix in (*path.parents, path):
            raw = prefix.as_posix()
            key = unicodedata.normalize("NFC", raw).casefold()
            if spellings.setdefault(key, raw) != raw:
                raise SyncError("ambiguous_name")


def manifest(data):
    return {name: sha256(content).digest() for name, content in data.items()}


def choose_version(left, right, old):
    """欠落を伝播させず、両側の編集では共有版を原名に維持する。"""
    if left == right:
        return (left if left is not None else old), False
    if left is None or right is None:
        return (right if left is None else left), False
    if left == old:
        return right, False
    if right == old:
        return left, False
    return right, True


class FakeDrive:
    """同一プロセス内の一括公開。障害は公開前に注入する。"""

    def __init__(self, capacity=64 * 1024 * 1024):
        self.capacity = capacity
        self.files = {}
        self.conflicts = {}
        self.fault = None
        self.lock = Lock()

    def publish(self, scope, files, conflicts, expected):
        if self.fault in {"authentication", "interrupted"}:
            raise SyncError(self.fault)
        proposed = {**self.files, scope: files}
        archived = {**self.conflicts, **conflicts}
        byte_count = sum(len(value) for data in (*proposed.values(), *archived.values())
                         for value in data.values())
        if byte_count > self.capacity:
            raise SyncError("remote_full")
        if self.fault == "integrity" or manifest(proposed[scope]) != expected:
            raise SyncError("verification_failed")
        self.files = proposed
        self.conflicts = archived


class Device:
    def __init__(self, profile, capacity=64 * 1024 * 1024):
        self.profile = profile
        self.capacity = capacity
        self.files = {}
        self.baselines = {}
        self.history = deque(maxlen=30)
        self.last_success = None


def sync(device, drive, scope, *, online=True):
    """共有範囲を一つ同期する。結果履歴にはファイル名を含めない。"""
    if scope not in device.profile.enabled:
        return "disabled"
    if not online:
        return "offline"
    if not drive.lock.acquire(blocking=False):
        return "busy"
    try:
        local = device.files.get(scope, {})
        remote = drive.files.get(scope, {})
        baseline = device.baselines.get(scope, {})
        validate_names(local, remote, baseline)
        merged, conflicts = {}, {}
        restored = 0
        for name in sorted(local.keys() | remote.keys() | baseline.keys()):
            left, right, old = local.get(name), remote.get(name), baseline.get(name)
            chosen, conflict = choose_version(left, right, old)
            if conflict:
                # 競合版をエミュレーターの探索範囲外に置く。
                key = (scope, name, sha256(left).digest(), sha256(right).digest())
                conflicts[key] = {"local": left, "remote": right}
            if chosen is not None:
                merged[name] = chosen
                restored += old is not None and (left is None or right is None)
        local_proposed = {**device.files, scope: merged.copy()}
        if sum(len(value) for data in local_proposed.values() for value in data.values()) > device.capacity:
            raise SyncError("local_full")
        expected = manifest(local_proposed[scope])
        drive.publish(scope, merged, conflicts, expected)
        device.files = local_proposed
        device.baselines[scope] = merged.copy()
        device.last_success = datetime.now(timezone.utc)
        device.history.append(("ok", len(merged), len(conflicts), restored))
        return "ok"
    except SyncError as error:
        device.history.append((str(error), 0, 0, 0))
        return str(error)
    finally:
        drive.lock.release()
