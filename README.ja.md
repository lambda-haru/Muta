# Muta — AI 統合 Wayland デスクトップ環境

[![Version](https://img.shields.io/badge/version-0.7.0-blue.svg)](CHANGELOG.md)
[![License: GPL v2+](https://img.shields.io/badge/License-GPLv2%2B-green.svg)](LICENSE)
[![GNOME / Mutter](https://img.shields.io/badge/Mutter%20%2F%20GNOME%20Shell-50.1-informational.svg)](patches/mutter/)

[English](README.md) | **日本語**

**Muta** は、Linux（Wayland / GNOME Shell 50.1 / Mutter 50.1）上で **人間（`seat0`）** と **AI エージェント（`seat1`）** が、マウスカーソル・キーボードフォーカス・日本語 IME を奪い合わずに同じデスクトップ上で並行作業・共同作業できる 4 層構成の AI 統合デスクトップ環境です。

> **ステータス（`v0.7.0`）**: GNOME Shell / Mutter 50.1（Wayland）向けの初期公開プレビュー版です。Mutter 本体は独立プレフィックス（`/opt/muta`）へ導入し、専用の GDM セッション（`Muta AI Desktop (Wayland)`）として登録するため、既存の Ubuntu / GNOME 環境を一切壊さずに導入・切り替えできます。

---

## 主な特徴

- **デュアルシートによる真の並行操作（`seat0` + `seat1`）**
  - Mutter 50.1 への独自拡張により仮想 AI シート（`seat1`）を実装。人間がテキストエディタやブラウザで入力・操作している裏側で、フォーカスや日本語 IME（Wayland `IBus` / `zwp_text_input_v3` および X11/XWayland `fcitx5` / XIM）を奪わずに AI が担当ウィンドウへポインタ・キーボード・クリップボード・UTF-8 テキスト入力を行えます。VS Code / Electron / XWayland / 端末など `zwp_text_input_v3` 非対応アプリへの日本語入力も、人間のクリップボードを自動退避・復元しながら確実に注入できます。
- **ウィンドウ単位の所有権管理と安全制御**
  - 各ウィンドウを **`User`**（コンポジタ C 層で AI 入力を完全遮断。閲覧のみ許可する **`Read`** は 3px 緑枠で表示）、**`AI`**（3px 水色枠。AI 専用操作で `seat0` のキーボード／IME／ホバーを完全遮断し、クリック時は最前面表示・移動・最小化・安全な WM メニューのみ実行。リサイズ・最大化・タイル化は禁止）、**`Shared`**（3px 黄色枠。人間操作で自動一時停止し、設定秒数の無操作で自動復帰可能な共同モード）に切り替え可能。
  - **サイドバー**だけでなく、任意ウィンドウの **タイトルバー右クリックメニュー（`Muta AI ▸`）** から直接譲渡・共有・読み取り許可が行えます。
  - **`Super+Shift+Escape`** またはサイドバーの **`KILL`** ボタンで AI 入力を即座に全停止できます。
- **Boost モード（デスクトップ全体の掌握・協働）**
  - サイドバーのクイックメニュー（`⋮`）から確認付きで有効化可能。`muta-settings` やパスワードマネージャ等の保護対象を除く全ウィンドウを一括で `Shared` に切り替え、人間の操作で全体が一時停止（手動再開・無操作自動復帰両対応）、終了または `Super+Shift+Escape` で開始前のウィンドウ所有権を復元します。
  - Boost 有効時限定のフルデスクトップ MCP ツール（`desktop_launch_app` / 保護ウィンドウを自動黒塗り秘匿する `desktop_capture_screen` / `desktop_window_manage` / `desktop_global_shortcut`）を解放し、サンドボックス方針も設定画面から `follow_policy` / `home_plus_policy` / `unrestricted` で切替できます。
- **Bubblewrap（`bwrap`）隔離コンソール・FileChooser ポータル・高権限アプリの隔離譲渡**
  - 標準でホストの `$HOME` を一切見せず、明示的に許可したディレクトリのみ（`rw` / `ro` / `deny`）をマウントする隔離 PTY コンソール（`console_exec` / `console_interactive` / `muta-attach`）を内蔵。未許可パスを参照した場合はサイドバー承認カード（RO/RW・一時/永続）から自動リマウント＆再実行できます。
  - Muta セッション専用の `xdg-desktop-portal` `FileChooser` バックエンド（`muta.portal`）により、`User` ウィンドウは通常の GNOME/GTK ダイアログへ透過転送しつつ、`AI`/`Shared` ウィンドウでは許可ディレクトリのみを表示する `bwrap` 隔離 GTK4 ピッカーへ差し替えます。
  - Nautilus や端末エミュレータ（Ptyxis 等）を AI へ渡す際は、現在開いているディレクトリを自動検出（`org.freedesktop.FileManager1` D-Bus / `/proc` / AT-SPI2）し、**そのフォルダだけに閉じた `bwrap` 隔離ウィンドウ（RW / RO）** でシームレスに置き換えます。元のウィンドウはコンポジタ層で完全に非表示化（`inhibit_mapped` + `hide_from_window_list`、Dock 上も 1 ウィンドウのまま）され、画面ロック・サスペンド復帰後も維持されるほか、隔離対象フォルダは `console_exec` へ自動同期され、`$HOME` 許可時の機密ディレクトリ（`.ssh` / `.gnupg` / `.aws` 等）自動マスクや返還時の実行中プロセス検知も備えています。
- **ネイティブ GNOME Shell サイドバー・電源制御 & GTK4/libadwaita 設定画面**
  - 画面右端への**カーソル押し込み（`Meta.Barrier` + `PressureBarrier`）**、またはトップバーの `Muta` ボタンで開閉するオーバーレイ／プッシュ両対応サイドバー。クイックメニュー（`⋮`）から **Clamshell（スリープ防止）** および **画面消灯（AI 継続・人間操作で即時復帰）** も切り替え可能です。
  - 3 タブ構成（ライブプレビュー付き **Windows** / **Console** / Markdown・履歴・IME 対応複数行入力・モデル＋思考レベル分離選択・チャット別カスタム指示ドロワー付き **Chat**）。日本語／英語の即時切替、フォントサイズ・サイドバー幅のリアルタイム変更に対応。
  - 独立ウィンドウの **`muta-settings`**（AI からの閲覧・操作・譲渡をハードコードで完全禁止）から、ポリシープロファイル・フォルダ権限・コマンド正規表現ルール・Boost サンドボックス方針・隔離設定・AI プラットフォーム（`agy` / `codex` / `claude` / `gemini-api` / `claude-api` / `openai-compat` / `mock`）・**カスタム指示**を柔軟に設定できます。
- **標準 MCP サーバー（`muta-mcp`）**
  - パスワード欄を無条件秘匿する AT-SPI2 構造化ツリー取得、右クリックメニュー合成対応ウィンドウキャプチャ、一括 GUI 操作（`desktop_batch_actions`）、隔離コンソール実行、Boost 全体操作ツール、承認ダイアログ、およびリアルタイムな `notifications/resources/updated` 通知を stdio MCP として提供します。

---

## アーキテクチャ

```mermaid
flowchart TB
  subgraph L4["Layer 4: MCP サーバー (Python / stdio)"]
    MCP["muta-mcp<br/>GUI 観測・操作・バッチ実行・コンソール・承認"]
  end

  subgraph L3["Layer 3: システムデーモン & 設定アプリ (Python / Gio.DBus)"]
    DAEMON["muta-daemon<br/>org.muta.AiDesktop.Daemon"]
    POLICY["ポリシーエンジン & 監査ログ<br/>~/.config/muta/policy.toml"]
    BWRAP["bwrap PTY コンソール &<br/>高権限アプリ隔離起動"]
    ATSPI["AT-SPI2 リーダー<br/>(パスワード欄自動秘匿)"]
    SETTINGS["muta-settings<br/>(GTK4 / libadwaita)"]
    DAEMON --- POLICY
    DAEMON --- BWRAP
    DAEMON --- ATSPI
  end

  subgraph L2["Layer 2: GNOME Shell 50 拡張機能 (TypeScript → ESM GJS)"]
    EXT["muta@muta.local<br/>org.muta.AiDesktop.Compositor"]
    SIDEBAR["右端サイドバー<br/>(Windows / Console / Chat)"]
    WMENU["タイトルバーメニュー & オーバーレイ<br/>(Muta AI ▸ / 枠線 / AI カーソル)"]
    EXT --- SIDEBAR
    EXT --- WMENU
  end

  subgraph L1["Layer 1: カスタム Mutter 50.1 (C / /opt/muta)"]
    SEAT0["人間シート (seat0)"]
    SEAT1["仮想 AI シート (seat1)"]
    OWN["ウィンドウ所有権<br/>USER / AI / SHARED + IME 分離"]
    SEAT0 --- OWN
    SEAT1 --- OWN
  end

  MCP -- "Session D-Bus" --> DAEMON
  MCP -- "Session D-Bus" --> EXT
  SETTINGS -- "Session D-Bus" --> DAEMON
  EXT -- "Session D-Bus" --> DAEMON
  EXT -- "GJS / GI" --> L1
```

---

## リポジトリ構成

```text
Muta/
├── VERSION                # SemVer の単一情報源（現在 0.7.0）
├── CHANGELOG.md           # 変更履歴
├── LICENSE                # GNU General Public License v2.0 or later
├── docs/
│   ├── AIWindowManager.md # 詳細設計仕様書
│   └── VERSIONING.md      # バージョニング・リリース方針
├── mutter/                # Layer 1: アップストリーム GNOME mutter (tag 50.1) git submodule
├── patches/mutter/        # Layer 1: Muta C オーバーレイ (src/ai/) ＋最小フックパッチ
├── shell-extension/       # Layer 2: GNOME Shell 50 拡張機能 (TypeScript → ESM GJS)
├── daemon/                # Layer 3: muta-daemon / muta-attach / muta-settings (Python / uv)
├── mcp-server/            # Layer 4: muta-mcp stdio MCP サーバー (Python / uv)
└── scripts/               # 環境構築・Mutter ビルド・--devkit 起動・GDM 導入・バージョン管理
```

---

## 動作要件

- **OS / デスクトップ**: **GNOME Shell 50.x（Wayland）** を搭載した Linux（Ubuntu 26.04 / GNOME 50.1 で検証済み。`lib`/`lib64` やマルチアーチパス・セッションモードは動的に検出するため他ディストロでも利用可能です）。
- **必要なツール・ライブラリ**: `git`, `meson`, `ninja`, `gcc`, Mutter 50 ビルド依存一式、`bubblewrap` (`bwrap`), `nodejs` / `npm`, Python 3.11+, `uv`, PyGObject（`python3-gi`, GTK4, libadwaita, AT-SPI2 typelib）。

<details>
<summary>Ubuntu / Debian 以外のパッケージ導入目安（Fedora / Arch Linux）</summary>

- **Fedora**:
  ```bash
  sudo dnf builddep mutter
  sudo dnf install meson ninja-build gcc git nodejs npm bubblewrap python3-gobject gtk4 libadwaita at-spi2-core dbus-x11
  ```
- **Arch Linux**:
  ```bash
  sudo pacman -S --needed base-devel meson ninja git nodejs npm bubblewrap python-gobject gtk4 libadwaita at-spi2-core mutter
  ```

</details>

---

## インストール手順

### 1. リポジトリのクローン（`mutter` サブモジュール込み）

```bash
git clone --recurse-submodules git@github.com:lambda-haru/Muta.git
cd Muta
```

サブモジュールなしでクローンしてしまった場合：

```bash
git submodule update --init --recursive
```

### 2. 依存パッケージと開発環境のセットアップ

```bash
./scripts/setup-dev.sh
```

Mutter のビルド依存、`bubblewrap`、GTK4/libadwaita/AT-SPI2 の PyGObject バインディング、`nodejs`/`npm`、`/opt/muta` の作成、`uv` および `.venv`（システム `gi` 継承）・`uv sync`・`npm install` までを一括で準備します。

### 3. Layer 1 パッチ適用と Mutter のビルド・`/opt/muta` への導入

```bash
./scripts/apply-mutter-patches.sh apply
./scripts/build-mutter.sh
```

> **ポイント**: カスタム Mutter 50.1 と軽量シム `libmuta-gir-redirect.so` は `/opt/muta` にのみ配置され、システム標準の `/usr/lib` は一切書き換えません。

### 4. GNOME Shell 拡張機能のビルド・配置

```bash
./scripts/install-extension.sh
```

---

## 起動方法

### 方法 A: ネスト環境（`--devkit`）で安全に動作確認（初回推奨）

ログアウトせずに別ウィンドウ内で Muta 一式を起動できます：

```bash
./scripts/run-devkit.sh full
```

単体テスト用オプション：
- `./scripts/run-devkit.sh mutter` — Muta Mutter 単体起動
- `./scripts/run-devkit.sh gnome-shell` — GNOME Shell + Muta `libmutter`（`muta-daemon` なし）

### 方法 B: 実環境の専用 GDM Wayland セッションとして導入

GNOME 50 の systemd ユーザーセッション機構（`gnome-session@muta.target` + `org.gnome.Shell@muta.service` + `muta-daemon.service`）を使い、通常の Ubuntu / GNOME セッションと完全に分離して登録します。通常セッションへログインし直した際は `muta@muta.local` が自動的に休止します。

```bash
# 1. ユーザー側設定（systemd user ユニット、拡張機能有効化、アクセシビリティ有効化／sudo 不要）
./scripts/install-session.sh

# 2. システム側 GDM セッション登録と /opt/muta/bin/muta-gnome-shell ラッパー配置
sudo ./scripts/install-session.sh --system
```

導入後：
1. 現在のデスクトップから**ログアウト**します。
2. GDM ログイン画面でユーザーを選び、右下の**歯車アイコン（⚙）**から **`Muta AI Desktop (Wayland)`** を選択してログインします。
3. **初回ログイン時の拡張機能有効化（重要）**：
   > **注意**: Wayland 環境の GNOME Shell は新規配置された拡張機能をログイン後に認識するため、初回ログイン直後はサイドバーやトップバーの **`Muta`** が自動的に表示されない場合があります。その場合は **GNOME Shell Extensions（拡張機能）アプリ**（または Extension Manager）を開いて **`Muta AI Desktop`** をオンにするか、端末で次を実行してください：
   > ```bash
   > gnome-extensions enable muta@muta.local
   > ```
   > 通常の Ubuntu / GNOME セッションに戻った際は Muta セッション外であることを自動判定して休止するため、有効のままにしておいて問題ありません。

#### ログ確認・元に戻す・アンインストール

- **実セッションのログ確認**:
  ```bash
  journalctl --user -u org.gnome.Shell@muta.service -u muta-daemon.service -b --no-pager
  ```
- **通常セッションへ戻す**: ログアウトして GDM の歯車アイコンから通常の `Ubuntu` / `GNOME` を選ぶだけで元に戻ります。
- **GDM セッション登録を削除する**:
  ```bash
  ./scripts/install-session.sh --uninstall
  sudo ./scripts/install-session.sh --uninstall-system
  ```

---

## AI バックエンド・MCP 接続設定

サイドバー右上の **設定（⚙）**（または `.venv/bin/muta-settings`）を開き、**AI プラットフォーム**から利用するバックエンドを選択できます：

| ドライバ | 種別 | 説明 |
|---|---|---|
| `agy` | CLI (`bwrap`) | Google Antigravity CLI（`PATH` または `~/.local/bin/agy`）。中立ワークスペース＋Muta 専用 `xdg-dbus-proxy` 内で隔離実行し、モデル一覧・思考レベルを動的取得 |
| `codex` | CLI (`bwrap`) | OpenAI Codex CLI（`bwrap`＋Muta 専用 `xdg-dbus-proxy` 隔離、カタログ／`/v1/models` 動的取得、推論強度設定、スレッド履歴引き継ぎ対応） |
| `claude` | CLI (`bwrap`) | Anthropic Claude Code CLI（`bwrap`＋Muta 専用 `xdg-dbus-proxy` 隔離、`--tools ""`＋`mcp__muta-desktop__*` 固定、スレッド別 `--resume` 対応）。※サードパーティ連携では `ANTHROPIC_API_KEY` または `claude-api` ドライバの利用を推奨します（コンシューマ向け Pro/Max OAuth は Anthropic 規約上の制限対象となる場合があります） |
| `gemini-api` | API | Gemini REST API 直接接続（SSE ストリーミング・マルチモーダル Muta ツール呼び出し・チャットモデル動的取得・世代別思考量制御対応。API キーは `~/.config/muta/secrets/gemini_api_key` に権限 `0600` で保存） |
| `claude-api` | API | Anthropic Messages API（`/v1/messages`）直接接続（マルチモーダル Muta ツール呼び出し・`/v1/models` 動的取得・Base URL 指定・拡張思考制御対応。API キーは `~/.config/muta/secrets/anthropic_api_key` に `0600` で保存） |
| `openai-compat` | API / ローカル | OpenAI 互換・ローカル LLM サーバー（`llama-server` `http://127.0.0.1:8080/v1` / Ollama `11434` / LM Studio `1234` / OpenAI `https://api.openai.com/v1` / カスタム URL）対応。API キー任意、`/v1/models` 動的取得、手動モデル名指定、マルチモーダル Muta ツール呼び出しに対応 |
| `mock` | Mock | オフライン UI 確認用のモックドライバ |

外部の MCP 対応クライアントから Layer 4 MCP サーバーへ直接接続する場合は、`.venv/bin/muta-mcp` を指定してください（[.agents/mcp_config.json](.agents/mcp_config.json) 参照）：

```json
{
  "mcpServers": {
    "muta-desktop": {
      "command": "/path/to/Muta/.venv/bin/muta-mcp",
      "args": []
    }
  }
}
```

### カスタム指示（サイドバーチャット）

サイドバーチャットの全ドライバ（CLI: `agy` / `codex` / `claude`、API: `gemini-api` / `claude-api` / `openai-compat`）に適用されるカスタム指示を、グローバル設定とチャットスレッド単位の 2 階層で管理できます。

- **グローバルルール（`muta-settings` →「カスタム指示」）**:
  - 複数の名前付きルールを作成し、個別の ON/OFF・上下並び替えで順に連結して適用できます。
  - 各ルールに適用条件（**常時** / **Boost モード有効時のみ**）を指定でき、Boost 切替に連動して自動反映されます。
  - 設定は権限ポリシーとは独立した `~/.config/muta/instructions.toml`（権限 `0600`・ホットリロード対応・合計上限 64 KB）に保存され、プロファイル切替の影響を受けず、未有効ルールが隔離エージェントへ露出することもありません。
  - 通常時／Boost 時を切り替えられる**実効プロンプトプレビュー**と、高度な設定としての **Muta 標準システムプロンプトの切替（追記／置換／無効化）** および標準プロンプト全文の閲覧・コピー機能を備えています（置換・無効化時も共有中ウィンドウ ID 等の動的コンテキストは常に維持されます）。
- **チャットスレッド個別設定（サイドバー Chat タブ下部「指示」ボタン）**:
  - モデル選択と同じ引き出しパネル（ドロワー）から、グローバルルールをライブ継承しつつ特定ルールだけ個別 ON/OFF（差分保持のため後から追加されたグローバルルールも自動追従）、グローバルの一括無効化／リセット、および**そのチャット専用の追加指示**（Enter 改行・自動保存）を設定できます。
- **ドライバ別の注入方式**:
  - API ドライバは各 API のネイティブシステムプロンプト欄へ、`claude` CLI は `--append-system-prompt`、`codex` CLI は `-c developer_instructions=...`、`agy` CLI は毎ターンの構造化プロンプトセクションとして動的注入されます。

### 隔離起動（`bwrap` 差し替え）の対応範囲

| 区分 | 対象アプリ | 譲渡時の動作 |
|---|---|---|
| **実機検証済み（GNOME 50 / Wayland）** | **Nautilus**, **Ptyxis** | 現在フォルダ自動検出・フォルダ限定 `bwrap` 差し替え・Dock 1 ウィンドウ維持・返還時実行中コマンド検知に対応 |
| **対応 Wayland 端末（プロファイル定義済み）** | **GNOME Console (`kgx`)**, **Alacritty**, **Kitty**, **Foot**, **Ghostty**, **WezTerm**, **Konsole** | 元アプリ自身の独立起動／作業ディレクトリ引数と設定ファイル読取専用マウントを用いて `bwrap` 内で隔離起動 |
| **直接隔離起動に非対応の端末** | **xterm**（X11 専用）, **GNOME Terminal**（`gnome-terminal-server` / systemd 依存） | サイドバー確認カード上で通知した上で **Ptyxis**（または導入済みの対応 Wayland 端末）へ代替起動、または警告付きで直接譲渡 |
| **一般アプリ・独自追加の高権限アプリ** | ブラウザ・エディタ・他ファイルマネージャ・カスタム `high_privilege_apps` | アプリ個別の `bwrap` 差し替えは行わず、`muta-filechooser-portal` によるファイルダイアログ制限および譲渡前確認＋`⚠ FULL HOST ACCESS` バッジで保護 |

---

## 基本操作・ショートカット

- **サイドバーを開く**: **画面右端へカーソルを押し込む**（圧力バリア）、トップバーの **`Muta`** をクリック、または **`Super+Shift+M`**。
- **ウィンドウの譲渡・共有**: ウィンドウの**タイトルバーを右クリック → `Muta AI ▸`**、サイドバーの **Windows** タブ、または **`Super+Shift+A`**（`USER → AI → SHARED` 切替）。
- **緊急停止**: **`Super+Shift+Escape`** またはサイドバー右上の **`KILL`** ボタンで全 AI 入力を即時停止・`seat1` をリセット。
- **チャット入力**: `Enter` で送信（日本語 IME 変換確定の `Enter` では誤送信されません）、`Shift+Enter` で改行、`Esc` でフォーカス解除。

---

## 開発・テスト・バージョニング

### テストとビルド

```bash
# Python デーモン・MCP サーバーテスト
dbus-run-session -- .venv/bin/pytest -v daemon/tests mcp-server/tests

# GNOME Shell 拡張機能の型チェック・ビルド
npm --prefix shell-extension run typecheck
npm --prefix shell-extension run build
```

### `mutter/` 改変時のパッチ書き出し

`mutter/` サブモジュール内では直接コミットせず、`patches/mutter/` へ書き出して管理します：

```bash
./scripts/apply-mutter-patches.sh export
```

### バージョニング

Muta は [Semantic Versioning](https://semver.org/) を採用しています。ルート直下の [`VERSION`](VERSION) を基準に、`daemon` / `mcp-server` / `shell-extension` を同期管理します：

```bash
# CLI バージョン確認
.venv/bin/muta-daemon --version
.venv/bin/muta-mcp --version

# 全マニフェストのバージョン一括更新（--tag を付けると annotated tag vX.Y.Z も作成）
./scripts/bump-version.sh 0.2.3 --tag
```

---

## ドキュメント・ライセンス

- 詳細設計仕様書: [docs/AIWindowManager.md](docs/AIWindowManager.md)
- バージョニング・リリース方針: [docs/VERSIONING.md](docs/VERSIONING.md)
- 変更履歴: [CHANGELOG.md](CHANGELOG.md)
- ライセンス: **GNU General Public License v2.0 or later**（[LICENSE](LICENSE)、アップストリーム GNOME Mutter と準拠）
