import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

import type {
  BoostSandboxMode,
  ChatMessage,
  ChatThreadInstructions,
  InstructionsConfig,
  PolicyConfig,
  PolicyProfile,
  ThreadRuntimeState,
  UserQuestionRequest,
  WindowConflictItem,
  WindowContextEntry,
} from './types.js';

const DAEMON_BUS = 'org.muta.AiDesktop.Daemon';
const DAEMON_PATH = '/org/muta/AiDesktop/Daemon';
const DAEMON_IFACE = 'org.muta.AiDesktop.Daemon';

export class DaemonClient {
  private _signalSubs: number[] = [];
  private _nameWatchId = 0;
  private _onPolicyChanged?: (policy: PolicyConfig) => void;
  private _onInstructionsChanged?: (instructions: InstructionsConfig) => void;
  private _onChatMessage?: (role: string, text: string, meta: Record<string, any>) => void;
  private _onThreadStateChanged?: (threadId: string, state: ThreadRuntimeState) => void;
  private _onUserQuestionRequested?: (questionId: string, threadId: string, payload: UserQuestionRequest) => void;
  private _onUserQuestionResolved?: (questionId: string, threadId: string) => void;
  private _onBoostStateChanged?: (active: boolean, paused: boolean, sandboxMode: BoostSandboxMode) => void;
  private _onPowerStateChanged?: (clamshell: boolean, displayOff: boolean) => void;
  private _onDaemonReady?: () => void;

  connectSignals(handlers: {
    onPolicyChanged?: (policy: PolicyConfig) => void;
    onInstructionsChanged?: (instructions: InstructionsConfig) => void;
    onChatMessage?: (role: string, text: string, meta: Record<string, any>) => void;
    onThreadStateChanged?: (threadId: string, state: ThreadRuntimeState) => void;
    onUserQuestionRequested?: (questionId: string, threadId: string, payload: UserQuestionRequest) => void;
    onUserQuestionResolved?: (questionId: string, threadId: string) => void;
    onBoostStateChanged?: (active: boolean, paused: boolean, sandboxMode: BoostSandboxMode) => void;
    onPowerStateChanged?: (clamshell: boolean, displayOff: boolean) => void;
    onDaemonReady?: () => void;
  }): void {
    this._onPolicyChanged = handlers.onPolicyChanged;
    this._onInstructionsChanged = handlers.onInstructionsChanged;
    this._onChatMessage = handlers.onChatMessage;
    this._onThreadStateChanged = handlers.onThreadStateChanged;
    this._onUserQuestionRequested = handlers.onUserQuestionRequested;
    this._onUserQuestionResolved = handlers.onUserQuestionResolved;
    this._onBoostStateChanged = handlers.onBoostStateChanged;
    this._onPowerStateChanged = handlers.onPowerStateChanged;
    this._onDaemonReady = handlers.onDaemonReady;

    if (!this._nameWatchId) {
      this._nameWatchId = Gio.bus_watch_name(
        Gio.BusType.SESSION,
        DAEMON_BUS,
        Gio.BusNameWatcherFlags.NONE,
        () => {
          this._onDaemonReady?.();
        },
        null
      );
    }

    this._signalSubs.push(
      Gio.DBus.session.signal_subscribe(
        DAEMON_BUS,
        DAEMON_IFACE,
        'PolicyChanged',
        DAEMON_PATH,
        null,
        Gio.DBusSignalFlags.NONE,
        (_conn: any, _sender: string, _path: string, _iface: string, _sig: string, params: any) => {
          try {
            const [jsonStr] = params.deepUnpack();
            this._onPolicyChanged?.(JSON.parse(jsonStr));
          } catch (e) {
            logError(e, 'Muta: Failed to parse PolicyChanged signal');
          }
        }
      )
    );

    this._signalSubs.push(
      Gio.DBus.session.signal_subscribe(
        DAEMON_BUS,
        DAEMON_IFACE,
        'InstructionsChanged',
        DAEMON_PATH,
        null,
        Gio.DBusSignalFlags.NONE,
        (_conn: any, _sender: string, _path: string, _iface: string, _sig: string, params: any) => {
          try {
            const [jsonStr] = params.deepUnpack();
            this._onInstructionsChanged?.(JSON.parse(jsonStr));
          } catch (e) {
            logError(e, 'Muta: Failed to parse InstructionsChanged signal');
          }
        }
      )
    );

    this._signalSubs.push(
      Gio.DBus.session.signal_subscribe(
        DAEMON_BUS,
        DAEMON_IFACE,
        'ChatMessagePosted',
        DAEMON_PATH,
        null,
        Gio.DBusSignalFlags.NONE,
        (_conn: any, _sender: string, _path: string, _iface: string, _sig: string, params: any) => {
          try {
            const [role, text, metaJson] = params.deepUnpack();
            this._onChatMessage?.(role, text, JSON.parse(metaJson || '{}'));
          } catch (e) {
            logError(e, 'Muta: Failed to parse ChatMessagePosted signal');
          }
        }
      )
    );

    this._signalSubs.push(
      Gio.DBus.session.signal_subscribe(
        DAEMON_BUS,
        DAEMON_IFACE,
        'ThreadStateChanged',
        DAEMON_PATH,
        null,
        Gio.DBusSignalFlags.NONE,
        (_conn: any, _sender: string, _path: string, _iface: string, _sig: string, params: any) => {
          try {
            const [threadId, stateJson] = params.deepUnpack();
            this._onThreadStateChanged?.(String(threadId), JSON.parse(stateJson || '{}'));
          } catch (e) {
            logError(e, 'Muta: Failed to parse ThreadStateChanged signal');
          }
        }
      )
    );

    this._signalSubs.push(
      Gio.DBus.session.signal_subscribe(
        DAEMON_BUS,
        DAEMON_IFACE,
        'UserQuestionRequested',
        DAEMON_PATH,
        null,
        Gio.DBusSignalFlags.NONE,
        (_conn: any, _sender: string, _path: string, _iface: string, _sig: string, params: any) => {
          try {
            const [qid, threadId, payloadJson] = params.deepUnpack();
            this._onUserQuestionRequested?.(
              String(qid),
              String(threadId),
              JSON.parse(payloadJson || '{}')
            );
          } catch (e) {
            logError(e, 'Muta: Failed to parse UserQuestionRequested signal');
          }
        }
      )
    );

    this._signalSubs.push(
      Gio.DBus.session.signal_subscribe(
        DAEMON_BUS,
        DAEMON_IFACE,
        'UserQuestionResolved',
        DAEMON_PATH,
        null,
        Gio.DBusSignalFlags.NONE,
        (_conn: any, _sender: string, _path: string, _iface: string, _sig: string, params: any) => {
          try {
            const [qid, threadId] = params.deepUnpack();
            this._onUserQuestionResolved?.(String(qid), String(threadId));
          } catch (e) {
            logError(e, 'Muta: Failed to parse UserQuestionResolved signal');
          }
        }
      )
    );

    this._signalSubs.push(
      Gio.DBus.session.signal_subscribe(
        DAEMON_BUS,
        DAEMON_IFACE,
        'BoostStateChanged',
        DAEMON_PATH,
        null,
        Gio.DBusSignalFlags.NONE,
        (_conn: any, _sender: string, _path: string, _iface: string, _sig: string, params: any) => {
          try {
            const [active, paused, sandboxMode] = params.deepUnpack();
            this._onBoostStateChanged?.(Boolean(active), Boolean(paused), String(sandboxMode) as BoostSandboxMode);
          } catch (e) {
            logError(e, 'Muta: Failed to parse BoostStateChanged signal');
          }
        }
      )
    );

    this._signalSubs.push(
      Gio.DBus.session.signal_subscribe(
        DAEMON_BUS,
        DAEMON_IFACE,
        'PowerStateChanged',
        DAEMON_PATH,
        null,
        Gio.DBusSignalFlags.NONE,
        (_conn: any, _sender: string, _path: string, _iface: string, _sig: string, params: any) => {
          try {
            const [clamshell, displayOff] = params.deepUnpack();
            this._onPowerStateChanged?.(Boolean(clamshell), Boolean(displayOff));
          } catch (e) {
            logError(e, 'Muta: Failed to parse PowerStateChanged signal');
          }
        }
      )
    );
  }

  destroy(): void {
    if (this._nameWatchId) {
      Gio.bus_unwatch_name(this._nameWatchId);
      this._nameWatchId = 0;
    }
    for (const id of this._signalSubs) {
      Gio.DBus.session.signal_unsubscribe(id);
    }
    this._signalSubs = [];
  }

  private _callAsync(
    method: string,
    params: any | null,
    timeoutMs = 15000
  ): Promise<any[]> {
    return new Promise((resolve, reject) => {
      Gio.DBus.session.call(
        DAEMON_BUS,
        DAEMON_PATH,
        DAEMON_IFACE,
        method,
        params,
        null,
        Gio.DBusCallFlags.NONE,
        timeoutMs,
        null,
        (conn: any, res: any) => {
          try {
            const reply = conn.call_finish(res);
            resolve(reply ? reply.deepUnpack() : []);
          } catch (err) {
            reject(err);
          }
        }
      );
    });
  }

  async getPolicy(): Promise<PolicyConfig> {
    const [raw] = await this._callAsync('GetPolicy', null);
    return JSON.parse(raw);
  }

  async updatePolicy(policy: PolicyConfig): Promise<boolean> {
    const [ok] = await this._callAsync(
      'UpdatePolicy',
      new GLib.Variant('(s)', [JSON.stringify(policy)])
    );
    return Boolean(ok);
  }

  async setPolicyProfile(profile: PolicyProfile): Promise<boolean> {
    const [ok] = await this._callAsync(
      'SetPolicyProfile',
      new GLib.Variant('(s)', [profile])
    );
    return Boolean(ok);
  }

  async consoleExec(
    sessionId: string,
    command: string,
    timeoutMs = 30000
  ): Promise<{ exitCode: number; stdout: string; stderr: string; cwd: string; timedOut: boolean }> {
    const [exitCode, stdout, stderr, cwd, timedOut] = await this._callAsync(
      'ConsoleExec',
      new GLib.Variant('(ssu)', [sessionId, command, timeoutMs]),
      timeoutMs + 5000
    );
    return { exitCode, stdout, stderr, cwd, timedOut };
  }

  async consoleOpenExternalTerminal(sessionId = 'default'): Promise<boolean> {
    const waylandDisplay = GLib.getenv('WAYLAND_DISPLAY') || '';
    const [ok] = await this._callAsync(
      'ConsoleOpenExternalTerminal',
      new GLib.Variant('(ss)', [sessionId, waylandDisplay])
    );
    return Boolean(ok);
  }

  async submitChat(text: string, attachedWindowIds: number[] = []): Promise<void> {
    await this._callAsync(
      'SubmitChat',
      new GLib.Variant('(sat)', [text, attachedWindowIds])
    );
  }

  async submitChatToThread(
    threadId: string,
    text: string,
    attachedWindowIds: number[] = [],
    conflictMode: 'ask' | 'wait' | 'exclude' = 'ask'
  ): Promise<{
    status: string;
    thread_id?: string;
    reason?: string;
    conflicts?: WindowConflictItem[];
    locked_window_ids?: number[];
  }> {
    const [raw] = await this._callAsync(
      'SubmitChatToThread',
      new GLib.Variant('(ssats)', [threadId, text, attachedWindowIds, conflictMode])
    );
    return JSON.parse(raw || '{}');
  }

  async queueChatMessage(threadId: string, text: string): Promise<{ ok: boolean; item?: any }> {
    const [raw] = await this._callAsync(
      'QueueChatMessage',
      new GLib.Variant('(ss)', [threadId, text])
    );
    return JSON.parse(raw || '{}');
  }

  async cancelQueuedMessage(threadId: string, itemId: string): Promise<boolean> {
    const [ok] = await this._callAsync(
      'CancelQueuedMessage',
      new GLib.Variant('(ss)', [threadId, itemId])
    );
    return Boolean(ok);
  }

  async steerChatThread(threadId: string, itemId = ''): Promise<boolean> {
    const [ok] = await this._callAsync(
      'SteerChatThread',
      new GLib.Variant('(ss)', [threadId, itemId])
    );
    return Boolean(ok);
  }

  async stopChatThread(threadId: string): Promise<boolean> {
    const [ok] = await this._callAsync(
      'StopChatThread',
      new GLib.Variant('(s)', [threadId])
    );
    return Boolean(ok);
  }

  async stopAllChats(): Promise<number> {
    const [cnt] = await this._callAsync('StopAllChats', null);
    return Number(cnt || 0);
  }

  async getThreadRuntimeStates(): Promise<{
    threads: Record<string, ThreadRuntimeState>;
    locked_windows: Record<string, string>;
    pending_queue: Array<{ thread_id: string; reason: string; waiting_for_windows: number[] }>;
  }> {
    const [raw] = await this._callAsync('GetThreadRuntimeStates', null);
    return JSON.parse(raw || '{}');
  }

  async resolveUserQuestion(
    questionId: string,
    response: { status: 'answered' | 'completed' | 'cancelled'; answer?: string; selected_choice?: string }
  ): Promise<boolean> {
    const [ok] = await this._callAsync(
      'ResolveUserQuestion',
      new GLib.Variant('(ss)', [questionId, JSON.stringify(response)])
    );
    return Boolean(ok);
  }

  async setChatPinned(threadId: string, pinned: boolean): Promise<boolean> {
    const [ok] = await this._callAsync(
      'SetChatPinned',
      new GLib.Variant('(sb)', [threadId, pinned])
    );
    return Boolean(ok);
  }

  async getChatThreadMessages(
    threadId: string,
    beforeIndex = -1,
    limit = 50
  ): Promise<{
    thread_id: string;
    messages: ChatMessage[];
    start_index: number;
    end_index: number;
    total_count: number;
    has_more: boolean;
  }> {
    const [raw] = await this._callAsync(
      'GetChatThreadMessages',
      new GLib.Variant('(siu)', [threadId, beforeIndex, limit])
    );
    return JSON.parse(raw || '{}');
  }

  async getAgentDriver(): Promise<{ active: string; available: string[] }> {
    const [active, available] = await this._callAsync('GetAgentDriver', null);
    return { active: String(active), available: Array.from(available || []).map(String) };
  }

  async setAgentDriver(name: string): Promise<boolean> {
    const [ok] = await this._callAsync('SetAgentDriver', new GLib.Variant('(s)', [name]));
    return Boolean(ok);
  }

  async listAgentModels(refresh = false): Promise<{
    driver: string;
    current_model: string;
    models: Array<{ id: string; label: string; base?: string; effort?: string }>;
    drivers: Array<{ name: string; label: string; available: boolean; hint: string; model: string }>;
  }> {
    const [raw] = await this._callAsync('ListAgentModels', new GLib.Variant('(b)', [refresh]), 20000);
    return JSON.parse(raw);
  }

  async setAgentModel(modelId: string): Promise<boolean> {
    const [ok] = await this._callAsync('SetAgentModel', new GLib.Variant('(s)', [modelId]));
    return Boolean(ok);
  }

  async stopChat(): Promise<void> {
    await this._callAsync('StopChat', null);
  }

  async resetChatSession(): Promise<void> {
    await this._callAsync('ResetChatSession', null);
  }

  async listChatThreads(): Promise<{
    active_id: string;
    threads: Array<{
      id: string;
      title: string;
      updated_at: number;
      last_used_at?: number;
      updated_label: string;
      pinned?: boolean;
      expires_in_days?: number | null;
      driver: string;
      model: string;
      has_backend_session: boolean;
      message_count: number;
      window_count?: number;
      window_contexts?: WindowContextEntry[];
      has_custom_instructions?: boolean;
      instructions?: ChatThreadInstructions;
      runtime_state?: string;
      unread?: boolean;
      has_pending_question?: boolean;
      queued_count?: number;
      preview: string;
    }>;
  }> {
    const [raw] = await this._callAsync('ListChatThreads', null);
    return JSON.parse(raw);
  }

  async getChatThread(threadId = ''): Promise<{
    id: string;
    title: string;
    pinned?: boolean;
    driver: string;
    model: string;
    backend_session_id: string;
    messages: ChatMessage[];
    window_contexts?: WindowContextEntry[];
    instructions?: ChatThreadInstructions;
    runtime?: ThreadRuntimeState;
  }> {
    const [raw] = await this._callAsync('GetChatThread', new GLib.Variant('(s)', [threadId]));
    return JSON.parse(raw);
  }

  async createChatThread(): Promise<{
    id: string;
    title: string;
    pinned?: boolean;
    driver: string;
    model: string;
    backend_session_id: string;
    messages: ChatMessage[];
    window_contexts?: WindowContextEntry[];
    instructions?: ChatThreadInstructions;
    runtime?: ThreadRuntimeState;
  }> {
    const [raw] = await this._callAsync('CreateChatThread', null);
    return JSON.parse(raw);
  }

  async selectChatThread(threadId: string): Promise<{
    id: string;
    title: string;
    pinned?: boolean;
    driver: string;
    model: string;
    backend_session_id: string;
    messages: ChatMessage[];
    window_contexts?: WindowContextEntry[];
    instructions?: ChatThreadInstructions;
    runtime?: ThreadRuntimeState;
  }> {
    const [raw] = await this._callAsync('SelectChatThread', new GLib.Variant('(s)', [threadId]));
    return JSON.parse(raw);
  }

  async deleteChatThread(threadId: string): Promise<boolean> {
    const [ok] = await this._callAsync('DeleteChatThread', new GLib.Variant('(s)', [threadId]));
    return Boolean(ok);
  }

  async setChatWindows(threadId: string, windows: WindowContextEntry[]): Promise<boolean> {
    const [ok] = await this._callAsync(
      'SetChatWindows',
      new GLib.Variant('(ss)', [threadId, JSON.stringify(windows)])
    );
    return Boolean(ok);
  }

  async getInstructions(): Promise<InstructionsConfig> {
    const [raw] = await this._callAsync('GetInstructions', null);
    return JSON.parse(raw);
  }

  async setChatInstructions(threadId: string, instructions: ChatThreadInstructions): Promise<boolean> {
    const [ok] = await this._callAsync(
      'SetChatInstructions',
      new GLib.Variant('(ss)', [threadId, JSON.stringify(instructions)])
    );
    return Boolean(ok);
  }

  async getGlobalWindows(): Promise<WindowContextEntry[]> {
    const [raw] = await this._callAsync('GetGlobalWindows', null);
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed : [];
  }

  async setGlobalWindows(windows: WindowContextEntry[]): Promise<boolean> {
    const [ok] = await this._callAsync(
      'SetGlobalWindows',
      new GLib.Variant('(s)', [JSON.stringify(windows)])
    );
    return Boolean(ok);
  }

  async openSettings(page = 'general'): Promise<boolean> {
    const waylandDisplay = GLib.getenv('WAYLAND_DISPLAY') || '';
    const [ok] = await this._callAsync('OpenSettings', new GLib.Variant('(ss)', [page, waylandDisplay]));
    return Boolean(ok);
  }

  async detectWindowDirectory(
    windowId: number,
    pid: number,
    appId: string,
    title: string
  ): Promise<{
    path: string;
    confident: boolean;
    source: string;
    is_high_privilege: boolean;
    kind: string;
    sandbox_app?: string;
    sandbox_app_label?: string;
    sandbox_supported_native?: boolean;
    sandbox_fallback_reason?: string;
  }> {
    const [raw] = await this._callAsync(
      'DetectWindowDirectory',
      new GLib.Variant('(tiss)', [windowId, pid, appId, title]),
      8000
    );
    return JSON.parse(raw);
  }

  async launchSandboxedApp(
    kind: string,
    targetDir: string,
    dirMode: 'rw' | 'ro',
    targetOwner: string,
    originalWindowId: number,
    sourceAppId = ''
  ): Promise<{
    sandbox_id: string;
    kind: string;
    target_dir: string;
    dir_mode: 'rw' | 'ro';
    target_owner: string;
    original_window_id: number;
    bwrap_pid: number;
    alive: boolean;
    sandbox_app?: string;
    sandbox_supported_native?: boolean;
    sandbox_fallback_reason?: string;
  }> {
    const waylandDisplay = GLib.getenv('WAYLAND_DISPLAY') || '';
    const [raw] = await this._callAsync(
      'LaunchSandboxedApp',
      new GLib.Variant('(sssstss)', [
        kind,
        targetDir,
        dirMode,
        targetOwner,
        originalWindowId,
        waylandDisplay,
        sourceAppId,
      ]),
      10000
    );
    return JSON.parse(raw);
  }

  async checkSandboxBusy(sandboxId: string): Promise<{ busy: boolean; processes: string[] }> {
    const [raw] = await this._callAsync('CheckSandboxBusy', new GLib.Variant('(s)', [sandboxId]));
    return JSON.parse(raw);
  }

  async closeSandbox(sandboxId: string): Promise<boolean> {
    const [ok] = await this._callAsync('CloseSandbox', new GLib.Variant('(s)', [sandboxId]));
    return Boolean(ok);
  }

  async matchWindowPid(
    pid: number,
    aiWindowPids: number[]
  ): Promise<{
    matched: boolean;
    source: 'sandbox' | 'ai_process_tree' | 'none';
    sandbox?: {
      sandbox_id: string;
      kind: string;
      target_dir: string;
      dir_mode: 'rw' | 'ro';
      target_owner: string;
      original_window_id: number;
      bwrap_pid: number;
    };
    ancestor_pid?: number;
  }> {
    const [raw] = await this._callAsync(
      'MatchWindowPid',
      new GLib.Variant('(iai)', [pid, aiWindowPids]),
      3000
    );
    return JSON.parse(raw);
  }

  async resolveApproval(
    reqId: string,
    approved: boolean,
    options: Record<string, any> = {}
  ): Promise<void> {
    await this._callAsync(
      'ResolveApproval',
      new GLib.Variant('(sbs)', [reqId, approved, JSON.stringify(options)])
    );
  }

  async setClamshellMode(enabled: boolean): Promise<boolean> {
    const [ok] = await this._callAsync('SetClamshellMode', new GLib.Variant('(b)', [enabled]));
    return Boolean(ok);
  }

  async setDisplayPowerSave(off: boolean): Promise<boolean> {
    const [ok] = await this._callAsync('SetDisplayPowerSave', new GLib.Variant('(b)', [off]));
    return Boolean(ok);
  }

  async getPowerState(): Promise<{ clamshell: boolean; displayOff: boolean }> {
    const [clamshell, displayOff] = await this._callAsync('GetPowerState', null);
    return { clamshell: Boolean(clamshell), displayOff: Boolean(displayOff) };
  }

  async getBoostState(): Promise<{ active: boolean; paused: boolean; sandboxMode: BoostSandboxMode }> {
    const [active, paused, sandboxMode] = await this._callAsync('GetBoostState', null);
    return {
      active: Boolean(active),
      paused: Boolean(paused),
      sandboxMode: String(sandboxMode || 'follow_policy') as BoostSandboxMode,
    };
  }

  async setBoostState(active: boolean, paused: boolean): Promise<boolean> {
    const [ok] = await this._callAsync('SetBoostState', new GLib.Variant('(bb)', [active, paused]));
    return Boolean(ok);
  }

  async setSessionLocked(locked: boolean): Promise<boolean> {
    const [ok] = await this._callAsync('SetSessionLocked', new GLib.Variant('(b)', [locked]), 3000);
    return Boolean(ok);
  }
}
