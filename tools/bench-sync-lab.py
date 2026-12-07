"""架空データの同期時間・論理バイト数・ピーク RSS を計測する。"""
import argparse
import json
import os
from pathlib import Path
import resource
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time

from sync_lab import advance, create_lab, prepare, register
from sync_lab_storage import read


def tree_bytes(path):
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except FileNotFoundError:
            # ワーカーが作業ファイルを公開または解放した。
            continue
    return total


def rss_kib(pid):
    if pid is None:
        return 0
    try:
        status = (Path("/proc") / str(pid) / "status").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return 0
    return next((int(line.split()[1]) for line in status.splitlines()
                 if line.startswith("VmRSS:")), 0)


def step(root, device, rclone, count):
    peak = 0
    peak_tree_rss = 0
    transfer_pid = None
    done = threading.Event()

    def observe(pid):
        nonlocal transfer_pid
        transfer_pid = pid

    def sample(_=None):
        nonlocal peak, peak_tree_rss
        size = tree_bytes(root / "staging") + tree_bytes(root / "cloud" / ".writes")
        size += sum(tree_bytes(device / ".writes") for device in (root / "devices").iterdir())
        peak = max(peak, size)
        peak_tree_rss = max(peak_tree_rss, rss_kib(os.getpid()) + rss_kib(transfer_pid))

    def poll():
        while not done.wait(0.005):
            sample()

    before_cloud = tree_bytes(root / "cloud" / "objects") + tree_bytes(root / "cloud" / "generations")
    before_generation = len(list((root / "cloud" / "generations").iterdir()))
    transactions = root / "devices" / device / "transactions"
    before_archive = sum(tree_bytes(path / "archive") for path in transactions.iterdir())
    worker = threading.Thread(target=poll)
    sample()
    worker.start()
    start = time.perf_counter()
    copied = 0
    try:
        for _ in range(count):
            operation = prepare(root, device)
            if operation == "noop":
                continue
            if advance(root, device, rclone, checkpoint=sample, transfer_observer=observe) != "ok":
                raise RuntimeError("測定対象の同期が完了しませんでした")
            record = read(transactions / operation / "journal")
            copied += sum(record.get(key, 0) for key in (
                "archived_bytes", "staged_bytes", "shared_bytes", "local_bytes", "evidence_bytes"))
    finally:
        elapsed = time.perf_counter() - start
        done.set()
        worker.join()
    after_archive = sum(tree_bytes(path / "archive") for path in transactions.iterdir())
    after_cloud = tree_bytes(root / "cloud" / "objects") + tree_bytes(root / "cloud" / "generations")
    return {"peak_tree_rss_kib": peak_tree_rss, "seconds": round(elapsed, 4), "copy_bytes": copied, "work_peak_bytes": peak,
            "archive_growth": after_archive - before_archive, "cloud_growth": after_cloud - before_cloud,
            "generations": len(list((root / "cloud" / "generations").iterdir())) - before_generation,
            "peak_process_rss_kib": max(resource.getrusage(who).ru_maxrss
                                        for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN))}


def execute(rclone, dataset):
    file_count, file_size = {"save": (16, 32 * 1024), "rom": (4, 16 * 1024 * 1024)}[dataset]
    with TemporaryDirectory() as temporary:
        root = Path(temporary) / "lab"
        create_lab(root)
        for device in ("a", "b"):
            register(root, device)

        def put(device, index, value):
            path = root / "devices" / device / "files" / f"dummy-{index:02}.bin"
            block = bytes([value]) * (32 * 1024)
            with path.open("wb") as file:
                for _ in range(file_size // len(block)):
                    file.write(block)

        def run(label, device="a", count=1):
            output = subprocess.check_output(
                [sys.executable, __file__, str(rclone), "--step", str(root), device, str(count)],
                text=True, timeout=90)
            print(dataset, label, output.strip(), flush=True)

        for index in range(file_count):
            put("a", index, index + 1)
        run("initial")
        run("unchanged")
        put("a", 0, 101)
        run("one")
        for index in (1, 2):
            put("a", index, 102 + index)
        run("multiple")
        run("peer_setup", device="b")
        put("b", 0, 120)
        run("peer_edit", device="b")
        put("a", 0, 121)
        run("conflict")
        run("ten_unchanged", count=10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("rclone", type=Path)
    parser.add_argument("--step", nargs=3)
    args = parser.parse_args()
    rclone = args.rclone.resolve(strict=True)
    if args.step:
        root, device, count = args.step
        print(json.dumps(step(Path(root), device, rclone, int(count))))
    else:
        for dataset in ("save", "rom"):
            execute(rclone, dataset)
