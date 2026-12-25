# Mutter パッチ管理方針

将来の Mutter バージョンアップ（50.x → 51.x+）への追従コストを最小化するため、Layer 1 の改変は以下の原則で管理します。

1. **新規コードの分離:** Muta 固有の実装（`MetaAiSeatManager`、所有権管理、調停ロジック、ハイブリッド `seat1` ルーティング、`memfd` キャプチャ等）は `src/ai/` 配下の新規ファイル群へ集約する。
2. **最小フックパッチ:** Mutter 既存ファイル（`meta-wayland-seat.c`, `meta-wayland-data-device.c`, `meta-wayland-text-input.c`, `meta-wayland-xdg-shell.c`, `meta-window.c` 等）への変更は最小限のフック呼び出しに留め、Step 3.1〜3.4 ごとに連番パッチとして管理する。
3. **独立インストール:** ビルド成果物は `/opt/muta` へインストールし、システム標準の `libmutter-18` を上書きしない。
