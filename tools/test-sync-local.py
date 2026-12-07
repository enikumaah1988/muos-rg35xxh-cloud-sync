"""ローカルCLIのガードと隔離した実バイナリの動作を確認する。"""
import argparse
import importlib.util
import json
from pathlib import Path
import tempfile
import subprocess

spec = importlib.util.spec_from_file_location("sync_local", Path(__file__).with_name("sync-local.py"))
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)


def refuses(fn, expected):
    try:
        fn()
    except expected:
        return
    raise AssertionError("停止せず進行しました")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("rclone", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="sync-local-cli-", ignore_cleanup_errors=True) as temp:
        root = Path(temp) / "lab"
        sync.create_lab(root)
        pair = sync.prepare_pair(root, "rg35xxh", "snes", "save")
        a, b = pair / "left", pair / "right"
        another = sync.prepare_pair(root, "android", "snes", "save")
        (another / "left" / "other.srm").write_bytes(b"outside selection")
        def child(*args, **kwargs):
            result = subprocess.run(*args, **kwargs)
            if result.returncode:
                message = result.stderr.decode(errors="replace") if isinstance(result.stderr, bytes) else result.stderr
                print(message.replace(str(root), "<test-root>"))
            return result
        def run(mode, trigger="manual"):
            return sync.execute(root, "rg35xxh", "snes", "save", args.rclone, mode, trigger, runner=child)
        refuses(lambda: run("run"), RuntimeError)
        refuses(lambda: run("initial", "before-game"), ValueError)
        refuses(lambda: sync.prepare_pair(root, "..", "snes", "save"), ValueError)
        (a / "same.srm").write_bytes(b"left original")
        (b / "same.srm").write_bytes(b"right original")
        refuses(lambda: run("initial"), RuntimeError)
        assert (b / "same.srm").read_bytes() == b"right original"
        (b / "same.srm").rename(b / "right.srm")
        (a / "dummy.rom").write_bytes(b"not in profile")
        print("PASS phase guard, invalid scope, and initial conflict refusal")
        for i in range(6):
            (a / f"extra-{i}.sav").write_bytes(bytes([i]))
        result = run("initial")
        assert json.loads(result.read_text())["status"] == "pass"
        assert (b / "same.srm").read_bytes() == b"left original"
        assert not (b / "dummy.rom").exists() and not (b / "other.srm").exists()
        refuses(lambda: run("initial"), RuntimeError)
        (a / "same.srm").write_bytes(b"left changed")
        (b / "same.srm").write_bytes(b"right changed")
        result = run("run", "after-game")
        assert json.loads(result.read_text())["trigger"] == "after-game"
        for side in (a,b):
            assert {f.read_bytes() for f in side.glob("same*")} == {b"left changed", b"right changed"}
        print("PASS separated initial/run phases, profile filters, and conflict retention")
        with sync.exclusive(pair):
            refuses(lambda: run("run"), FileExistsError)
        print("PASS overlapping job rejected")
        pending = pair / "state" / "recovery-required"
        pending.write_text("simulated interrupted process", encoding="utf-8")
        refuses(lambda: run("run"), RuntimeError)
        recovered = run("recover")
        assert json.loads(recovered.read_text())["status"] == "pass" and not pending.exists()
        print("PASS unresolved run blocks normal mode until explicit recovery")
        (a / "extra-0.sav").unlink()
        result = run("run", "before-game")
        assert not (b / "extra-0.sav").exists()
        assert (result.parent / "right-backup" / "extra-0.sav").read_bytes() == bytes([0])
        print("PASS allowed deletion retains a copy outside the endpoints")
        (b / "RCLONE_TEST").unlink()
        refuses(lambda: run("recover"), RuntimeError)
        assert (a / "right.srm").read_bytes() == b"right original"
        print("PASS missing marker blocks recovery without losing existing saves")


if __name__ == "__main__":
    main()
