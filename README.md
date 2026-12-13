# クラウド同期

> 開発と管理の移行先は [muOS Addons for RG35XX H](https://github.com/enikumaah1988/muos-rg35xxh-addons) です。旧 main の資料は [Addons の Cloud Sync ディレクトリ](https://github.com/enikumaah1988/muos-rg35xxh-addons/tree/main/cloud-sync) に移管しました。
>
> 旧 Draft PR #1 の実装候補・試験・独立レビュー資料は [Addons の保全ブランチ](https://github.com/enikumaah1988/muos-rg35xxh-addons/tree/consolidate/cloud-sync-draft/cloud-sync) で参照できます。候補の採用判断と外部検証は保留です。

Google Drive同期アプリの回収先です。同期の方向・競合処理・削除時の挙動は実装確認後に記載します。

開発対象は RG35XX H、OSの基準は Andromeda 2606.0 です。

GitHubでは開発資料と確認済みのソースをPublicで管理します。正式リリースは実機検証と品質確認を終えてから行います。認証情報、個人情報、ROM、BIOS、セーブデータ、ログ、実機バックアップ、端末固有の機密設定はローカルで管理します。第三者素材の登録前には、該当する版・素材の出所、再配布条件、クレジットを確認します。

[Google Drive同期の棚卸し](docs/sync-inventory.md)
