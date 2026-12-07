"""ゲーム連動契約を検証する Linux 専用のインターフェース。"""
from contextlib import contextmanager
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from cloud_sync import SyncError

from cloud_shared import listed_head
from sync_lab import check_snapshot, cloud_head, device_path, guard_pending, journals
from sync_lab_actions import fingerprint, indexed
from sync_lab_storage import inventory, lock, read, require, save


def set_enabled(root, name, enabled):
    device = device_path(root, name)
    with lock(device / "gate"):
        require(journals(device)[0] is None, "recovery_required")
        save(device / "policy", {"enabled": enabled})


def status_locked(device, online, *, verify=False, transport=None):
    game = read(device / "game")
    baseline = read(device / "baseline")
    operation = None
    try:
        operation = guard_pending(device)
        recovery = operation is not None
    except (SyncError, OSError):
        recovery = True
        try:
            start = read(device / "start")
            operation = read(device / "pending") or (start["record"]["id"] if start else None)
        except (SyncError, OSError, KeyError, TypeError):
            pass
    outcome = indexed(device)
    last = outcome["last"]
    if not recovery and last:
        journal = read(device / "transactions" / last["id"] / "journal")
        require(journal["phase"] == "complete" and journal["finalized"]
                and last["snapshot"] == baseline["transaction"], "outcome_mismatch")
    changed = (inventory(device / "files") != baseline["files"] if verify
               else fingerprint(device / "files") != outcome["inventory"])
    cloud_snapshot = None
    if online:
        cloud = device.parent.parent / "cloud"
        with lock(cloud / "gate"):
            head = listed_head(transport) if transport else cloud_head(cloud)
            cloud_snapshot = head["snapshot"]
            if verify:
                if transport:
                    transport.verify_snapshot(cloud_snapshot)
                else:
                    check_snapshot(cloud, cloud_snapshot)
            if head["pending"]:
                recovery = True
    resync = outcome["resync"] or (cloud_snapshot is not None and cloud_snapshot != baseline)
    conflicts = sorted(outcome["conflicts"])
    unsent = game["unsent"] or changed
    return {"initial_unsynced": last is None, "last_success": last, "local_changed": changed,
            "content_verified": verify, "recovery": recovery, "pending_operation": operation, "unsettled": not game["settled"],
            "unsent": unsent, "conflicts": conflicts, "offline": not online,
            "shared_unconfirmed": cloud_snapshot is None, "resync_required": resync,
            "synced": bool(last and verify and online and not (
                recovery or conflicts or not game["settled"] or unsent or resync))}


def game_status(root, name, *, online=True, verify=False, transport=None):
    device = device_path(root, name)
    with lock(device / "gate"):
        return status_locked(device, online, verify=verify, transport=transport)


@contextmanager
def game_session(root, name):
    device = device_path(root, name)
    with lock(device / "gate") as gate_fd:
        # 起動可否は端末の確定状態を使う。Wi-Fi や全件照合を待たない。
        require(guard_pending(device) is None, "recovery_required")
        require(read(device / "game")["settled"], "save_unsettled")
        outcome = indexed(device)
        require(not outcome["conflicts"], "unresolved_conflict")
        require(not outcome["resync"], "resync_required")
        if outcome["last"]:
            journal = read(device / "transactions" / outcome["last"]["id"] / "journal")
            require(journal["phase"] == "complete" and journal["finalized"]
                    and outcome["last"]["snapshot"] == read(device / "baseline")["transaction"],
                    "outcome_mismatch")
        # ランチャーはエミュレーターにもロック記述子を継承させる。
        save(device / "game", {"settled": False, "unsent": True})
        yield gate_fd


def confirm_save(root, name):
    """コア別に終了と書込み完了を確認できた呼出元だけが使う模擬境界。"""
    device = device_path(root, name)
    with lock(device / "gate"):
        status = read(device / "game")
        save(device / "game", {**status, "settled": True})


def run_with_deadline(root, name, rclone, seconds, *, online=True, pause=None):
    if not online:
        return "offline"
    command = [sys.executable, str(Path(__file__).with_name("run-sync-lab.py")),
               str(root), name, "apply", "--rclone", str(rclone)]
    if pause is not None:
        command.extend(("--pause", pause))
    with subprocess.Popen(command, start_new_session=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as worker:
        try:
            output, error = worker.communicate(timeout=seconds)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(worker.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            worker.communicate(timeout=2)
            # ワーカーと転送子の終了は同時とは限らない。継承ロックの消滅を照合する。
            gate = device_path(root, name) / "gate"
            deadline = time.monotonic() + 2
            while True:
                try:
                    with lock(gate):
                        return "timeout"
                except SyncError as error:
                    if str(error) != "busy":
                        raise
                    if time.monotonic() >= deadline:
                        raise SyncError("worker_not_quiescent") from error
                    time.sleep(0.02)
        require(worker.returncode == 0, error.strip() or "worker_failed")
        return output.strip()
