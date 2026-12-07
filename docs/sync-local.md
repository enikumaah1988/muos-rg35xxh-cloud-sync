# ローカル双方向同期CLI

`sync-local.py` はダミーデータ用の旧ローカル試作です。削除閾値20%などの回帰試験に使用します。現在の保全契約と永続復旧の試作は [同期品質レビュー](sync-quality-review.md) を参照してください。クラウドリモート、認証設定、実機のマウント先を選ぶ機能はありません。空の設定と専用キャッシュを使い、環境の `RCLONE_*` は無効にします。指定するrcloneは信頼できるローカルの実行ファイルです。

```text
python tools/sync-local.py --root <新規の短い作業パス> create-lab
python tools/sync-local.py --root <作業パス> prepare rg35xxh snes save
python tools/sync-local.py --root <作業パス> initial rg35xxh snes save --rclone <rclone>
python tools/sync-local.py --root <作業パス> run rg35xxh snes save --rclone <rclone> --trigger before-game
python tools/sync-local.py --root <作業パス> run rg35xxh snes save --rclone <rclone> --trigger after-game
python tools/sync-local.py --root <作業パス> recover rg35xxh snes save --rclone <rclone>
```

初回実行の前に `pairs/rg35xxh/snes/save/{left,right}` へ架空セーブを入れる。機種・コア・種別ごとに端点、状態、排他ロックを分離する。対応種別はセーブ、ステート、設定、メタデータ。型ごとの許可拡張子だけを含める。ゲーム連動は呼び出し側がゲーム起動前と終了後に通常同期を待つ設計で、ツール自体はゲームを起動しない。起動中ゲームの検知と、失敗時の起動ポリシーは実機実装で決める。

同名・異内容の初回同期は中止する。正常な初回の後はresyncを自動実行しない。中断・失敗の保留印が残った場合、通常実行を拒否し、明示的な `recover` を要求する。古いロックを自動削除せず、ベースラインと端点の確認を再開条件にする。初回が途中で失敗した場合は両側の内容を保全して新しい実験領域でやり直す。正式環境の再同期運用は未確定。

rcloneのアクセス確認と削除閾値20%を有効にする。閾値内の削除は、対岸のファイルをその実行の外部退避先へ移す。競合は両版を保持し、拡張子を維持して次回フィルターから外れないようにする。競合ファイル名はゲーム側で自動選択しない。結果JSONは時刻、フェーズ、呼び出しタイミング、件数、終了コードを保存する。rcloneの生出力と認証・ファイル一覧を結果JSONには保存しない。処理は権限のある同一PCプロセス間の競合までは排他するが、外部の同時編集、媒体消失、故意のパス差し替え、クラウド固有同期を保証しない。

## 検証

公式のSHA-256に照合したWindows rclone v1.69.1で、既存のローカル試験 `test-local-bisync.py` の7項目を再実行した。通信断は子プロセス停止の代替試験。追加の `test-sync-local.py` は、初回と通常の分離、初回衝突拒否、機種別フィルター、競合保全、排他、明示復旧、閾値内の削除退避、アクセス停止をダミー領域で検証する。実機のARM版、Google Drive、ログの端末ローテーション、実際のゲーム連動は未確認。

v1.69.1では既存7項目がPASS。追加のCLI試験6グループはWindows版v1.69.1とv1.76.0の両方でPASS。競合後の再実行では拡張子を維持する設定が必要なことを確認し、フィルターから外れることによる誤削除判定を解消した。
