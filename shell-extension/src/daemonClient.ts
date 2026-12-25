import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

import type { PolicyConfig, PolicyProfile } from './types.js';

const DAEMON_BUS = 'org.muta.AiDesktop.Daemon';
const DAEMON_PATH = '/org/muta/AiDesktop/Daemon';
const DAEMON_IFACE = 'org.muta.AiDesktop.Daemon';

export class DaemonClient {
  private _signalSubs: number[] = [];
  private _onPolicyChanged?: (policy: PolicyConfig) => void;
  private _onChatMessage?: (role: string, text: string, meta: Record<string, string>) => void;

  connectSignals(handlers: {
    onPolicyChanged?: (policy: PolicyConfig) => void;
    onChatMessage?: (role: string, text: string, meta: Record<string, string>) => void;
  }): void {
    this._onPolicyChanged = handlers.onPolicyChanged;
    this._onChatMessage = handlers.onChatMessage;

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
  }

  destroy(): void {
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
      updated_label: string;
      driver: string;
      model: string;
      has_backend_session: boolean;
      message_count: number;
      preview: string;
    }>;
  }> {
    const [raw] = await this._callAsync('ListChatThreads', null);
    return JSON.parse(raw);
  }

  async getChatThread(threadId = ''): Promise<{
    id: string;
    title: string;
    driver: string;
    model: string;
    backend_session_id: string;
    messages: Array<{ role: string; text: string; timestamp?: string; meta?: Record<string, string> }>;
  }> {
    const [raw] = await this._callAsync('GetChatThread', new GLib.Variant('(s)', [threadId]));
    return JSON.parse(raw);
  }

  async createChatThread(): Promise<{
    id: string;
    title: string;
    driver: string;
    model: string;
    backend_session_id: string;
    messages: Array<{ role: string; text: string; timestamp?: string; meta?: Record<string, string> }>;
  }> {
    const [raw] = await this._callAsync('CreateChatThread', null);
    return JSON.parse(raw);
  }

  async selectChatThread(threadId: string): Promise<{
    id: string;
    title: string;
    driver: string;
    model: string;
    backend_session_id: string;
    messages: Array<{ role: string; text: string; timestamp?: string; meta?: Record<string, string> }>;
  }> {
    const [raw] = await this._callAsync('SelectChatThread', new GLib.Variant('(s)', [threadId]));
    return JSON.parse(raw);
  }

  async deleteChatThread(threadId: string): Promise<boolean> {
    const [ok] = await this._callAsync('DeleteChatThread', new GLib.Variant('(s)', [threadId]));
    return Boolean(ok);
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
}
