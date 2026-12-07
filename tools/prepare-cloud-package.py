"""インストール操作を含まないパッケージ候補を新規ディレクトリへ組み立てる。"""
import argparse
from pathlib import Path
import shutil


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    project = Path(__file__).resolve().parent.parent
    output = args.destination
    if not output.parent.is_dir() or output.parent.is_symlink() or output.exists():
        parser.error("新規の出力ディレクトリを指定してください")
    shutil.copytree(project / "package" / "cloud-sync", output)
    (output / "mux_launch.sh").chmod(0o755)
    runtime = output / "tools"
    runtime.mkdir()
    for file in ("run-cloud-app.py", "probe-cloud-native.py", "cloud_app.py", "cloud_adapters.py", "cloud_shared.py", "cloud_sync.py",
                 "sync_lab.py", "sync_lab_storage.py", "sync_lab_safety.py",
                 "sync_lab_actions.py", "sync_lab_game.py"):
        shutil.copyfile(project / "tools" / file, runtime / file)
    preview = output / "preview"
    preview.mkdir()
    shutil.copyfile(project / "preview" / "index.html", preview / "index.html")


if __name__ == "__main__":
    main()
