# Cloud Sync パッケージ候補

`python tools/prepare-cloud-package.py <新規出力ディレクトリ>` で、独立したディレクトリに候補を組み立てる。生成物には `mux_launch.sh`、ダミー設定テンプレート、ホスト用アプリ本体、HTML、依存条件の文書を含む。Andromeda 2606.0 の標準 `mux_launch.sh <アプリディレクトリ>` を入口にする。実機への起動は検証待ちの終了コードを返す。OS設定、共有Catalogue、マウント、Wi-Fiを操作しない。

## ランタイムと再配布

| 依存 | ホストでの扱い | ライセンス原文 |
| --- | --- | --- |
| Python 3.11以降 | ホストのシステムランタイム。バイナリの同梱なし | [Python Software Foundation License](https://docs.python.org/3/license.html) |
| rclone bisync | 外部指定。Linux v1.69.1・v1.76.0で試験。バイナリの同梱なし | [MIT License](https://github.com/rclone/rclone/blob/v1.69.1/COPYING) |
| Noto Sans CJK JP | ホストにある場合に使用。フォントの同梱なし | [SIL Open Font License 1.1](https://github.com/notofonts/noto-cjk/blob/main/Sans/LICENSE) |
| SDL系の端末ランタイム | 候補。採用・同梱は保留 | [SDL zlib License](https://github.com/libsdl-org/SDL/blob/main/LICENSE.txt) |

バイナリ・フォントの正式同梱を決めた場合は、採用版のライセンス原文・帰属表示・依存ライセンスを配布物と照合して同梱する。ホストからは `python tools/run-cloud-app.py --rclone <ローカルのrclone>` で架空データの一時試作を起動できる。ホスト終了時は新規操作を受け付けず、同期ワーカーを安全な境界で停止・回収してから一時環境を破棄する。

## 実機導入設計

実機検証後に、許可されたアプリ領域へ独立ディレクトリを配置する。初回構成で各領域の媒体と書込み可否を照合し、全範囲無効から始める。SD1・SD2の固定パスは未確定。アンインストールではアプリ本体のみを除去対象とし、設定・未完了ジャーナル・退避・共有履歴は独立して保持する。保全資料の削除は別の明示操作とする。実機起動・インストール・アンインストールは今回未検証。
