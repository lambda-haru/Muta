export type AiOwner = 'OWNER_USER' | 'OWNER_AI' | 'OWNER_SHARED';
export type Decision = 'allow' | 'ask' | 'deny';
export type DirMode = 'rw' | 'ro' | 'deny';
export type SandboxDirMode = 'rw' | 'ro';
export type HandoverMode = 'ask' | 'sandbox_clone' | 'direct';
export type InheritMode = 'off' | 'sandboxed_only' | 'all_ai_spawned';
export type PolicyProfile = 'strict' | 'balanced' | 'autonomous';
export type UiLanguage = 'auto' | 'ja' | 'en';
export type SidebarMode = 'overlay' | 'push';
export type BoostSandboxMode = 'follow_policy' | 'home_plus_policy' | 'unrestricted';

export interface WindowInfo {
  id: number;
  pid?: number;
  title: string;
  appId: string;
  owner: AiOwner;
  readable: boolean;
  paused: boolean;
  isXwayland: boolean;
  geometry: [number, number, number, number];
  metaWindow?: any;
}

export interface DirectoryRule {
  path: string;
  mode: DirMode;
}

export interface PolicyConfig {
  profile: PolicyProfile;
  ui?: {
    language: UiLanguage;
    sidebar_mode: SidebarMode;
    overlay_pinned: boolean;
    sidebar_width: number;
    font_size: number;
  };
  agent?: {
    driver: string;
    model: string;
    timeout_sec: number;
    openai_base_url?: string;
    claude_base_url?: string;
    autonomous_default?: boolean;
    autonomous_max_cycles?: number;
    max_parallel_threads?: number;
    history_ttl_days?: number;
  };
  boost?: {
    sandbox_mode: BoostSandboxMode;
  };
  directories: DirectoryRule[];
  console: {
    network: Decision;
    default_command: Decision;
    default_timeout_ms: number;
    command_rules: Array<{ pattern: string; decision: Decision; reason: string }>;
  };
  windows: {
    ai_read_scope: 'flagged_only' | 'all_windows';
    ai_overlay_default?: boolean;
    app_read_rules: Array<{ app_id_pattern: string; decision: Decision; reason: string }>;
    shared_passthrough_apps: string[];
    shared_auto_resume_sec: number;
    nautilus_handover_mode: HandoverMode;
    terminal_handover_mode: HandoverMode;
    sandbox_default_dir_mode: SandboxDirMode;
    apply_handover_to_shared: boolean;
    warn_high_privilege_confirm: boolean;
    warn_high_privilege_badge: boolean;
    mask_sensitive_home_dirs: boolean;
    sensitive_home_dirs: string[];
    high_privilege_apps: string[];
    inherit_ai_spawned_windows: InheritMode;
  };
  gui: {
    default_input: Decision;
    clipboard_read: Decision;
    clipboard_write: Decision;
    sensitive_shortcuts: string[];
    sensitive_shortcut_decision: Decision;
    app_input_rules: Array<{ app_id_pattern: string; decision: Decision; reason: string }>;
  };
}

export interface ApprovalRequest {
  reqId: string;
  category: string;
  summary: string;
  detail: Record<string, string>;
}

export interface ActivityLogItem {
  kind: string;
  text: string;
  timestamp?: string;
  tool?: string;
  status?: string;
  detail?: string;
}

export interface QueuedChatMessage {
  id: string;
  text: string;
  created_at: number;
}

export interface UserQuestionRequest {
  question_id: string;
  thread_id: string;
  kind: 'question' | 'action';
  prompt: string;
  choices: string[];
  allow_free_text: boolean;
  window_id: number;
  keep_readable: boolean;
  action_label: string;
  handoff_applied: boolean;
  handoff_target_owner: string;
  handoff_window_title: string;
  created_at: number;
}

export type ThreadRunStateKind = 'idle' | 'running' | 'waiting_user' | 'queued';

export interface ThreadRuntimeState {
  thread_id: string;
  state: ThreadRunStateKind;
  thinking_text: string;
  progress_items: ActivityLogItem[];
  queued_messages: QueuedChatMessage[];
  pending_question: UserQuestionRequest | null;
  locked_window_ids: number[];
  unread: boolean;
  queue_reason: string;
}

export interface WindowConflictItem {
  window_id: number;
  holder_thread_id: string;
  holder_title: string;
}

export interface ChatMessage {
  id?: string;
  role: string;
  text: string;
  meta: Record<string, string>;
  timestamp?: string;
  activity_log?: ActivityLogItem[];
  question_card?: Record<string, any>;
}

export interface WindowContextEntry {
  window_id: number;
  owner: AiOwner;
  readable: boolean;
  app_id: string;
  title: string;
  login_session: string;
}

export type SystemPromptMode = 'append' | 'replace' | 'disable';
export type InstructionRuleScope = 'always' | 'boost';

export interface InstructionRule {
  id: string;
  name: string;
  content: string;
  enabled: boolean;
  scope: InstructionRuleScope;
}

export interface InstructionsConfig {
  system_prompt_mode: SystemPromptMode;
  system_prompt_override: string;
  rules: InstructionRule[];
  total_bytes?: number;
  max_bytes?: number;
  warn_bytes?: number;
  driver_name?: string;
  driver_kind?: 'cli' | 'api';
}

export interface ChatThreadInstructions {
  disable_global: boolean;
  rule_overrides: Record<string, boolean>;
  custom_text: string;
  allow_overlay?: boolean | null;
  autonomous_mode?: boolean | null;
}

export type RgbaTuple = [number, number, number, number];

export interface OverlayItemBase {
  id: string;
  type: 'text' | 'image' | 'rect' | 'circle' | 'arrow' | 'line';
  opacity: number;
  z_index: number;
  ttl_ms: number;
}

export interface OverlayTextItem extends OverlayItemBase {
  type: 'text';
  x: number;
  y: number;
  text: string;
  font_size: number;
  bold: boolean;
  italic: boolean;
  monospace: boolean;
  color_rgba: RgbaTuple;
  bg_rgba: RgbaTuple | null;
  border_rgba: RgbaTuple | null;
  border_width: number;
  padding: number;
  border_radius: number;
  max_width: number;
  align: 'left' | 'center' | 'right';
  anchor: 'top_left' | 'top_right' | 'bottom_left' | 'bottom_right' | 'center';
  shadow: boolean;
}

export interface OverlayImageItem extends OverlayItemBase {
  type: 'image';
  x: number;
  y: number;
  width: number;
  height: number;
  natural_width: number;
  natural_height: number;
  image_kind: 'svg' | 'png_base64';
  svg?: string;
  png_base64?: string;
  fit: 'contain' | 'cover' | 'fill';
  border_radius: number;
  bg_rgba: RgbaTuple | null;
  border_rgba: RgbaTuple | null;
  border_width: number;
}

export interface OverlayRectItem extends OverlayItemBase {
  type: 'rect';
  x: number;
  y: number;
  width: number;
  height: number;
  color_rgba: RgbaTuple;
  fill_rgba: RgbaTuple | null;
  stroke_width: number;
  border_radius: number;
  dashed: boolean;
  label: string;
  label_color_rgba: RgbaTuple;
  label_bg_rgba: RgbaTuple | null;
}

export interface OverlayCircleItem extends OverlayItemBase {
  type: 'circle';
  cx: number;
  cy: number;
  rx: number;
  ry: number;
  color_rgba: RgbaTuple;
  fill_rgba: RgbaTuple | null;
  stroke_width: number;
  dashed: boolean;
  label: string;
  label_color_rgba: RgbaTuple;
  label_bg_rgba: RgbaTuple | null;
}

export interface OverlayArrowItem extends OverlayItemBase {
  type: 'arrow';
  x1: number;
  y1: number;
  x2: number;
  y2: number;
  color_rgba: RgbaTuple;
  stroke_width: number;
  head_size: number;
  dashed: boolean;
  label: string;
  label_color_rgba: RgbaTuple;
  label_bg_rgba: RgbaTuple | null;
}

export interface OverlayLineItem extends OverlayItemBase {
  type: 'line';
  points: Array<[number, number]>;
  color_rgba: RgbaTuple;
  stroke_width: number;
  dashed: boolean;
}

export type OverlayItem =
  | OverlayTextItem
  | OverlayImageItem
  | OverlayRectItem
  | OverlayCircleItem
  | OverlayArrowItem
  | OverlayLineItem;
