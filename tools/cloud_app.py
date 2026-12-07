"""複数範囲のプロファイルと隔離エンジンを結ぶホスト用アプリ。"""
from dataclasses import dataclass, asdict
from pathlib import Path
import threading

from cloud_adapters import LabStorage, MockDrive, SharedAdapter, StorageAdapter
from cloud_sync import KINDS, SyncError, check_id
from sync_lab import advance, checked_root, create_lab, device_path, prepare, register
from sync_lab_actions import find_archive, indexed
from sync_lab_game import game_status
from sync_lab_storage import canonical, digest, inventory, lock, read, require, save, write_tree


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
        require(type(self.compatibility_verified) is bool, "compatibility_unverified")

    @property
    def id(self):
        return digest(canonical([self.system, self.core, self.kind, self.game_id, self.compatibility]))

    @property
    def allowed(self):
        return self.kind not in {"save", "state"} or self.compatibility_verified


class CloudApp:
    def __init__(self, root, rclone, scopes, *, device="host-demo", model="rg35xxh", group="dummy-group",
                 storage_factory=LabStorage, shared_factory=MockDrive, reopen=False, host_managed=False):
        for value in (device, model, group):
            check_id(value)
        self.root, self.rclone = root, rclone
        self.device, self.model, self.group = device, model, group
        self.scopes = {scope.id: scope for scope in scopes}
        require(len({key[:20] for key in self.scopes}) == len(self.scopes), "scope_path_collision")
        self.profile_path = root / "profile"
        if not self.profile_path.exists():
            require(not reopen, "profile_invalid")
            require(not any(root.glob("s-*")), "profile_invalid")
            save(self.profile_path, {"device": device, "model": model, "group": group, "enabled": []})
        self.profile()
        self.adapters: dict[str, SharedAdapter] = {}
        self.storages: dict[str, StorageAdapter] = {}
        for key, scope in self.scopes.items():
            # 短いパスは bisync の一覧ファイル名の上限を避けるため。
            location = self.location(key)
            if not location.exists():
                require(not reopen, "host_scope_missing")
                create_lab(location)
                register(location, device, scope={**asdict(scope), "id": key, "group": group,
                                                  "host_managed": host_managed})
            stored = read(device_path(location, device) / "scope")
            require(isinstance(stored, dict) and stored.get("id") == key and stored.get("group") == group,
                    "scope_identity_changed")
            if reopen:
                require(stored.get("host_managed") is True, "invalid_host_workspace")
                require(read(location / "mock-root") == f"mock:{group}:{key}", "drive_root_changed")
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

    def profile(self):
        profile = read(self.profile_path)
        require(isinstance(profile, dict) and
                (profile.get("device"), profile.get("model"), profile.get("group"))
                == (self.device, self.model, self.group), "profile_identity_changed")
        ranges = profile.get("enabled")
        require(isinstance(ranges, list) and all(isinstance(key, str) and key in self.scopes for key in ranges)
                and len(ranges) == len(set(ranges)), "profile_invalid")
        return profile

    def enabled(self, key):
        return key in self.profile()["enabled"]

    def authorize(self, key):
        require(self.enabled(key), "scope_disabled")
        scope = self.scopes[key]
        require(self.allowed(scope), "compatibility_unverified")
        stored = read(device_path(self.location(key), self.device) / "scope")
        current = asdict(scope)
        fields = ("system", "core", "kind", "game_id", "compatibility", "compatibility_verified")
        require(isinstance(stored, dict) and stored.get("id") == key and stored.get("group") == self.group
                and type(stored.get("compatibility_verified")) is bool
                and all(stored.get(field) == current[field] for field in fields), "compatibility_changed")

    def idle(self):
        require(self.worker is None or not self.worker.is_alive(), "busy")

    def toggle(self, key):
        with self.lock:
            self.idle()
            profile = self.profile()
            keys = set(profile["enabled"])
            require(key in self.scopes and (key in keys or self.allowed(self.scopes[key])),
                    "compatibility_unverified")
            keys.symmetric_difference_update({key})
            save(self.profile_path, {**profile, "enabled": sorted(keys)})

    def set_online(self, online):
        with self.lock:
            self.idle()
            self.online = bool(online)

    def request_stop(self):
        with self.lock:
            if not self.job or not self.job["running"]:
                return "already_finished"
            self.cancel.set()
            self.job["stop_state"] = "stop_requested"
            return "stop_requested"

    def shutdown(self, seconds):
        self.request_stop()
        if self.worker:
            self.worker.join(seconds)
        return (self.worker is None or not self.worker.is_alive()) and (
            self.job is None or self.job["result"] != "transfer_unconfirmed")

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
                        try:
                            intent = read(device / "start")
                            status["pending_operation"] = (read(device / "pending")
                                                           or (intent["record"]["id"] if intent else None))
                            status["recovery"] = bool(status["pending_operation"] or read(device / "transfer"))
                        except (SyncError, OSError, KeyError, TypeError):
                            status["recovery"] = True
                    status.update(error=str(error), shared_unconfirmed=True)
                rows.append({**asdict(scope), "id": key, "allowed": self.allowed(scope), "enabled": self.enabled(key),
                             "status": status, "conflicts": conflicts})
            return {"job": self.job, "online": self.online, "scopes": rows}

    def archives(self, key):
        with self.lock:
            self.idle()
            root = self.location(key)
            device = device_path(root, self.device)
            result = {}
            for folder in (device / "transactions").iterdir():
                record = read(folder / "journal")
                if record["phase"] != "complete" or not record["finalized"]:
                    continue
                for name, entries in record["plan"]["keep"].items():
                    for item in entries.values():
                        content = item["sha256"]
                        if item["category"] != "official":
                            identity = (folder.name, name, content)
                            if identity not in result:
                                result[identity] = {"origin": folder.name, "name": name, "sha256": content,
                                                    **self.archive_metadata(device, folder.name, name, content)}
            return sorted(result.values(), key=lambda item: (item["observed_at"] or "", item["origin"]),
                          reverse=True)

    def archive_metadata(self, device, origin, name, content):
        record = read(device / "transactions" / origin / "journal")
        metadata = {"observed_at": record.get("observed_at"), "observed_device": None,
                    "archive_verified": False, "size": None}
        for conflict in record.get("conflict_details", {}).values():
            if conflict["name"] == name:
                for version in conflict["version_details"].values():
                    if version["sha256"] == content:
                        metadata.update(version)
        try:
            path = find_archive(device, origin, name, content)
            metadata.update(archive_verified=True, size=path.stat().st_size)
        except (SyncError, OSError):
            metadata.update(archive_verified=False, size=None)
        return metadata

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
            self.authorize(key)
            location = self.location(key)
            result = prepare(location, self.device, online=self.online, request=request,
                             transport=self.adapters[key], authorize=lambda: self.authorize(key))
            if not isinstance(result, dict):
                return result
            device = device_path(location, self.device)
            selected = result["sha256"]
            local = device / "files" / result["name"]
            return {**result, "scope_info": asdict(self.scopes[key]),
                    "selected": self.archive_metadata(device, result["origin"], result["name"], selected)
                    if selected else None,
                    "current_local_size": local.stat().st_size if result["current_local"] else None,
                    "current_remote_size": self.adapters[key].object_source(result["current_remote"]).stat().st_size
                    if result["current_remote"] else None}

    def start(self, key, mode, *, request=None, token=None, transaction_id=None):
        with self.lock:
            self.idle()
            require(mode in {"sync", "recover", "resolve", "restore"}, "invalid_action")
            location = self.location(key)
            device = device_path(location, self.device)
            require(read(device / "transfer") is None, "transfer_unconfirmed")
            if mode != "recover":
                self.authorize(key)
            require(mode not in {"resolve", "restore"} or (
                isinstance(request, dict) and request.get("kind") == mode and token
            ), "confirmation_required")
            self.cancel.clear()
            self.job = {"running": self.online, "phase": "prepare", "result": None, "scope": key,
                        "stop_state": "running" if self.online else "complete"}
            if not self.online:
                self.job["result"] = "offline"
                return dict(self.job)

            def mark(phase):
                with self.lock:
                    self.job["phase"] = phase
                require(not self.cancel.is_set(), "interrupted")

            def transfer(pid):
                if pid is not None:
                    with self.lock:
                        self.job["phase"] = "transferring"

            def run():
                result = "internal_error"
                stop_state = "complete"
                try:
                    adapter = self.adapters[key]
                    require(all(area.readable and area.writable for area in self.storage(key).values()),
                            "storage_unavailable")
                    if mode != "recover":
                        self.authorize(key)
                    if mode == "recover":
                        operation = None
                    elif request is not None:
                        operation = prepare(location, self.device, request=request, confirm=token,
                                            transport=adapter, checkpoint=mark,
                                            authorize=lambda: self.authorize(key))
                    else:
                        operation = prepare(location, self.device, transport=adapter, checkpoint=mark,
                                            authorize=lambda: self.authorize(key))
                    result = operation
                    if mode == "recover" or isinstance(operation, str) and len(operation) == 32:
                        result = advance(location, self.device, self.rclone, recover=mode == "recover",
                                         transport=adapter, checkpoint=mark, storage=self.storages[key],
                                         authorize=lambda: self.authorize(key), transaction_id=transaction_id,
                                         cancel=self.cancel, transfer_observer=transfer)
                except (SyncError, OSError) as error:
                    result = str(error) if isinstance(error, SyncError) else "filesystem_error"
                    if result in {"interrupted", "transfer_stopped", "transfer_unconfirmed"}:
                        try:
                            with lock(device / "gate"), lock(location / "cloud" / "gate"):
                                require(read(device / "transfer") is None
                                        and read(location / "cloud" / "transfer") is None, "transfer_unconfirmed")
                                pending = bool(read(device / "pending") or read(device / "start"))
                        except (SyncError, OSError):
                            if result == "transfer_stopped":
                                result = "transfer_unconfirmed"
                            pending = True
                        stop_state = "recovery_wait" if pending else "stopped"
                finally:
                    with self.lock:
                        self.job.update(running=False, result=result, stop_state=stop_state,
                                        transfer_stop_confirmed=result == "transfer_stopped")

            self.worker = threading.Thread(target=run, daemon=True)
            self.worker.start()
            return dict(self.job)

    def storage(self, key):
        self.location(key)
        return self.storages[key].areas()


def demo_app(root: Path, rclone: Path, *, host_managed=False):
    title = "星を巡る長い旅の記憶と帰還の物語　架空ゲーム完全版"
    scopes = [Scope("snes", "snes9x", kind, "dummy-game", "dummy-format-v1", title, True)
              for kind in ("save", "rom", "state", "settings", "metadata")]
    scopes += [Scope("snes", "snes9x", "save", "dummy-game", "dummy-format-v2", title, True),
               Scope("snes", "snes9x", "save", "dummy-moon", "dummy-format-v1", "月面の架空探検", True)]
    app = CloudApp(root, rclone, scopes, host_managed=host_managed)
    key = scopes[0].id
    location = app.location(key)
    register(location, "dummy-peer", scope=asdict(scopes[0]))
    write_tree(location / "devices" / "dummy-peer" / "files", "game.srm", b"dummy shared save")
    prepare(location, "dummy-peer")
    advance(location, "dummy-peer", rclone)
    write_tree(location / "devices" / app.device / "files", "game.srm", b"dummy local save")
    if host_managed:
        (root / "host.gate").touch(exist_ok=False)
        save(root / "HOST", {"version": 1, "device": app.device, "model": app.model,
                             "group": app.group, "scopes": [asdict(scope) for scope in scopes]})
    return app


def reopen_app(root, rclone, *, device="host-demo", model="rg35xxh", group="dummy-group"):
    root = checked_root(root)
    identity = read(root / "HOST")
    require(isinstance(identity, dict) and identity.get("version") == 1
            and (identity.get("device"), identity.get("model"), identity.get("group"))
            == (device, model, group), "invalid_host_workspace")
    entries = identity.get("scopes")
    require(isinstance(entries, list) and bool(entries), "invalid_host_workspace")
    try:
        scopes = [Scope(**entry) for entry in entries]
    except (TypeError, ValueError) as error:
        raise SyncError("invalid_host_workspace") from error
    keys = {scope.id[:20] for scope in scopes}
    require(len(keys) == len(scopes)
            and {path.name for path in root.glob("s-*")} == {"s-" + key for key in keys},
            "invalid_host_workspace")
    return CloudApp(root, rclone, scopes, device=device, model=model, group=group, reopen=True)
