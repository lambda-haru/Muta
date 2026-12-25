# Mutter ベース AI 統合デスクトップ環境 設計仕様書

## 1. プロジェクト概要・基本方針

### 1.1 目的

Ubuntu（Wayland / GNOME Shell）環境において、既存の GNOME Shell 拡張機能の互換性を維持したまま、人間と AI エージェントが互いに操作を妨げず並行作業・共同作業できるデスクトップ環境を構築する。

### 1.2 基本要件

* **ベース環境:** Ubuntu 26.04 LTS / GNOME Shell 50.1 / Mutter 50.x（Wayland）。カスタム Mutter は `/opt/muta` の独立 prefix に導入し、開発時は `--devkit` ネスト実行、実運用時は専用 GDM セッション（`XDG_CURRENT_DESKTOP=Muta:GNOME`）で既存 Ubuntu セッションを壊さず運用する。将来の Mutter 51+ へのアップグレードを見据え、改変は `src/ai/` ＋既存ファイルへの最小フックパッチ群で管理する。
* **互換性維持:** 既存の GNOME Shell 拡張機能との互換性を維持する。既存 API（`global.display.focus_window` 等）は原則として人間側（`seat0`）の状態を返す。
* **入力・フォーカスの分離:** 単一セッション内に人間用（`seat0`）と AI 用（`seat1`）の 2 系統のフォーカス・入力・クリップボードを持ち、異なるウィンドウに同時にフォーカスを当てられるようにする。実装はハイブリッド方式（実第 2 `wl_seat` を基本とし、未対応クライアントはクライアント単位の仮想ルーティングへフォールバック）を採用する。
* **同一空間混在（案 2）:** AI が所有するウィンドウも普段のデスクトップ／ワークスペース上に実体を配置し、枠線・バッジ・AI 用仮想カーソルで視覚的に識別する。
* **所有権の行き来と共同操作:** 起動中のウィンドウをプロセス再起動なしで「人間専有」「AI 専有」「共同操作」の間で切り替え可能にする。
* **柔軟かつ厳格な権限管理:** ファイルシステム・ネットワーク・コマンドパターン・ウィンドウ閲覧・GUI 入力操作の権限は、`~/.config/muta/policy.toml`（および設定 UI）から **3 値ルール（`allow` / `ask` / `deny`）＋プリセット（`strict` / `balanced` / `autonomous`）＋個別ルール上書き** で柔軟に制御できる構造とする。

---

## 2. ウィンドウ所有権モデルとアクセス制御

### 2.1 所有権状態（3 状態）と閲覧フラグ

すべての管理対象ウィンドウ（`MetaWindow`）に `owner` と `ai_readable` 属性を付与する。

| 状態 | 視覚的識別 | 人間（`seat0`）の操作 | AI（`seat1`）のアクセス |
| --- | --- | --- | --- |
| **`OWNER_USER`**（非共有） | 装飾なし | 通常通り操作可能 | 閲覧・操作ともに不可 |
| **`OWNER_USER`**（`ai_readable=true`） | 閲覧許可を示す枠線／アイコン | 通常通り操作可能 | **閲覧のみ可能**（キャプチャ・AT-SPI2 参照可。入力 API は無条件拒否） |
| **`OWNER_AI`** | 専用色の枠線＋AI 仮想カーソル | **クライアント領域への入力遮断**（閲覧のみ）。ウィンドウ移動・リサイズ・ワークスペース移動・所有権引き取り等の WM 操作は許可 | 閲覧・操作ともに可能 |
| **`OWNER_SHARED`** | 共同操作用の枠線／バッジ（一時停止時は色変化） | 通常通り操作可能 | 閲覧・操作ともに可能（Mutter 側で競合調停） |

### 2.2 ユーザ側ウィンドウの閲覧スコープ（`ai_read_scope`）と柔軟な権限ポリシー

* `flagged_only`（デフォルト）：`ai_readable == true` が設定された `OWNER_USER` ウィンドウのみ AI に公開する。
* `all_windows`：すべての `OWNER_USER` ウィンドウを AI から閲覧可能にする（サイドバーの設定トグルで即時切替可能）。
* `ai_read_scope` の設定にかかわらず、`OWNER_USER` への入力注入は Mutter 層で無条件に拒否する。
* **柔軟なポリシーエンジン（`~/.config/muta/policy.toml`）:** Layer 3 デーモンが SSOT として保持し、プリセット（`strict` / `balanced` / `autonomous`）の切替と、ディレクトリ（`rw` / `ro` / `deny`・サブパス除外）・コマンドパターン・ネットワーク・アプリ別閲覧ルール（パスワード管理アプリの常時 `deny` 等）・GUI 危険操作（クリップボード書込・特定ショートカット等）・`OWNER_SHARED` 自動再開タイマーをすべて `allow` / `ask` / `deny` の 3 値で設定ファイルと UI の両方から変更可能とする。デフォルト（`balanced`）では許可ディレクトリ内のコマンド実行と `OWNER_AI` 操作を自律実行し、許可外アクセスや明示的承認要求で承認ダイアログを出す。

### 2.3 `OWNER_SHARED`（共同操作）の 2 モード

既存アプリの大半が単一フォーカス・単一キャレット前提である制約に対処するため、2 つの動作モードを設ける。

1. **`MEDIATED`（調停付き共有・デフォルト）**
* **人間優先の一時停止（Preemption）:** `seat0` からポインタまたはキー入力が入った瞬間、Mutter 側で `seat1` の入力注入を即時ブロックし（`PAUSED_BY_USER` 状態）、外部エージェントへ `UserIntervened` シグナルを送信する。
* **状態再同期を伴う再開:** 安全のため**サイドバーまたはショートカットからの手動再開をデフォルト**とし、無操作タイマーによる自動再開は設定オプションとして提供する。再開時、AI は最新の AT-SPI2 スナップショットまたは静止画を再取得してから操作を再開する。
* **グラブ・ドラッグ・文字入力の排他:** 片方のシートがドラッグ中またはグラブ保持中は他方の操作を拒否する。`CommitText` 等の連続入力中に人間が割り込んだ場合は AI 側の残余入力を破棄する。


2. **`PASSTHROUGH`（同時入力・対応アプリ向け）**
* GTK や SDL 等でシートごとの独立入力に対応したアプリに限り、ホワイトリストまたはウィンドウ設定で調停を介さず `seat0`・`seat1` のイベントを並行配信する。



### 2.4 子ウィンドウ・新規ウィンドウの帰属ルール

* `OWNER_AI` ウィンドウから開かれたモーダルダイアログ、ポップアップ（`xdg_popup`）、`transient_for` を持つ子ウィンドウは `OWNER_AI` を自動継承する。
* ブラウザ等の単一プロセス型アプリでは PID による判別ができないため、`transient_for` に加えて直前に `seat1` が操作したウィンドウや `xdg_activation` トークンを参照して帰属先を判定する。

### 2.5 XWayland の一括管理

* Mutter の `MetaXWaylandManager` が単一のルートレス X サーバーを管理する構造に合わせ、すべての XWayland ウィンドウ（`META_WINDOW_CLIENT_TYPE_X11`）を単一の所有権グループ（`xwayland_owner`）として一括管理する。
* いずれかの XWayland ウィンドウの所有権を変更すると全 XWayland ウィンドウが一括で切り替わる。ネイティブ Wayland ウィンドウとは独立して並行作業できる。

---

## 3. コンポジタ・入力・描画の振る舞い

### 3.1 同時フォーカスと非表示時の描画維持

* **同時アクティブ状態:** `seat0` のフォーカス対象（`OWNER_USER`）と `seat1` のフォーカス対象（`OWNER_AI`）の双方に対し、`xdg_toplevel` の `activated` 状態を同時に維持する。
* **`Suspended` 抑止と継続描画:** `OWNER_AI` / `OWNER_SHARED` のウィンドウは、他ウィンドウの裏に隠れた場合（オクルージョン）、別ワークスペースにある場合、または最小化された場合でも `XDG_TOPLEVEL_STATE_SUSPENDED` を送らず、フレームコールバックを継続配信する。最小化しても裏で AI の作業を継続する。
* **ミラー表示:** 別ワークスペースや最小化中の AI ウィンドウを監視するため、サイドバー内に `ClutterClone` によるライブプレビュー（読み取り専用コピー）を表示する。

### 3.2 IME・日本語入力（`zwp_text_input_v3`）の分離

* `seat1` は変換中文字列（`preedit_string`）を介さず、`zwp_text_input_v3` の `commit_string` を用いて確定文字列を直接注入する。これにより、人間（`seat0`）の日本語変換状態との干渉を防ぐ。
* アプリ側からパスワードや機密入力（`sensitive_data`）と宣言された入力欄、および AT-SPI2 の `ROLE_PASSWORD_TEXT` に対する AI 側の読み取り・入力を禁止する。

### 3.3 クリップボード・ドラッグ＆ドロップ・ファイルピッカー

* **クリップボード分離:** `seat0` と `seat1` で `wl_data_device` を分離し、AI のコピー＆ペーストが人間のクリップボードを上書きしないようにする。
* **クロスシート D&D:** 人間（`OWNER_USER`）から AI 側ウィンドウ（`OWNER_AI`）またはサイドバーへのファイル等のドラッグ＆ドロップを明示的な受け渡し操作として許可する。
* **ファイルピッカーのアクセス範囲制限:**
* 標準の `org.freedesktop.portal.FileChooser` の `current_folder` は初期フォルダ提案に過ぎず移動制限機能を持たないため、`~/.config/xdg-desktop-portal/Muta-portals.conf`（専用セッション `XDG_CURRENT_DESKTOP=Muta:GNOME` 限定）で独自の `org.freedesktop.impl.portal.FileChooser` バックエンドを登録し、通常 Ubuntu セッションへ影響させない。
* 呼び出し元ウィンドウの所有権を Mutter へ照会し、`OWNER_AI` / `OWNER_SHARED` からの要求時は許可ディレクトリ一覧の範囲外へ移動・選択できない専用ピッカー（または `bwrap` 環境下ピッカー）を起動し、返却 URI を検証する。



---

## 4. AI 専用コンソールとディレクトリ権限管理

### 4.1 専用コンソール方式の採用

* AI のコマンド実行は、既存端末の GUI 操作ではなく **Bubblewrap（`bwrap`）によるマウント名前空間隔離 ＋ Linux 擬似端末（PTY）** の専用コンソールを主軸とする。
* 標準出力・標準エラー・終了コード（exit status）を構造化テキストとして MCP へ直接返す。
* 人間はサイドバー内の軽量出力ログ＋1 行コマンド入力欄（St/Clutter 実装）から即時確認・入力できるほか、「端末で開く」操作で通常の外部端末（`ptyxis`）から同一 PTY へアタッチして対話操作・TUI 操作を行える。
* 既存の SSH セッションや TUI を引き継ぎたい例外時のみ、通常の端末ウィンドウを `OWNER_AI` / `OWNER_SHARED` として渡す（ディレクトリ制限非適用である旨を UI に明示する）。

### 4.2 `cd` とディレクトリ権限の強制（`bwrap`）

* Linux カーネルの Landlock LSM は現時点で `chdir(2)`（`cd`）や `stat(2)` を制限対象に含めず、また `rbash` はリダイレクト等も禁止され実用的でないため、**`bwrap` によるマウント名前空間の隔離**を採用する。
* 空の `tmpfs` ルート上に、システム実行に必要な `/usr` 等を `--ro-bind` でマウントし、ホストの `/home` は完全に隔離した上で、許可されたディレクトリのみを **読み書き可（`--bind`）** または **読み取り専用（`--ro-bind`）** でマウントする。特定サブディレクトリの除外は `--ro-bind` / `--tmpfs` の上書きで行う。
* デフォルトではネットワークを許可し、プロジェクト単位の永続シェルセッション（`cwd`・環境変数を維持）として運用する。ネットワーク遮断（`--unshare-net`）やコマンドパターン承認はポリシー設定から柔軟に切替可能とする。
* 許可ディレクトリが動的に追加・変更された場合は、新しいマウント構成で `bwrap` セッションを再構成する。AI が許可外パスへのアクセスを要求した際はサイドバーに承認リクエストを出し、承認後に再構成・再実行する。

---

## 5. サイドバー UI・電源制御・フェイルセーフ

### 5.1 サイドバー UI

* **モード切替:** GNOME Shell の `Main.layoutManager.addChrome()` の `affectsStruts` をランタイムで切り替え、**押し出しモード**（`affectsStruts: true`、ワークエリア縮小）と **オーバーレイモード**（`affectsStruts: false`、最前面重ね表示）を選択可能にする。
* **構成要素:**
1. ヘッダーバー（表示モード切替、`ai_read_scope` 切替、クラムシェル化トグル、緊急停止スイッチ）
2. 管理ウィンドウリスト（`OWNER_AI` / `OWNER_SHARED` のライブプレビュー・引き取り・一時停止、`OWNER_USER` の閲覧フラグ切替）
3. 許可ディレクトリ・権限ポリシー設定管理・専用コンソールビュー（`ptyxis` アタッチ対応）
4. チャットエリア（指示入力、実行ログ、危険操作・権限要求の承認ダイアログ。Layer 3 のプラグイン式 `AgentDriver` 経由で `agy` CLI / API エージェントを駆動）



### 5.2 電源管理・画面消灯・クラムシェル化

* **サスペンド時の自動一時停止:** `systemd-logind`（`org.freedesktop.login1.Manager`）の `Inhibit()` で `sleep` の `delay` ロックを取得し、`PrepareForSleep(true)` 受信時に AI 操作ループと専用コンソールを一時停止してからロック FD を閉じる。
* **画面消灯のみでの継続動作:** ロックによる拡張機能停止を避けるため、`org.gnome.Mutter.DisplayConfig` の `PowerSaveMode` を用いて画面消灯のみで AI 作業を継続する。
* **サスペンド無効化＋クラムシェル化トグル:** トグル ON 時、`systemd-logind` で `sleep:handle-lid-switch:idle` の `block` ロックを取得し、あわせて GNOME 環境で蓋閉じを直接制御する `gsd-power`（`org.gnome.settings-daemon.plugins.power` の `lid-close-ac-action` / `lid-close-battery-action`）を連動制御する。OFF 時または異常終了時に元の設定へ復元する。

### 5.3 フェイルセーフ・監査

* **緊急停止（Kill Switch）:** グローバルショートカットおよびサイドバーボタンから `seat1` の入力受付・押下中キー／ボタン・グラブをコンポジタレベルで即座に解放・ロックする。
* **エージェント切断時の挙動:** D-Bus の `NameOwnerChanged` とハートビートでエージェントの死活を監視する。切断検知時は即座に `seat1` を強制リセットした上で所有権を自動変更せず、ユーザへ通知して「ウィンドウを `OWNER_USER` へ取り戻すか／再接続を待つか」を確認する。
* **監査ログ:** GUI 入力・専用コンソール実行・ファイル選択・承認結果をすべてシステムデーモン側で記録する。

---

## 6. 4 層アーキテクチャと責務境界

| レイヤー | 実装技術 | 主な責務 | 設計原則 |
| --- | --- | --- | --- |
| **Layer 1: コンポジタ層** | Mutter 50.x 本体（C 言語パッチ、`src/ai/`＋最小フック） | `seat1` 管理（ハイブリッド）、同時フォーカス、描画維持、所有権・XWayland 制御、入力遮断・調停、フレームキャプチャ | プロトコル制約と回避不能なセキュリティ境界の強制のみに最小化し、将来の Mutter バージョンへの rebase 容易性を保つ。 |
| **Layer 2: シェル UI 層** | GNOME Shell 拡張機能（TypeScript → ESM GJS、UUID: `muta@muta.local`） | サイドバー UI、権限設定 UI、枠線・カーソル描画、ショートカット、通知・承認 UI、コンポジタ側 D-Bus 窓口 | 変更頻度の高い UI・レイアウト処理を集中させ、Mutter 再ビルド頻度を抑える。 |
| **Layer 3: システム連携層** | 常駐デーモン（Python 3.14 / `uv` / `Gio.DBus`） | 柔軟な権限ポリシー SSOT（`~/.config/muta/policy.toml`）、監査ログ（`~/.local/state/muta/audit.jsonl`）、`bwrap` PTY マルチプレクサ、カスタム `FileChooser`、AT-SPI2 統合、プラグイン式 `AgentDriver`、電源制御、死活監視 | 重い I/O や隔離処理をコンポジタ外に分離し、障害がデスクトップ全体を落とさないようにする。 |
| **Layer 4: AI 接続層** | MCP サーバー（Python 3.14 / `mcp` SDK） | MCP Tools / Resources 公開（`stdio`）、Layer 3 デーモンとの D-Bus ブリッジ | モデル・クライアント差し替え時に下位 3 層を無変更に保つ。 |

### 境界の重要決定事項

* **D-Bus 窓口:** コンポジタ制御の D-Bus 公開は Layer 2（GJS）が担い、Layer 1（Mutter C）は GObject / GIR API の公開と権限・調停の強制に徹する。ただし画像キャプチャは Layer 1 で生成した `memfd` を UNIX FD パッシングでゼロコピー転送する。
* **Mutter 側主な変更対象候補:**
* `src/wayland/meta-wayland-seat.c`（`seat1` の入力・フォーカス分離）
* `src/wayland/meta-wayland-data-device.c`（独立クリップボード・クロスシート D&D）
* `src/wayland/meta-wayland-text-input.c`（`seat1` の `commit_string` 直接注入・機密欄ブロック）
* `src/wayland/meta-wayland-xdg-shell.c`（`Suspended` 抑止・同時 `activated`）
* `MetaWindow` / `MetaDisplay`（所有権・`ai_readable`・XWayland グループ管理）



---

## 7. レイヤー間インターフェース仕様

### 7.1 Layer 1 (Mutter C) ⇔ Layer 2 (GNOME Shell GJS) [GObject / GIR]

```c
typedef enum {
  META_AI_OWNER_USER   = 0,
  META_AI_OWNER_AI     = 1,
  META_AI_OWNER_SHARED = 2,
} MetaAiOwner;

typedef enum {
  META_AI_SHARED_MODE_MEDIATED    = 0,
  META_AI_SHARED_MODE_PASSTHROUGH = 1,
} MetaAiSharedMode;

```

#### `MetaWindow` 拡張

* `meta_window_get_ai_owner (MetaWindow *window) -> MetaAiOwner`
* `meta_window_get_ai_readable (MetaWindow *window) -> gboolean`
* `meta_window_is_ai_paused_by_user (MetaWindow *window) -> gboolean`
* `meta_window_get_ai_shared_mode (MetaWindow *window) -> MetaAiSharedMode`
* シグナル：`ai-state-changed`

#### `MetaAiSeatManager`（`meta_display_get_ai_seat_manager()` で取得）

| メソッド / シグナル | シグネチャ概要 | 役割・C 側強制事項 |
| --- | --- | --- |
| `set_window_owner` | `(window_id, owner, GError **err) -> gboolean` | 所有権遷移。XWayland ウィンドウの場合は全 XWayland ウィンドウを一括更新。 |
| `set_window_readable` | `(window_id, gboolean readable)` | `ai_readable` 設定。 |
| `set_read_scope` | `(gboolean all_windows)` | `flagged_only` / `all_windows` 切替。 |
| `set_shared_mode` | `(window_id, MetaAiSharedMode mode)` | `OWNER_SHARED` の調停／パススルー切替。 |
| `resume_shared_window` | `(window_id) -> gboolean` | `PAUSED_BY_USER` 解除。 |
| `inject_pointer_move` | `(window_id, double rel_x, double rel_y, GError **err)` | ウィンドウ相対座標で `seat1` ポインタ移動。`OWNER_USER` や一時停止中はエラー。 |
| `inject_pointer_button` | `(window_id, uint32 button, gboolean pressed, GError **err)` | クリック・ドラッグ。`seat0` グラブ中は拒否。 |
| `inject_pointer_scroll` | `(window_id, double dx, double dy, GError **err)` | スクロール注入。 |
| `inject_key_event` | `(window_id, uint32 keyval, gboolean pressed, GError **err)` | キー入力注入。 |
| `commit_text` | `(window_id, const char *utf8_text, GError **err)` | `zwp_text_input_v3` で確定文字列注入。機密入力欄は拒否。 |
| `set_clipboard` / `get_clipboard` | `(const char *mime, GBytes *data)` / `(const char *mime) -> GBytes*` | `seat1` 専用クリップボードのみ操作。 |
| `capture_window_memfd` | `(window_id, MetaRectangle *crop, GError **err) -> int (fd)` | RGBA バッファを `memfd` へ書き込み FD を返す。閲覧権限なしは拒否。 |
| `emergency_reset_seat` | `(void)` | `seat1` の押下中キー・ボタン・グラブを即時全解放しロック。 |
| シグナル `user-intervened` | `(uint64 window_id)` | `OWNER_SHARED` で `seat0` 入力検知時に発火。 |
| シグナル `ai-cursor-moved` | `(uint64 window_id, double abs_x, double abs_y, gboolean visible)` | 仮想カーソル描画更新用。 |

---

### 7.2 Layer 2 ⇔ Layer 3 [D-Bus (Session Bus)]

D-Bus 型シグネチャ：`t`=uint64, `u`=uint32, `i`=int32, `s`=string, `b`=boolean, `d`=double, `h`=UNIX FD, `ay`=byte array, `a{sv}`=dict。

#### A. コンポジタ側サービス（Layer 2 公開）

* **Bus Name:** `org.muta.AiDesktop.Compositor`
* **Object Path:** `/org/muta/AiDesktop/Compositor`

| メソッド | 引数 | 戻り値 | 説明 |
| --- | --- | --- | --- |
| `ListWindows` | なし | `aa{sv}` | 参照可能なウィンドウ一覧（`id:t`, `title:s`, `app_id:s`, `owner:s`, `readable:b`, `paused:b`, `is_xwayland:b`, `geometry:(iiii)`, `a11y_bus_name:s`, `a11y_obj_path:s`） |
| `GetWindowOwner` | `t window_id` | `s owner, b readable` | カスタム `FileChooser` 等からの所有権照会 |
| `CaptureWindow` | `t window_id, a{sv} crop` | `h memfd, u width, u height, u stride, s format` | `memfd` によるゼロコピー静止画取得（`crop` 省略可） |
| `InjectPointerMove` | `t window_id, d rel_x, d rel_y` | なし | `seat1` ポインタ移動（ウィンドウ相対座標） |
| `InjectPointerButton` | `t window_id, u button, b pressed` | なし | `seat1` ボタン操作 |
| `InjectPointerScroll` | `t window_id, d dx, d dy` | なし | `seat1` スクロール操作 |
| `InjectKeyEvent` | `t window_id, u keyval, b pressed` | なし | `seat1` キー操作 |
| `CommitText` | `t window_id, s text` | なし | `seat1` 確定文字列注入 |
| `GetClipboard` / `SetClipboard` | `s mime` / `s mime, ay data` | `ay data` / なし | `seat1` クリップボード操作 |
| `EmergencyResetSeat` | なし | なし | `seat1` 強制解放・ロック |
| `ShowApprovalRequest` | `s req_id, s category, s summary, a{sv} detail` | なし | サイドバーへ承認ダイアログ表示 |
| `ShowDisconnectPrompt` | `s reason, at ai_window_ids` | なし | 切断通知と取り戻し確認 UI 表示 |
| `PostChatMessage` | `s role, s text, a{sv} meta` | なし | サイドバーチャットへのメッセージ・ログ出力 |

* **シグナル（Layer 2 → Layer 3）:**
* `WindowStateChanged(t window_id, s owner, b readable, b paused)`
* `UserIntervened(t window_id)`
* `UserChatSubmitted(s text, at attached_window_ids)`
* `ApprovalResolved(s req_id, b approved, a{sv} options)`
* `DisconnectActionChosen(s action)`（`"reclaim_all"` / `"wait_reconnect"`）
* `PolicyUpdated(a{sv} policy)`



#### B. デーモン側サービス（Layer 3 公開）

* **Bus Name:** `org.muta.AiDesktop.Daemon`
* **Object Path:** `/org/muta/AiDesktop/Daemon`
* **権限ポリシー管理:**
* `GetPolicy() → s policy_json` / `UpdatePolicy(s policy_json) → b ok` / `SetPolicyProfile(s profile) → b ok`
* `EvaluatePermission(s action, a{sv} context) → (s decision, s reason)`（`decision`: `"allow"` / `"ask"` / `"deny"`）
* **AT-SPI2 統合:**
* `GetA11ySnapshot(t window_id, a{sv} opts) → (s snapshot_id, s tree_json, b truncated)`
* `opts`: `diff_from:s`, `max_depth:u`, `max_nodes:u`。`ROLE_PASSWORD_TEXT` は除外済み。


* `InvokeA11yAction(t window_id, s snapshot_id, s ref_id, s action, s value) → b handled`


* **専用コンソール（`bwrap` + PTY）:**
* `ConsoleExec(s session_id, s command, u timeout_ms) → (i exit_code, s stdout, s stderr, b timed_out)`
* `ConsoleSendInput(s session_id, s data)`
* `ConsoleReadBuffer(s session_id, u since_seq) → (u next_seq, s text)`
* `GetAllowedDirs() → a(ss)` / `SetAllowedDirs(a(ss) dirs)`（`mode`: `"rw"` / `"ro"`）


* **電源・死活監視:**
* `SetClamshellMode(b enabled)`
* `SetDisplayPowerSave(b off)`
* `RegisterAgent(s agent_name) → s lease_id` / `Heartbeat(s lease_id)`



---

### 7.3 Layer 4: MCP サーバー公開仕様

連続映像ストリーミングは行わず、**AT-SPI2 構造化スナップショット（`ref` ベース）を主軸とし、オンデマンド静止画・部分ズーム・Set-of-Mark（SoM）画像を補助とするハイブリッド形式**を採用する。専用セッション起動時に `ACCESSIBILITY_ENABLED=1` 等を自動付与して AT-SPI2 を最大限有効化し、それでもツリーが空になるアプリ（ゲーム・Canvas・一部 Electron 等）では自動的に静止画キャプチャ＋相対座標操作へフォールバックする。座標系はすべて対象ウィンドウ左上を `(0, 0)` とする**ウィンドウ相対座標**で統一する。

#### A. MCP Resources（状態変化時に `notifications/resources/updated` を発行）

* `desktop://windows`：参照可能な全ウィンドウのメタデータ一覧
* `desktop://window/{id}/state`：対象ウィンドウの詳細状態（`PAUSED_BY_USER`、最新 `snapshot_id` 等）
* `desktop://policy/dirs`：許可ディレクトリ一覧（`rw` / `ro`）
* `desktop://console/sessions`：アクティブな `bwrap` PTY セッション一覧

#### B. MCP Tools

1. **GUI 観測**
* `desktop_get_a11y_tree({ window_id, diff_from?, max_depth?, max_nodes? })` → `ref` 付きコンパクトツリー（`Text Content`）
* `desktop_capture_window({ window_id, overlay_som? })` → PNG Base64（`Image Content`）
* `desktop_zoom_region({ window_id, x, y, width, height })` → 指定矩形の高解像度切り出し PNG（`Image Content`）


2. **GUI 操作（`OWNER_AI` / `OWNER_SHARED` のみ）**
* `desktop_click_ref({ window_id, snapshot_id, ref, button? })` → AT-SPI2 直接アクションを試行し、非対応時は `seat1` ポインタ入力へフォールバック
* `desktop_pointer_action({ window_id, action, x, y, to_x?, to_y?, dx?, dy? })` → `move` / `click` / `double_click` / `drag` / `scroll`
* `desktop_type_text({ window_id, text, ref? })` → `CommitText` 経由の確定文字列注入
* `desktop_key_event({ window_id, keys })` → キーシーケンス入力
* `desktop_clipboard({ action, text? })` → `seat1` 専用クリップボードの `get` / `set`


3. **専用コンソール**
* `console_exec({ session_id?, command, timeout_ms? })` → `{ exit_code, stdout, stderr, cwd, timed_out }`
* `console_interactive({ session_id, input?, read_only? })` → 対話型 PTY 入出力


4. **ユーザ協調・承認**
* `desktop_request_approval({ category, summary, detail? })` → `{ approved, options? }`（ユーザ応答までブロック）



---

## 8. 統一エラーコードと規定動作

| エラーコード | 発生条件 | AI エージェント側の規定動作 |
| --- | --- | --- |
| **`ERR_PERMISSION_DENIED`** | `OWNER_USER` への入力、閲覧未許可ウィンドウ参照、パスワード欄アクセス | 即時中止。必要なら承認ツール経由でユーザへ権限付与を依頼。 |
| **`ERR_PAUSED_BY_USER`** | `OWNER_SHARED` で人間介入中（Preemption 状態） | 操作ループを停止し、再開通知受信後に `desktop_get_a11y_tree` で状態を再同期。 |
| **`ERR_STALE_SNAPSHOT`** | `desktop_click_ref` の `snapshot_id` が古い（UI 変化済み） | `desktop_get_a11y_tree` を再取得して再判断。 |
| **`ERR_SEAT_GRABBED`** | ポップアップやドラッグ操作による排他中 | 短時間待機後に状態を再確認。 |

---

## 9. クライアント接続先（Antigravity CLI 等）

* 個人向けサブスクリプション枠（Free / Google AI Pro / Google AI Ultra）を利用する場合は、**Antigravity CLI（`agy`）** に Layer 4 のローカル MCP サーバー（`stdio` 接続）を登録して使用する。
* クォータ制限を回避して常時自律ループを回す場合は、別枠の Gemini API キーまたはローカル LLM サーバー（OpenAI 互換 API 等）から Layer 4 の MCP サーバーへ接続する構成にそのまま切り替え可能とする。
