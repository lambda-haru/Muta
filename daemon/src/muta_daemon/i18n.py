"""Internationalization (ja / en) helpers for Muta daemon & GTK4 settings window."""

from __future__ import annotations

import locale
import os
from typing import Literal

ResolvedLang = Literal["ja", "en"]


def resolve_lang(setting: str = "auto") -> ResolvedLang:
    """Resolve 'auto' | 'ja' | 'en' into concrete 'ja' or 'en'."""
    low = (setting or "auto").strip().lower()
    if low == "ja":
        return "ja"
    if low == "en":
        return "en"
    for env_key in ("LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE"):
        val = os.environ.get(env_key, "").strip().lower()
        if val:
            return "ja" if val.startswith("ja") else "en"
    try:
        loc = (locale.getlocale()[0] or "").lower()
        if loc.startswith("ja"):
            return "ja"
    except Exception:
        pass
    return "en"


_STRINGS: dict[str, dict[ResolvedLang, str]] = {
    "app.title": {"ja": "Muta 設定", "en": "Muta Settings"},
    "nav.general": {"ja": "一般", "en": "General"},
    "nav.platform": {"ja": "AI プラットフォーム", "en": "AI Platform"},
    "nav.instructions": {"ja": "カスタム指示", "en": "Custom Instructions"},
    "nav.policy": {"ja": "権限・ポリシー", "en": "Permissions & Policy"},
    "nav.handover": {"ja": "譲渡・サンドボックス", "en": "Handover & Sandbox"},
    "nav.apps": {"ja": "アプリ別ルール", "en": "Apps & Security"},
    "status.saved": {"ja": "保存しました", "en": "Saved"},
    "status.daemon_offline": {
        "ja": "muta-daemon に接続できません。設定は表示のみです。",
        "en": "Cannot connect to muta-daemon. Settings are read-only.",
    },
    # General
    "gen.group.lang": {"ja": "言語と表示", "en": "Language & Appearance"},
    "gen.lang.title": {"ja": "表示言語", "en": "Display Language"},
    "gen.lang.sub": {"ja": "サイドバーと設定ウィンドウに即時反映されます", "en": "Applied immediately to sidebar and settings"},
    "gen.lang.auto": {"ja": "自動（OS 設定に従う）", "en": "Auto (Follow OS)"},
    "gen.lang.ja": {"ja": "日本語", "en": "日本語 (Japanese)"},
    "gen.lang.en": {"ja": "English", "en": "English"},
    "gen.font_size.title": {"ja": "サイドバーのフォントサイズ (px)", "en": "Sidebar Font Size (px)"},
    "gen.font_size.sub": {"ja": "10〜20 px の範囲でサイドバー全体の文字サイズを調整します", "en": "Scale all sidebar text proportionally (10–20 px)"},
    "gen.group.sidebar": {"ja": "サイドバー動作", "en": "Sidebar Behavior"},
    "gen.sidebar_mode.title": {"ja": "表示モード", "en": "Display Mode"},
    "gen.sidebar_mode.sub": {"ja": "Overlay は画面端から重ね表示、Push は作業領域を確保します", "en": "Overlay floats above windows; Push reserves screen space"},
    "gen.sidebar_mode.overlay": {"ja": "Overlay（重ね表示）", "en": "Overlay (Floating)"},
    "gen.sidebar_mode.push": {"ja": "Push（常時領域確保）", "en": "Push (Docked)"},
    "gen.sidebar_width.title": {"ja": "サイドバーの幅 (px)", "en": "Sidebar Width (px)"},
    "gen.sidebar_width.sub": {"ja": "280〜720 px の範囲で変更できます", "en": "Adjust sidebar width (280–720 px)"},
    "gen.overlay_pinned.title": {"ja": "Overlay をピン留め", "en": "Pin Overlay"},
    "gen.overlay_pinned.sub": {"ja": "外側クリックやマウス離脱で自動的に隠さないようにします", "en": "Keep Overlay open even when clicking outside"},
    # AI Platform
    "plat.group.active": {"ja": "使用する AI プラットフォーム", "en": "Active AI Platform"},
    "plat.group.active.desc": {
        "ja": "チャットから呼び出すエージェント CLI / API を選択します",
        "en": "Choose the AI agent CLI or API backend used by Sidebar Chat",
    },
    "plat.group.cli": {"ja": "CLI エージェント（bwrap 隔離実行）", "en": "CLI Agents (bwrap Isolated)"},
    "plat.group.cli.desc": {
        "ja": "専用ワークスペースと Muta 専用 D-Bus プロキシ内で実行されます",
        "en": "Executed inside a neutral workspace with a Muta-only D-Bus proxy",
    },
    "plat.group.api": {"ja": "API / ローカル LLM", "en": "API & Local LLM"},
    "plat.group.api.desc": {
        "ja": "外部 CLI 不要で Muta ネイティブツールと画面認識を直接利用します",
        "en": "Direct REST API backends with native Muta desktop tools and vision",
    },
    "plat.group.conn": {"ja": "接続・認証設定", "en": "Connection & Authentication"},
    "plat.group.conn.desc": {
        "ja": "選択中の API / ローカル LLM のエンドポイントと API キーを設定します",
        "en": "Configure endpoint URL and API key for the selected API / local backend",
    },
    "plat.ready": {"ja": "利用可能", "en": "Ready"},
    "plat.unavailable": {"ja": "未導入 / 未設定", "en": "Not available"},
    "plat.group.model": {"ja": "デフォルトモデル・実行設定", "en": "Default Model & Execution"},
    "plat.model.title": {"ja": "モデル", "en": "Model"},
    "plat.model.refresh": {"ja": "モデル一覧を更新", "en": "Refresh models"},
    "plat.model.manual": {"ja": "手動モデル名（任意）", "en": "Manual Model Name (Optional)"},
    "plat.model.apply": {"ja": "適用", "en": "Apply"},
    "plat.preset.title": {"ja": "エンドポイント プリセット", "en": "Endpoint Preset"},
    "plat.preset.custom": {"ja": "カスタム URL", "en": "Custom URL"},
    "plat.base_url.title": {"ja": "Base URL", "en": "Base URL"},
    "plat.base_url.save": {"ja": "URL を保存", "en": "Save URL"},
    "plat.key.saved_badge": {"ja": "保存済み (0600)", "en": "Configured (0600)"},
    "plat.key.unset_badge": {"ja": "未設定", "en": "Not set"},
    "plat.key.optional_badge": {"ja": "未設定（任意）", "en": "Optional"},
    "plat.gemini_key.title": {"ja": "Gemini API キー", "en": "Gemini API Key"},
    "plat.anthropic_key.title": {"ja": "Anthropic API キー", "en": "Anthropic API Key"},
    "plat.openai_key.title": {"ja": "API キー（任意）", "en": "API Key (Optional)"},
    "plat.gemini_key.saved": {"ja": "保存済み (~/.config/muta/secrets/)", "en": "Configured (~/.config/muta/secrets/)"},
    "plat.gemini_key.unset": {"ja": "未設定", "en": "Not configured"},
    "plat.gemini_key.save": {"ja": "保存", "en": "Save"},
    "plat.gemini_key.clear": {"ja": "削除", "en": "Clear"},
    "plat.test.title": {"ja": "接続テスト", "en": "Connection Test"},
    "plat.test.btn": {"ja": "テスト実行", "en": "Test"},
    "plat.test.running": {"ja": "接続を確認中…", "en": "Testing connection…"},
    "plat.claude_cli.note": {
        "ja": "サードパーティ連携では ANTHROPIC_API_KEY または Claude API ドライバの利用を推奨します（Pro/Max OAuth は規約制限の対象となる場合があります）",
        "en": "For third-party harness use, ANTHROPIC_API_KEY or the Claude API driver is recommended (consumer Pro/Max OAuth may be restricted by Anthropic ToS)",
    },
    "plat.adv.title": {"ja": "詳細設定（タイムアウト）", "en": "Advanced (Timeout)"},
    "plat.adv.sub": {"ja": "CLI / API 実行タイムアウトを管理します", "en": "Configure optional agent execution timeout"},
    "plat.timeout.title": {"ja": "エージェント実行タイムアウト (秒)", "en": "Agent Timeout (seconds)"},
    "plat.timeout.sub": {"ja": "0 = 無制限（完了または Stop まで待機）", "en": "0 = Unlimited (wait until finished or stopped)"},
    # Permissions & Policy
    "pol.group.preset": {"ja": "基本ポリシー", "en": "Core Policy"},
    "pol.profile.title": {"ja": "権限プロファイル", "en": "Permission Profile"},
    "pol.profile.sub": {"ja": "プロファイル切替時もディレクトリ・UI・AI設定は保持されます", "en": "Preserves directories, UI, and AI settings when switching"},
    "pol.profile.strict": {"ja": "Strict（厳格）", "en": "Strict"},
    "pol.profile.balanced": {"ja": "Balanced（標準）", "en": "Balanced"},
    "pol.profile.autonomous": {"ja": "Autonomous（自律）", "en": "Autonomous"},
    "pol.read_scope.title": {"ja": "AI のウィンドウ読み取り範囲", "en": "AI Window Read Scope"},
    "pol.read_scope.sub": {"ja": "未譲渡ウィンドウの読み取り可否を制御します", "en": "Controls whether AI can read non-handed-over windows"},
    "pol.read_scope.flagged": {"ja": "許可フラグ付きのみ (flagged_only)", "en": "Flagged Windows Only"},
    "pol.read_scope.all": {"ja": "全ウィンドウ (all_windows)", "en": "All Windows"},
    "pol.overlay_default.title": {"ja": "AI ウィンドウオーバーレイを既定で許可", "en": "Allow AI Window Overlays by Default"},
    "pol.overlay_default.sub": {
        "ja": "AI が閲覧可能なウィンドウ上に透明な注釈（文字・画像・図形）を描画することを既定で許可します（各チャットのカスタム指示からも個別に ON/OFF 切替可能）",
        "en": "Allow AI to draw transparent click-through annotations (text, images, shapes) on readable windows by default (can also be toggled per chat in Custom Instructions)",
    },
    "pol.group.dirs": {"ja": "隔離コンソール許可ディレクトリ", "en": "Allowed Console Directories"},
    "pol.group.dirs.desc": {
        "ja": "専用 bwrap コンソールへマウントするフォルダと権限（RW / RO / Deny）",
        "en": "Folders mounted into the isolated bwrap console with RW / RO / Deny rules",
    },
    "pol.dirs.add": {"ja": "フォルダを追加…", "en": "Add Folder…"},
    "pol.dirs.empty": {"ja": "許可ディレクトリがありません", "en": "No allowed directories configured"},
    "pol.group.io": {"ja": "コンソール・ネットワーク・クリップボード", "en": "Console, Network & Clipboard"},
    "pol.net.title": {"ja": "コンソールからのネットワーク通信", "en": "Console Network Access"},
    # Autonomous Chat, Parallelism & History TTL
    "plat.group.autonomy": {
        "ja": "チャット自律実行・並列処理・履歴保持",
        "en": "Chat Autonomy, Parallelism & History",
    },
    "plat.autonomous.title": {
        "ja": "自律タスク完遂モード（基本設定）",
        "en": "Autonomous Task Mode (Default)",
    },
    "plat.autonomous.sub": {
        "ja": "1 命令で計画・実行・検証・必要時の質問応答まで自動継続して完遂を目指します（各チャットでも個別に切替可能）",
        "en": "Auto-continue multi-step tasks end-to-end with progress logs, pause wait, and user handoff (can also be toggled per chat)",
    },
    "plat.max_cycles.title": {
        "ja": "自律モードの最大継続サイクル数",
        "en": "Autonomous Mode Max Cycles",
    },
    "plat.max_cycles.sub": {
        "ja": "上限到達時は進捗を報告しユーザーに続行を確認します（1 サイクル最大 50 ステップ、0 = 無制限）",
        "en": "Ask user before continuing once this many 50-step cycles run (0 = unlimited)",
    },
    "plat.max_parallel.title": {
        "ja": "最大並列チャットスレッド数",
        "en": "Max Parallel Chat Threads",
    },
    "plat.max_parallel.sub": {
        "ja": "通常モード時にバックグラウンドで同時実行できるスレッド上限（Boost 中は安全のため常に 1 本ずつ直列実行）",
        "en": "Maximum background chat threads running concurrently (Boost Mode always runs serially 1 at a time)",
    },
    "plat.history_ttl.title": {
        "ja": "未使用チャット履歴の自動削除（日数）",
        "en": "Auto-Delete Inactive Chats (Days)",
    },
    "plat.history_ttl.sub": {
        "ja": "最終利用日時（閲覧または送受信）から指定日数経過した未ピン留めスレッドを自動削除（0 = 無効）",
        "en": "Automatically delete unpinned threads idle longer than this many days since last view/message (0 = disabled)",
    },
    "pol.clip_r.title": {"ja": "AI クリップボード読み取り", "en": "AI Clipboard Read"},
    "pol.clip_w.title": {"ja": "AI クリップボード書き込み", "en": "AI Clipboard Write"},
    "pol.adv.title": {"ja": "詳細ルール（コマンド・GUI 入力）", "en": "Advanced Rules (Commands & GUI Input)"},
    "pol.adv.sub": {"ja": "正規表現コマンドルールや GUI 入力の既定アクションを編集します", "en": "Edit regex command rules and default GUI input decisions"},
    "pol.cmd_default.title": {"ja": "既定のコマンド実行ポリシー", "en": "Default Command Policy"},
    "pol.cmd_default.sub": {
        "ja": "AI がコンソールコマンド（console_exec）を実行するときの確認要否",
        "en": "Whether to ask before AI runs console commands (console_exec)",
    },
    "pol.cmd_timeout.title": {"ja": "コマンド既定タイムアウト (ms)", "en": "Default Command Timeout (ms)"},
    "pol.gui_default.title": {"ja": "既定の GUI 入力ポリシー", "en": "Default GUI Input Policy"},
    "pol.shortcut_dec.title": {"ja": "危険ショートカット（Ctrl+Q / Alt+F4 等）", "en": "Sensitive Shortcuts (Ctrl+Q, Alt+F4…)"},
    "pol.cmd_rules.add": {"ja": "コマンドルールを追加", "en": "Add Command Rule"},
    "pol.cmd_rules.pattern": {"ja": "正規表現パターン (例: ^git\\s+push)", "en": "Regex pattern (e.g. ^git\\s+push)"},
    "pol.cmd_rules.reason": {"ja": "理由（任意）", "en": "Reason (optional)"},
    # Handover & Sandbox
    "ho.group.modes": {"ja": "高権限アプリの譲渡動作", "en": "High-Privilege Handover"},
    "ho.group.modes.desc": {
        "ja": "ファイルマネージャ（Nautilus）や対応 Wayland 端末（Ptyxis / kgx / Alacritty / Kitty / Foot / Ghostty / WezTerm / Konsole）を隔離起動します。非対応端末（xterm / GNOME Terminal 等）は代替端末で隔離起動、その他高権限アプリは警告付き直接譲渡となります。",
        "en": "Isolates Nautilus and supported Wayland terminals (Ptyxis, kgx, Alacritty, Kitty, Foot, Ghostty, WezTerm, Konsole). Unsupported terminals (e.g. xterm, GNOME Terminal) fall back to a supported Wayland terminal; other high-privilege apps warn before direct handover.",
    },
    "ho.nautilus.title": {"ja": "Nautilus の譲渡モード", "en": "Nautilus Handover Mode"},
    "ho.terminal.title": {"ja": "端末（Terminal）の譲渡モード", "en": "Terminal Handover Mode"},
    "ho.mode.ask": {"ja": "毎回確認 (ask)", "en": "Ask Every Time"},
    "ho.mode.sandbox": {"ja": "自動で隔離起動 (sandbox_clone)", "en": "Auto Sandbox Clone"},
    "ho.mode.direct": {"ja": "そのまま譲渡 (direct)", "en": "Direct Handover"},
    "ho.dir_mode.title": {"ja": "隔離起動時の既定アクセス権", "en": "Default Sandbox Access"},
    "ho.dir_mode.rw": {"ja": "読み書き (RW)", "en": "Read & Write (RW)"},
    "ho.dir_mode.ro": {"ja": "読み取り専用 (RO)", "en": "Read-Only (RO)"},
    "ho.shared.title": {"ja": "Shared モードにも隔離確認を適用", "en": "Apply Handover Rules to Shared"},
    "ho.warn_confirm.title": {"ja": "高権限アプリの直接譲渡時に確認警告を表示", "en": "Warn Before Direct High-Privilege Handover"},
    "ho.warn_badge.title": {"ja": "フル権限譲渡ウィンドウに警告バッジを表示", "en": "Show Full-Host Warning Badge"},
    "ho.inherit.title": {"ja": "AI が起動した子ウィンドウの所有権継承", "en": "AI-Spawned Child Window Inheritance"},
    "ho.inherit.sandboxed": {"ja": "隔離ウィンドウ内のみ継承 (sandboxed_only)", "en": "Sandboxed Windows Only"},
    "ho.inherit.all": {"ja": "すべての AI 子ウィンドウを継承 (all_ai_spawned)", "en": "All AI-Spawned Windows"},
    "ho.inherit.off": {"ja": "継承しない (off)", "en": "Off"},
    "ho.adv.mask.title": {"ja": "機密ディレクトリ保護（$HOME マスク）", "en": "Sensitive Home Directory Masking"},
    "ho.adv.mask.sub": {
        "ja": "$HOME 全体をマウントした際も認証情報フォルダを自動遮断します",
        "en": "Auto-mask credential folders with empty tmpfs when $HOME is mounted",
    },
    "ho.mask.enable": {"ja": "機密ディレクトリを自動マスクする", "en": "Auto-Mask Sensitive $HOME Dirs"},
    "ho.mask.add_hint": {"ja": "$HOME からの相対パス (例: .kube)", "en": "Relative path under $HOME (e.g. .kube)"},
    # Boost Mode
    "boost.group.title": {"ja": "Boost モード（デスクトップ全体掌握）", "en": "Boost Mode (Full-Desktop Control)"},
    "boost.group.desc": {
        "ja": "Boost 有効時の隔離コンソールおよび AI 起動アプリのサンドボックス範囲",
        "en": "Sandbox scope for console and AI-launched apps while Boost mode is active",
    },
    "boost.sandbox.title": {"ja": "Boost 時のサンドボックス方針", "en": "Boost Sandbox Policy"},
    "boost.sandbox.sub": {
        "ja": "いずれのモードでも Muta 設定保護・パスワード遮断・緊急停止は維持されます",
        "en": "Muta Settings protection, password redaction, and kill switch always remain enforced",
    },
    "boost.sandbox.follow": {"ja": "通常ポリシーに従う (follow_policy)", "en": "Follow Normal Policy (follow_policy)"},
    "boost.sandbox.home": {"ja": "$HOME + 通常ポリシー (home_plus_policy)", "en": "$HOME + Normal Policy (home_plus_policy)"},
    "boost.sandbox.unrestricted": {"ja": "無制限・bwrap 無効 (unrestricted)", "en": "Unrestricted / No bwrap (unrestricted)"},
    # Apps & Security
    "apps.group.shared": {"ja": "Shared モード動作", "en": "Shared Mode Behavior"},
    "apps.auto_resume.title": {"ja": "人間操作後の自動再開タイマー (秒)", "en": "Auto-Resume After Human Input (sec)"},
    "apps.auto_resume.sub": {"ja": "0 = 手動再開のみ", "en": "0 = Manual resume only"},
    "apps.read_rules.title": {"ja": "アプリ別 読み取りルール", "en": "Per-App Read Rules"},
    "apps.read_rules.sub": {"ja": "パスワードマネージャ等の AI 読み取り可否を glob で指定", "en": "Allow / ask / deny AI reading by app_id glob pattern"},
    "apps.input_rules.title": {"ja": "アプリ別 入力ルール", "en": "Per-App Input Rules"},
    "apps.input_rules.sub": {"ja": "特定アプリへの AI 入力操作を glob で制限", "en": "Allow / ask / deny AI input by app_id glob pattern"},
    "apps.hp.title": {"ja": "高権限アプリ一覧（警告・隔離対象）", "en": "High-Privilege App Patterns"},
    "apps.hp.sub": {"ja": "譲渡時に隔離起動や警告の対象となる app_id パターン", "en": "app_id glob patterns treated as high-privilege apps"},
    "apps.pass.title": {"ja": "Shared パススルー対象アプリ", "en": "Shared Passthrough Apps"},
    "apps.pass.sub": {"ja": "Shared モードで人間操作を自動一時停止しないアプリ", "en": "Apps where human input does not pause AI in Shared mode"},
    "apps.pattern_hint": {"ja": "app_id パターン (例: *firefox*)", "en": "app_id glob (e.g. *firefox*)"},
    "apps.protected_note": {
        "ja": "※ Muta 設定ウィンドウ自体は常に AI からの読み取り・操作・譲渡が禁止されています。",
        "en": "Note: The Muta Settings window itself is unconditionally protected from AI read, input, and handover.",
    },
    # Common decisions & buttons
    "dec.allow": {"ja": "許可 (allow)", "en": "Allow"},
    "dec.ask": {"ja": "確認 (ask)", "en": "Ask"},
    "dec.deny": {"ja": "拒否 (deny)", "en": "Deny"},
    "dir.rw": {"ja": "読み書き (RW)", "en": "RW"},
    "dir.ro": {"ja": "読取専用 (RO)", "en": "RO"},
    "dir.deny": {"ja": "遮断 (Deny)", "en": "Deny"},
    "btn.add": {"ja": "追加", "en": "Add"},
    "btn.remove": {"ja": "削除", "en": "Remove"},
    "btn.edit": {"ja": "編集", "en": "Edit"},
    "btn.save": {"ja": "保存", "en": "Save"},
    "btn.cancel": {"ja": "キャンセル", "en": "Cancel"},
    "btn.copy": {"ja": "コピー", "en": "Copy"},
    "btn.close": {"ja": "閉じる", "en": "Close"},
    "btn.move_up": {"ja": "上へ移動", "en": "Move Up"},
    "btn.move_down": {"ja": "下へ移動", "en": "Move Down"},
    "status.copied": {"ja": "クリップボードにコピーしました", "en": "Copied to clipboard"},
    # Custom Instructions
    "inst.group.rules": {"ja": "カスタム指示ルール", "en": "Custom Instruction Rules"},
    "inst.group.rules.desc": {
        "ja": "有効にしたルールが一覧の上から順に連結され、サイドバーチャットの全ドライバへ適用されます（保存先: ~/.config/muta/instructions.toml）",
        "en": "Enabled rules are combined from top to bottom and applied to all Sidebar Chat drivers (stored in ~/.config/muta/instructions.toml)",
    },
    "inst.rules.add": {"ja": "ルールを追加", "en": "Add Rule"},
    "inst.rules.empty": {"ja": "カスタム指示ルールはまだありません", "en": "No custom instruction rules yet"},
    "inst.rules.empty.sub": {
        "ja": "「ルールを追加」から、応答スタイルや作業方針などを登録できます",
        "en": "Click “Add Rule” to create reusable behavior, tone, or workflow instructions",
    },
    "inst.scope.always": {"ja": "常時（グローバル）", "en": "Always (Global)"},
    "inst.scope.boost": {"ja": "Boost モード有効時のみ", "en": "Boost Mode Only"},
    "inst.badge.boost": {"ja": "Boost", "en": "Boost"},
    "inst.dialog.add_title": {"ja": "ルールを追加", "en": "Add Rule"},
    "inst.dialog.edit_title": {"ja": "ルールを編集", "en": "Edit Rule"},
    "inst.dialog.name": {"ja": "ルール名", "en": "Rule Name"},
    "inst.dialog.scope": {"ja": "適用条件", "en": "Scope"},
    "inst.dialog.enabled": {"ja": "このルールを有効にする", "en": "Enable Rule"},
    "inst.dialog.content": {"ja": "指示内容", "en": "Instruction Content"},
    "inst.dialog.content_hint": {
        "ja": "AI に常に守らせたいルールや回答スタイルを記述してください…",
        "en": "Write instructions, preferences, or constraints for the AI…",
    },
    "inst.err.empty_name": {"ja": "ルール名を入力してください", "en": "Please enter a rule name"},
    "inst.err.too_large": {
        "ja": "カスタム指示の合計サイズが上限 (64 KB) を超えています",
        "en": "Total custom instructions size exceeds the 64 KB limit",
    },
    "inst.warn.large": {
        "ja": "指示が長文です（コンテキスト消費が増える場合があります）",
        "en": "Instructions are getting long and may consume extra context tokens",
    },
    "inst.group.preview": {"ja": "実効プロンプト プレビュー", "en": "Effective Prompt Preview"},
    "inst.group.preview.desc": {
        "ja": "現在の設定で AI に渡されるシステムプロンプト全体の合成結果を確認できます",
        "en": "Inspect the final composed system prompt sent to the active AI backend",
    },
    "inst.preview.normal": {"ja": "通常時", "en": "Normal"},
    "inst.preview.boost": {"ja": "Boost 時", "en": "Boost"},
    "inst.preview.meta": {
        "ja": "ドライバ種別: {kind} ・ 有効ルール: {rules} 件 ・ 合計: {chars} 文字 ({bytes} / 64 KB)",
        "en": "Driver kind: {kind} · Active rules: {rules} · Total: {chars} chars ({bytes} / 64 KB)",
    },
    "inst.group.advanced": {"ja": "高度な設定（標準システムプロンプト）", "en": "Advanced (Built-in System Prompt)"},
    "inst.adv.title": {"ja": "Muta 標準システムプロンプトの上書き・無効化", "en": "Override or Disable Built-in Prompt"},
    "inst.adv.sub": {
        "ja": "既定は「追記」です。置換・無効化を選んでも共有中ウィンドウ ID 等の動的コンテキストは維持されます",
        "en": "Defaults to Append. Dynamic context (attached window IDs, Boost status) is always preserved",
    },
    "inst.mode.title": {"ja": "標準システムプロンプトの扱い", "en": "Built-in Prompt Mode"},
    "inst.mode.append": {"ja": "追記（既定：Muta 標準 ＋ カスタム指示）", "en": "Append (Default: Muta Built-in + Custom)"},
    "inst.mode.replace": {"ja": "置換（専用ベーステキスト ＋ カスタム指示）", "en": "Replace (Custom Base Text + Custom Rules)"},
    "inst.mode.disable": {"ja": "無効化（標準プロンプトなし・カスタム指示のみ）", "en": "Disable (Omit Built-in Prompt)"},
    "inst.builtin.title": {"ja": "Muta 標準システムプロンプトを確認", "en": "Inspect Muta Built-in Prompt"},
    "inst.builtin.sub": {
        "ja": "上書き・置換時のたたき台として標準プロンプト全文を閲覧・コピーできます",
        "en": "View or copy the current built-in system prompt as a starting point",
    },
    "inst.builtin.view": {"ja": "閲覧…", "en": "View…"},
    "inst.builtin.dialog_title": {"ja": "Muta 標準システムプロンプト", "en": "Muta Built-in System Prompt"},
    "inst.builtin.load_to_override": {"ja": "置換テキストへ流し込む", "en": "Load into Replacement"},
    "inst.override.title": {"ja": "ベース置換テキスト（「置換」モード時に使用）", "en": "Base Replacement Text (Used in Replace Mode)"},
    "inst.override.save": {"ja": "置換テキストを保存", "en": "Save Replacement"},
    "inst.override.loaded": {"ja": "標準プロンプトを置換欄へ読み込みました（保存してください）", "en": "Loaded built-in prompt into replacement field (click Save)"},
}


def tr(lang: ResolvedLang, key: str) -> str:
    entry = _STRINGS.get(key)
    if not entry:
        return key
    return entry.get(lang) or entry.get("en") or key
