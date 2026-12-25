# Muta — Mutter ベース AI 統合デスクトップ環境

Ubuntu（Wayland / GNOME Shell 50.1 / Mutter 50.x）上で、人間（`seat0`）と AI エージェント（`seat1`）が互いに操作を妨げず並行作業・共同作業できるデスクトップ環境です。

## ドキュメント

- [設計仕様書](docs/AIWindowManager.md)
- [実装の進め方](docs/進め方.md)

## リポジトリ構成

```text
Muta/
├── docs/              # 設計仕様書・進め方
├── mutter/            # Layer 1: アップストリーム GNOME mutter (tag 50.1) git submodule
├── patches/mutter/    # Layer 1: Muta 改変（src/ai/ ソース＋最小フックパッチ群）
├── shell-extension/   # Layer 2: GNOME Shell 拡張機能 (TypeScript -> ESM GJS, muta@muta.local)
├── daemon/            # Layer 3: システムデーモン (Python 3.14 / uv / Gio.DBus / bwrap / AT-SPI2 / Policy)
├── mcp-server/        # Layer 4: MCP サーバー (Python 3.14 / mcp SDK / stdio)
└── scripts/           # 開発環境構築・Mutter ビルド・--devkit 起動スクリプト
```

## Step 0 クイックスタート

```bash
# 1. 開発ツール・Mutter ビルド依存の導入（要 sudo）
./scripts/setup-dev.sh

# 2. Mutter 50.1 のビルド & /opt/muta へのインストール
./scripts/build-mutter.sh

# 3. ネスト環境 (--devkit) での起動確認
./scripts/run-devkit.sh mutter       # Mutter 単体
./scripts/run-devkit.sh gnome-shell  # GNOME Shell 付き
```
