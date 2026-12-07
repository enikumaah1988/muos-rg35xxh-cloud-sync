"""隔離された Linux 試験領域向けの永続化と内容照合。"""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

from cloud_sync import SyncError, validate_names


def require(condition, reason):
    if not condition:
        raise SyncError(reason)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")


def flush_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def directory(path):
    require(stat.S_ISDIR(path.lstat().st_mode), "invalid_directory")
    return path


def new_dir(path):
    path.mkdir(mode=0o700)
    flush_dir(path.parent)
    return path


def replace_stream(path, writer, scratch=None, hook=None):
    fd, temporary = tempfile.mkstemp(dir=scratch or path.parent, prefix=".sync-tmp-")
    try:
        with os.fdopen(fd, "wb") as stream:
            writer(stream)
            stream.flush()
            os.fsync(stream.fileno())
        if hook:
            hook("synced")
        os.replace(temporary, path)
        if hook:
            hook("replaced")
        flush_dir(path.parent)
        if scratch is not None:
            flush_dir(scratch)
    finally:
        Path(temporary).unlink(missing_ok=True)


def atomic(path, data, scratch=None, hook=None):
    def writer(stream):
        if hook:
            split = len(data) // 2
            stream.write(data[:split])
            stream.flush()
            hook("writing")
            stream.write(data[split:])
        else:
            stream.write(data)
    replace_stream(path, writer, scratch, hook)


def save(path, value, hook=None):
    atomic(path, canonical({"payload": value, "sha256": digest(canonical(value))}), hook=hook)


def read(path):
    try:
        regular_file(path)
        record = json.loads(path.read_bytes())
        value = record["payload"]
        require(record["sha256"] == digest(canonical(value)), "record_checksum")
        return value
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise SyncError("record_unreadable") from error


def regular_file(path):
    status = path.lstat()
    require(stat.S_ISREG(status.st_mode) and status.st_nlink == 1, "invalid_entry")


@contextmanager
def lock(path):
    regular_file(path)
    with path.open("rb") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise SyncError("busy") from error
        yield stream.fileno()


def inventory(root):
    directory(root)
    result = {}

    def scan(folder):
        for entry in folder.iterdir():
            status = entry.lstat()
            if stat.S_ISDIR(status.st_mode):
                scan(entry)
                continue
            require(stat.S_ISREG(status.st_mode) and status.st_nlink == 1, "invalid_entry")
            with entry.open("rb") as stream:
                result[entry.relative_to(root).as_posix()] = hashlib.file_digest(stream, "sha256").hexdigest()

    scan(root)
    validate_names(result)
    return result


def check_file(path, expected):
    regular_file(path)
    with path.open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == expected, "content_changed")


def tree_target(root, name):
    directory(root)
    path = root / name
    parent = root
    for part in path.parent.relative_to(root).parts:
        parent = parent / part
        if not parent.exists():
            new_dir(parent)
        directory(parent)
    # 作業ファイルはエミュレーターの探索範囲外に置く。
    scratch = root.parent / ".writes"
    if not scratch.exists():
        new_dir(scratch)
    return path, directory(scratch)


def write_tree(root, name, content):
    path, scratch = tree_target(root, name)
    atomic(path, content, scratch)


def copy_tree(root, name, source, expected):
    regular_file(source)
    path, scratch = tree_target(root, name)
    def writer(output):
        checksum = hashlib.sha256()
        with source.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                checksum.update(chunk)
                output.write(chunk)
        require(checksum.hexdigest() == expected, "content_changed")
    replace_stream(path, writer, scratch)
    return path.stat().st_size
