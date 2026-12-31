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

export interface ChatMessage {
  role: string;
  text: string;
  meta: Record<string, string>;
  timestamp?: string;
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
}
