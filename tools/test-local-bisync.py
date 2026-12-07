"""通信を使わない、使い捨てディレクトリでのbisync検証。"""
import argparse
import os
import subprocess
import tempfile
import time
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rclone", type=Path, required=True)
    args = parser.parse_args()
    executable = args.rclone.resolve(strict=True)
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("RCLONE_")}
    with tempfile.TemporaryDirectory(prefix="muos-bisync-") as d:
        root = Path(d)
        config = root / "empty.conf"
        config.write_text("", encoding="utf-8")
        base = [str(executable), "--config", str(config), "--cache-dir", str(root / "cache")]
        def run_cmd(*args):
            return subprocess.run([*base, *map(str, args)], env=env, cwd=root,
                                  capture_output=True, text=True, timeout=80)
        print(run_cmd("version").stdout.splitlines()[0])

        def new_pair(name):
            dirs = tuple(root / name / segment for segment in ("left", "right", "state"))
            for folder in dirs:
                folder.mkdir(parents=True)
            for folder in dirs[:2]:
                (folder / "RCLONE_TEST").write_bytes(b"present")
            return dirs

        def argv(pair, *flags):
            left, right, state = pair
            return [*base, "bisync", str(left), str(right), "--workdir", str(state),
                    "--check-access", "--max-delete", "20", "--compare", "size,checksum", *flags]

        def sync(pair, *flags, success=True):
            result = subprocess.run(argv(pair, *flags), env=env, cwd=root, capture_output=True, text=True, timeout=80)
            if (result.returncode == 0) != success:
                raise AssertionError(result.stdout + result.stderr)
            return result

        def put(folder, name, data):
            p = folder / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)

        pair = new_pair("normal")
        a, b, _ = pair
        put(a, "left.sav", b"L")
        put(b, "right.sav", b"R")
        sync(pair, "--resync")
        assert (a / "right.sav").read_bytes() == b"R" and (b / "left.sav").read_bytes() == b"L"
        print("PASS initial resync")
        put(a, "left.sav", b"left edit")
        put(b, "right.sav", b"right edit")
        sync(pair)
        assert (b / "left.sav").read_bytes() == b"left edit" and (a / "right.sav").read_bytes() == b"right edit"
        print("PASS bidirectional updates")
        put(a, "left.sav", b"conflict left one")
        put(b, "left.sav", b"conflict right two")
        sync(pair, "--conflict-resolve", "none", "--conflict-loser", "num")
        for folder in (a, b):
            assert {p.read_bytes() for p in folder.glob("left*")} == {b"conflict left one", b"conflict right two"}
        print("PASS conflict retains both saves")

        pair = new_pair("deletion")
        a, b, _ = pair
        for i in range(12):
            put(a, f"save-{i}.sav", bytes([i]))
        sync(pair, "--resync")
        for p in sorted(a.glob("*.sav"))[:8]:
            p.unlink()
        result = sync(pair, success=False)
        assert "too many deletes" in result.stderr.lower() or "max-delete" in result.stderr.lower(), result.stderr
        assert len(list(b.glob("*.sav"))) == 12
        sync(pair, "--resync")
        assert len(list(a.glob("*.sav"))) == 12
        print("PASS mass-deletion guard and explicit resync recovery")

        pair = new_pair("profile")
        a, b, _ = pair
        put(a, "rg35xxh/coreA/save.srm", b"save content")
        put(a, "android/coreB/save.srm", b"android save")
        put(a, "rg35xxh/coreA/demo.rom", b"dummy ROM")
        filters = root / "profile.rules"
        filters.write_text("+ /RCLONE_TEST\n+ /rg35xxh/coreA/**.srm\n- /**\n", encoding="utf-8")
        for path in (a, b):
            assert path.is_relative_to(root)
        sync(pair, "--resync", "--filters-file", str(filters))
        assert (b / "rg35xxh/coreA/save.srm").read_bytes() == b"save content"
        assert not (b / "android/coreB/save.srm").exists() and not (b / "rg35xxh/coreA/demo.rom").exists()
        print("PASS sample hardware/core filter and ROM exclusion")
        (b / "RCLONE_TEST").unlink()
        result = sync(pair, "--filters-file", str(filters), success=False)
        assert "check-access" in result.stderr.lower() or "access test" in result.stderr.lower(), result.stderr
        assert (a / "rg35xxh/coreA/save.srm").read_bytes() == b"save content"
        print("PASS missing access marker blocks the sync")

        pair = new_pair("interruption")
        a, b, state = pair
        put(a, "saver.srm", b"before interruption")
        sync(pair, "--resync")
        put(a, "transfer.srm", b"x" * (2 * 1024 * 1024))
        with subprocess.Popen(argv(pair, "--recover", "--resilient", "--bwlimit", "16k"),
                              env=env, cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
            time.sleep(2)
            assert process.poll() is None
            process.kill()
            process.wait(timeout=10)
        assert (b / "saver.srm").read_bytes() == b"before interruption"
        result = sync(pair, "--recover", "--resilient", success=False)
        assert "prior lock file found" in result.stderr.lower(), result.stderr
        # 廃棄用の作業状態に限り、停止を確認した子プロセスのロックを解除する。
        lock, = state.glob("*.lck")
        assert lock.resolve().is_relative_to(root)
        lock.unlink()
        sync(pair, "--recover", "--resilient")
        assert (b / "transfer.srm").read_bytes() == (a / "transfer.srm").read_bytes()
        assert (b / "saver.srm").read_bytes() == b"before interruption"
        print("PASS process interruption and recovery with existing save intact")


if __name__ == "__main__":
    main()


