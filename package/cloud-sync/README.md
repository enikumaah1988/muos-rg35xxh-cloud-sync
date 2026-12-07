# Cloud Sync パッケージ候補

`python tools/prepare-cloud-package.py <新規出力ディレクトリ>` で、独立したディレクトリに候補を組み立てる。生成物には `mux_launch.sh`、ダミー設定テンプレート、ホスト用アプリ本体、HTML、依存条件の文書を含む。Andromeda 2606.0 の標準 `mux_launch.sh <アプリディレクトリ>` を入口にする。実機への起動は検証待ちの終了コードを返す。OS設定、共有Catalogue、マウント、Wi-Fiを操作しない。

## ランタイムと再配布

| 依存 | ホストでの扱い | ライセンス原文 |
| --- | --- | --- |
| Python 3.11以降 | ホストのシステムランタイム。バイナリの同梱なし | [Python Software Foundation License](https://docs.python.org/3/license.html) |
| rclone bisync | 外部指定。Linux v1.69.1・v1.76.0で試験。バイナリの同梱なし | [MIT License](https://github.com/rclone/rclone/blob/v1.69.1/COPYING) |
| Noto Sans CJK JP | ホストにある場合に使用。フォントの同梱なし | [SIL Open Font License 1.1](https://github.com/notofonts/noto-cjk/blob/main/Sans/LICENSE) |
| SDL系の端末ランタイム | 候補。採用・同梱は保留 | [SDL zlib License](https://github.com/libsdl-org/SDL/blob/main/LICENSE.txt) |

バイナリ・フォントの正式同梱を決めた場合は、採用版のライセンス原文・帰属表示・依存ライセンスを配布物と照合して同梱する。ホストからは `python tools/run-cloud-app.py --rclone <ローカルのrclone>` で架空データの一時試作を起動できる。ホスト終了時のワーカー停止契約と試験領域の保全は、下記を参照。

## 実機導入設計

実機検証後に、許可されたアプリ領域へ独立ディレクトリを配置する。初回構成で各領域の媒体と書込み可否を照合し、全範囲無効から始める。SD1・SD2の固定パスは未確定。アンインストールではアプリ本体のみを除去対象とし、設定・未完了ジャーナル・退避・共有履歴は独立して保持する。保全資料の削除は別の明示操作とする。実機起動・インストール・アンインストールは今回未検証。

## ネイティブ実装のホスト試験

付属の `tools/probe-cloud-native.py` は SDL2 のウィンドウ・ソフトウェアサーフェス、Pillow/FreeType と指定された日本語フォント、SDLの上下・A/B入力イベント、既存の隔離同期エンジンへの接続を一つのプロセスで試験する。ホストにある Python・Pillow・SDL2・日本語フォント・rclone を参照する。640×480の論理解像度を使用する。

```sh
SDL_VIDEODRIVER=dummy python tools/probe-cloud-native.py --font "$FONT" --rclone "$RCLONE"
```

SDL2 + SDL_ttf をARM側の候補とする。ホスト試験のフォント経路は Pillow/FreeType。実機SDK、SDL2/SDL_ttf、FreeType、入力ドライバー、描画バックエンド、ABI、フォントを確認してから正式実装で採用する。依存ライブラリ・フォントは同梱しない。[Pillowのライセンス原文](https://github.com/python-pillow/Pillow/blob/main/LICENSE) · [FreeTypeのライセンス原文](https://freetype.org/license.html) · [SDL_ttfのライセンス原文](https://github.com/libsdl-org/SDL_ttf/blob/main/LICENSE.txt)

ホストWeb試作の終了時は中断要求とともに最大5秒ワーカーを待つ。終了が未確認なら失敗で終了し、架空試験領域を保持する。子プロセスが持つゲートと永続保留が解除されるまで他の処理が進まない。終了確認済みでも、保全先は表示した上で保持する。[実機検証の手順](../../docs/device-validation.md)


## 保全領域を開き直す

`python tools/run-cloud-app.py --resume <停止時の保全先> --rclone "$RCLONE"` で、識別済みの形式v5ホスト試験領域を再度開く。端末・機種・グループが同一であることを確認し、復旧確認画面に表示された元の処理IDを用いる。識別のない旧領域、設定欠損、別端末・グループは自動移行しない。

展開物では、このREADMEから [実機検証計画](../../docs/device-validation.md)・[同期設計](../../docs/cloud-sync-design.md)・[安全契約と試験](../../docs/sync-quality-review.md) を参照できる。SDL2のホスト検証はウィンドウとソフトウェアサーフェス、Pillow/FreeTypeの日本語描画、投入したSDLイベントを使用する。ARM向けSDL_ttf・画面デバイス・物理ボタン・標準メニュー復帰は未検証。
