import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Mtk from 'gi://Mtk';
import St from 'gi://St';

import type { AiOwner, ApprovalRequest, WindowInfo } from './types.js';

const XKB_KEY_Control_L = 0xffe3;
const XKB_KEY_Shift_L = 0xffe1;
const XKB_KEY_v = 0x0076;

const TERMINAL_APP_TOKENS = [
  'ptyxis',
  'gnome-terminal',
  'org.gnome.terminal',
  'org.gnome.console',
  'kgx',
  'ghostty',
  'alacritty',
  'kitty',
  'wezterm',
  'konsole',
  'xfce4-terminal',
  'tilix',
  'terminator',
  'foot',
  'urxvt',
  'rxvt',
  'xterm',
  'sakura',
  'guake',
  'yakuake',
];

export const COMPOSITOR_BUS_NAME = 'org.muta.AiDesktop.Compositor';
export const COMPOSITOR_OBJ_PATH = '/org/muta/AiDesktop/Compositor';

const COMPOSITOR_IFACE_XML = `
<node>
  <interface name="org.muta.AiDesktop.Compositor">
    <method name="ListWindows">
      <arg type="aa{sv}" name="windows" direction="out"/>
    </method>
    <method name="GetWindowOwner">
      <arg type="t" name="window_id" direction="in"/>
      <arg type="s" name="owner" direction="out"/>
      <arg type="b" name="readable" direction="out"/>
    </method>
    <method name="CaptureWindow">
      <arg type="t" name="window_id" direction="in"/>
      <arg type="a{sv}" name="crop" direction="in"/>
      <arg type="h" name="memfd" direction="out"/>
      <arg type="u" name="width" direction="out"/>
      <arg type="u" name="height" direction="out"/>
      <arg type="u" name="stride" direction="out"/>
      <arg type="s" name="format" direction="out"/>
    </method>
    <method name="InjectPointerMove">
      <arg type="t" name="window_id" direction="in"/>
      <arg type="d" name="rel_x" direction="in"/>
      <arg type="d" name="rel_y" direction="in"/>
    </method>
    <method name="InjectPointerButton">
      <arg type="t" name="window_id" direction="in"/>
      <arg type="u" name="button" direction="in"/>
      <arg type="b" name="pressed" direction="in"/>
    </method>
    <method name="InjectPointerScroll">
      <arg type="t" name="window_id" direction="in"/>
      <arg type="d" name="dx" direction="in"/>
      <arg type="d" name="dy" direction="in"/>
    </method>
    <method name="InjectKeyEvent">
      <arg type="t" name="window_id" direction="in"/>
      <arg type="u" name="keyval" direction="in"/>
      <arg type="b" name="pressed" direction="in"/>
    </method>
    <method name="CommitText">
      <arg type="t" name="window_id" direction="in"/>
      <arg type="s" name="text" direction="in"/>
    </method>
    <method name="GetClipboard">
      <arg type="s" name="mime" direction="in"/>
      <arg type="ay" name="data" direction="out"/>
    </method>
    <method name="SetClipboard">
      <arg type="s" name="mime" direction="in"/>
      <arg type="ay" name="data" direction="in"/>
    </method>
    <method name="EmergencyResetSeat"/>
    <method name="ShowApprovalRequest">
      <arg type="s" name="req_id" direction="in"/>
      <arg type="s" name="category" direction="in"/>
      <arg type="s" name="summary" direction="in"/>
      <arg type="a{sv}" name="detail" direction="in"/>
    </method>
    <method name="ShowDisconnectPrompt">
      <arg type="s" name="reason" direction="in"/>
      <arg type="at" name="ai_window_ids" direction="in"/>
    </method>
    <method name="PostChatMessage">
      <arg type="s" name="role" direction="in"/>
      <arg type="s" name="text" direction="in"/>
      <arg type="a{sv}" name="meta" direction="in"/>
    </method>

    <signal name="WindowStateChanged">
      <arg type="t" name="window_id"/>
      <arg type="s" name="owner"/>
      <arg type="b" name="readable"/>
      <arg type="b" name="paused"/>
    </signal>
    <signal name="UserIntervened">
      <arg type="t" name="window_id"/>
    </signal>
    <signal name="UserChatSubmitted">
      <arg type="s" name="text"/>
      <arg type="at" name="attached_window_ids"/>
    </signal>
    <signal name="ApprovalResolved">
      <arg type="s" name="req_id"/>
      <arg type="b" name="approved"/>
      <arg type="a{sv}" name="options"/>
    </signal>
    <signal name="DisconnectActionChosen">
      <arg type="s" name="action"/>
    </signal>
    <signal name="PolicyUpdated">
      <arg type="a{sv}" name="policy"/>
    </signal>
  </interface>
</node>
`;

interface LocalWindowState {
  owner: AiOwner;
  readable: boolean;
  paused: boolean;
}

export interface CompositorCallbacks {
  onWindowsChanged: () => void;
  onWindowMapped?: (metaWindow: any) => void;
  onApprovalRequested: (req: ApprovalRequest) => void;
  onDisconnectPrompt: (reason: string, aiWindowIds: number[]) => void;
  onChatMessage: (role: string, text: string, meta: Record<string, string>) => void;
  onAiCursorMoved: (windowId: number, x: number, y: number, visible: boolean) => void;
}

interface TrackedSignal {
  obj: any;
  id: number;
}

export class CompositorDbusService {
  private _dbusImpl: any = null;
  private _ownerId = 0;
  private _localState = new Map<number, LocalWindowState>();
  private _closingIds = new Set<number>();
  private _trackedWindows = new Map<number, TrackedSignal[]>();
  private _xwaylandOwner: AiOwner = 'OWNER_USER';
  private _readScopeAll = false;
  private _sharedAutoResumeSec = 0;
  private _autoResumeTimers = new Map<number, number>();
  private _clipboard = new Map<string, Uint8Array>();
  private _pasteQueue: Promise<void> = Promise.resolve();
  private _callbacks: CompositorCallbacks;
  private _globalSignals: TrackedSignal[] = [];
  private _refreshTimeoutId = 0;

  constructor(callbacks: CompositorCallbacks) {
    this._callbacks = callbacks;
  }

  private _getAiSeatManager(): any | null {
    const disp = global.display;
    if (disp && typeof disp.get_ai_seat_manager === 'function') {
      return disp.get_ai_seat_manager();
    }
    return null;
  }

  private _scheduleWindowsChanged(): void {
    if (this._refreshTimeoutId) return;
    this._refreshTimeoutId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 40, () => {
      this._refreshTimeoutId = 0;
      this._callbacks.onWindowsChanged();
      return GLib.SOURCE_REMOVE;
    });
  }

  private _trackWindow(win: any): void {
    if (!win) return;
    const id = this._windowId(win);
    if (!id || this._trackedWindows.has(id) || this._closingIds.has(id)) return;

    const sigs: TrackedSignal[] = [];
    const onChange = () => this._scheduleWindowsChanged();
    const onClose = () => {
      this._closingIds.add(id);
      this._cancelAutoResume(id);
      this._untrackWindow(id);
      this._localState.delete(id);
      this._scheduleWindowsChanged();
    };

    for (const sigName of [
      'notify::title',
      'notify::wm-class',
      'notify::gtk-application-id',
      'notify::minimized',
      'size-changed',
    ]) {
      try {
        sigs.push({ obj: win, id: win.connect(sigName, onChange) });
      } catch {
        // Ignore unsupported property/signal
      }
    }
    try {
      sigs.push({ obj: win, id: win.connect('ai-state-changed', onChange) });
    } catch {
      // Layer 1 signal may not exist on stock mutter
    }
    for (const closeSig of ['unmanaging', 'unmanaged']) {
      try {
        sigs.push({ obj: win, id: win.connect(closeSig, onClose) });
      } catch {
        // Ignore
      }
    }

    const actor = win.get_compositor_private?.();
    if (actor) {
      try {
        sigs.push({ obj: actor, id: actor.connect('destroy', onClose) });
      } catch {
        // Ignore
      }
    }

    this._trackedWindows.set(id, sigs);
  }

  private _untrackWindow(id: number): void {
    const sigs = this._trackedWindows.get(id);
    if (!sigs) return;
    for (const s of sigs) {
      try {
        s.obj.disconnect(s.id);
      } catch {
        // Already finalized
      }
    }
    this._trackedWindows.delete(id);
  }

  enable(): void {
    this._dbusImpl = Gio.DBusExportedObject.wrapJSObject(COMPOSITOR_IFACE_XML, this);
    this._dbusImpl.export(Gio.DBus.session, COMPOSITOR_OBJ_PATH);
    this._ownerId = Gio.bus_own_name(
      Gio.BusType.SESSION,
      COMPOSITOR_BUS_NAME,
      Gio.BusNameOwnerFlags.REPLACE,
      null,
      null,
      null
    );

    const disp = global.display;
    const wm = global.window_manager;

    this._globalSignals.push({
      obj: disp,
      id: disp.connect('window-created', (_d: any, win: any) => {
        this._trackWindow(win);
        this._scheduleWindowsChanged();
      }),
    });
    this._globalSignals.push({
      obj: wm,
      id: wm.connect('map', (_wm: any, actor: any) => {
        const win = actor?.get_meta_window?.();
        if (win) {
          this._trackWindow(win);
          this._callbacks.onWindowMapped?.(win);
        }
        this._scheduleWindowsChanged();
      }),
    });
    this._globalSignals.push({
      obj: wm,
      id: wm.connect('destroy', (_wm: any, actor: any) => {
        const win = actor?.get_meta_window?.();
        if (win) {
          const id = this._windowId(win);
          this._closingIds.add(id);
          this._cancelAutoResume(id);
          this._untrackWindow(id);
          this._localState.delete(id);
        }
        this._scheduleWindowsChanged();
      }),
    });

    // Track all windows already open when extension is enabled
    for (const actor of global.get_window_actors()) {
      const win = actor?.get_meta_window?.();
      if (win) this._trackWindow(win);
    }

    const mgr = this._getAiSeatManager();
    if (mgr) {
      this._globalSignals.push({
        obj: mgr,
        id: mgr.connect('user-intervened', (_m: any, windowId: number) => {
          this._scheduleAutoResume(Number(windowId));
          this.emitUserIntervened(Number(windowId));
          this._scheduleWindowsChanged();
        }),
      });
      this._globalSignals.push({
        obj: mgr,
        id: mgr.connect('ai-cursor-moved', (_m: any, wid: number, x: number, y: number, visible: boolean) => {
          this._callbacks.onAiCursorMoved(wid, x, y, visible);
        }),
      });
    }
  }

  disable(): void {
    this._cancelAllAutoResume();
    if (this._refreshTimeoutId) {
      GLib.source_remove(this._refreshTimeoutId);
      this._refreshTimeoutId = 0;
    }

    for (const id of Array.from(this._trackedWindows.keys())) {
      this._untrackWindow(id);
    }
    this._closingIds.clear();

    for (const s of this._globalSignals) {
      try {
        s.obj.disconnect(s.id);
      } catch {
        // Ignore already disconnected signal
      }
    }
    this._globalSignals = [];

    if (this._dbusImpl) {
      this._dbusImpl.unexport();
      this._dbusImpl = null;
    }
    if (this._ownerId) {
      Gio.bus_unown_name(this._ownerId);
      this._ownerId = 0;
    }
  }

  private _windowId(win: any): number {
    return typeof win.get_id === 'function' ? Number(win.get_id()) : 0;
  }

  private _isXwayland(win: any): boolean {
    try {
      return win.get_client_type() === Meta.WindowClientType.X11;
    } catch {
      return false;
    }
  }

  private _stateForWindow(win: any): LocalWindowState {
    // Prefer Layer 1 Mutter C attributes once available (Step 3.1+)
    if (typeof win.get_ai_owner === 'function') {
      const ownerEnum = win.get_ai_owner();
      const owner: AiOwner =
        ownerEnum === 1 ? 'OWNER_AI' : ownerEnum === 2 ? 'OWNER_SHARED' : 'OWNER_USER';
      return {
        owner,
        readable: Boolean(win.get_ai_readable?.()),
        paused: Boolean(win.is_ai_paused_by_user?.()),
      };
    }

    const id = this._windowId(win);
    let st = this._localState.get(id);
    if (!st) {
      st = {
        owner: this._isXwayland(win) ? this._xwaylandOwner : 'OWNER_USER',
        readable: false,
        paused: false,
      };
      this._localState.set(id, st);
    }
    return st;
  }

  getManagedWindows(includeAiPopups = false): WindowInfo[] {
    const out: WindowInfo[] = [];
    const seen = new Set<number>();

    for (const actor of global.get_window_actors()) {
      if (!actor || actor.is_destroyed?.()) continue;
      const win = actor.get_meta_window?.();
      if (!win || win.is_override_redirect?.()) {
        continue;
      }
      const wtype = win.get_window_type();
      const isNormal = wtype === Meta.WindowType.NORMAL && !win.is_skip_taskbar?.();
      const isAiPopupOrDialog =
        includeAiPopups &&
        (wtype === Meta.WindowType.POPUP_MENU ||
          wtype === Meta.WindowType.DROPDOWN_MENU ||
          wtype === Meta.WindowType.DIALOG ||
          wtype === Meta.WindowType.MODAL_DIALOG) &&
        this._stateForWindow(win).owner !== 'OWNER_USER';

      if (!isNormal && !isAiPopupOrDialog) {
        continue;
      }
      const id = this._windowId(win);
      if (!id || this._closingIds.has(id) || seen.has(id)) {
        continue;
      }
      seen.add(id);
      this._trackWindow(win);

      const st = this._stateForWindow(win);
      const rect = win.get_frame_rect();
      const rawTitle = (win.get_title?.() || '').trim();
      const appId = win.get_gtk_application_id?.() || win.get_wm_class?.() || '';
      const pid = typeof win.get_pid === 'function' ? Number(win.get_pid()) : 0;
      out.push({
        id,
        pid,
        title: rawTitle || appId || '(untitled)',
        appId,
        owner: st.owner,
        readable: st.readable,
        paused: st.paused,
        isXwayland: this._isXwayland(win),
        geometry: [rect.x, rect.y, rect.width, rect.height],
        metaWindow: win,
      });
    }
    return out;
  }

  isProtectedApp(appId: string): boolean {
    const low = (appId || '').trim().toLowerCase();
    return low.startsWith('org.muta.aidesktop.settings') || low.includes('muta-settings');
  }

  setWindowOwner(windowId: number, owner: AiOwner): void {
    const current = this.getManagedWindows().find((w) => w.id === windowId);
    if (current && this.isProtectedApp(current.appId) && owner !== 'OWNER_USER') {
      return;
    }
    if (current?.isXwayland) {
      for (const w of this.getManagedWindows()) {
        if (w.isXwayland) this._cancelAutoResume(w.id);
      }
    } else {
      this._cancelAutoResume(windowId);
    }
    const mgr = this._getAiSeatManager();
    if (mgr) {
      const enumVal = owner === 'OWNER_AI' ? 1 : owner === 'OWNER_SHARED' ? 2 : 0;
      mgr.set_window_owner(windowId, enumVal);
      const target = this.getManagedWindows().find((w) => w.id === windowId);
      if (target) {
        this._emitWindowStateChanged(target.id, target.owner, target.readable, target.paused);
      }
      this._callbacks.onWindowsChanged();
      return;
    }

    const wins = this.getManagedWindows();
    const target = wins.find((w) => w.id === windowId);
    if (!target) return;

    if (target.isXwayland) {
      // XWayland unified ownership group (§2.5)
      this._xwaylandOwner = owner;
      for (const w of wins) {
        if (w.isXwayland) {
          const st = this._stateForWindow(w.metaWindow);
          st.owner = owner;
          st.paused = false;
          this._emitWindowStateChanged(w.id, st.owner, st.readable, st.paused);
        }
      }
    } else {
      const st = this._stateForWindow(target.metaWindow);
      st.owner = owner;
      st.paused = false;
      this._emitWindowStateChanged(windowId, st.owner, st.readable, st.paused);
    }
    this._callbacks.onWindowsChanged();
  }

  setWindowReadable(windowId: number, readable: boolean): void {
    const current = this.getManagedWindows().find((w) => w.id === windowId);
    if (current && this.isProtectedApp(current.appId) && readable) {
      return;
    }
    const mgr = this._getAiSeatManager();
    if (mgr) {
      mgr.set_window_readable(windowId, readable);
      const target = this.getManagedWindows().find((w) => w.id === windowId);
      if (target) {
        this._emitWindowStateChanged(target.id, target.owner, target.readable, target.paused);
      }
      this._callbacks.onWindowsChanged();
      return;
    }

    const target = this.getManagedWindows().find((w) => w.id === windowId);
    if (!target) return;
    const st = this._stateForWindow(target.metaWindow);
    st.readable = readable;
    this._emitWindowStateChanged(windowId, st.owner, st.readable, st.paused);
    this._callbacks.onWindowsChanged();
  }

  setReadScopeAll(allWindows: boolean): void {
    this._readScopeAll = allWindows;
    const mgr = this._getAiSeatManager();
    mgr?.set_read_scope(allWindows);
    this._callbacks.onWindowsChanged();
  }

  setSharedAutoResumeSec(sec: number): void {
    const next = Math.max(0, Math.floor(Number(sec) || 0));
    const prev = this._sharedAutoResumeSec;
    this._sharedAutoResumeSec = next;
    if (next <= 0) {
      this._cancelAllAutoResume();
      return;
    }
    if (next !== prev) {
      for (const w of this.getManagedWindows()) {
        if (w.owner === 'OWNER_SHARED' && w.paused) {
          this._scheduleAutoResume(w.id);
        }
      }
    }
  }

  private _cancelAutoResume(windowId: number): void {
    const tid = this._autoResumeTimers.get(windowId);
    if (tid) {
      GLib.source_remove(tid);
      this._autoResumeTimers.delete(windowId);
    }
  }

  private _cancelAllAutoResume(): void {
    for (const tid of this._autoResumeTimers.values()) {
      GLib.source_remove(tid);
    }
    this._autoResumeTimers.clear();
  }

  private _scheduleAutoResume(windowId: number): void {
    this._cancelAutoResume(windowId);
    if (this._sharedAutoResumeSec <= 0 || !windowId) return;
    const delaySec = this._sharedAutoResumeSec;
    const tid = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, delaySec, () => {
      this._autoResumeTimers.delete(windowId);
      const target = this.getManagedWindows().find((w) => w.id === windowId);
      if (target && target.owner === 'OWNER_SHARED' && target.paused) {
        this.resumeSharedWindow(windowId);
      }
      return GLib.SOURCE_REMOVE;
    });
    this._autoResumeTimers.set(windowId, tid);
  }

  resumeSharedWindow(windowId: number): void {
    this._cancelAutoResume(windowId);
    const mgr = this._getAiSeatManager();
    if (mgr) {
      mgr.resume_shared_window(windowId);
      const target = this.getManagedWindows().find((w) => w.id === windowId);
      if (target) {
        this._emitWindowStateChanged(target.id, target.owner, target.readable, target.paused);
      }
      this._callbacks.onWindowsChanged();
      return;
    }
    const st = this._localState.get(windowId);
    if (st) {
      st.paused = false;
      this._emitWindowStateChanged(windowId, st.owner, st.readable, false);
      this._callbacks.onWindowsChanged();
    }
  }

  cycleFocusedWindowOwner(): void {
    const win = global.display.focus_window;
    if (!win) return;
    const id = this._windowId(win);
    const st = this._stateForWindow(win);
    const next: AiOwner =
      st.owner === 'OWNER_USER'
        ? 'OWNER_AI'
        : st.owner === 'OWNER_AI'
          ? 'OWNER_SHARED'
          : 'OWNER_USER';
    this.setWindowOwner(id, next);
  }

  // --- D-Bus Methods (org.muta.AiDesktop.Compositor) ---

  ListWindows(): any[] {
    const result: any[] = [];
    for (const w of this.getManagedWindows(true)) {
      if (this.isProtectedApp(w.appId)) continue;
      const visibleToAi =
        w.owner !== 'OWNER_USER' || w.readable || this._readScopeAll;
      if (!visibleToAi) continue;

      const pid = typeof w.metaWindow.get_pid === 'function' ? Number(w.metaWindow.get_pid()) : 0;
      result.push({
        id: new GLib.Variant('t', w.id),
        pid: new GLib.Variant('i', pid),
        title: new GLib.Variant('s', w.title),
        app_id: new GLib.Variant('s', w.appId),
        owner: new GLib.Variant('s', w.owner),
        readable: new GLib.Variant('b', w.readable),
        paused: new GLib.Variant('b', w.paused),
        is_xwayland: new GLib.Variant('b', w.isXwayland),
        geometry: new GLib.Variant('(iiii)', w.geometry),
        a11y_bus_name: new GLib.Variant('s', ''),
        a11y_obj_path: new GLib.Variant('s', ''),
      });
    }
    return result;
  }

  GetWindowOwner(windowId: number): [string, boolean] {
    const target = this.getManagedWindows().find((w) => w.id === windowId);
    if (!target || this.isProtectedApp(target.appId)) {
      return ['OWNER_USER', false];
    }
    return [target.owner, target.readable];
  }

  CaptureWindowAsync(params: [number, Record<string, any>], invocation: any): void {
    const [windowId, rawCrop] = params;
    const mgr = this._getAiSeatManager();
    if (!mgr || typeof mgr.capture_window_memfd !== 'function') {
      invocation.return_dbus_error(
        'org.muta.AiDesktop.Error.ERR_BACKEND_UNAVAILABLE',
        `Mutter memfd capture not yet enabled (Step 3.4) for window ${windowId}`
      );
      return;
    }
    try {
      let cropRect: any = null;
      if (rawCrop && Object.keys(rawCrop).length > 0) {
        const unpackNum = (v: any): number =>
          typeof v?.deepUnpack === 'function' ? Number(v.deepUnpack()) : Number(v ?? 0);
        const cx = unpackNum(rawCrop.x);
        const cy = unpackNum(rawCrop.y);
        const cw = unpackNum(rawCrop.width);
        const ch = unpackNum(rawCrop.height);
        if (cw > 0 && ch > 0) {
          cropRect = new Mtk.Rectangle({ x: cx, y: cy, width: cw, height: ch });
        }
      }
      const [fd, width, height, stride] = mgr.capture_window_memfd(windowId, cropRect);
      const fdList = Gio.UnixFDList.new_from_array([fd]);
      invocation.return_value_with_unix_fd_list(
        new GLib.Variant('(huuus)', [0, width, height, stride, 'RGBA']),
        fdList
      );
    } catch (err: any) {
      const msg = String(err?.message ?? err);
      const errName = msg.includes('not found')
        ? 'org.muta.AiDesktop.Error.ERR_NOT_FOUND'
        : 'org.muta.AiDesktop.Error.ERR_PERMISSION_DENIED';
      invocation.return_dbus_error(errName, msg);
    }
  }

  private _requireAiWritable(windowId: number): WindowInfo {
    const target = this.getManagedWindows(true).find((w) => w.id === windowId);
    if (!target || target.owner === 'OWNER_USER') {
      throw new GLib.Error(
        Gio.DBusError,
        Gio.DBusError.ACCESS_DENIED,
        'ERR_PERMISSION_DENIED: Input injection to OWNER_USER window is blocked'
      );
    }
    if (target.owner === 'OWNER_SHARED' && target.paused) {
      throw new GLib.Error(
        Gio.DBusError,
        Gio.DBusError.FAILED,
        'ERR_PAUSED_BY_USER: OWNER_SHARED window is paused by user intervention'
      );
    }
    return target;
  }

  InjectPointerMove(windowId: number, relX: number, relY: number): void {
    const target = this._requireAiWritable(windowId);
    const mgr = this._getAiSeatManager();
    if (mgr) {
      mgr.inject_pointer_move(windowId, relX, relY);
    } else {
      this._callbacks.onAiCursorMoved(
        windowId,
        target.geometry[0] + relX,
        target.geometry[1] + relY,
        true
      );
    }
  }

  InjectPointerButton(windowId: number, button: number, pressed: boolean): void {
    this._requireAiWritable(windowId);
    this._getAiSeatManager()?.inject_pointer_button(windowId, button, pressed);
  }

  InjectPointerScroll(windowId: number, dx: number, dy: number): void {
    this._requireAiWritable(windowId);
    this._getAiSeatManager()?.inject_pointer_scroll(windowId, dx, dy);
  }

  InjectKeyEvent(windowId: number, keyval: number, pressed: boolean): void {
    this._requireAiWritable(windowId);
    this._getAiSeatManager()?.inject_key_event(windowId, keyval, pressed);
  }

  private _isTerminalApp(appId: string): boolean {
    const low = (appId || '').trim().toLowerCase();
    if (!low) return false;
    return TERMINAL_APP_TOKENS.some((tok) => low.includes(tok));
  }

  private _isTextMime(mime: string): boolean {
    const low = (mime || '').trim().toLowerCase();
    return (
      low === '' ||
      low.startsWith('text/') ||
      low === 'utf8_string' ||
      low === 'string' ||
      low === 'compound_text'
    );
  }

  private _sleepMs(ms: number): Promise<void> {
    return new Promise((resolve) => {
      GLib.timeout_add(GLib.PRIORITY_DEFAULT, Math.max(1, ms), () => {
        resolve();
        return GLib.SOURCE_REMOVE;
      });
    });
  }

  private _clipboardGetText(timeoutMs = 500): Promise<string | null> {
    return new Promise((resolve) => {
      let settled = false;
      const done = (val: string | null) => {
        if (settled) return;
        settled = true;
        if (tid) {
          GLib.source_remove(tid);
          tid = 0;
        }
        resolve(val);
      };
      let tid = GLib.timeout_add(GLib.PRIORITY_DEFAULT, timeoutMs, () => {
        tid = 0;
        done(null);
        return GLib.SOURCE_REMOVE;
      });
      try {
        St.Clipboard.get_default().get_text(St.ClipboardType.CLIPBOARD, (_cb: any, text: string | null) => {
          done(text ?? null);
        });
      } catch {
        done(null);
      }
    });
  }

  private _clipboardGetContent(mime: string, timeoutMs = 500): Promise<Uint8Array | null> {
    return new Promise((resolve) => {
      let settled = false;
      const done = (val: Uint8Array | null) => {
        if (settled) return;
        settled = true;
        if (tid) {
          GLib.source_remove(tid);
          tid = 0;
        }
        resolve(val);
      };
      let tid = GLib.timeout_add(GLib.PRIORITY_DEFAULT, timeoutMs, () => {
        tid = 0;
        done(null);
        return GLib.SOURCE_REMOVE;
      });
      try {
        St.Clipboard.get_default().get_content(
          St.ClipboardType.CLIPBOARD,
          mime,
          (_cb: any, bytes: any) => {
            if (!bytes) {
              done(null);
              return;
            }
            const data = typeof bytes.get_data === 'function' ? bytes.get_data() : bytes;
            done(data ? new Uint8Array(data) : null);
          }
        );
      } catch {
        done(null);
      }
    });
  }

  private async _commitTextViaClipboardPaste(
    windowId: number,
    target: WindowInfo,
    text: string
  ): Promise<void> {
    const mgr = this._getAiSeatManager();
    if (!mgr) {
      throw new Error('ERR_BACKEND_UNAVAILABLE: Mutter AI seat manager unavailable');
    }

    const cb = St.Clipboard.get_default();
    let prevText: string | null = null;
    let prevMime: string | null = null;
    let prevBytes: Uint8Array | null = null;

    try {
      const mimes: string[] = cb.get_mimetypes?.(St.ClipboardType.CLIPBOARD) ?? [];
      if (mimes.some((m) => this._isTextMime(m))) {
        prevText = await this._clipboardGetText();
      } else if (mimes.length > 0) {
        prevMime = mimes[0];
        prevBytes = await this._clipboardGetContent(prevMime);
      }
    } catch {
      // Best-effort snapshot
    }

    try {
      cb.set_text(St.ClipboardType.CLIPBOARD, text);
      mgr.sync_clipboard_to_window?.(windowId);
      await this._sleepMs(30);

      // Re-verify writable right before injecting paste keys (human may have intervened)
      this._requireAiWritable(windowId);

      const useShift = this._isTerminalApp(target.appId);
      mgr.inject_key_event(windowId, XKB_KEY_Control_L, true);
      if (useShift) {
        mgr.inject_key_event(windowId, XKB_KEY_Shift_L, true);
      }
      mgr.inject_key_event(windowId, XKB_KEY_v, true);
      mgr.inject_key_event(windowId, XKB_KEY_v, false);
      if (useShift) {
        mgr.inject_key_event(windowId, XKB_KEY_Shift_L, false);
      }
      mgr.inject_key_event(windowId, XKB_KEY_Control_L, false);

      // Give target app time to complete selection transfer before restoring human clipboard
      await this._sleepMs(180);
    } finally {
      try {
        const cur = await this._clipboardGetText(250);
        if (cur === text) {
          if (prevText !== null) {
            cb.set_text(St.ClipboardType.CLIPBOARD, prevText);
          } else if (prevMime && prevBytes && prevBytes.length > 0) {
            cb.set_content(St.ClipboardType.CLIPBOARD, prevMime, new GLib.Bytes(prevBytes));
          } else {
            cb.set_text(St.ClipboardType.CLIPBOARD, '');
          }
        }
      } catch {
        // Ignore restore errors
      }
    }
  }

  private _returnDbusError(invocation: any, err: any): void {
    const msg = String(err?.message ?? err);
    const errName = msg.includes('ERR_PAUSED_BY_USER')
      ? 'org.muta.AiDesktop.Error.ERR_PAUSED_BY_USER'
      : msg.includes('ERR_SEAT_GRABBED')
        ? 'org.muta.AiDesktop.Error.ERR_SEAT_GRABBED'
        : msg.includes('ERR_NOT_FOUND') || msg.includes('not found')
          ? 'org.muta.AiDesktop.Error.ERR_NOT_FOUND'
          : msg.includes('ERR_PERMISSION_DENIED')
            ? 'org.muta.AiDesktop.Error.ERR_PERMISSION_DENIED'
            : 'org.muta.AiDesktop.Error.ERR_FAILED';
    invocation.return_dbus_error(errName, msg);
  }

  CommitTextAsync(params: [number, string], invocation: any): void {
    const [rawWindowId, text] = params;
    const windowId = Number(rawWindowId);
    let target: WindowInfo;
    try {
      target = this._requireAiWritable(windowId);
    } catch (err) {
      this._returnDbusError(invocation, err);
      return;
    }

    if (!text) {
      invocation.return_value(null);
      return;
    }

    const mgr = this._getAiSeatManager();
    if (!mgr) {
      invocation.return_value(null);
      return;
    }

    try {
      mgr.commit_text(windowId, text);
      invocation.return_value(null);
      return;
    } catch (err: any) {
      const msg = String(err?.message ?? err);
      const isFallbackNeeded =
        msg.includes('ERR_UNSUPPORTED_TEXT_FALLBACK') ||
        msg.includes('text-input-v3');
      if (!isFallbackNeeded) {
        this._returnDbusError(invocation, err);
        return;
      }
    }

    // Fallback for non-ASCII text on apps without zwp_text_input_v3
    // (e.g. VS Code / Electron / XWayland / terminals): serialized atomic paste
    // with automatic save & restore of the user's clipboard.
    const run = this._pasteQueue.then(() =>
      this._commitTextViaClipboardPaste(windowId, target, text)
    );
    this._pasteQueue = run.catch(() => {});
    run
      .then(() => invocation.return_value(null))
      .catch((err) => this._returnDbusError(invocation, err));
  }

  GetClipboardAsync(params: [string], invocation: any): void {
    const [mime] = params;
    const run = async (): Promise<Uint8Array> => {
      if (this._isTextMime(mime)) {
        const txt = await this._clipboardGetText();
        if (txt !== null) {
          return new TextEncoder().encode(txt);
        }
      } else {
        const raw = await this._clipboardGetContent(mime);
        if (raw && raw.length > 0) {
          return raw;
        }
      }
      const mgr = this._getAiSeatManager();
      if (mgr && typeof mgr.get_clipboard === 'function') {
        const bytes = mgr.get_clipboard(mime);
        return bytes ? new Uint8Array(bytes.get_data()) : new Uint8Array();
      }
      return this._clipboard.get(mime) ?? new Uint8Array();
    };
    run()
      .then((data) => invocation.return_value(new GLib.Variant('(ay)', [data])))
      .catch((err) => this._returnDbusError(invocation, err));
  }

  SetClipboard(mime: string, data: Uint8Array): void {
    const arr = data instanceof Uint8Array ? data : new Uint8Array(data);
    const mgr = this._getAiSeatManager();
    if (mgr && typeof mgr.set_clipboard === 'function') {
      mgr.set_clipboard(mime, new GLib.Bytes(arr));
    } else {
      this._clipboard.set(mime, arr);
    }
    try {
      const cb = St.Clipboard.get_default();
      if (this._isTextMime(mime)) {
        const text = new TextDecoder('utf-8').decode(arr);
        cb.set_text(St.ClipboardType.CLIPBOARD, text);
      } else {
        cb.set_content(St.ClipboardType.CLIPBOARD, mime, new GLib.Bytes(arr));
      }
      mgr?.sync_clipboard_to_window?.(0);
    } catch (err) {
      logError(err as any, 'Muta: St.Clipboard sync failed');
    }
  }

  EmergencyResetSeat(): void {
    this._cancelAllAutoResume();
    this._getAiSeatManager()?.emergency_reset_seat();
    // Pause all OWNER_SHARED windows locally as well
    for (const w of this.getManagedWindows()) {
      if (w.owner === 'OWNER_SHARED') {
        const st = this._stateForWindow(w.metaWindow);
        st.paused = true;
        this._emitWindowStateChanged(w.id, st.owner, st.readable, true);
      }
    }
    this._callbacks.onAiCursorMoved(0, 0, 0, false);
    this._callbacks.onWindowsChanged();
  }

  ShowApprovalRequest(
    reqId: string,
    category: string,
    summary: string,
    detail: Record<string, any>
  ): void {
    const unpacked: Record<string, string> = {};
    for (const [k, v] of Object.entries(detail || {})) {
      unpacked[k] = typeof v?.deepUnpack === 'function' ? String(v.deepUnpack()) : String(v);
    }
    this._callbacks.onApprovalRequested({ reqId, category, summary, detail: unpacked });
  }

  ShowDisconnectPrompt(reason: string, aiWindowIds: number[]): void {
    this._callbacks.onDisconnectPrompt(reason, aiWindowIds);
  }

  PostChatMessage(role: string, text: string, meta: Record<string, any>): void {
    const unpacked: Record<string, string> = {};
    for (const [k, v] of Object.entries(meta || {})) {
      unpacked[k] = typeof v?.deepUnpack === 'function' ? String(v.deepUnpack()) : String(v);
    }
    this._callbacks.onChatMessage(role, text, unpacked);
  }

  // --- Signal emitters ---

  private _emitWindowStateChanged(
    windowId: number,
    owner: AiOwner,
    readable: boolean,
    paused: boolean
  ): void {
    this._dbusImpl?.emit_signal(
      'WindowStateChanged',
      new GLib.Variant('(tsbb)', [windowId, owner, readable, paused])
    );
  }

  emitUserIntervened(windowId: number): void {
    this._dbusImpl?.emit_signal('UserIntervened', new GLib.Variant('(t)', [windowId]));
  }

  emitUserChatSubmitted(text: string, attachedWindowIds: number[]): void {
    this._dbusImpl?.emit_signal(
      'UserChatSubmitted',
      new GLib.Variant('(sat)', [text, attachedWindowIds])
    );
  }

  emitApprovalResolved(reqId: string, approved: boolean, options: Record<string, string> = {}): void {
    const dict: Record<string, any> = {};
    for (const [k, v] of Object.entries(options)) {
      dict[k] = new GLib.Variant('s', v);
    }
    this._dbusImpl?.emit_signal(
      'ApprovalResolved',
      new GLib.Variant('(sba{sv})', [reqId, approved, dict])
    );
  }

  emitDisconnectActionChosen(action: 'reclaim_all' | 'wait_reconnect'): void {
    this._dbusImpl?.emit_signal('DisconnectActionChosen', new GLib.Variant('(s)', [action]));
  }
}
