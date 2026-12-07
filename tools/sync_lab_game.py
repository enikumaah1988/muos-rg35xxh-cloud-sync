"""ゲーム連動契約を検証する Linux 専用のインターフェース。"""
from contextlib import contextmanager
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from cloud_sync import SyncError

from sync_lab import device_path, journals
from sync_lab_storage import lock, read, require, save


def set_enabled(root, name, enabled):
    device = device_path(root, name)
    with lock(device / "gate"):
        require(journals(device)[0] is None, "recovery_required")
        save(device / "policy", {"enabled": enabled})


@contextmanager
def game_session(root, name):
    device = device_path(root, name)
    with lock(device / "gate") as gate_fd:
        require(journals(device)[0] is None, "recovery_required")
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
