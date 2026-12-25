export type AiOwner = 'OWNER_USER' | 'OWNER_AI' | 'OWNER_SHARED';
export type Decision = 'allow' | 'ask' | 'deny';
export type DirMode = 'rw' | 'ro' | 'deny';
export type PolicyProfile = 'strict' | 'balanced' | 'autonomous';

export interface WindowInfo {
  id: number;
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
