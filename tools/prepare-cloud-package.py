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
    for file in ("run-cloud-app.py", "run-sync-lab.py", "probe-cloud-native.py", "cloud_app.py", "cloud_adapters.py", "cloud_shared.py", "cloud_sync.py",
                 "sync_lab.py", "sync_lab_storage.py", "sync_lab_safety.py",
                 "sync_lab_actions.py", "sync_lab_game.py", "sync_transfer.py"):
        shutil.copyfile(project / "tools" / file, runtime / file)
    preview = output / "preview"
    preview.mkdir()
    shutil.copyfile(project / "preview" / "index.html", preview / "index.html")
    docs = output / "docs"
    docs.mkdir()
    for file in ("device-validation.md", "cloud-sync-design.md", "sync-quality-review.md", "sync-local.md",
                 "local-bisync.md"):
        shutil.copyfile(project / "docs" / file, docs / file)
    shutil.copytree(project / "docs" / "captures", docs / "captures")
    # 設計書のリポジトリ内リンクも、展開物の README に解決する。
    readme = output / "README.md"
    readme.write_text(readme.read_text().replace("../../docs/", "docs/"))
    design = docs / "cloud-sync-design.md"
    design.write_text(design.read_text().replace("../package/cloud-sync/README.md", "../README.md"))


if __name__ == "__main__":
    main()
