# クラウド同期

RG35XX H 向け Cloud Sync の開発リポジトリです。隔離したローカル領域で、rclone bisync を使う双方向同期、旧版保全、強制終了後の復旧を検証しています。

開発対象は RG35XX H、OSの基準は Andromeda 2606.0 です。

GitHubでは開発資料と確認済みのソースをPublicで管理します。正式リリースは実機検証と品質確認を終えてから行います。認証情報、個人情報、ROM、BIOS、セーブデータ、ログ、実機バックアップ、端末固有の機密設定はローカルで管理します。第三者素材の登録前には、該当する版・素材の出所、再配布条件、クレジットを確認します。

[Google Drive同期の棚卸し](docs/sync-inventory.md)

- [同期エンジンの品質レビューと試験](docs/sync-quality-review.md)
- [正式プロファイル・Drive・muOS アプリの設計](docs/cloud-sync-design.md)
- [ホスト用 640×480 アプリの起動と操作](docs/cloud-sync-design.md#ホスト画面と起動)
- [パッケージ候補の組立と導入設計](package/cloud-sync/README.md)
