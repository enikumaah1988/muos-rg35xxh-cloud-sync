"""使い捨てのローカル領域を対象にする手動bisync CLI。"""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import uuid

KINDS = {"save": (".sav", ".srm", ".eep", ".mcr"), "state": (".state", ".st0"),
         "settings": (".ini", ".cfg"), "metadata": (".json", ".txt", ".png")}
MARKER = "muos-local-bisync-lab-v1\n"
REQUIRED_FLAGS = ("--check-access", "--max-delete", "--conflict-resolve", "--conflict-loser",
                  "--backup-dir1", "--backup-dir2", "--recover", "--resilient", "--max-lock", "--compare")


def safe_slug(value):
    if not re.fullmatch("[a-z0-9][a-z0-9_-]{0,39}", value) or re.fullmatch(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])", value):
        raise ValueError("英小文字の機種・コア識別子を指定してください")
    return value


def assert_plain(path):
    # rcloneの状態一覧名には両端の絶対パスが入る。
    if os.name == "nt" and len(str(path)) >= 240:
        path = Path(chr(92)*2 + "?" + chr(92) + str(path))
    status = path.lstat()
    if stat.S_ISLNK(status.st_mode) or getattr(status, "st_file_attributes", 0) & 0x400:
        raise ValueError("リンクまたは再解析ポイントは使用できません")
    return status


def plain_chain(root, path):
    relative = path.relative_to(root)
    for item in (root, *(root.joinpath(*relative.parts[:i]) for i in range(1, len(relative.parts)+1))):
        assert_plain(item)


def raise_walk_error(error):
    raise error


def manifest(root, suffixes):
    content = {}
    for base, dirs, files in os.walk(root, onerror=raise_walk_error, followlinks=False):
        for leaf in (Path(base) / name for name in [*dirs, *files]):
            status = assert_plain(leaf)
            if stat.S_ISDIR(status.st_mode):
                continue
            if not stat.S_ISREG(status.st_mode):
                raise ValueError("通常ファイルのみを扱います")
            if leaf.suffix in suffixes:
                with leaf.open("rb") as f:
                    content[leaf.relative_to(root).as_posix()] = hashlib.file_digest(f, "sha256").hexdigest()
    return content


def create_lab(root):
    if root.anchor == "\\\\" or str(root).startswith("\\\\"):
        raise ValueError("ネットワークパスは使用できません")
    plain_chain(Path(root.anchor), root.parent)
    root.mkdir()
    (root / "LAB").write_text(MARKER, encoding="utf-8")
    (root / "config").touch(exist_ok=False)


def profile(root, device, core, kind, create=False):
    device, core = safe_slug(device), safe_slug(core)
    if kind not in KINDS:
        raise ValueError("データ種別が不正です")
    plain_chain(Path(root.anchor), root)
    if str(root).startswith("\\\\") or root == root.parent:
        raise ValueError("ローカルの実験ルートを指定してください")
    for filename in ("LAB", "config"):
        assert_plain(root / filename)
    if (root / "LAB").read_text(encoding="utf-8") != MARKER or (root / "config").stat().st_size:
        raise ValueError("実験ルートの印または空設定を確認できません")
    pair = root / "pairs" / device / core / kind
    if create:
        for directory in reversed([pair, *[p for p in pair.parents if p != root and p.is_relative_to(root)]]):
            if directory.exists():
                plain_chain(root, directory)
            else:
                directory.mkdir()
    plain_chain(root, pair)
    return pair


def filter_text(kind):
    return "+ /RCLONE_TEST\n" + "".join(f"+ **{suffix}\n" for suffix in KINDS[kind]) + "- **\n"


def prepare_pair(root, device, core, kind):
    pair = profile(root, device, core, kind, True)
    for name in ("left", "right", "state", "runs"):
        child = pair / name
        child.mkdir()
        if name in ("left", "right"):
            (child / "RCLONE_TEST").write_bytes(b"muos local lab")
    with (pair / "filter.txt").open("x", encoding="ascii", newline="\n") as f:
        f.write(filter_text(kind))
    return pair


@contextmanager
def exclusive(pair):
    lock = pair / "sync.lock"
    with lock.open("x", encoding="ascii") as handle:
        handle.write(f"{os.getpid()}\n")
    try:
        yield
    finally:
        lock.unlink()


def execute(root, device, core, kind, executable, phase, trigger="manual", runner=subprocess.run):
    pair = profile(root, device, core, kind)
    left, right, state, runs = (pair / name for name in ("left", "right", "state", "runs"))
    for folder in (left, right, state, runs):
        plain_chain(root, folder)
    if phase not in ("initial", "run", "recover") or trigger not in ("manual", "before-game", "after-game"):
        raise ValueError("同期モードが不正です")
    if phase != "run" and trigger != "manual":
        raise ValueError("ゲーム連動で初回同期・復旧は実行できません")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("RCLONE_")}
    executable = executable.resolve(strict=True)
    if str(executable).startswith("\\\\"):
        raise ValueError("ローカルのrcloneを指定してください")
    with exclusive(pair):
        manifest(state, ())
        stamp = state / "initial-ok"
        pending = state / "recovery-required"
        if stamp.is_symlink() or (stamp.exists() and not assert_plain(stamp)):
            raise ValueError("同期状態が不正です")
        if phase == "initial" and any(state.iterdir()):
            raise RuntimeError("初回同期は空の状態でのみ開始します")
        if phase != "initial" and not stamp.is_file():
            raise RuntimeError("正常に完了した初回同期がありません")
        if phase == "run" and pending.exists():
            raise RuntimeError("前回が未完了です。状態と端点を確認してからrecoverを実行してください")
        start = datetime.now(timezone.utc).isoformat()
        log = runs / uuid.uuid4().hex
        log.mkdir()
        for endpoint in (left, right):
            marker = endpoint / "RCLONE_TEST"
            if not marker.is_file() or not stat.S_ISREG(assert_plain(marker).st_mode) or marker.read_bytes() != b"muos local lab":
                raise RuntimeError("端点マーカーを確認できません")
        previous = [manifest(side, KINDS[kind]) for side in (left, right)]
        if phase == "initial" and any(previous[0][name] != previous[1][name] for name in previous[0].keys() & previous[1].keys()):
            raise RuntimeError("初回の衝突は先に手動で仕分けてください")
        filters = pair / "filter.txt"
        assert_plain(filters)
        if filters.read_text(encoding="ascii") != filter_text(kind):
            raise RuntimeError("対象フィルターが変更されています")
        base = [str(executable), "--config", str(root / "config"), "--cache-dir", str(log / "cache")]
        backend = runner([*base, "bisync", "--help"], env=env, cwd=root, capture_output=True, timeout=30, text=True)
        if backend.returncode or any(flag not in backend.stdout for flag in REQUIRED_FLAGS):
            raise RuntimeError("使用するrcloneの必須オプションを確認できません")
        command = [*base, "bisync", str(left), str(right), "--workdir", str(state),
                   "--filters-file", str(filters), "--check-access", "--max-delete", "20",
                   "--compare", "size,checksum",
                   "--conflict-resolve", "none", "--conflict-loser", "num", "--suffix-keep-extension", "--max-lock", "2m",
                   "--backup-dir1", str(log / "left-backup"), "--backup-dir2", str(log / "right-backup"),
                   "--resilient", "--recover"]
        if phase == "initial":
            command.append("--resync")
        report = {"phase": phase, "trigger": trigger, "start": start, "status": "interrupted",
                  "counts_before": [len(entries) for entries in previous]}
        result_path = log / "result.json"
        def write_report():
            candidate = log / "result.tmp"
            candidate.write_text(json.dumps(report, indent=2)+"\n", encoding="utf-8")
            candidate.replace(result_path)
        write_report()
        if not pending.exists():
            with pending.open("x", encoding="utf-8") as f:
                f.write(start+"\n")
        try:
            result = runner(command, env=env, cwd=root, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, timeout=300)
            report.update(status="blocked", exit_code=result.returncode)
            if result.returncode:
                raise RuntimeError(f"rclone停止（終了コード {result.returncode}）")
            current = [manifest(side, KINDS[kind]) for side in (left, right)]
            report["counts_after"] = [len(entries) for entries in current]
            if current[0] != current[1]:
                report["status"] = "verification_failed"
                raise RuntimeError("同期後の内容が一致しません")
            if phase == "initial" and current[0] != {**previous[0], **previous[1]}:
                report["status"] = "verification_failed"
                raise RuntimeError("初回同期の内容が事前一覧の和集合と一致しません")
            report["verified"] = True
            if phase == "initial":
                with stamp.open("x", encoding="utf-8") as f:
                    f.write(start+"\n")
            pending.unlink()
            report["status"] = "pass"
        finally:
            report["end"] = datetime.now(timezone.utc).isoformat()
            write_report()
        return result_path


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, required=True)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("create-lab")
    for phase in ("prepare", "initial", "run", "recover"):
        item = sub.add_parser(phase)
        item.add_argument("device")
        item.add_argument("core")
        item.add_argument("kind", choices=KINDS)
        if phase != "prepare":
            item.add_argument("--rclone", type=Path, required=True)
            item.add_argument("--trigger", choices=("manual", "before-game", "after-game"), default="manual")
    args = p.parse_args()
    root = Path(os.path.abspath(args.root))
    if args.command == "create-lab":
        create_lab(root)
    elif args.command == "prepare":
        print(prepare_pair(root, args.device, args.core, args.kind))
    else:
        print(execute(root, args.device, args.core, args.kind, args.rclone, args.command, args.trigger))


if __name__ == "__main__":
    main()
