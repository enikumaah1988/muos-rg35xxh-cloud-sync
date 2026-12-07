"""複数範囲のプロファイルと隔離エンジンを結ぶホスト用アプリ。"""
from dataclasses import dataclass, asdict
from pathlib import Path
import threading

from cloud_adapters import LabStorage, MockDrive, SharedAdapter, StorageAdapter
from cloud_sync import KINDS, SyncError, check_id
from sync_lab import advance, create_lab, device_path, prepare, register
from sync_lab_actions import find_archive, indexed
from sync_lab_game import game_status
from sync_lab_storage import canonical, digest, inventory, read, require, save, write_tree


@dataclass(frozen=True)
class Scope:
    system: str
    core: str
    kind: str
    game_id: str
    compatibility: str
    title: str
    compatibility_verified: bool = False

    def __post_init__(self):
        for value in (self.system, self.core, self.game_id, self.compatibility):
            check_id(value)
        require(self.kind in KINDS, "invalid_kind")

    @property
    def id(self):
        return digest(canonical([self.system, self.core, self.kind, self.game_id, self.compatibility]))

    @property
    def allowed(self):
        return self.kind not in {"save", "state"} or self.compatibility_verified


class CloudApp:
    def __init__(self, root, rclone, scopes, *, device="host-demo", model="rg35xxh", group="dummy-group",
                 storage_factory=LabStorage, shared_factory=MockDrive):
        for value in (device, model, group):
            check_id(value)
        self.root, self.rclone = root, rclone
        self.device, self.model, self.group = device, model, group
        self.scopes = {scope.id: scope for scope in scopes}
        require(len({key[:20] for key in self.scopes}) == len(self.scopes), "scope_path_collision")
        self.profile_path = root / "profile"
        if not self.profile_path.exists():
            save(self.profile_path, {"device": device, "model": model, "group": group, "enabled": []})
        profile = read(self.profile_path)
        require((profile["device"], profile["model"], profile["group"]) == (device, model, group),
                "profile_identity_changed")
        self.adapters: dict[str, SharedAdapter] = {}
        self.storages: dict[str, StorageAdapter] = {}
        for key, scope in self.scopes.items():
            # 短いパスは bisync の一覧ファイル名の上限を避けるため。
            location = self.location(key)
            if not location.exists():
                create_lab(location)
                register(location, device, scope={**asdict(scope), "id": key, "group": group})
            stored = read(device_path(location, device) / "scope")
            require(stored["id"] == key and stored["group"] == group, "scope_identity_changed")
            self.adapters[key] = shared_factory(location, group, key)
            self.storages[key] = storage_factory(location, device)
        self.online = False
        self.lock = threading.RLock()
        self.worker = None
        self.cancel = threading.Event()
        self.job = None

    def location(self, key):
        require(key in self.scopes, "unknown_scope")
        return self.root / ("s-" + key[:20])

    def allowed(self, scope):
        return scope.allowed and not (self.model == "rg35xxh" and scope.kind == "rom"
                                      and scope.system in {"ps2", "nds"})

    def enabled(self, key):
        return key in read(self.profile_path)["enabled"]

    def idle(self):
        require(self.worker is None or not self.worker.is_alive(), "busy")

    def toggle(self, key):
        with self.lock:
            self.idle()
            require(key in self.scopes and self.allowed(self.scopes[key]), "compatibility_unverified")
            profile = read(self.profile_path)
            keys = set(profile["enabled"])
            keys.symmetric_difference_update({key})
            save(self.profile_path, {**profile, "enabled": sorted(keys)})

    def set_online(self, online):
        with self.lock:
            self.idle()
            self.online = bool(online)

    def state(self):
        with self.lock:
            if self.worker and self.worker.is_alive():
                return {"job": dict(self.job), "online": self.online, "scopes": []}
            rows = []
            for key, scope in self.scopes.items():
                device = device_path(self.location(key), self.device)
                try:
                    status = game_status(self.location(key), self.device, online=self.online,
                                         transport=self.adapters[key])
                    conflicts = list(indexed(device)["conflicts"].values())
                except (SyncError, OSError) as error:
                    try:
                        status = game_status(self.location(key), self.device, online=False)
                        conflicts = list(indexed(device)["conflicts"].values())
                    except (SyncError, OSError):
                        status, conflicts = {}, []
                    status.update(error=str(error), shared_unconfirmed=True)
                rows.append({**asdict(scope), "id": key, "allowed": self.allowed(scope), "enabled": self.enabled(key),
                             "status": status, "conflicts": conflicts})
            return {"job": self.job, "online": self.online, "scopes": rows}

    def archives(self, key):
        with self.lock:
            self.idle()
            root = self.location(key)
            device = device_path(root, self.device)
            result = set()
            for folder in (device / "transactions").iterdir():
                record = read(folder / "journal")
                if record["phase"] != "complete" or not record["finalized"]:
                    continue
                for name, entries in record["plan"]["keep"].items():
                    for item in entries.values():
                        if item["category"] != "official":
                            result.add((folder.name, name, item["sha256"]))
            return [{"origin": origin, "name": name, "sha256": content} for origin, name, content in sorted(result)]

    def conflict(self, key, conflict_id):
        with self.lock:
            self.idle()
            device = device_path(self.location(key), self.device)
            entry = indexed(device)["conflicts"].get(conflict_id)
            require(entry is not None, "unknown_conflict")
            current = inventory(device / "files").get(entry["name"])
            versions = {}
            for side, value in entry["version_details"].items():
                try:
                    find_archive(device, entry["origin"], entry["name"], value["sha256"])
                    verified = True
                except (SyncError, OSError):
                    verified = False
                versions[side] = {**value, "archive_verified": verified,
                                  "matches_local_now": current == value["sha256"]}
            return {**entry, "version_details": versions}

    def preview_action(self, key, request):
        with self.lock:
            self.idle()
            require(self.enabled(key), "scope_disabled")
            return prepare(self.location(key), self.device, online=self.online, request=request,
                           transport=self.adapters[key])

    def start(self, key, mode, *, request=None, token=None):
        with self.lock:
            self.idle()
            require(mode in {"sync", "recover", "resolve", "restore"}, "invalid_action")
            location = self.location(key)
            require(mode == "recover" or self.enabled(key), "scope_disabled")
            require(mode not in {"resolve", "restore"} or (
                isinstance(request, dict) and request.get("kind") == mode and token
            ), "confirmation_required")
            self.cancel.clear()
            self.job = {"running": self.online, "phase": "prepare", "result": None, "scope": key}
            if not self.online:
                self.job["result"] = "offline"
                return dict(self.job)

            def mark(phase):
                with self.lock:
                    self.job["phase"] = phase
                require(not self.cancel.is_set(), "interrupted")

            def run():
                result = "unknown"
                try:
                    adapter = self.adapters[key]
                    require(all(area.readable and area.writable for area in self.storage(key).values()),
                            "storage_unavailable")
                    if mode == "recover":
                        operation = None
                    elif request is not None:
                        operation = prepare(location, self.device, request=request, confirm=token,
                                            transport=adapter, checkpoint=mark)
                    else:
                        operation = prepare(location, self.device, transport=adapter, checkpoint=mark)
                    result = operation
                    if mode == "recover" or isinstance(operation, str) and len(operation) == 32:
                        result = advance(location, self.device, self.rclone, recover=mode == "recover",
                                         transport=adapter, checkpoint=mark)
                except (SyncError, OSError) as error:
                    result = str(error) if isinstance(error, SyncError) else "filesystem_error"
                finally:
                    with self.lock:
                        self.job.update(running=False, result=result)

            self.worker = threading.Thread(target=run)
            self.worker.start()
            return dict(self.job)

    def storage(self, key):
        self.location(key)
        return self.storages[key].areas()


def demo_app(root: Path, rclone: Path):
    title = "星を巡る長い旅の記憶と帰還の物語　架空ゲーム完全版"
    scopes = [Scope("snes", "snes9x", kind, "dummy-game", "dummy-format-v1", title, True)
              for kind in ("save", "rom", "state", "settings", "metadata")]
    app = CloudApp(root, rclone, scopes)
    key = scopes[0].id
    location = app.location(key)
    register(location, "dummy-peer", scope=asdict(scopes[0]))
    write_tree(location / "devices" / "dummy-peer" / "files", "game.srm", b"dummy shared save")
    prepare(location, "dummy-peer")
    advance(location, "dummy-peer", rclone)
    write_tree(location / "devices" / app.device / "files", "game.srm", b"dummy local save")
    return app
