# Muta 実装監査レポート（機能・セキュリティ）

- **監査対象**: Muta 全 4 レイヤーおよび導入・運用スクリプト一式（`v0.2.2` + 現在の作業ツリー未コミット変更分を含む）
  - **Layer 1**: カスタム Mutter 50.1 C パッチ・オーバーレイ（`patches/mutter/`, `mutter/src/ai/`）
  - **Layer 2**: GNOME Shell 50 拡張機能（`shell-extension/src/`）
  - **Layer 3**: システムデーモン・`bwrap` 隔離・`FileChooser` ポータル・設定 UI（`daemon/src/muta_daemon/`）
  - **Layer 4**: MCP サーバー（`mcp-server/src/muta_mcp/`）
  - **Scripts**: セットアップ・ビルド・セッション登録・開発起動スクリプト（`scripts/`）
- **既存テスト・型検査結果**: `pytest`（全 34 件 PASS）、`npm --prefix shell-extension run typecheck`（PASS）、`mutter/` と `patches/mutter/` の差分整合性（一致）

---

## エグゼクティブサマリー

アーキテクチャ全体（デュアルシート設計、`bwrap` による名前空間隔離、4 層分離）は明確に設計されている一方、**ポリシー評価エンジン（`PolicyEngine`）と実運用コード経路の接続漏れ**、**CLI エージェント起動時の非隔離実行**、**`$HOME` 書込マウント時の永続化ファイル書換経路**、**HiDPI スケーリング時の座標系不一致**、および **Layer 1 C 実装におけるダングリングポインタ（Use-After-Free）** など、優先的に修正すべき重大な問題が確認されました。

### 検出項目一覧（全 24 件）

| ID | 種別 | 深刻度 | レイヤー | 概要 |
|---|---|---|---|---|
| [SEC-01](#sec-01) | Security | **Critical** | Layer 3 | CLI エージェントドライバ（`agy` / `claude` / `codex`）が `bwrap` 外のホスト上で権限確認スキップ付きで実行され、全隔離境界を迂回可能 |
| [SEC-02](#sec-02) | Security | **Critical** | Layer 1–4 | `window.read` / `gui.input` ポリシーが本番経路で未呼び出し（パスワード管理アプリ保護・`strict` GUI 承認・危険ショートカット・GUI 監査ログが形骸化） |
| [SEC-03](#sec-03) | Security | **Critical** | Layer 3 | `$HOME` 書込マウント時（標準の端末／Nautilus 隔離譲渡や Boost `home_plus_policy`）に D-Bus / systemd / shell 設定書換でホスト脱出が可能 |
| [SEC-04](#sec-04) | Security | **Critical** | Layer 3–4 | `console_interactive`（`ConsoleSendInput`）がコマンド実行ポリシー評価と監査ログを完全にバイパス（正規表現ルール自体にも抜け道あり） |
| [SEC-05](#sec-05) | Security | **High** | Layer 1–2 | `GetClipboard` / `SetClipboard` が `seat1` 専用ではなく人間側（`seat0`）のシステムクリップボードを直接読み書きする |
| [SEC-06](#sec-06) | Security | **High** | Layer 2, 4 | Boost `desktop_capture_screen` の保護ウィンドウ黒塗り秘匿が HiDPI スケール・モーダルダイアログ・D-Bus 直接呼び出しで漏れる |
| [SEC-07](#sec-07) | Security | **High** | Layer 2–3 | Wayland 環境で `ResolvePortalOwner` が `wayland:` ハンドル未対応等により `'OWNER_USER'` と誤判定し、制限なしホスト `FileChooser` を開く |
| [SEC-08](#sec-08) | Security | **High** | Layer 2 | `Super+Shift+A` が高権限アプリ（端末／Nautilus）の `bwrap` 隔離譲渡をバイパス／Boost ライブ切替がパスワード管理アプリを `OWNER_SHARED` 化する |
| [SEC-09](#sec-09) | Security | **High** | Layer 3 | 単一プロセス複数ウィンドウアプリ（ブラウザ・エディタ等）で AT-SPI2 照合が別ウィンドウに誤爆し、`OWNER_USER` を読み取り・操作し得る |
| [SEC-10](#sec-10) | Security | **High** | Layer 2–3 | Session D-Bus サービスの呼び出し元検証欠如（自己承認・ポリシー改ざん）および `console.py` のホスト環境変数・抽象ソケット露出 |
| [SEC-11](#sec-11) | Security | **Medium** | Layer 3 | `strict` プロファイル既定の `console.network = "ask"` が確認なしで常時ネットワーク許可（`--share-net`）になる |
| [SEC-12](#sec-12) | Security | **Medium** | Scripts, L3 | `/opt/muta` の一般ユーザー所有権、`/tmp/muta-devkit-config` の固定パス利用、API キー／ログ／設定ファイルの権限不備 |
| [FUNC-01](#func-01) | Functional | **Critical** | Layer 1 | `MetaAiSeatManager.ai_focus_window` がウィンドウ破棄時にクリアされず Use-After-Free でコンポジタ（Wayland セッション全体）がクラッシュする |
| [FUNC-02](#func-02) | Functional | **High** | Layer 1 | `meta_ai_seat_manager_on_window_created` が Mutter 本体から一度も呼ばれておらず、XWayland 新規ウィンドウ継承と C 側 `all_ai_spawned` が機能しない |
| [FUNC-03](#func-03) | Functional | **High** | Layer 1 | `meta_ai_wayland_seat_free` でバインド済み `wl_resource` リストと `tablet_seat` が未整理のまま解放され終了時に Use-After-Free を起こす |
| [FUNC-04](#func-04) | Functional | **High** | Layer 1, 3, 4 | HiDPI / 分数スケーリング環境でキャプチャ画像（物理ピクセル）とポインタ注入・ポップアップ合成・SoM・ズームの座標系（論理座標）が不一致 |
| [FUNC-05](#func-05) | Functional | **High** | Layer 2 | Boost モード有効中の画面ロック／サスペンド復帰時にスナップショットが消失し、ロック解除後に Boost 解除・所有権復元が不能になる |
| [FUNC-06](#func-06) | Functional | **High** | Layer 1–2 | 緊急停止（`KILL`）後に共有ウィンドウを 1 つ Resume すると `seat_locked` 全体が解除される／切断時一括回収で隔離ウィンドウが復元されない |
| [FUNC-07](#func-07) | Functional | **High** | Layer 2 | 直接サンドボックス起動ウィンドウに `unmanaged` シグナルが接続されず、閉じた後も `bwrap` プロセスとコンソールマウントがリークし続ける |
| [FUNC-08](#func-08) | Functional | **Medium** | Layer 3 | `console_exec` で `exit` や構文エラーを実行するとタイムアウト満了までハングする／不正 `session_id` で `bwrap` プロセス・FD がリークする |
| [FUNC-09](#func-09) | Functional | **Medium** | Layer 3 | チャットスレッド切替時に `ClaudeCliDriver` で別スレッドと文脈が混線し `CodexCliDriver` で履歴が喪失する／並列送信でプロセスが孤児化する |
| [FUNC-10](#func-10) | Functional | **Medium** | Layer 3 | 制限付き GTK4 `FileChooser` ピッカーがドットファイル／フォルダ（`.github`, `.gitignore` 等）を無条件除外し選択できない |
| [FUNC-11](#func-11) | Functional | **Low** | Layer 2–3 | サイドバー承認カードの応答が D-Bus シグナルと RPC の二重経路で送信され、`audit.jsonl` に重複ログが記録される |
| [FUNC-12](#func-12) | Functional | **Low** | Scripts, L2 | Git 管理下の `shell-extension/dist/` が `bump-version.sh` 等で再ビルドされず `src/` と乖離しやすい |

---

## 1. セキュリティ上の問題（要修正点）

---

<a id="sec-01"></a>
### SEC-01 [Critical] CLI エージェントドライバ（`agy` / `claude` / `codex`）のホスト非隔離実行と権限確認スキップ

- **該当箇所**:
  - `daemon/src/muta_daemon/agent_driver.py`: `L239-248` (`_SubprocessCliDriver._run_subprocess`), `L511-521` (`AgyCliDriver.submit`), `L795-803` (`CodexCliDriver.submit`), `L978-986` (`ClaudeCliDriver.submit`)
- **問題の詳細**:
  - サイドバーの Chat タブから `agy`・`claude`・`codex` を駆動する際、`muta-daemon` はホスト権限のまま（`bwrap` 隔離なしで）以下のフラグを付与してサブプロセスを起動しています。
    - `agy --no-server --dangerously-skip-permissions ...`
    - `claude --dangerously-skip-permissions --mcp-config ...`
    - `codex exec --full-auto ...`
  - これらの CLI エージェントは `muta-desktop` MCP ツールだけでなく、**CLI 自身に組み込まれたホスト側シェル実行・ファイル読み書きツール（`Bash` / `Read` / `Write` / `Edit` 等）をすべて自動承認状態で保持**しています。さらに作業ディレクトリ `cwd` が `self.project_dir`（Muta リポジトリ自身のルート）に設定されています。
  - **影響**: 閲覧対象 Web ページやドキュメントにプロンプトインジェクションが含まれていた場合、エージェントは `muta-mcp` の `bwrap` コンソールや `policy.toml` を一切通らずに自身の組み込みツールを呼び出し、`~/.ssh`・`~/.config/muta/policy.toml`・`gemini_api_key`・Muta デーモン自身のソースコードを直接読み書き・任意コマンド実行できます。
- **修正方針**:
  1. 各 CLI の組み込みホストツールを無効化し、利用可能ツールを `muta-desktop` MCP サーバーのツールのみに制限する（例: Claude Code なら `--tools ""` や `--allowedTools "mcp__muta-desktop__*"` のみ許可し `--dangerously-skip-permissions` を外す等）。
  2. CLI プロセス自体も `bwrap` でホストの機密パス（`~/.config/muta`, `~/.ssh`, Muta 本体ディレクトリ等）から隔離し（MCP 接続に必要な最小限の設定と D-Bus プロキシのみ公開）、`cwd` を空の一時ディレクトリまたは許可ディレクトリに設定する。

---

<a id="sec-02"></a>
### SEC-02 [Critical] `window.read` / `gui.input` ポリシーの本番経路での未強制と監査ログ欠落

- **該当箇所**:
  - `daemon/src/muta_daemon/policy.py`: `L740-750`, `L812-899`
  - `mcp-server/src/muta_mcp/server.py`: `L230-560`, `L745-764`
  - `daemon/src/muta_daemon/dbus_service.py`: `L696-815` (`_execute_agent_tool`), `L1029-1102` (`GetA11ySnapshot`, `InvokeA11yAction`, `ListA11yWindows`, `CaptureWindowPng`)
  - `shell-extension/src/compositorDbus.ts`: `L800-820` (`setWindowReadable`), `L911-935` (`ListWindows`), `L942-978` (`CaptureWindowAsync`)
  - `patches/mutter/overlay/src/ai/meta-ai-seat-manager.c`: `L1007-1015` (`meta_ai_seat_manager_capture_window_memfd`)
- **問題の詳細**:
  1. **`window.read` 未呼び出しによるパスワード管理アプリ等の漏洩**:
     - `PolicyEngine.evaluate("window.read", ...)` は単体テスト（`daemon/tests/test_policy.py`）からしか呼ばれていません。
     - `ai_read_scope = "all_windows"` を有効にした場合、`Compositor.ListWindows()` は `isProtectedApp`（`muta-settings`）のみを除外し、`windows.app_read_rules` で `deny` されているパスワード管理アプリ（`*keepass*`, `*1password*`, `*bitwarden*`, `org.gnome.Seahorse*`）を AI に返します。
     - さらに `CaptureWindowAsync` / `CaptureWindowPng` / `GetA11ySnapshot` / `setWindowReadable` のいずれも `app_read_rules`（`_deniedReadPatterns`）を検査しないため、パスワード管理アプリの画面キャプチャと AT-SPI2 ツリー取得が可能です。`CaptureWindowAsync` と C 側 `capture_window_memfd` は `read_scope_all == TRUE` 時に `muta-settings` 自体の保護判定すら行っていません。
     - また `Daemon.ListA11yWindows`（`dbus_service.py:1091`）は、`muta-settings` や閲覧未許可の `OWNER_USER` ウィンドウを含む全デスクトップの AT-SPI2 ウィンドウ一覧を無フィルタで返します（Layer 2 未接続時の `dbus_bridge.list_windows()` フォールバックからも呼ばれます）。
  2. **`gui.input` 未呼び出しによる `strict` プロファイル・アプリ別入力拒否・危険ショートカットの形骸化**:
     - `PolicyEngine.evaluate("gui.input", ...)` も本番コードから一度も呼ばれていません。
     - そのため `strict` プロファイルの `gui.default_input = "ask"`、設定画面の「アプリ別 GUI 入力ルール（`gui.app_input_rules`）」、および `desktop_key_event` / `desktop_batch_actions` における `gui.sensitive_shortcuts`（`<Ctrl>q`, `<Alt>F4`, `<Ctrl><Alt>Delete`, `<Super>l`）が一切機能していません。
  3. **`desktop_global_shortcut` のアクション名不一致バグ**:
     - `server.py:750` と `dbus_service.py:804` は `evaluate("gui.shortcut", {"shortcut": "ctrl+q"})` を呼んでいますが、`PolicyEngine.evaluate` には `"gui.shortcut"` という分岐が存在しません。結果として常に未知アクションの `"fallback"`（`decision = "ask"`）が返り、`strict`（`sensitive_shortcut_decision = "deny"`）でも拒否されず、逆に `Super` 単体などの安全なショートカットでも毎回承認ダイアログが出ます。
  4. **GUI 入力・ファイル選択の監査ログ欠落**:
     - 設計仕様書 §5.3 では「GUI 入力・専用コンソール実行・ファイル選択・承認結果をすべてシステムデーモン側で記録する」と定められていますが、現在 GUI 入力および `FileChooser` 選択結果は `AuditLogger` に一切記録されていません。
- **修正方針**:
  1. **閲覧制御の一元強制**: Layer 1 C (`capture_window_memfd`, `set_window_owner`, `set_window_readable`) で `is_protected_settings_window` を無条件拒否し、Layer 2 (`ListWindows`, `CaptureWindowAsync`, `setWindowReadable`) で `_isBoostExcludedApp(w.appId)`（`isProtectedApp` + `_deniedReadPatterns`）を常に拒否、さらに Layer 3 (`GetA11ySnapshot`, `CaptureWindowPng`, `_execute_agent_tool`) でも `self.policy.evaluate("window.read", ...)` を必ず実行し `ListA11yWindows` にも同フィルタを適用する。
  2. **入力制御と監査の一元強制**: GUI 入力（MCP サーバーおよび `GeminiApiDriver` の `_execute_agent_tool`）で `PolicyEngine.evaluate("gui.input", ...)`（`"ask"` 時は承認要求）と `AuditLogger.log("gui", ...)` を通す。キー配列から `<Ctrl>q` 形式への正規化ヘルパーを共通化し、`"gui.shortcut"` の誤記を `"gui.input"`（または正式な `"gui.shortcut"` 分岐追加）に統一する。

---

<a id="sec-03"></a>
### SEC-03 [Critical] `$HOME` 書込マウント時のセッション永続化ファイル書換によるサンドボックス脱出とマスク漏れ

- **該当箇所**:
  - `daemon/src/muta_daemon/policy.py`: `L72-80` (`_default_sensitive_home_dirs`)
  - `daemon/src/muta_daemon/console.py`: `L173-182` (`build_bwrap_argv`)
  - `daemon/src/muta_daemon/sandbox_app.py`: `L1018-1027` (`build_sandbox_gui_bwrap_argv`)
  - `daemon/src/muta_daemon/file_chooser_portal.py`: `L266-296` (`build_restricted_picker_bwrap_argv`)
- **問題の詳細**:
  - 新規に開いた端末や Nautilus の初期ディレクトリは通常 `$HOME` であり、隔離譲渡（既定 `rw`）や Boost `home_plus_policy` により `$HOME` が `rw` でバインドマウント（かつ `console_exec` へ自動同期）されるケースが頻繁に発生します。
  - しかし現在の `_default_sensitive_home_dirs` は `[".ssh", ".gnupg", ".aws", ".local/share/keyrings", ".config/muta", ".gemini"]` の 6 件のみで、かつ以下の欠陥があります。
    1. **即時ホスト脱出ベクタ**: `~/.local/share/dbus-1/services/`（Muta 自身が登録する `org.freedesktop.impl.portal.desktop.muta.service` を含む）、`~/.config/systemd/user/`（`muta-daemon.service` 等）、`~/.bashrc` / `~/.profile` / `~/.zshrc`、`~/.config/autostart/`、`~/.local/share/gnome-shell/extensions/` がすべて書込可能なまま露出しており、これらを書き換えることで `bwrap` 外のホスト上で任意のコマンドを自動実行させられます。
    2. **その他認証情報の露出**: `~/.claude`, `~/.codex`, `~/.config/gcloud`, `~/.kube`, `~/.docker`, `~/.git-credentials`, `~/.netrc`, `~/.npmrc`, `~/.pypirc`, ブラウザプロファイル（`~/.mozilla`, `~/.config/google-chrome`, `~/.config/chromium`）、パスワード管理アプリのデータ（`~/.config/Bitwarden`, `~/.config/keepassxc` 等）がマスクされていません。
    3. **未作成パスのマスクスキップ**: `if not sp.exists(): continue` としているため、ホストにまだ `~/.ssh` 等が存在しない場合はマスクされず、サンドボックス内から `~/.ssh/authorized_keys` や `~/.bashrc` を新規作成できます。
    4. **`file_chooser_portal.py` のマスク条件・ソート順バグ**: `file_chooser_portal.py:278` は `if p_str == home:` の文字列一致のみ判定しているため、親ディレクトリ（`/home` や `/`）が許可された場合に `home_mounted` が `False` のままとなり機密ディレクトリが一切マスクされません。また `L266` のソートキーに `_MODE_SORT_ORDER` がないため、同一パスに `deny` と `rw` がある場合に `rw` が後からマウントされて `deny` を上書きし得ます。
- **修正方針**:
  1. 実行制御・自動起動に関わるパス（`.bashrc`, `.bash_profile`, `.profile`, `.zshrc`, `.zprofile`, `.config/systemd`, `.local/share/dbus-1`, `.config/autostart`, `.local/share/gnome-shell`, `.local/bin`, `.config/xdg-desktop-portal`）および主要クレデンシャル（`.claude`, `.codex`, `.config/gcloud`, `.kube`, `.docker`, `.netrc`, `.git-credentials` 等）を保護対象に追加し、少なくともサンドボックスからは書込不可（`--ro-bind` または `--tmpfs` / `/dev/null`）にする。
  2. ホスト上に未作成の保護ディレクトリであっても、`bwrap` の `--tmpfs <path>`（または `--ro-bind /dev/null <file>` に先立つ空作成／親保護）でマウントポイントを確立するか、そもそも `$HOME` 直下全体の `rw` マウントを非推奨とし、`$HOME` 指定時は `tmpfs` の `$HOME` 上に可視サブディレクトリ（`Desktop`, `Documents`, `Downloads`, `Projects` 等）のみを個別マウントするホワイトリスト構造へ変更する。
  3. `file_chooser_portal.py` のマウント構築ロジックを `console.py` / `sandbox_app.py` と共通関数に統一し、`home_path.relative_to(p)` 判定と `_MODE_SORT_ORDER` を確実に適用する。

---

<a id="sec-04"></a>
### SEC-04 [Critical] `console_interactive`（`ConsoleSendInput`）によるコマンドポリシー・監査ログの完全バイパスと正規表現ルールの抜け道

- **該当箇所**:
  - `daemon/src/muta_daemon/console.py`: `L1013-1015` (`ConsoleManager.send_input`)
  - `daemon/src/muta_daemon/dbus_service.py`: `L1111-1113` (`ConsoleSendInput`)
  - `mcp-server/src/muta_mcp/server.py`: `L617-629` (`console_interactive`)
  - `daemon/src/muta_daemon/policy.py`: `L168-173`, `L765-779` (`_eval_console_exec`)
- **問題の詳細**:
  1. `console_exec` は `self.policy.evaluate("console.exec", {"command": command})` による許可／承認／拒否判定と未許可パスの検出、および `AuditLogger` 記録を通りますが、`console_interactive(session_id="default", input="...\n")`（`ConsoleSendInput`）はそれらを**一切通さず**、`get_or_create()` で起動した bash の PTY へ任意の文字列＋改行を直接送信します。これにより、`strict` プロファイル（全コマンド要承認）や `deny` コマンドルール、監査ログを完全に無効化できます。
  2. さらに `policy.py` の既定コマンド正規表現自体にも基本的なバイパスがあります。
     - `r"(^|[;&|]\s*)sudo\b"`: `re.MULTILINE` が未指定のため `"true\nsudo ..."`（改行区切り）で回避されるほか、`$(sudo ...)`, `/usr/bin/sudo`, `\sudo`, `env sudo`, `pkexec` で回避可能。
     - `r"rm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+/(?:\s|$)"`: `rm -fr /`（`f` が `r` より先）、`rm -r -f /`、`rm --recursive --force /`、`rm -rf /*` で回避可能。
- **修正方針**:
  1. `ConsoleSendInput`（`console_interactive` の書込）にも `PolicyEngine` の判定（少なくとも `default_command == "ask"` / `"deny"` 時の承認・拒否、および入力内容の `command_rules` 検査）と `AuditLogger` 記録を強制する。既存の実行中プロセスへの標準入力送信に限定する場合は、`exec` 実行中でない待機シェルへの生コマンド注入をブロックする。
  2. 正規表現は文字列レベルでの完全なシェル解析には限界があることを前提に、`bwrap` 側で `sudo` / `pkexec` / `su` バイナリを `/dev/null` マスク（`--unshare-user` や `PR_SET_NO_NEW_PRIVS` と併用）してカーネル／マウント層で特権昇格を不能にした上で、正規表現にも `re.MULTILINE`、`-fr` / 分割フラグ / `/*` 対応を追加する。

---

<a id="sec-05"></a>
### SEC-05 [High] `GetClipboard` / `SetClipboard` が `seat0`（人間側）クリップボードを直接読み書きする

- **該当箇所**:
  - `shell-extension/src/compositorDbus.ts`: `L1272-1325` (`GetClipboardAsync`, `SetClipboard`)
  - `patches/mutter/overlay/src/ai/meta-ai-seat-manager.c`: `L927-975`
  - `mutter/src/wayland/meta-wayland-data-device.c`: `L1296-1325`
- **問題の詳細**:
  - 設計仕様書 §3.3 および §7.1 では「`seat0` と `seat1` でクリップボードを分離し、AI が人間のクリップボードを読み書き・上書きしない」と定義されています。
  - しかし `compositorDbus.ts` の `GetClipboardAsync` は真っ先に `St.Clipboard.get_default()`（**人間の `seat0` グローバルクリップボード**）を読み取って返しており、`SetClipboard` も `St.Clipboard.get_default()` を永続的に上書きしています。
  - デフォルトの `balanced` プロファイルでは `gui.clipboard_read = "allow"` のため、人間がパスワード管理アプリ（`OWNER_USER`）からコピーしたパスワードや API キーを、AI が `desktop_clipboard(action="get")` でそのまま読み取れます。
  - なお、`CommitText` の非対応アプリ向けペーストフォールバック（`_commitTextViaClipboardPaste`）は直前の `St.Clipboard` を退避・復元していますが、`GetClipboard` / `SetClipboard` にはその分離がありません。また `desktop_clipboard` で `decision == "ask"`（`strict` プロファイル）となった際、承認ダイアログを出さずに即エラー終了しています（`server.py:600`）。
- **修正方針**:
  1. `GetClipboard` / `SetClipboard` は `MetaAiSeatManager` 内の `seat1` 専用クリップボードバッファ（`mgr.get_clipboard` / `mgr.set_clipboard`）のみを読み書きし、`St.Clipboard.get_default()`（`seat0`）には一切触れないようにする（`seat1` からアプリへペーストさせる場合のみ、対象ウィンドウが `OWNER_AI` / `OWNER_SHARED` であることを検証した上で一時退避・復元付き転送、または `seat1` 独自の `MetaSelectionSourceMemory` 経由でオファーを送る）。
  2. もし人間と AI 間の明示的クリップボード受け渡し機能を残す場合は、`balanced` でも `gui.clipboard_read = "ask"` をデフォルトにし、`"ask"` 時はサイドバー承認ダイアログを表示する。

---

<a id="sec-06"></a>
### SEC-06 [High] Boost `desktop_capture_screen` における保護ウィンドウ黒塗り秘匿の漏れ

- **該当箇所**:
  - `shell-extension/src/compositorDbus.ts`: `L462-475` (`getManagedWindows`), `L1388-1453` (`CaptureScreenAsync`)
  - `mcp-server/src/muta_mcp/server.py`: `L667-691` (`_redact_protected_rects_png`), `L706-717` (`desktop_capture_screen`)
- **問題の詳細**:
  1. **HiDPI / スケーリング時の黒塗り座標ズレ**: `CaptureScreenAsync` が返す `protectedRects` は論理ステージ座標（`get_frame_rect()` と `mon.x, mon.y`）ですが、`Shell.Screenshot` が生成する PNG は物理フレームバッファ解像度（論理サイズ × スケール倍率）です。`_redact_protected_rects_png` はスケール変換を行わずにピクセル座標として黒塗りするため、150% や 200% の HiDPI 環境では `muta-settings` やパスワード管理アプリの左上の一部しか塗られず、残りの画面内容が平文で AI に渡ります。また `monitorIndex = -1`（全モニタ撮影）時に負の座標やオフセット配置モニタがあると原点 `(0, 0)` 仮定も崩れます。
  2. **保護アプリのダイアログ・ポップアップ・システム認証画面の秘匿漏れ**: `getManagedWindows(true)` は `DIALOG` / `MODAL_DIALOG` / `POPUP_MENU` を含める条件として `owner !== 'OWNER_USER'` を要求しており、`is_skip_taskbar()` な `NORMAL` ウィンドウも除外します。保護対象アプリ（`muta-settings` や KeePassXC / Bitwarden 等）は常に `OWNER_USER` であるため、それらが開いたモーダルダイアログ・コンテキストメニュー・マスターパスワード入力ダイアログ、および GNOME Shell 自身のシステムモーダル（Polkit / Keyring 認証プロンプト `Main.modalCount > 0`）が一切黒塗りされません。
  3. **D-Bus 層での未秘匿画像露出**: 黒塗りが Layer 4（`muta-mcp`）側でしか行われていないため、Session D-Bus の `Compositor.CaptureScreen` を呼ぶ任意のクライアントは黒塗り前の生 PNG を取得できます。
- **修正方針**:
  1. 黒塗り処理を Layer 4 ではなく **Layer 2（または Layer 1 C）で D-Bus 返却前に完了**させる（または Cairo / Cogl 上で直接マスク描画してから PNG エンコードし、画像の実ピクセル幅 `img_w / stage_or_mon_logical_w` のスケール比を正確に掛ける）。
  2. `protectedRects` 収集時は `getManagedWindows` のフィルタを使わず、`global.get_window_actors()` の全マップ済みアクターを走査し、自身または `get_transient_for()` 祖先に `_isBoostExcludedApp`（保護設定画面・パスワード管理・`gcr-prompter`・Polkit エージェント等）を持つ全ウィンドウ（ポップアップ・ダイアログ・`override_redirect` 含む）の `get_buffer_rect()` をマスク対象に含める。さらに `Main.modalCount > 0`（GNOME Shell システム認証モーダル表示中）は画面全体キャプチャ自体を `ERR_PERMISSION_DENIED` で拒否する。

---

<a id="sec-07"></a>
### SEC-07 [High] Wayland 環境における `FileChooser` ポータル所有権判定（`ResolvePortalOwner`）の誤判定・回避

- **該当箇所**:
  - `shell-extension/src/compositorDbus.ts`: `L1342-1386` (`ResolvePortalOwner`)
  - `daemon/src/muta_daemon/file_chooser_portal.py`: `L758-779` (`_resolve_owner`), `L895-918` (`_on_method_call`)
- **問題の詳細**:
  - Wayland 上のアプリが `xdg-desktop-portal` の `FileChooser` を呼ぶ際、`parent_window` は `wayland:<exported_handle>` 形式（または未エクスポート時は空文字 `""`）になり、非 Flatpak / `bwrap` プロセスの `app_id` は空文字 `""` になります。
  - しかし `ResolvePortalOwner` は `x11:<xid>` しか解析しておらず、`app_id` が空または同一アプリの複数ウィンドウ（`OWNER_USER` と `OWNER_AI`）が開いている状況で、AT-SPI2 アクション経由（`_lastSeat1ActionMs` が更新されない）またはクリックから 3 秒以上経過後にダイアログが開かれると、`global.display.get_focus_window()`（人間が現在フォーカスしている `OWNER_USER` ウィンドウ）の所有権へフォールバックして `'OWNER_USER'` を返します。
  - その結果、`AI` / `Shared` ウィンドウからの要求であるにもかかわらず制限なしのホスト GNOME/GTK ファイルピッカーへプロキシされ、非許可ディレクトリが露出します（さらに人間側フォーカスへダイアログがポップアップすれば誤操作の危険もあります）。
- **修正方針**:
  1. `sandbox_app.py` の GUI `bwrap` ではホストのポータルへ到達しない隔離構成が基本である一方、ホスト上で動く `OWNER_AI` / `OWNER_SHARED` アプリ（ブラウザ等）からのポータル呼び出しに対しては、Mutter 側で `zxdg_exporter_v2` / `xdg_foreign` ハンドルと `MetaWindow` の対応を解決して `wayland:<handle>` から正確に `window_id` を特定する。
  2. `parent_window` も `app_id` も特定できない曖昧な要求において、現在 `OWNER_AI` または非一時停止の `OWNER_SHARED` ウィンドウが 1 つでも存在する場合は安全側（フェイルクローズ）に倒して制限付きピッカーを適用し、`appId` に複数ウィンドウが一致する場合もいずれかが `OWNER_AI` / `OWNER_SHARED` なら制限付きピッカー＋ `filter_uris_for_owner` を強制する。

---

<a id="sec-08"></a>
### SEC-08 [High] `Super+Shift+A` による高権限アプリ隔離バイパスと、Boost ライブ切替時のパスワード管理アプリ共有化

- **該当箇所**:
  - `shell-extension/src/compositorDbus.ts`: `L895-907` (`cycleFocusedWindowOwner`)
  - `shell-extension/src/extension.ts`: `L203-205`
  - `shell-extension/src/sidebar.ts`: `L864-872` (`_renderBoostBanner`)
- **問題の詳細**:
  1. **`Super+Shift+A`（`cycleFocusedWindowOwner`）の隔離バイパス**: サイドバー UI やタイトルバーメニューからの譲渡は `sidebar.requestWindowOwnerChange()` を経由して高権限アプリ（Nautilus・端末）を検出し `bwrap` 隔離ウィンドウへ差し替えますが、`Super+Shift+A` は `compositor.setWindowOwner()` を直接呼んでいます。そのため、ホストの端末や Nautilus にフォーカスした状態で `Super+Shift+A` を押すと、警告も `bwrap` 隔離も一切行われずホスト全権限の端末が直接 `OWNER_AI` になります。加えて、`OWNER_AI` になった瞬間に Layer 1 が `seat0` フォーカスを外すため、もう一度 `Super+Shift+A` を押しても元のウィンドウは `focus_window` ではなくなっており、`OWNER_SHARED` や `OWNER_USER` に戻すこともできません。
  2. **Boost サンドボックスモードのライブ切替バグ**: Boost 有効中にサイドバーバナーから `unrestricted` へ切り替えた際（`sidebar.ts:865`）、`!this._compositor.isProtectedApp(w.appId)` のみを判定して全 `OWNER_USER` ウィンドウを `OWNER_SHARED` に変更しており、`compositorDbus.ts:691` にある `_isBoostExcludedApp`（`app_read_rules` で `deny` されたパスワード管理アプリ等の除外）が抜けています。
- **修正方針**:
  1. `cycleFocusedWindowOwner` は `sidebar.requestWindowOwnerChange()` を経由させ、高権限アプリのハンドオーバー保護を必ず通す。また `focus_window` が `null` の場合はポインタ直下のウィンドウ（または直近に `Super+Shift+A` で遷移させたウィンドウ）を対象にすることで `AI -> SHARED -> USER` のサイクルを成立させる。
  2. `sidebar.ts:865` の判定を `!this._compositor.isBoostExcludedWindow(w)`（`_isBoostExcludedApp(w.appId)` の公開メソッド）に統一する。

---

<a id="sec-09"></a>
### SEC-09 [High] 単一プロセス複数ウィンドウアプリにおける AT-SPI2 ウィンドウ照合の誤爆

- **該当箇所**:
  - `daemon/src/muta_daemon/a11y.py`: `L424-478` (`_find_window_accessible`)
- **問題の詳細**:
  - `_find_window_accessible` は AT-SPI2 デスクトップ上の全ウィンドウを走査し、`pid` 一致（+10）、`title` 完全／部分一致（+8 / +4）、`app_id` 末尾一致（+3）のスコアが最大の最初のウィンドウを選択します。
  - Chrome / Firefox / VS Code / GNOME Text Editor 等の単一プロセスアプリでは、**人間の非公開 `OWNER_USER` ウィンドウと AI の `OWNER_AI` ウィンドウが同一 `pid`・同一 `app_id` を共有**します。両ウィンドウが同じタイトル（例: 新規タブや無題ドキュメント）である場合や、AI 操作でページ遷移した直後にタイトルが変わった場合、`j = 0` 側にある `OWNER_USER` ウィンドウが同点先着で選ばれ、`OWNER_USER` ウィンドウの DOM/UI ツリー漏洩および `InvokeA11yAction`（クリックや `set_value`）の誤発火が発生します。また `pid` も `title` も一致しない場合でも `app_id` 末尾一致（スコア 3 > 0）だけで別プロセスの同種アプリウィンドウにマッチしてしまいます。
- **修正方針**:
  1. `Compositor.ListWindows` が持つ対象ウィンドウの `geometry` `(x, y, width, height)` も `get_snapshot` に渡し、AT-SPI2 フレームのサイズ `(width, height)`（XWayland ではスクリーン座標 `(x, y)` も）との一致をスコアリング・必須検証に含める。
  2. `pid` が指定されているにもかかわらず `app_pid != pid` かつ `pid` の子孫でもないフレームは原則除外し（`app_id` のみの一致で選択しない）、さらに `Compositor` から全 `OWNER_USER`（非 readable）ウィンドウのタイトル・ジオメトリ一覧を参照して非許可ウィンドウと衝突する場合は Vision フォールバック（空スナップショット）へ安全に倒す。

---

<a id="sec-10"></a>
### SEC-10 [High] Session D-Bus サービスの呼び出し元検証欠如と、`console.py` の環境変数・抽象ソケット露出

- **該当箇所**:
  - `daemon/src/muta_daemon/dbus_service.py`: `L926-995` (`_handle_method_call`, `_dispatch`)
  - `shell-extension/src/compositorDbus.ts`: `L307-318`, `L1622-1645`
  - `daemon/src/muta_daemon/console.py`: `L135-138`, `L196-206`, `L293-305`
- **問題の詳細**:
  1. **Session D-Bus 上の管理 API 無認証公開**:
     - `org.muta.AiDesktop.Daemon` の `UpdatePolicy`, `SetPolicyProfile`, `SetAllowedDirs`, `ResolveApproval`, `SetBoostState`, `SetGeminiApiKey`, `OpenSettings` 等は呼び出し元 `sender` を一切検証していません。
     - そのため、Session D-Bus に接続可能な任意のプロセス（MCP クライアント、SEC-01 の CLI エージェント、あるいは後述の抽象ソケット経由のプロセス）が `dbus-send` / `gdbus` で `UpdatePolicy` を呼んで全制限を解除したり、`ResolveApproval` を呼んで自分が出した承認リクエストを自動承認したりできます。
     - 同様に `Compositor` の `ShowApprovalRequest` / `PostChatMessage` も任意の送信元から偽の承認カードやチャットメッセージを挿入でき、`CaptureScreen` は未黒塗り PNG を返します。
  2. **`console.py` の環境変数漏洩と抽象 UNIX ソケット到達性**:
     - `sandbox_app.py` は `DBUS_SESSION_BUS_ADDRESS` や `DISPLAY` を `--unsetenv` していますが、`console.py` の `build_bwrap_argv` は `LD_PRELOAD` / `LD_LIBRARY_PATH` / `GI_TYPELIB_PATH` の 3 つしか `--unsetenv` しておらず、`--clearenv` も指定していません。そのためデーモン環境にある `GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `DBUS_SESSION_BUS_ADDRESS`, `SSH_AUTH_SOCK` 等の環境変数がすべて `console_exec` 内のシェルから `env` で参照できます。
     - さらに `--share-net`（既定）ではネットワーク名前空間がホストと共有されるため、Linux の**抽象 UNIX ドメインソケット**（`scripts/run-devkit.sh` 等の `dbus-run-session` が使う `unix:abstract=/tmp/dbus-...` や、Mutter XWayland が `SI:localuser:$USER` 付きで開く `@/tmp/.X11-unix/X*`）は `--tmpfs /tmp` / `--tmpfs /run` を貫通して `bwrap` 内から直接接続可能です。
- **修正方針**:
  1. `Daemon` の管理・承認解決メソッド（`UpdatePolicy`, `SetPolicyProfile`, `SetAllowedDirs`, `ResolveApproval`, `SetBoostState`, `SetGeminiApiKey`）は、送信元 `sender` の D-Bus オーナーが `org.gnome.Shell`（または `org.muta.AiDesktop.Compositor` のユニーク名）もしくは `org.muta.AiDesktop.Settings`（`/proc/<pid>/cmdline` / `GetConnectionUnixProcessID` 検証）であることを確認し、AI／MCP 側プロセスからの呼び出しを `ERR_PERMISSION_DENIED` で拒否する。
  2. `console.py` の `build_bwrap_argv` に `--clearenv` を追加し、`PATH`, `HOME`, `USER`, `LANG`, `LC_*`, `TERM`, `TZ`, `MUTA_*` 等の安全な環境変数のみをホワイトリストで `--setenv` する。

---

<a id="sec-11"></a>
### SEC-11 [Medium] `console.network = "ask"`（`strict` プロファイル既定値）が確認なしで常時ネットワーク許可になる

- **該当箇所**:
  - `daemon/src/muta_daemon/policy.py`: `L224` (`PolicyConfig.for_profile("strict")`)
  - `daemon/src/muta_daemon/console.py`: `L135-138`
  - `daemon/src/muta_daemon/sandbox_app.py`: `L971-974`
  - `daemon/src/muta_daemon/settings_app.py`: `L739-747`
- **問題の詳細**:
  - `strict` プロファイルおよび `muta-settings` のネットワーク設定では `"allow"` / `"ask"` / `"deny"` の 3 値を選択でき、`strict` の既定値は `network = "ask"` です。
  - しかし `console.py` と `sandbox_app.py` の実装は `if policy.console.network == "deny": args.append("--unshare-net") else: args.append("--share-net")` となっており、`"ask"` の場合にユーザーへ確認することなく無条件で `--share-net`（ネットワーク常時許可）として起動します。
- **修正方針**:
  - `network == "ask"` の場合はデフォルトを `--unshare-net`（遮断）で起動した上で、セッション起動時またはネットワーク利用要求時にサイドバー承認カードでネットワーク有効化を確認して再構成するか、名前空間制約上コマンド単位の確認を行わない仕様とするなら UI・スキーマを `"allow"` / `"deny"` の 2 値（`strict` 既定値は `"deny"`）に改める。

---

<a id="sec-12"></a>
### SEC-12 [Medium] `/opt/muta` の所有権、`/tmp` 固定パス利用、および機密ファイルのパーミッション不備

- **該当箇所**:
  - `scripts/setup-dev.sh`: `L50-58`
  - `scripts/install-session.sh`: `L145-158`
  - `scripts/run-devkit.sh`: `L47-105`
  - `daemon/src/muta_daemon/dbus_service.py`: `L1258-1260` (`SetGeminiApiKey`)
  - `daemon/src/muta_daemon/audit.py`: `L45-48`
  - `daemon/src/muta_daemon/chat_store.py`: `L137-139`
  - `daemon/src/muta_daemon/policy.py`: `L705-709`
- **問題の詳細**:
  1. **`/opt/muta` の非 root 所有権と `LD_LIBRARY_PATH` 継承**: `setup-dev.sh` が `sudo chown -R "$USER:$USER" /opt/muta` を実行する一方、`install-session.sh --system` は全ユーザー共通の GDM セッション `/usr/share/wayland-sessions/muta.desktop` から `/opt/muta/bin/muta-gnome-shell` を起動します。そのため `sudo` 権限を持たない一般ユーザー権限プロセスからコンポジタバイナリや `libmuta-gir-redirect.so` を書き換え可能であり、マルチユーザー環境では他ユーザーへの権限昇格になります。また `muta-gir-redirect.c` は `LD_PRELOAD` のみを除去しており、`LD_LIBRARY_PATH` と `GI_TYPELIB_PATH` が GNOME Shell から起動される全子アプリへ継承されます。
  2. **`/tmp/muta-devkit-config` の固定パス**: `run-devkit.sh` が誰でも書き込み可能な `/tmp` 直下に固定名ディレクトリを作成し、`DBUS_SESSION_BUS_ADDRESS` を `dbus.env` へ標準 umask で書き出しています（シンボリックリンク攻撃およびローカル他ユーザーへのセッションバスアドレス露出）。
  3. **API キー・監査ログ・チャット履歴のファイル権限**:
     - `SetGeminiApiKey` は `key_file.write_text(...)` の後に `os.chmod(key_file, 0o600)` を実行しており、作成から `chmod` までの間 umask（通常 `0644`）で平文露出する TOCTOU 競合があります。
     - `~/.local/state/muta/audit.jsonl`（実行コマンド履歴）、`chats.json`（全会話履歴）、`~/.config/muta/policy.toml` が明示的な `0700` / `0600` 権限なしで作成されています。
- **修正方針**:
  1. 実運用 GDM セッション導入時（`install-session.sh --system`）は `/opt/muta` 配下の所有権を `root:root`（`0755`）に固定する（ビルド時の `meson install` のみ `sudo` を使うかステージング経由にする）。また `muta-gnome-shell` では `LD_LIBRARY_PATH` ではなくカスタム `gnome-shell` ラッパー／RPATH または起動直後の環境変数クリーンアップを検討する。
  2. `run-devkit.sh` の一時設定先は `${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/muta-devkit-config`（`0700`）または `mktemp -d` に変更する。
  3. `gemini_api_key`, `audit.jsonl`, `chats.json`, `policy.toml` は親ディレクトリを `mode=0o700` で作成し、ファイル作成時に `os.open(..., os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)`（追記時は `os.O_APPEND` + `0o600`）で最初から `0600` 権限を付与する。

---

## 2. 機能上の問題（要修正点）

---

<a id="func-01"></a>
### FUNC-01 [Critical] Layer 1 Mutter C: `ai_focus_window` のダングリングポインタによる Use-After-Free クラッシュ

- **該当箇所**:
  - `patches/mutter/overlay/src/ai/meta-ai-seat-manager.c`: `L44`, `L201-205`, `L232-246`, `L963-966`
- **問題の詳細**:
  - `MetaAiSeatManager` 構造体の `MetaWindow *ai_focus_window` は生ポインタで保持されていますが、対象ウィンドウが閉じられて破棄（`unmanaging` / `finalize`）された際に `self->ai_focus_window` を `NULL` にクリアする処理（`g_object_add_weak_pointer` や `unmanaged` シグナル切断、または `meta_window_unmanage` フック）がどこにも存在しません。
  - **再現手順**:
    1. ウィンドウ A を `OWNER_AI` に設定する（または AI 入力を送る）→ `self->ai_focus_window = A` になる。
    2. ウィンドウ A を閉じる（アプリ終了、隔離ウィンドウ回収時の `sbWin.delete()`、Boost の `ManageWindow("close")` 等）→ `A` が解放され `self->ai_focus_window` がダングリングポインタになる。
    3. 別のウィンドウ B に AI 操作を行う、所有権を変更する、`KILL` を押す、または `sync_clipboard_to_window(manager, 0)` を呼ぶ → `set_ai_focus_window` 内の `meta_window_set_ai_focus_internal(self->ai_focus_window, FALSE)` が解放済みメモリ上の `META_IS_WINDOW` を参照し、**`gnome-shell` が SIGSEGV でクラッシュして Wayland セッション全体が強制終了**します。
- **修正方針**:
  - `set_ai_focus_window` で `g_object_add_weak_pointer(G_OBJECT(self->ai_focus_window), (gpointer *)&self->ai_focus_window)` / `g_object_remove_weak_pointer` を必ず対で管理するとともに、`window.c` の `meta_window_unmanage()` 冒頭でも `ai_seat_manager` にウィンドウ破棄を通知してフォーカスおよび `ai_seat` サーフェス参照をクリーンアップする。

---

<a id="func-02"></a>
### FUNC-02 [High] Layer 1 Mutter C: `meta_ai_seat_manager_on_window_created` フックの呼び出し漏れ

- **該当箇所**:
  - `patches/mutter/overlay/src/ai/meta-ai-seat-manager.c`: `L1547-1586`
  - `patches/mutter/overlay/src/ai/meta-ai-seat-manager-private.h`: `L35-36`
  - `patches/mutter/0001-muta-core-hooks.patch`
- **問題の詳細**:
  - `meta_ai_seat_manager_on_window_created()` は実装・ヘッダ宣言されているにもかかわらず、`mutter/src/` 内のどこからも呼び出されていません（`MetaDisplay::window-created` シグナル接続も存在しません）。
  - **影響**:
    1. XWayland ウィンドウ群が `OWNER_AI` または `OWNER_SHARED`（`manager->xwayland_owner != META_AI_OWNER_USER`）の状態で新しい X11 ウィンドウ（ダイアログや別ウィンドウ）が開かれた際、その新規ウィンドウだけが `META_AI_OWNER_USER` のまま取り残され、設計仕様書 §2.5 の XWayland 一括所有権グループの整合性が崩れます。
    2. 同関数内に実装されている C 側の `inherit_mode >= 2`（`all_ai_spawned` 時の同一 PID 直近 3 秒 `seat1` 操作による子ウィンドウ自動帰属ヒューリスティック、設計仕様書 §2.4）が一切実行されないデッドコードになっています（Layer 2 側の `matchWindowPid` は親子プロセス関係のみを見るため、ブラウザ等の単一プロセス新規ウィンドウに効きません）。
- **修正方針**:
  - `meta_ai_seat_manager_new()` 内で `display` の `"window-created"` シグナルに `g_signal_connect_object` で接続するか、`src/core/display.c` の `meta_display_notify_window_created()` から `meta_ai_seat_manager_on_window_created()` を呼び出す（後処理時は `patches/mutter/0001-muta-core-hooks.patch` を再エクスポートする）。

---

<a id="func-03"></a>
### FUNC-03 [High] Layer 1 Mutter C: `meta_ai_wayland_seat_free` における Wayland リソース・タブレットシート解放不備

- **該当箇所**:
  - `patches/mutter/overlay/src/ai/meta-ai-wayland-seat.c`: `L131-148` (`bind_ai_seat`), `L371-373`, `L398-423` (`meta_ai_wayland_seat_free`)
- **問題の詳細**:
  1. クライアントが `seat1` の `wl_seat` グローバルをバインドすると、生成された `wl_resource` が `ai_seat->base.base_resource_list` に連結され、デストラクタ `unbind_resource` と `user_data = &ai_seat->base` が設定されます。しかし `meta_ai_wayland_seat_free` で呼んでいる `wl_global_destroy()` はグローバル公開を止めるだけで既存のバインド済み `wl_resource` を破棄しません。直後に `g_free(ai_seat)` されるため、コンポジタ終了時のクライアント破棄（`wl_display_destroy_clients`）やクライアントからの要求時に解放済みの `ai_seat` メモリへアクセス（Use-After-Free）します。
  2. `meta_wayland_tablet_manager_ensure_seat(compositor->tablet_manager, seat)` で `tablet_manager->seats` ハッシュテーブルに登録された `&ai_seat->base` ポインタが、`meta_ai_wayland_seat_free` 時に解除されないまま残ります。
- **修正方針**:
  - `meta_ai_wayland_seat_free` 内で `ai_seat->base.base_resource_list` を `wl_resource_for_each_safe` で走査し、リンクを外すか `wl_resource_set_user_data(res, NULL)` + `wl_resource_set_destructor(res, NULL)` で安全に無害化する（併せて `data_device` / `primary_data_device` の選択ソースも解除する）。また `seat1` ではタブレット機能を提供していないため、`meta_wayland_tablet_manager_ensure_seat` の呼び出し自体を削除（または `tablet_manager` からの登録解除を追加）する。

---

<a id="func-04"></a>
### FUNC-04 [High] HiDPI / 分数スケーリング環境におけるキャプチャ画像と各種座標系の不一致

- **該当箇所**:
  - `patches/mutter/overlay/src/ai/meta-ai-seat-manager.c`: `L694-715` (`inject_pointer_move`), `L1024-1210` (`capture_window_memfd`)
  - `daemon/src/muta_daemon/capture.py`: `L86-105` (`apply_som_overlay`)
  - `mcp-server/src/muta_mcp/server.py`: `L328-344` (`desktop_zoom_region`), `L402-437` (`desktop_pointer_action`)
- **問題の詳細**:
  - Mutter 50 の `meta_window_actor_get_image(actor, clip)`（`mutter/src/compositor/meta-window-actor.c:1645`）は、論理座標の `clip` に対して `clutter_actor_get_resource_scale(actor)` を掛けた**物理ピクセル解像度**の `cairo_surface_t` を返します（例: 論理 `800×600` のウィンドウは 200% HiDPI 環境で `1600×1200` ピクセルの画像になる）。
  - これに対し、以下の 3 箇所すべてで `resource_scale == 1.0` が暗黙仮定されています。
    1. **C 側ポップアップ合成オフセット（`meta-ai-seat-manager.c:1165-1166`）**: `off_x = (child_frame.x - frame_rect.x) - crop_ox` が論理座標のまま物理ピクセルバッファ `dst` に加算されるため、右クリックメニューが本来の `1 / resource_scale` の誤った位置に合成される（親と子で `resource_scale` が等しい場合でもオフセットだけ未スケール）。
    2. **Vision クリック座標（`desktop_capture_window` → `desktop_pointer_action`）**: AI は `1600×1200` のキャプチャ画像を見て `(1200, 900)` を指定するが、`inject_pointer_move` は論理 `frame_rect`（`800×600`）への相対オフセットとして扱うためウィンドウの外をクリックする。
    3. **SoM オーバーレイ描画（`capture.py:96`）**: AT-SPI2 の論理座標 `node.bounds` を物理ピクセル画像へそのまま描画するため、SoM の赤枠と `e1` ラベルが左上に縮小してズレる。
- **修正方針**:
  - **方針 A（推奨・全レイヤー一貫）**: `meta_ai_seat_manager_capture_window_memfd` 内で、`cairo_surf` のサイズが論理 `clip_rect.width × clip_rect.height` と異なる（`resource_scale != 1.0`）場合に Cairo で論理サイズ（`frame_rect` 基準の 1:1 座標系）へダウンスケールしてから合成・返却する（高解像度が必要な `crop` / `desktop_zoom_region` のみ物理解像度を許容するか、キャプチャメタデータに `logical_width`, `logical_height`, `scale` を明示する）。
  - 少なくともポップアップ合成時の `off_x`, `off_y` には必ず `resource_scale` を掛け、`apply_som_overlay` でも `img.width / window_logical_width` のスケール係数を適用する。

---

<a id="func-05"></a>
### FUNC-05 [High] Boost モード有効中の画面ロック／サスペンド復帰後に Boost 解除と所有権復元が不能になる

- **該当箇所**:
  - `shell-extension/src/extension.ts`: `L178-198` (`disable`)
  - `shell-extension/src/compositorDbus.ts`: `L386-396` (`disable`), `L671-730` (`setBoostMode`)
  - `shell-extension/src/sidebar.ts`: `L3237-3239` (`_refreshPolicy`)
- **問題の詳細**:
  - GNOME Shell は画面ロック時に全拡張機能の `disable()` を呼び、ロック解除時に `enable()` を再実行します。`HandoverManager` はモジュールスコープ変数（`_persistedSandboxes`）で隔離ウィンドウ状態を保持していますが、`CompositorDbusService` は `disable()` 時に `_boostSnapshot.clear()` と `_boostActive = false` を実行して破棄してしまいます。
  - 一方、Mutter C 層の各 `MetaWindow` は `OWNER_SHARED` のまま維持され、`muta-daemon` 側も `_boost_active = True` のまま残ります。
  - ロック解除後、`sidebar._refreshPolicy()` はデーモンの `GetBoostState()` を読んでサイドバー UI 上の Boost バナーを有効表示しますが、新しく生成された `CompositorDbusService` の `_boostActive` は `false` のまま同期されません。結果として、(1) Boost 専用 MCP ツールがすべて `This operation requires Boost mode` で失敗し、(2) ユーザーが「Boost 終了」ボタンを押しても `setBoostMode(false)` 冒頭の `if (active === this._boostActive) return;` で弾かれて解除できず、(3) 仮に解除できても `_boostSnapshot` が消えているためロック前の所有権状態を復元できません。
- **修正方針**:
  - `handover.ts` と同様に、`isSessionLock == true` での `CompositorDbusService.disable(preserveState)` では `_boostActive`・`_boostPaused`・`_boostSnapshot` をモジュールスコープへ退避し、ロック中は安全のため C 側の Boost／共有ウィンドウを一時停止（`pauseBoost`）した上で、ロック解除後の `enable()` で退避状態を復元する。通常の拡張機能無効化（`isSessionLock == false`）時は `setBoostMode(false)` を呼んで全ウィンドウの所有権を復元しデーモンにも `setBoostState(false, false)` を通知する。

---

<a id="func-06"></a>
### FUNC-06 [High] 緊急停止（`KILL`）ロックが共有ウィンドウ 1 件の再開で解除される問題と、切断時一括回収の隔離未復元

- **該当箇所**:
  - `patches/mutter/overlay/src/ai/meta-ai-seat-manager.c`: `L506-525` (`resume_shared_window`), `L1327-1359` (`emergency_reset_seat`)
  - `shell-extension/src/sidebar.ts`: `L2303-2310` (`_renderApprovals` の `__disconnect__` 処理)
- **問題の詳細**:
  1. `emergency_reset_seat` は `manager->seat_locked = TRUE` を設定して全 `OWNER_AI` / `OWNER_SHARED` への AI 入力を遮断しますが、`meta_ai_seat_manager_resume_shared_window` が `manager->seat_locked = FALSE` を無条件に実行するため、ある 1 つの `OWNER_SHARED` ウィンドウで Resume が呼ばれると（または設定画面で `shared_auto_resume_sec` が変更されて `_scheduleAutoResume` が再起動すると）、別にある `OWNER_AI` ウィンドウへのロックまで同時に解除されてしまいます。
  2. エージェント切断プロンプト（`req.reqId === '__disconnect__'`）で「Reclaim all to USER」を押した際、`this._compositor.setWindowOwner(w.id, 'OWNER_USER')` を直接呼んでいるため、`bwrap` 隔離譲渡中の Nautilus / 端末ウィンドウが閉じられず、元のホスト側ウィンドウが `inhibit_mapped` で非表示のまま取り残されます。
- **修正方針**:
  1. `seat_locked`（グローバル緊急停止状態）と個別共有ウィンドウの `paused_by_user` を分離するか、明示的な緊急ロック解除操作（または新規譲渡）まで `OWNER_AI` の入力ロックを維持する。
  2. `__disconnect__` の一括回収ループでは `this._handover.getSandboxMeta(w.id)` を確認し、隔離ウィンドウであれば `this._handover.reclaimSandboxedWindow(w.id, w.metaWindow)` を呼ぶ。

---

<a id="func-07"></a>
### FUNC-07 [High] 直接起動された隔離 GUI ウィンドウのクローズ監視漏れによるプロセス・マウント残留

- **該当箇所**:
  - `shell-extension/src/handover.ts`: `L539-572` (`handleWindowMapped` 内の非 `pendingSwaps` 分岐)
- **問題の詳細**:
  - 既存ウィンドウとの差し替え（`pendingSwaps`）ではなく、Boost の `desktop_launch_app` による Nautilus / 端末起動や、隔離中 Nautilus から開かれた子ウィンドウがマップされた際、`_sandboxByWinId.set(winId, ...)` でメタデータを登録していますが、`this._attachMetaSignals(winId, metaWindow, meta)` を呼び忘れています。
  - そのためユーザーがその隔離ウィンドウを閉じても `unmanaged` ハンドラが発火せず、(1) `_sandboxByWinId` にエントリが残り続ける、(2) `daemon.closeSandbox(sb.sandbox_id)` が呼ばれず `bwrap` 内の `dbus-daemon`（`dbus-run-session`）が終了しないままプロセスリークする、(3) `sandbox_apps.active_mounts()` が生存と判定し続け `console_exec` への一時フォルダマウントが解放されない、という 3 つの問題が同時に発生します。
- **修正方針**:
  - `L552` で生成した `SandboxWindowMeta` に対しても `this._attachMetaSignals(winId, metaWindow, meta)` を必ず呼び出す（`originalWindowId === 0` のため `_closeOriginal` は安全に no-op となります）。

---

<a id="func-08"></a>
### FUNC-08 [Medium] `console_exec` の `exit` / 構文エラー時タイムアウトハングと、不正 `session_id` 時のリソースリーク

- **該当箇所**:
  - `daemon/src/muta_daemon/console.py`: `L255-265` (`BwrapPtySession.__init__`), `L508-600` (`exec_command`)
- **問題の詳細**:
  1. **`exit` や構文エラーで `timeout_ms`（既定 30 秒）まで必ずハングする**: `exec_command` は `{ command\n}` を対話シェル本体（サブシェルではない）で実行するため、`command` 内に `exit` が含まれると bash プロセス自体が即終了して `__MUTA_END_` センチネルが出力されません。しかし `L536-545` の待機ループは `self.is_alive()` をチェックしていないため、プロセス終了後も `timeout_ms` 満了まで待ち続け `timed_out=True` を返します。またクォート閉じ忘れ等の bash 構文エラー時は bash が PS2（`> `）継続入力待ちに入って 30 秒ハングし、以降のコマンド実行もすべて壊れます。
  2. **タイムアウト後のストリーム汚染**: タイムアウト時に `\x03`（Ctrl+C）を書き込むだけのため、`SIGINT` を無視するプロセスが動き続けて後から出力を流し、次の `exec_command` の `stdout` に混入します。
  3. **`session_id` 未検証によるプロセス／FD リーク**: `BwrapPtySession.__init__` は `_start_process()` と `_start_reader_thread()` を実行した後に `_start_socket_server()` で `pty-{session_id}.sock` を `bind()` します。`session_id` に `/` が含まれる場合や `AF_UNIX` のパス長上限（108 バイト）を超える文字列が渡された場合、`bind()` が例外を送出して `self.close()` が呼ばれず、起動済みの `bwrap` プロセス・PTY `master_fd`・リーダースレッドがリークします。
- **修正方針**:
  1. `session_id` を `^[A-Za-z0-9_.-]{1,48}$` でバリデーションし、`__init__` 内で例外が発生した場合は `try ... except: self.close(); raise` で確実に後始末する。
  2. `exec_command` の待機ループ内で `if not self.is_alive(): break` を検査する。実行前に `bash -n` 相当の構文チェックを行うか、タイムアウト発生時は当該 PTY セッションを再起動（`cwd` のみ引き継ぎ）してストリーム汚染と孤児ジョブを確実にリセットする。

---

<a id="func-09"></a>
### FUNC-09 [Medium] チャットドライバのスレッド切替時の文脈混線・履歴喪失および並列送信時の孤児プロセス化

- **該当箇所**:
  - `daemon/src/muta_daemon/agent_driver.py`: `L224-315` (`_SubprocessCliDriver`), `L784-815` (`CodexCliDriver.submit`), `L965-999` (`ClaudeCliDriver.submit`), `L1375-1530` (`GeminiApiDriver.submit`)
  - `daemon/src/muta_daemon/dbus_service.py`: `L1163-1244` (`SubmitChat`, `SelectChatThread`)
- **問題の詳細**:
  1. **`ClaudeCliDriver` のスレッド間会話混線**: `SelectChatThread` は `drv.stop()` と `drv.set_session_context(...)` を呼びますが、`_SubprocessCliDriver._has_turn` はリセットされず、`ClaudeCliDriver` はスレッド固有セッション ID を使わずに `if self._has_turn: argv.append("-c")`（直近のグローバル会話を継続）だけを付与します。そのため過去スレッドや新規スレッドへ切り替えて送信すると、全く別のスレッドの Claude セッションにメッセージが混入します。
  2. **`CodexCliDriver` の文脈喪失**: `CodexCliDriver` は `_session_id` も `_history_messages` も参照していないため、同一チャットスレッド内の 2 ターン目以降で直前の会話文脈が毎回完全に失われます。
  3. **並列 `SubmitChat` によるプロセス孤児化**: 応答生成中に次の `SubmitChat` が呼ばれると、先行実行を `stop()` せずに新しいワーカースレッドを起動して `self._proc`（または `self._active_resp`）を上書きするため、古い CLI サブプロセスを `StopChat` で停止できなくなり、2 つの応答が同一スレッドに混ざって書き込まれます。
- **修正方針**:
  1. `ClaudeCliDriver` では `--output-format json` から `session_id` を取得して `backend_session_id` として保存し、`--resume <session_id>` でスレッド単位に正確に再開する（未保存時は `self._history_messages` をプロンプト文脈に含め `-c` は使わない）。`CodexCliDriver` でもセッション再開または履歴要約／直近履歴注入を行う。
  2. 各ドライバの `submit()` 冒頭で既存の実行中ターンがあれば先に `self.stop()` で確実に停止（またはビジーエラー返却）してから次ターンを開始する。

---

<a id="func-10"></a>
### FUNC-10 [Medium] 制限付き GTK4 `FileChooser` ピッカーでドットファイル／フォルダが選択不能

- **該当箇所**:
  - `daemon/src/muta_daemon/file_chooser_portal.py`: `L445-447` (`_populate`)
- **問題の詳細**:
  - 制限付き GTK4 ファイルピッカーのディレクトリ一覧描画で `if entry.name.startswith("."): continue` が無条件に実行されており、「隠しファイルを表示」トグルもありません。
  - そのため、ポリシーで明示的に許可された開発プロジェクトディレクトリ内であっても、`.github/`, `.vscode/`, `.gitignore`, `.env.example` 等のドット始まりファイル・ディレクトリを一切開くことも保存先として選ぶこともできません。
- **修正方針**:
  - ヘッダーバーに「隠しファイルを表示（Show Hidden Files）」トグルボタン（またはショートカット `Ctrl+H`）を追加する（その際も `_is_sensitive_home_subpath` に該当する機密ディレクトリは引き続き除外する）。

---

<a id="func-11"></a>
### FUNC-11 [Low] サイドバー承認カードの応答が二重送信され監査ログが重複記録される

- **該当箇所**:
  - `shell-extension/src/sidebar.ts`: `L2312-2314`
  - `daemon/src/muta_daemon/dbus_service.py`: `L880-891`, `L909-924`, `L1268-1272`
- **問題の詳細**:
  - サイドバーで承認カードのボタンを押した際、`this._compositor.emitApprovalResolved(req.reqId, ok, opts)`（D-Bus シグナル）と `this._daemon.resolveApproval(req.reqId, ok, opts)`（D-Bus メソッド呼び出し）の両方を送信しています。
  - `muta-daemon` は両方を購読・処理しており、`_resolve_approval()` は `_pending_approvals` の有無にかかわらず毎回 `self.audit.log("approval", "resolved", ...)` を書き出すため、1 回の承認操作につき `audit.jsonl` に同一 `req_id` のレコードが必ず 2 行重複して記録されます。
- **修正方針**:
  - 応答経路を `daemon.resolveApproval`（RPC）に一本化する（または `_resolve_approval` 内で `_pending_approvals.pop(req_id, None)` が `None` だった場合は既に解決済みとして監査ログ出力をスキップする）。

---

<a id="func-12"></a>
### FUNC-12 [Low] `shell-extension/dist/` のビルド同期漏れ

- **該当箇所**:
  - `scripts/bump-version.sh`: `L57-63`
  - `shell-extension/dist/`
- **問題の詳細**:
  - `shell-extension/dist/` は `.gitignore` で Git 管理外となっていますが、`install-extension.sh` はこの `dist/` へシンボリックリンクを張ります。
  - しかし `bump-version.sh` は `shell-extension/metadata.json` のみを書き換えて `npm --prefix shell-extension run build` を実行しないため、ローカルに展開された `dist/metadata.json` や `dist/*.js` が古いまま取り残されます。
- **修正方針**:
  - `bump-version.sh` の末尾で `npm --prefix "$ROOT_DIR/shell-extension" run build` を実行するように修正する。

---

## 3. 推奨修正ロードマップ

1. **最優先（ホスト境界・クラッシュ防止 — 即時対応推奨）**
   - **SEC-01**: CLI ドライバの組み込みホストツール無効化と実行隔離
   - **SEC-02**: `window.read` / `gui.input` ポリシーの本番経路への接続、`gui.shortcut` 名不一致修正、パスワード管理アプリ保護の徹底、監査ログ記録
   - **SEC-03**: `$HOME` 書込マウント時の永続化パス（systemd / D-Bus services / shell rc 等）保護と `file_chooser_portal.py` マスク条件統一
   - **SEC-04**: `console_interactive`（`ConsoleSendInput`）へのポリシー・監査強制と `sudo`/`pkexec` バイナリマスク
   - **FUNC-01 / FUNC-03**: Layer 1 C の `ai_focus_window` 弱参照化・`unmanage` フック追加および `meta_ai_wayland_seat_free` の UAF 修正
2. **高優先（隔離の一貫性・HiDPI・セッション状態復元）**
   - **SEC-05**: `GetClipboard` / `SetClipboard` の `seat1` 完全分離
   - **SEC-06 / FUNC-04**: HiDPI `resource_scale` 対応と Layer 2/1 側での保護ウィンドウ（ダイアログ・認証モーダル含む）黒塗り処理
   - **SEC-07**: Wayland `FileChooser` の `wayland:<handle>` 対応と安全側フォールバック
   - **SEC-08**: `Super+Shift+A` の `HandoverManager` 経由化と Boost ライブ切替の除外アプリ判定修正
   - **SEC-09**: AT-SPI2 ウィンドウ照合へのジオメトリ検証・非許可ウィンドウ衝突回避の追加
   - **SEC-10**: Session D-Bus 管理 API の送信元検証と `console.py` の `--clearenv` 化
   - **FUNC-02 / FUNC-05 / FUNC-06 / FUNC-07**: `on_window_created` 接続、画面ロック時の Boost スナップショット保持、緊急ロック解除条件の分離、直接起動隔離ウィンドウのシグナル接続
3. **中・低優先（堅牢性・UX・運用スクリプト改善）**
   - **SEC-11 / SEC-12**: `console.network = "ask"` の挙動修正、`/opt/muta` 所有権・`/tmp` 一時ディレクトリ・`0600` ファイル作成権限の徹底
   - **FUNC-08 / FUNC-09 / FUNC-10 / FUNC-11 / FUNC-12**: `console_exec` のシェル終了検知と `session_id` 検証、チャットドライバのスレッド別セッション管理・排他制御、制限付きピッカーの隠しファイル表示トグル、承認二重ログ抑止、`bump-version.sh` のビルド同期

---

## 4. 対応状況

本レポートの全 24 項目（`SEC-01`〜`SEC-12`、`FUNC-01`〜`FUNC-12`）について修正および回帰テスト追加を完了済みです（あわせて `claude-api` / `openai-compat` ドライバ追加と `muta-settings` AI プラットフォーム画面刷新も実施）。
