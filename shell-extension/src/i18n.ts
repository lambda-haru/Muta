import GLib from 'gi://GLib';

import type { UiLanguage } from './types.js';

export type ResolvedLang = 'ja' | 'en';

export function resolveUiLang(setting: UiLanguage = 'auto'): ResolvedLang {
  if (setting === 'ja') return 'ja';
  if (setting === 'en') return 'en';
  try {
    const langs = GLib.get_language_names?.() ?? [];
    for (const raw of langs) {
      const low = String(raw || '').toLowerCase();
      if (!low || low === 'c' || low === 'posix') continue;
      return low.startsWith('ja') ? 'ja' : 'en';
    }
  } catch {
    // Fallback below
  }
  const envLang = (GLib.getenv('LC_ALL') || GLib.getenv('LC_MESSAGES') || GLib.getenv('LANG') || '').toLowerCase();
  return envLang.startsWith('ja') ? 'ja' : 'en';
}

const STRINGS: Record<string, Record<ResolvedLang, string>> = {
  'tab.windows': { ja: 'Windows', en: 'Windows' },
  'tab.console': { ja: 'Console', en: 'Console' },
  'tab.chat': { ja: 'Chat', en: 'Chat' },
  'hdr.kill': { ja: 'KILL', en: 'KILL' },
  'hdr.kill_notify_title': { ja: 'Muta 緊急停止', en: 'Muta Emergency Stop' },
  'hdr.kill_notify_body': {
    ja: 'AI seat1 の入力をリセットし、Shared ウィンドウを一時停止しました。',
    en: 'AI seat1 input reset & shared windows paused.',
  },
  'quick.mode': { ja: '表示モード', en: 'Sidebar Mode' },
  'quick.mode.overlay': { ja: 'Overlay', en: 'Overlay' },
  'quick.mode.push': { ja: 'Push', en: 'Push' },
  'quick.scope': { ja: 'AI 読取範囲', en: 'Read Scope' },
  'quick.scope.flagged': { ja: '許可のみ', en: 'Flagged' },
  'quick.scope.all': { ja: '全ウィンドウ', en: 'All' },
  'quick.profile': { ja: 'プロファイル', en: 'Profile' },
  'quick.settings': { ja: '詳細設定を開く…', en: 'Open Settings…' },
  'quick.clamshell': { ja: 'Clamshell (スリープ防止)', en: 'Clamshell (Keep Awake)' },
  'quick.clamshell.on': { ja: 'ON', en: 'ON' },
  'quick.clamshell.off': { ja: 'OFF', en: 'OFF' },
  'quick.display_off': { ja: '画面消灯 (AI 継続)', en: 'Screen Off (AI Keeps Running)' },
  'quick.display_off.btn': { ja: '消灯する', en: 'Turn Off' },
  'quick.display_off.wake': { ja: '復帰する', en: 'Wake' },
  'quick.boost': { ja: 'Boost (全体掌握)', en: 'Boost (Full Desktop)' },
  'quick.boost.on': { ja: 'ON', en: 'ON' },
  'quick.boost.off': { ja: 'OFF', en: 'OFF' },
  // Boost Mode banner & confirm dialog
  'boost.banner.active': { ja: '⚡ BOOST 有効（全体掌握）', en: '⚡ BOOST ACTIVE (Full Desktop)' },
  'boost.banner.paused': { ja: '⚡ BOOST 一時停止中（人間介入）', en: '⚡ BOOST PAUSED (Human Active)' },
  'boost.btn.pause': { ja: '一時停止', en: 'Pause' },
  'boost.btn.resume': { ja: '再開', en: 'Resume' },
  'boost.btn.stop': { ja: 'Boost 終了', en: 'Stop Boost' },
  'boost.confirm.title': { ja: '⚡ Boost モードを有効にしますか？', en: '⚡ Enable Boost Mode?' },
  'boost.confirm.desc': {
    ja: '保護対象を除く全ウィンドウを Shared に切り替え、AI によるアプリ起動・画面キャプチャ・ウィンドウ管理・グローバルショートカットを許可します。人間の操作で全体が一時停止し、Super+Shift+Escape で即時終了できます。',
    en: 'Switches all non-protected windows to Shared and enables AI app launch, full-screen capture, window management, and global shortcuts. Human input pauses all Boost windows; Super+Shift+Escape stops immediately.',
  },
  'boost.confirm.sandbox': { ja: 'サンドボックス方針: {mode}', en: 'Sandbox policy: {mode}' },
  'boost.confirm.sandbox_label': { ja: '権限（サンドボックス方針）:', en: 'Sandbox permission:' },
  'boost.confirm.enable': { ja: 'Boost を開始', en: 'Start Boost' },
  'boost.confirm.cancel': { ja: 'キャンセル', en: 'Cancel' },
  'boost.sandbox.follow_policy': { ja: '通常ポリシー (follow_policy)', en: 'Follow Policy' },
  'boost.sandbox.home_plus_policy': { ja: '$HOME + 通常ポリシー', en: '$HOME + Policy' },
  'boost.sandbox.unrestricted': { ja: '無制限 (unrestricted)', en: 'Unrestricted' },
  'boost.sandbox.short.follow_policy': { ja: '通常', en: 'Policy' },
  'boost.sandbox.short.home_plus_policy': { ja: '$HOME', en: '$HOME' },
  'boost.sandbox.short.unrestricted': { ja: '無制限', en: 'Full' },
  'boost.sandbox.hint.follow_policy': {
    ja: 'コンソールと Nautilus / 端末を許可ディレクトリのみに bwrap 隔離（sudo 不可）',
    en: 'Sandboxes console, Nautilus & terminals to allowed policy dirs (bwrap; no sudo)',
  },
  'boost.sandbox.hint.home_plus_policy': {
    ja: 'コンソールと Nautilus / 端末を $HOME + 許可ディレクトリに bwrap 隔離（.ssh 等は自動マスク）',
    en: 'Sandboxes console, Nautilus & terminals to $HOME + policy dirs (sensitive folders masked)',
  },
  'boost.sandbox.hint.unrestricted': {
    ja: '⚠ bwrap 無効（Nautilus / 端末もホスト直接共有・sudo 可。Muta 設定保護と緊急停止は維持）',
    en: '⚠ bwrap disabled (host Nautilus/terminals shared directly & sudo; Muta Settings & kill switch remain protected)',
  },
  'boost.notify.on': { ja: 'Boost モードを開始しました。Super+Shift+Escape で即時終了できます。', en: 'Boost Mode enabled. Press Super+Shift+Escape anytime to stop.' },
  'boost.notify.off': { ja: 'Boost モードを終了し、ウィンドウ所有権を元に戻しました。', en: 'Boost Mode stopped and window ownership restored.' },
  // Top bar indicator
  'indicator.boost': { ja: 'Muta ⚡BOOST', en: 'Muta ⚡BOOST' },
  'indicator.boost_paused': { ja: 'Muta ⚡PAUSED', en: 'Muta ⚡PAUSED' },
  'indicator.clamshell': { ja: 'Muta ☕', en: 'Muta ☕' },
  // Windows tab
  'win.title': { ja: 'ウィンドウ一覧', en: 'Managed Windows' },
  'win.empty': { ja: '管理対象のウィンドウはありません。', en: 'No open windows.' },
  'win.protected': { ja: '保護済み', en: 'Protected' },
  'win.denied': { ja: 'ポリシー拒否', en: 'Policy Denied' },
  'win.full_host': { ja: 'フル権限', en: 'FULL HOST' },
  'win.paused': { ja: '一時停止中', en: 'PAUSED' },
  'win.readable': { ja: '読取可', en: 'Read' },
  'win.btn.user': { ja: 'User', en: 'User' },
  'win.btn.ai': { ja: 'AI', en: 'AI' },
  'win.btn.shared': { ja: 'Shared', en: 'Shared' },
  'win.btn.read': { ja: 'Read', en: 'Read' },
  'win.btn.global': { ja: '🌐 Global', en: '🌐 Global' },
  'win.badge.global': { ja: '🌐 GLOBAL', en: '🌐 GLOBAL' },
  'win.badge.overlay': { ja: '✦ OVERLAY ({n})', en: '✦ OVERLAY ({n})' },
  'win.btn.clear_overlay': { ja: 'オーバーレイ消去', en: 'Clear Overlay' },
  'win.btn.clear_all_overlays': { ja: '全オーバーレイ消去', en: 'Clear Overlays' },
  'win.btn.min': { ja: '最小化', en: 'Min' },
  'win.btn.unmin': { ja: '復元', en: 'Show' },
  // Handover cards
  'ho.busy.title': { ja: '実行中コマンドあり', en: 'Running Command Detected' },
  'ho.busy.sub': {
    ja: '隔離環境内で {procs} が実行中です。終了して元のウィンドウへ戻しますか？',
    en: '{procs} is still running inside the sandbox. Terminate and restore the original window?',
  },
  'ho.busy.force': { ja: '終了して元へ戻す', en: 'Terminate & Restore' },
  'ho.title': { ja: '高権限アプリの譲渡', en: 'High-Privilege Handover' },
  'ho.desc.sandbox': {
    ja: 'そのまま渡すとホスト全体へアクセス可能になります。現在のフォルダのみに限定して隔離起動（置き換え）できます。',
    en: 'Direct handover grants full host access. You can launch an isolated sandbox clone restricted to the current folder.',
  },
  'ho.desc.direct': {
    ja: 'そのまま渡すとホスト全体へアクセス可能になります。続行しますか？',
    en: 'Direct handover grants full host access. Continue?',
  },
  'ho.path.hint': {
    ja: '隔離マウントするディレクトリパス (例: ~/work)',
    en: 'Directory path to mount in sandbox (e.g. ~/work)',
  },
  'ho.path.undetected': {
    ja: '現在のディレクトリを自動特定できませんでした。パスを確認・入力してください。',
    en: 'Could not auto-detect the current directory. Please verify or enter the path.',
  },
  'ho.fallback_terminal': {
    ja: 'ℹ {app} は Wayland 隔離起動に直接非対応のため、隔離時は代わりに {fallback} で起動します。',
    en: 'ℹ {app} cannot run directly in the Wayland sandbox; sandbox mode will open in {fallback} instead.',
  },
  'ho.path.empty_err': {
    ja: '隔離起動するディレクトリパスを入力してください。',
    en: 'Please enter a directory path for sandbox launch.',
  },
  'ho.err.launch': { ja: '隔離起動失敗', en: 'Sandbox launch failed' },
  'ho.err.auto_launch': { ja: '自動隔離起動に失敗しました', en: 'Auto sandbox launch failed' },
  'ho.btn.rw': { ja: '隔離起動 (RW)', en: 'Sandbox (RW)' },
  'ho.btn.ro': { ja: '隔離起動 (RO)', en: 'Sandbox (RO)' },
  'ho.btn.direct': { ja: 'そのまま渡す (フル権限)', en: 'Direct Handover (Full Access)' },
  'ho.btn.cancel': { ja: 'キャンセル', en: 'Cancel' },
  'ho.btn.suppress': {
    ja: '次回からこの確認を表示しない (direct へ変更)',
    en: 'Do not ask again (switch to direct)',
  },
  // Approvals
  'appr.approve': { ja: '許可', en: 'Approve' },
  'appr.allow_once': { ja: '今回のみ許可', en: 'Allow Once' },
  'appr.allow_thread': { ja: 'このスレッド中は許可', en: 'Allow for This Chat' },
  'appr.deny': { ja: '拒否', en: 'Deny' },
  'appr.reclaim_all': { ja: 'すべて User へ戻す', en: 'Reclaim all to User' },
  'appr.wait': { ja: '再接続を待つ', en: 'Wait for reconnect' },
  'appr.path.ro_temp': { ja: 'RO (一時)', en: 'RO (Temp)' },
  'appr.path.rw_temp': { ja: 'RW (一時)', en: 'RW (Temp)' },
  'appr.path.ro_persist': { ja: 'RO (永続)', en: 'RO (Persist)' },
  'appr.path.rw_persist': { ja: 'RW (永続)', en: 'RW (Persist)' },
  // Console tab
  'con.title': { ja: '隔離コンソール (bwrap)', en: 'Isolated Console (bwrap)' },
  'con.title_thread': { ja: '隔離コンソール ({id})', en: 'Isolated Console ({id})' },
  'con.open_term': { ja: '端末で開く', en: 'Open Terminal' },
  'con.empty': {
    ja: '(待機中。下の入力欄から実行するか外部端末で開けます)',
    en: '(Ready. Run a command below or open in an external terminal.)',
  },
  'con.hint': { ja: 'コマンドを入力…', en: 'Enter shell command…' },
  'con.run': { ja: '実行', en: 'Run' },
  // Chat tab
  'chat.new_title': { ja: '新しいチャット', en: 'New Chat' },
  'chat.history': { ja: '履歴', en: 'History' },
  'chat.back': { ja: '戻る', en: 'Back' },
  'chat.new': { ja: '新規', en: 'New' },
  'chat.history_title': { ja: 'セッション履歴', en: 'Sessions' },
  'chat.history_empty': { ja: '保存されたセッション履歴はまだありません。', en: 'No saved sessions yet.' },
  'chat.history_count': { ja: '{n}件', en: '{n} msgs' },
  'chat.history_wins': { ja: '🪟 {n}', en: '🪟 {n}' },
  'chat.history_inst': { ja: '指示あり', en: 'Custom' },
  'chat.history_ctx': { ja: '文脈継続可', en: 'Resumable' },
  'chat.welcome_sub': {
    ja: 'AI に渡したウィンドウの並列操作や、隔離コンソールでの作業を指示できます。',
    en: 'Ask Muta AI to operate AI-owned windows in parallel or run tasks in the isolated console.',
  },
  'chat.starter.1': {
    ja: 'AI に渡しているウィンドウ一覧と状態を確認して',
    en: 'Inspect all AI-visible windows and their current state',
  },
  'chat.starter.2': {
    ja: 'AI ウィンドウをキャプチャして内容を要約して',
    en: 'Capture the AI window and summarize its contents',
  },
  'chat.starter.3': {
    ja: 'コンソールで現在の作業ディレクトリを確認して',
    en: 'Check the current working directory in the console',
  },
  'chat.entry_hint': { ja: 'Muta AI に指示を送る…', en: 'Message Muta AI…' },
  'chat.ctx_none': {
    ja: 'AI ウィンドウ未割当（Windows タブで AI / Shared を選択）',
    en: 'No AI windows assigned (select AI / Shared in Windows tab)',
  },
  'chat.ctx_overlay_title': {
    ja: 'コンテキスト ({n})',
    en: 'Context ({n})',
  },
  'chat.picker_title': { ja: 'モデル選択', en: 'Model' },
  'chat.thinking_level': { ja: '思考レベル', en: 'Thinking Level' },
  'chat.inst_pill': { ja: '指示', en: 'Rules' },
  'chat.inst_drawer_title': { ja: 'カスタム指示（このチャット）', en: 'Instructions (This Chat)' },
  'chat.inst_global_label': { ja: 'グローバルルール', en: 'Global Rules' },
  'chat.inst_global_empty': {
    ja: 'グローバルルール未登録（⚙ から設定できます）',
    en: 'No global rules yet (configure in ⚙ Settings)',
  },
  'chat.inst_mute_global': { ja: '一括無効', en: 'Mute All' },
  'chat.inst_muted_note': {
    ja: 'このチャットではグローバルルールを一時無効化しています',
    en: 'Global rules are muted for this chat',
  },
  'chat.inst_reset_global': { ja: '戻す', en: 'Reset' },
  'chat.inst_boost_tag': { ja: 'Boost', en: 'Boost' },
  'chat.inst_custom_tag': { ja: '個別', en: 'Custom' },
  'chat.inst_overlay_label': { ja: 'ウィンドウオーバーレイ', en: 'Window Overlay' },
  'chat.inst_overlay_on': { ja: '許可', en: 'ON' },
  'chat.inst_overlay_off': { ja: '無効', en: 'OFF' },
  'chat.inst_auto_label': { ja: '自律タスク完遂モード', en: 'Autonomous Task Mode' },
  'chat.inst_auto_on': { ja: 'ON', en: 'ON' },
  'chat.inst_auto_off': { ja: 'OFF', en: 'OFF' },
  // Autonomous progress log, mid-run queue & immediate steer
  'chat.activity_log_title': { ja: '作業ログ ({n}件)', en: 'Activity Log ({n})' },
  'chat.activity_live_title': { ja: '作業中 ({n}ステップ)', en: 'Working ({n} steps)' },
  'chat.queued_header': { ja: '追記キュー ({n})', en: 'Queued Follow-ups ({n})' },
  'chat.queued_send_now': { ja: '即時送信', en: 'Send Now' },
  'chat.queued_waiting_boost': {
    ja: '⏳ Boost モード実行中のため順番待ちしています（前のスレッド完了後に自動開始）',
    en: '⏳ Queued while another thread runs in Boost Mode (starts automatically next)',
  },
  'chat.queued_waiting_limit': {
    ja: '⏳ 並列実行上限に達しているため順番待ちしています（空き次第自動開始）',
    en: '⏳ Queued at parallel execution limit (starts automatically when a slot opens)',
  },
  'chat.queued_waiting_window': {
    ja: '⏳ ウィンドウ使用中のスレッド完了を待っています（解放され次第自動開始）',
    en: '⏳ Waiting for another thread to release overlapping windows (starts automatically)',
  },
  // Human-in-the-loop question / action handoff card
  'chat.ask_question_title': { ja: '❓ AI からの質問', en: '❓ Question from AI' },
  'chat.ask_action_title': { ja: '🖐️ ユーザー操作のお願い', en: '🖐️ Manual Action Requested' },
  'chat.ask_handoff_private': {
    ja: '🔒 「{win}」をプライバシー保護のため User（非閲覧）へ一時切替しました。完了後に自動で AI へ戻ります。',
    en: '🔒 Temporarily switched "{win}" to private User mode. Ownership will restore to AI when done.',
  },
  'chat.ask_handoff_shared': {
    ja: '🤝 「{win}」を Shared（一時停止）へ一時切替しました。完了後に自動で AI へ戻ります。',
    en: '🤝 Temporarily switched "{win}" to paused Shared mode. Ownership will restore to AI when done.',
  },
  'chat.ask_done_btn': { ja: '操作完了して続行', en: 'Done & Continue' },
  'chat.ask_submit_btn': { ja: '回答を送信', en: 'Send Answer' },
  'chat.ask_cancel_btn': { ja: '見送る / キャンセル', en: 'Decline / Cancel' },
  'chat.ask_hint': { ja: '回答を入力（下のチャット欄からも送信可）…', en: 'Type your reply (or send from chat input below)…' },
  'chat.ask_notify_title': { ja: 'Muta AI が応答を待っています', en: 'Muta AI is waiting for your input' },
  // Overlapping window conflict prompt
  'chat.conflict_title': { ja: '🔒 他スレッドがウィンドウを使用中', en: '🔒 Window Locked by Another Thread' },
  'chat.conflict_desc': {
    ja: '以下のウィンドウは別スレッドが実行中のためロックされています：\n{list}',
    en: 'These windows are locked by currently running thread(s):\n{list}',
  },
  'chat.conflict_wait': { ja: '完了待ちでキュー開始', en: 'Queue & Wait for Completion' },
  'chat.conflict_exclude': { ja: '重複ウィンドウを除いて即開始', en: 'Start Now Without Overlapping Windows' },
  // History badges, pin, TTL & pagination
  'chat.history_running': { ja: '● 実行中', en: '● Running' },
  'chat.history_waiting': { ja: '❓ 回答待ち', en: '❓ Waiting' },
  'chat.history_queued': { ja: '⏳ 待機中', en: '⏳ Queued' },
  'chat.history_unread': { ja: '● 未読', en: '● Unread' },
  'chat.history_pin': { ja: '📌', en: '📌' },
  'chat.history_unpin': { ja: 'ピン留め中', en: 'Pinned' },
  'chat.history_expires_days': { ja: 'あと{d}日', en: '{d}d left' },
  'chat.history_expires_today': { ja: 'まもなく削除', en: 'Expires soon' },
  'chat.load_older': { ja: '↑ 過去のメッセージを読み込む（残り {n} 件）', en: '↑ Load older messages ({n} more)' },
  'chat.inst_thread_label': { ja: 'このチャット専用の追加指示', en: 'Chat-Specific Addendum' },
  'chat.inst_thread_hint': {
    ja: 'このチャットだけの前提や出力形式を記述（Enter で改行・自動保存）…',
    en: 'Add instructions for this chat only (Enter for newline, auto-saved)…',
  },
  'chat.inst_clear': { ja: 'クリア', en: 'Clear' },
  'chat.inst_saved': { ja: '自動保存済み', en: 'Saved' },
  'chat.inst_saving': { ja: '保存中…', en: 'Saving…' },
  'chat.inst_open_settings': { ja: 'グローバル設定を開く', en: 'Open Global Settings' },
  'chat.copy': { ja: 'コピー', en: 'Copy' },
  'chat.copied': { ja: 'コピー済 ✓', en: 'Copied ✓' },
  'chat.wrap': { ja: '折返し', en: 'Wrap' },
  'chat.stop': { ja: '停止', en: 'Stop' },
  // Titlebar window right-click menu (Muta AI submenu)
  'wmenu.muta': { ja: 'Muta AI', en: 'Muta AI' },
  'wmenu.to_ai': { ja: 'AI に渡す', en: 'Hand over to AI' },
  'wmenu.to_shared': { ja: 'AI と共有 (Shared)', en: 'Share with AI (Shared)' },
  'wmenu.to_user': { ja: 'User に戻す', en: 'Reclaim to User' },
  'wmenu.switch_ai': { ja: 'AI 専用にする', en: 'Switch to AI Only' },
  'wmenu.switch_shared': { ja: 'Shared に切替', en: 'Switch to Shared' },
  'wmenu.resume_ai': { ja: 'AI を再開', en: 'Resume AI' },
  'wmenu.allow_read': { ja: 'AI に読み取り許可', en: 'Allow AI to Read' },
  'wmenu.clear_overlay': { ja: 'オーバーレイを消去', en: 'Clear Overlay' },
  'wmenu.minimize': { ja: '最小化', en: 'Hide' },
  'wmenu.move': { ja: '移動', en: 'Move' },
};

export function tr(lang: ResolvedLang, key: string, params?: Record<string, string | number>): string {
  const entry = STRINGS[key];
  let text = entry ? (entry[lang] ?? entry.en ?? key) : key;
  if (params) {
    for (const [k, v] of Object.entries(params)) {
      text = text.replace(`{${k}}`, String(v));
    }
  }
  return text;
}
