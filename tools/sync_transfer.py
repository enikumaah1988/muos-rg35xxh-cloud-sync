"""Linux ホスト転送監督。中断時はグループと引き取った子孫を回収する。"""
import ctypes
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time

from cloud_sync import SyncError
from sync_lab_storage import read, require, save

STOPPED, UNCONFIRMED = 10, 11


def descendants():
    parents = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
        except (FileNotFoundError, ProcessLookupError):
            continue
        parents.setdefault(int(fields[1]), []).append(int(entry.name))
    result = [os.getpid()]
    for parent in result:
        result.extend(parents.get(parent, ()))
    return result[1:]


def signal_group(child, signum):
    children = descendants()
    group_present = child.returncode is None
    for pid in children:
        try:
            group_present |= os.getpgid(pid) == child.pid
        except ProcessLookupError:
            pass
    if group_present:
        try:
            os.killpg(child.pid, signum)
        except ProcessLookupError:
            pass
    # グループを移動した子も subreaper が追跡する。
    for pid in children:
        try:
            os.kill(pid, signum)
        except ProcessLookupError:
            pass


def supervise(fence, shared_fence, operation, pass_fds, command):
    libc = ctypes.CDLL(None, use_errno=True)
    # PR_SET_CHILD_SUBREAPER。孤児になった子孫を自分の子として回収する。
    if libc.prctl(36, 1, 0, 0, 0) != 0:
        return UNCONFIRMED
    require(read(fence) == read(shared_fence) == operation, "transfer_fence_mismatch")
    child = subprocess.Popen(command, stdin=subprocess.DEVNULL, start_new_session=True,
                             pass_fds=pass_fds)
    stop = None
    cancelled = False
    while True:
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                require(read(fence) == read(shared_fence) == operation, "transfer_fence_mismatch")
                save(shared_fence, None)
                save(fence, None)
                return STOPPED if cancelled else int(stop is not None or child.returncode != 0)
            if not pid:
                break
            if pid == child.pid:
                child.returncode = os.waitstatus_to_exitcode(status)
        if not cancelled and select.select([0], [], [], 0.05)[0]:
            # ホスト消失による EOF も中断要求として扱う。
            os.read(0, 1)
            cancelled = True
        if cancelled or child.returncode is not None:
            if stop is None:
                stop = time.monotonic()
                signal_group(child, signal.SIGTERM)
            elif time.monotonic() - stop >= 2:
                signal_group(child, signal.SIGKILL)
                if time.monotonic() - stop >= 3.5:
                    return UNCONFIRMED
        if cancelled:
            time.sleep(0.05)


def run_supervised(command, *, env, folder, pass_fds, fence, shared_fence, operation, cancel, observer):
    save(shared_fence, operation)
    save(fence, operation)
    supervised = [sys.executable, str(Path(__file__).resolve()), str(fence), str(shared_fence), operation,
                  ",".join(map(str, pass_fds)), *command]
    with subprocess.Popen(supervised, env=env, cwd=folder, stdin=subprocess.PIPE,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          pass_fds=pass_fds, start_new_session=True) as worker:
        if observer:
            observer(worker.pid)
        try:
            while worker.poll() is None:
                if cancel.wait(0.05):
                    # pipe を閉じ、監督側に確実に EOF を通知する。
                    worker.stdin.close()
                    worker.stdin = None
                    break
            result = worker.wait()
        finally:
            if observer:
                observer(None)
    require(read(fence) is None and read(shared_fence) is None and result != UNCONFIRMED, "transfer_unconfirmed")
    if result == STOPPED:
        raise SyncError("transfer_stopped")
    require(result == 0, "bisync_failed")


if __name__ == "__main__":
    fence, shared_fence, operation, descriptors, *command = sys.argv[1:]
    raise SystemExit(supervise(Path(fence), Path(shared_fence), operation, tuple(map(int, descriptors.split(","))), command))
