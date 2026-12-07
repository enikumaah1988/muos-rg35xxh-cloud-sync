#!/bin/sh
# HELP: Cloud Sync
# ICON: cloud-sync

# Andromeda のアプリ起動契約でアプリディレクトリを受け取る。
# ネイティブ実行と実機の保存領域は検証後に有効化する。
app_dir=${1:-}
case "$app_dir" in
    /*) ;;
    *) printf '%s\n' 'Cloud Sync: アプリパスを確認できません。' >&2; exit 64 ;;
esac
if [ ! -r "$app_dir/config.example.json" ]; then
    printf '%s\n' 'Cloud Sync: 設定テンプレートがありません。' >&2
    exit 66
fi
printf '%s\n' 'Cloud Sync: 実機ランタイム未検証のため起動を保留します。' >&2
exit 69
