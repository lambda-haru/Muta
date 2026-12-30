import GdkPixbuf from 'gi://GdkPixbuf';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Mtk from 'gi://Mtk';
import Shell from 'gi://Shell';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

import type { AiOwner, ApprovalRequest, InheritMode, WindowInfo } from './types.js';

const AUTH_PROMPT_TOKENS = [
  'gcr-prompter',
  'polkit-gnome-authentication-agent',
  'polkit-kde-authentication-agent',
  'polkit-mate-authentication-agent',
  'org.gnome.shell.portalhelper',
];

// Preserved across GNOME Shell screen-lock / suspend (disable -> enable cycle)
// so Boost ownership snapshots are never lost when locking the screen.
let _persistedBoostActive = false;
let _persistedBoostPaused = false;
let _persistedBoostSnapshot = new Map<number, { owner: AiOwner; readable: boolean }>();

const XKB_KEY_Control_L = 0xffe3;
const XKB_KEY_Shift_L = 0xffe1;
const XKB_KEY_Left = 0xff51;
const XKB_KEY_a = 0x0061;
const XKB_KEY_c = 0x0063;
const XKB_KEY_u = 0x0075;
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
    <method name="InjectPointerClick">
      <arg type="t" name="window_id" direction="in"/>
      <arg type="d" name="rel_x" direction="in"/>
      <arg type="d" name="rel_y" direction="in"/>
      <arg type="u" name="button" direction="in"/>
      <arg type="u" name="count" direction="in"/>
    </method>
    <method name="InjectPointerDrag">
      <arg type="t" name="window_id" direction="in"/>
      <arg type="d" name="from_x" direction="in"/>
      <arg type="d" name="from_y" direction="in"/>
      <arg type="d" name="to_x" direction="in"/>
      <arg type="d" name="to_y" direction="in"/>
      <arg type="u" name="button" direction="in"/>
      <arg type="u" name="steps" direction="in"/>
      <arg type="u" name="duration_ms" direction="in"/>
    </method>
    <method name="InjectPointerScrollAt">
      <arg type="t" name="window_id" direction="in"/>
      <arg type="d" name="rel_x" direction="in"/>
      <arg type="d" name="rel_y" direction="in"/>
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
    <method name="CopyTextFromWindow">
      <arg type="t" name="window_id" direction="in"/>
      <arg type="b" name="select_all" direction="in"/>
      <arg type="s" name="text" direction="out"/>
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
    <method name="ResolvePortalOwner">
      <arg type="s" name="app_id" direction="in"/>
      <arg type="s" name="parent_window" direction="in"/>
      <arg type="s" name="owner" direction="out"/>
    </method>
    <method name="CaptureScreen">
      <arg type="i" name="monitor_index" direction="in"/>
      <arg type="ay" name="png_bytes" direction="out"/>
      <arg type="s" name="protected_rects_json" direction="out"/>
    </method>
    <method name="ManageWindow">
      <arg type="t" name="window_id" direction="in"/>
      <arg type="s" name="action" direction="in"/>
      <arg type="a{sv}" name="params" direction="in"/>
      <arg type="b" name="ok" direction="out"/>
    </method>
    <method name="TriggerGlobalShortcut">
      <arg type="as" name="keys" direction="in"/>
      <arg type="b" name="ok" direction="out"/>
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
  onBoostStateChanged?: (active: boolean, paused: boolean) => void;
  shouldDeferBoostWindow?: (win: WindowInfo) => boolean;
  onBoostActivated?: (deferredWindows: WindowInfo[]) => void;
  onBoostDeactivated?: () => void;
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
  private _sharedPassthroughPatterns: string[] = [];
  private _deniedReadPatterns: string[] = [];
  private _inheritMode: InheritMode = 'sandboxed_only';
  private _boostActive = false;
  private _boostPaused = false;
  private _boostSnapshot = new Map<number, { owner: AiOwner; readable: boolean }>();
  private _boostAutoResumeTimerId = 0;
  private _emergencyLocked = false;
  private _lastShortcutWindowId = 0;
  private _lastSeat1ActionMs = 0;
  private _lastSeat1WindowId = 0;
  private _autoResumeTimers = new Map<number, number>();
  private _pausedNotifiedWindows = new Set<number>();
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
      this._pausedNotifiedWindows.delete(id);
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
          if (this._boostActive) {
            this._autoEnrollWindowInBoost(win);
          } else {
            const st = this._stateForWindow(win);
            if (st.owner === 'OWNER_SHARED') {
              this._applySharedModeForWindow(this._windowId(win), win.get_gtk_application_id?.() || win.get_wm_class?.() || '');
            }
          }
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
          this._pausedNotifiedWindows.delete(id);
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
          const wid = Number(windowId);
          if (this._boostActive) {
            if (this._boostPaused) {
              // Already paused: only refresh auto-resume countdown (avoid rebuilding sidebar/ClutterClone 4x/sec)
              this._scheduleBoostAutoResume();
              return;
            }
            this.pauseBoost();
            this.emitUserIntervened(wid);
            return;
          }
          // Always extend inactivity countdown while user keeps interacting
          this._scheduleAutoResume(wid);
          if (this._pausedNotifiedWindows.has(wid)) {
            // Already paused & notified: avoid 250ms-interval UI redraws during trackpad scrolling
            return;
          }
          this._pausedNotifiedWindows.add(wid);
          this.emitUserIntervened(wid);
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

    // Restore Boost mode safely (paused) after returning from screen lock / suspend
    if (_persistedBoostActive) {
      this._boostActive = true;
      this._boostPaused = true;
      this._boostSnapshot = new Map(_persistedBoostSnapshot);
      _persistedBoostActive = false;
      _persistedBoostPaused = false;
      _persistedBoostSnapshot.clear();
      try {
        mgr?.set_boost_active?.(true);
      } catch {
        // Ignore
      }
      this.pauseBoost();
    }
  }

  disable(preserveState = false): void {
    this._cancelBoostAutoResume();
    this._cancelAllAutoResume();
    this._pausedNotifiedWindows.clear();
    if (this._boostActive) {
      if (preserveState) {
        // Screen lock / suspend: pause Boost safely and preserve ownership snapshot for unlock
        this.pauseBoost();
        _persistedBoostActive = true;
        _persistedBoostPaused = true;
        _persistedBoostSnapshot = new Map(this._boostSnapshot);
        this._boostActive = false;
        this._boostPaused = false;
        this._boostSnapshot.clear();
      } else {
        _persistedBoostActive = false;
        _persistedBoostPaused = false;
        _persistedBoostSnapshot.clear();
        this.setBoostMode(false);
      }
    } else if (!preserveState) {
      _persistedBoostActive = false;
      _persistedBoostPaused = false;
      _persistedBoostSnapshot.clear();
    }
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
    if (!low) return false;
    if (low.startsWith('org.muta.aidesktop.settings') || low.includes('muta-settings')) {
      return true;
    }
    return AUTH_PROMPT_TOKENS.some((tok) => low.includes(tok));
  }

  private _globMatch(pattern: string, value: string): boolean {
    const p = (pattern || '').trim().toLowerCase();
    const v = (value || '').trim().toLowerCase();
    if (!p || !v) return false;
    const escaped = p.replace(/[.+^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '.*').replace(/\?/g, '.');
    try {
      return new RegExp(`^${escaped}$`, 'i').test(v);
    } catch {
      return false;
    }
  }

  private _isSharedPassthroughApp(appId: string): boolean {
    if (!appId) return false;
    return this._sharedPassthroughPatterns.some((pat) => this._globMatch(pat, appId));
  }

  isBoostExcludedApp(appId: string): boolean {
    if (this.isProtectedApp(appId)) return true;
    if (!appId) return false;
    return this._deniedReadPatterns.some((pat) => this._globMatch(pat, appId));
  }

  private _isBoostExcludedApp(appId: string): boolean {
    return this.isBoostExcludedApp(appId);
  }

  private _applySharedModeForWindow(windowId: number, appId: string): void {
    const mgr = this._getAiSeatManager();
    if (!mgr || typeof mgr.set_shared_mode !== 'function') return;
    const mode = this._isSharedPassthroughApp(appId) ? 1 : 0; // 1 = PASSTHROUGH, 0 = MEDIATED
    try {
      mgr.set_shared_mode(windowId, mode);
    } catch {
      // Ignore if window already gone
    }
  }

  setSharedPassthroughApps(patterns: string[]): void {
    this._sharedPassthroughPatterns = Array.isArray(patterns) ? patterns.map(String) : [];
    for (const w of this.getManagedWindows()) {
      if (w.owner === 'OWNER_SHARED') {
        this._applySharedModeForWindow(w.id, w.appId);
      }
    }
  }

  setDeniedReadAppPatterns(patterns: string[]): void {
    this._deniedReadPatterns = Array.isArray(patterns) ? patterns.map(String) : [];
  }

  setInheritMode(mode: InheritMode): void {
    this._inheritMode = mode;
    const mgr = this._getAiSeatManager();
    if (mgr && typeof mgr.set_inherit_mode === 'function') {
      const enumVal = mode === 'off' ? 0 : mode === 'all_ai_spawned' ? 2 : 1;
      mgr.set_inherit_mode(enumVal);
    }
  }

  isBoostActive(): boolean {
    return this._boostActive;
  }

  isBoostPaused(): boolean {
    return this._boostPaused;
  }

  private _cancelBoostAutoResume(): void {
    if (this._boostAutoResumeTimerId) {
      GLib.source_remove(this._boostAutoResumeTimerId);
      this._boostAutoResumeTimerId = 0;
    }
  }

  private _scheduleBoostAutoResume(): void {
    this._cancelBoostAutoResume();
    if (!this._boostActive || !this._boostPaused || this._sharedAutoResumeSec <= 0) return;
    this._boostAutoResumeTimerId = GLib.timeout_add_seconds(
      GLib.PRIORITY_DEFAULT,
      this._sharedAutoResumeSec,
      () => {
        this._boostAutoResumeTimerId = 0;
        if (this._boostActive && this._boostPaused) {
          this.resumeBoost();
        }
        return GLib.SOURCE_REMOVE;
      }
    );
  }

  private _autoEnrollWindowInBoost(win: any): void {
    if (!this._boostActive || !win) return;
    const wtype = win.get_window_type?.();
    if (wtype !== Meta.WindowType.NORMAL || win.is_skip_taskbar?.()) return;
    const appId = win.get_gtk_application_id?.() || win.get_wm_class?.() || '';
    if (this._isBoostExcludedApp(appId)) return;
    const id = this._windowId(win);
    if (!id) return;
    const rect = win.get_frame_rect?.() ?? { x: 0, y: 0, width: 0, height: 0 };
    const info: WindowInfo = {
      id,
      pid: typeof win.get_pid === 'function' ? Number(win.get_pid()) : 0,
      title: (win.get_title?.() || '').trim() || appId,
      appId,
      owner: 'OWNER_USER',
      readable: false,
      paused: false,
      isXwayland: this._isXwayland(win),
      geometry: [rect.x, rect.y, rect.width, rect.height],
      metaWindow: win,
    };
    if (this._callbacks.shouldDeferBoostWindow?.(info)) {
      // High-privilege windows (Nautilus / terminals) under sandboxed Boost are handled
      // exclusively via HandoverManager (matched by PID if launched in bwrap; host instances stay USER).
      return;
    }
    this.setWindowOwner(id, 'OWNER_SHARED');
    if (this._boostPaused) {
      this.pauseSharedWindow(id);
    }
  }

  pauseSharedWindow(windowId: number): void {
    this._pausedNotifiedWindows.add(windowId);
    const mgr = this._getAiSeatManager();
    if (mgr && typeof mgr.pause_shared_window === 'function') {
      mgr.pause_shared_window(windowId);
    } else {
      const st = this._localState.get(windowId);
      if (st) st.paused = true;
    }
    const target = this.getManagedWindows().find((w) => w.id === windowId);
    if (target) {
      this._emitWindowStateChanged(target.id, target.owner, target.readable, true);
    }
  }

  setBoostMode(active: boolean): void {
    if (active === this._boostActive) return;
    const mgr = this._getAiSeatManager();

    if (active) {
      this._boostSnapshot.clear();
      const wins = this.getManagedWindows();
      for (const w of wins) {
        this._boostSnapshot.set(w.id, { owner: w.owner, readable: w.readable });
      }
      this._boostActive = true;
      this._boostPaused = false;
      this._cancelAllAutoResume();
      this._cancelBoostAutoResume();
      mgr?.set_boost_active?.(true);

      // Notify daemon BEFORE launching Boost sandboxes so LaunchSandboxedApp sees boost_active=true
      this._callbacks.onBoostStateChanged?.(true, false);

      const deferred: WindowInfo[] = [];
      for (const w of wins) {
        if (this._isBoostExcludedApp(w.appId)) continue;
        if (this._callbacks.shouldDeferBoostWindow?.(w)) {
          deferred.push(w);
          continue;
        }
        this.setWindowOwner(w.id, 'OWNER_SHARED');
      }
      if (deferred.length > 0) {
        this._callbacks.onBoostActivated?.(deferred);
      }
      this._callbacks.onWindowsChanged();
      return;
    }

    // Turning Boost OFF: reclaim Boost-created sandboxes first, then restore ownership snapshot
    this._cancelBoostAutoResume();
    this._cancelAllAutoResume();
    this._boostActive = false;
    this._boostPaused = false;
    mgr?.set_boost_active?.(false);
    this._callbacks.onBoostDeactivated?.();

    const snapshot = new Map(this._boostSnapshot);
    this._boostSnapshot.clear();
    for (const w of this.getManagedWindows()) {
      if (this.isProtectedApp(w.appId)) continue;
      const prev = snapshot.get(w.id);
      if (prev) {
        this.setWindowOwner(w.id, prev.owner);
        this.setWindowReadable(w.id, prev.readable);
      } else if (w.owner !== 'OWNER_USER') {
        this.setWindowOwner(w.id, 'OWNER_USER');
        this.setWindowReadable(w.id, false);
      }
    }
    this._callbacks.onBoostStateChanged?.(false, false);
    this._callbacks.onWindowsChanged();
  }

  /** Replace the Boost restore snapshot so switching sessions while Boost is ON restores the active session on Boost exit. */
  replaceBoostSnapshot(entries: Map<number, { owner: AiOwner; readable: boolean }>): void {
    this._boostSnapshot.clear();
    for (const w of this.getManagedWindows()) {
      if (this.isProtectedApp(w.appId)) continue;
      const desired = entries.get(w.id);
      this._boostSnapshot.set(
        w.id,
        desired ? { owner: desired.owner, readable: desired.readable } : { owner: 'OWNER_USER', readable: false }
      );
    }
  }

  /** Atomically apply a target ownership/readable map across all non-protected windows (used on session switch). */
  applyWindowContextMap(entries: Map<number, { owner: AiOwner; readable: boolean }>): void {
    const wins = this.getManagedWindows();
    const mgr = this._getAiSeatManager();

    // Determine unified XWayland owner from target map (if any XWayland window is AI/Shared)
    let x11Owner: AiOwner = 'OWNER_USER';
    for (const w of wins) {
      if (!w.isXwayland || this.isProtectedApp(w.appId)) continue;
      const desired = entries.get(w.id);
      if (desired?.owner === 'OWNER_AI') {
        x11Owner = 'OWNER_AI';
        break;
      }
      if (desired?.owner === 'OWNER_SHARED') {
        x11Owner = 'OWNER_SHARED';
      }
    }

    let x11AppliedOnMgr = false;
    for (const w of wins) {
      if (this.isProtectedApp(w.appId)) continue;
      const desired = entries.get(w.id);
      const targetOwner: AiOwner = w.isXwayland
        ? x11Owner
        : (desired?.owner ?? 'OWNER_USER');
      const targetReadable = Boolean(desired?.readable) || targetOwner !== 'OWNER_USER';

      if (targetOwner !== 'OWNER_USER') {
        this._emergencyLocked = false;
      }
      this._cancelAutoResume(w.id);
      this._pausedNotifiedWindows.delete(w.id);

      if (mgr) {
        if (!w.isXwayland || !x11AppliedOnMgr) {
          const enumVal = targetOwner === 'OWNER_AI' ? 1 : targetOwner === 'OWNER_SHARED' ? 2 : 0;
          mgr.set_window_owner(w.id, enumVal);
          if (targetOwner === 'OWNER_SHARED') {
            this._applySharedModeForWindow(w.id, w.appId);
          }
          if (w.isXwayland) x11AppliedOnMgr = true;
        }
        mgr.set_window_readable(w.id, targetReadable);
      } else {
        if (w.isXwayland) {
          this._xwaylandOwner = x11Owner;
        }
        const st = this._stateForWindow(w.metaWindow);
        st.owner = targetOwner;
        st.readable = targetReadable;
        st.paused = false;
      }

      const fresh = this.getManagedWindows().find((x) => x.id === w.id);
      if (fresh) {
        this._emitWindowStateChanged(fresh.id, fresh.owner, fresh.readable, fresh.paused);
      }
    }
    this._callbacks.onWindowsChanged();
  }

  pauseBoost(): void {
    if (!this._boostActive) return;
    const mgr = this._getAiSeatManager();
    this._boostPaused = true;
    for (const w of this.getManagedWindows()) {
      if (w.owner === 'OWNER_SHARED') {
        if (mgr && typeof mgr.pause_shared_window === 'function') {
          mgr.pause_shared_window(w.id);
        } else {
          const st = this._stateForWindow(w.metaWindow);
          st.paused = true;
        }
        this._emitWindowStateChanged(w.id, 'OWNER_SHARED', w.readable, true);
      }
    }
    this._scheduleBoostAutoResume();
    this._callbacks.onBoostStateChanged?.(true, true);
    this._callbacks.onWindowsChanged();
  }

  resumeBoost(): void {
    if (!this._boostActive) return;
    this._cancelBoostAutoResume();
    this._pausedNotifiedWindows.clear();
    const mgr = this._getAiSeatManager();
    this._boostPaused = false;
    for (const w of this.getManagedWindows()) {
      if (w.owner === 'OWNER_SHARED') {
        if (mgr) {
          mgr.resume_shared_window(w.id);
        } else {
          const st = this._stateForWindow(w.metaWindow);
          st.paused = false;
        }
        this._emitWindowStateChanged(w.id, 'OWNER_SHARED', w.readable, false);
      }
    }
    this._callbacks.onBoostStateChanged?.(true, false);
    this._callbacks.onWindowsChanged();
  }

  setWindowOwner(windowId: number, owner: AiOwner): void {
    const current = this.getManagedWindows().find((w) => w.id === windowId);
    if (current && this.isProtectedApp(current.appId) && owner !== 'OWNER_USER') {
      return;
    }
    if (owner !== 'OWNER_USER') {
      this._emergencyLocked = false;
    }
    if (current?.isXwayland) {
      for (const w of this.getManagedWindows()) {
        if (w.isXwayland) {
          this._cancelAutoResume(w.id);
          this._pausedNotifiedWindows.delete(w.id);
        }
      }
    } else {
      this._cancelAutoResume(windowId);
      this._pausedNotifiedWindows.delete(windowId);
    }
    const mgr = this._getAiSeatManager();
    if (mgr) {
      const enumVal = owner === 'OWNER_AI' ? 1 : owner === 'OWNER_SHARED' ? 2 : 0;
      mgr.set_window_owner(windowId, enumVal);
      if (owner === 'OWNER_SHARED' && current) {
        this._applySharedModeForWindow(windowId, current.appId);
      }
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
    if (current && this._isBoostExcludedApp(current.appId) && readable) {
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
      this._cancelBoostAutoResume();
      this._cancelAllAutoResume();
      return;
    }
    if (next !== prev) {
      if (this._emergencyLocked) {
        return;
      }
      if (this._boostActive && this._boostPaused) {
        this._scheduleBoostAutoResume();
        return;
      }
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
    if (this._emergencyLocked || this._sharedAutoResumeSec <= 0 || !windowId) return;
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
    this._pausedNotifiedWindows.delete(windowId);
    this._emergencyLocked = false;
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

  getTargetWindowForShortcut(): WindowInfo | null {
    const wins = this.getManagedWindows();
    // 1. Check topmost window under the pointer — essential for OWNER_AI windows,
    //    which intentionally never receive seat0 keyboard focus_window.
    try {
      const [px, py] = global.get_pointer();
      const actors = global.get_window_actors();
      for (let i = actors.length - 1; i >= 0; i--) {
        const actor = actors[i];
        if (!actor || actor.is_destroyed?.() || !actor.visible) continue;
        const mw = actor.get_meta_window?.();
        if (!mw || mw.minimized) continue;
        const wid = this._windowId(mw);
        const match = wins.find((w) => w.id === wid);
        if (!match) continue;
        const [gx, gy, gw, gh] = match.geometry;
        if (px >= gx && px < gx + gw && py >= gy && py < gy + gh) {
          if (match.owner === 'OWNER_AI') {
            this._lastShortcutWindowId = match.id;
            return match;
          }
          break;
        }
      }
    } catch {
      // Ignore pointer lookup errors
    }

    // 2. Otherwise use currently focused seat0 window
    const focused = global.display.focus_window;
    if (focused) {
      const fid = this._windowId(focused);
      const hit = wins.find((w) => w.id === fid);
      if (hit) {
        this._lastShortcutWindowId = hit.id;
        return hit;
      }
    }

    // 3. Fallback to most recently cycled window (e.g. immediately after USER -> AI unset focus)
    if (this._lastShortcutWindowId) {
      const prev = wins.find((w) => w.id === this._lastShortcutWindowId);
      if (prev) return prev;
    }
    return null;
  }

  cycleFocusedWindowOwner(): void {
    const target = this.getTargetWindowForShortcut();
    if (!target) return;
    const next: AiOwner =
      target.owner === 'OWNER_USER'
        ? 'OWNER_AI'
        : target.owner === 'OWNER_AI'
          ? 'OWNER_SHARED'
          : 'OWNER_USER';
    this.setWindowOwner(target.id, next);
  }

  // --- D-Bus Methods (org.muta.AiDesktop.Compositor) ---

  ListWindows(): any[] {
    const result: any[] = [];
    for (const w of this.getManagedWindows(true)) {
      if (this._isBoostExcludedApp(w.appId)) continue;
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
    const [rawWindowId, rawCrop] = params;
    const windowId = Number(rawWindowId);
    const mgr = this._getAiSeatManager();
    if (!mgr || typeof mgr.capture_window_memfd !== 'function') {
      invocation.return_dbus_error(
        'org.muta.AiDesktop.Error.ERR_BACKEND_UNAVAILABLE',
        `Mutter memfd capture not yet enabled (Step 3.4) for window ${windowId}`
      );
      return;
    }
    // Enforce protected / denied-read app exclusion unconditionally in Layer 2
    for (const actor of global.get_window_actors()) {
      const mw = actor?.get_meta_window?.();
      if (!mw || this._windowId(mw) !== windowId) continue;
      const appId = mw.get_gtk_application_id?.() || mw.get_wm_class?.() || '';
      if (this._isBoostExcludedApp(appId)) {
        invocation.return_dbus_error(
          'org.muta.AiDesktop.Error.ERR_PERMISSION_DENIED',
          `ERR_PERMISSION_DENIED: Window ${windowId} (${appId}) is blocked from AI capture`
        );
        return;
      }
      break;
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
    this._lastSeat1ActionMs = Date.now();
    this._lastSeat1WindowId = windowId;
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

  InjectPointerScrollAtAsync(
    params: [number, number, number, number, number],
    invocation: any
  ): void {
    const [rawWindowId, rawX, rawY, rawDx, rawDy] = params;
    const windowId = Number(rawWindowId);
    const relX = Number(rawX);
    const relY = Number(rawY);
    const dx = Math.max(-20, Math.min(20, Number.isFinite(Number(rawDx)) ? Number(rawDx) : 0));
    const dy = Math.max(-20, Math.min(20, Number.isFinite(Number(rawDy)) ? Number(rawDy) : 0));

    const run = async () => {
      const mgr = this._getAiSeatManager();
      const targetStart = this._requireAiWritable(windowId);
      if (!mgr) {
        this._callbacks.onAiCursorMoved(
          windowId,
          targetStart.geometry[0] + relX,
          targetStart.geometry[1] + relY,
          true
        );
        return;
      }

      if (dx === 0 && dy === 0) {
        mgr.inject_pointer_move(windowId, relX, relY);
        return;
      }

      // Position pointer first and let XWayland/XI2 settle EnterNotify + XI_DeviceChanged
      // before dispatching per-notch scroll frames. Splitting multi-notch scroll into
      // individual frames (and >=2 sub-frames for a 1-notch scroll) prevents XI2 clients
      // (e.g. Avalonia XI2Manager) from swallowing a single-frame scroll during valuator
      // baseline initialization.
      mgr.inject_pointer_move(windowId, relX, relY);
      await this._sleepMs(10);

      const rawSteps = Math.max(Math.round(Math.abs(dx)), Math.round(Math.abs(dy)));
      const steps = Math.max(2, Math.min(20, rawSteps));
      const stepDx = dx / steps;
      const stepDy = dy / steps;

      for (let i = 0; i < steps; i++) {
        this._requireAiWritable(windowId);
        if (typeof mgr.inject_pointer_scroll_at === 'function') {
          mgr.inject_pointer_scroll_at(windowId, relX, relY, stepDx, stepDy);
        } else {
          mgr.inject_pointer_move(windowId, relX, relY);
          mgr.inject_pointer_scroll(windowId, stepDx, stepDy);
        }
        if (i + 1 < steps) {
          await this._sleepMs(10);
        }
      }
    };

    run()
      .then(() => invocation.return_value(null))
      .catch((err) => this._returnDbusError(invocation, err));
  }

  private _injectPointerButtonAt(
    mgr: any,
    target: WindowInfo,
    windowId: number,
    relX: number,
    relY: number,
    button: number,
    pressed: boolean
  ): void {
    if (mgr) {
      if (typeof mgr.inject_pointer_button_at === 'function') {
        mgr.inject_pointer_button_at(windowId, relX, relY, button, pressed);
      } else {
        mgr.inject_pointer_move(windowId, relX, relY);
        mgr.inject_pointer_button(windowId, button, pressed);
      }
    } else {
      this._callbacks.onAiCursorMoved(
        windowId,
        target.geometry[0] + relX,
        target.geometry[1] + relY,
        true
      );
    }
  }

  InjectPointerClickAsync(
    params: [number, number, number, number, number],
    invocation: any
  ): void {
    const [rawWindowId, rawX, rawY, rawButton, rawCount] = params;
    const windowId = Number(rawWindowId);
    const relX = Number(rawX);
    const relY = Number(rawY);
    const button = Number(rawButton) || 1;
    const count = Math.max(1, Math.min(3, Math.floor(Number(rawCount) || 1)));

    const run = async () => {
      const mgr = this._getAiSeatManager();
      for (let i = 0; i < count; i++) {
        const target = this._requireAiWritable(windowId);
        this._injectPointerButtonAt(mgr, target, windowId, relX, relY, button, true);
        await this._sleepMs(20);
        // Re-check writable before release: if user intervened mid-click, Layer 1's
        // filter_user_event() already released held buttons cleanly, so abort without
        // emitting a duplicate release.
        const targetRel = this._requireAiWritable(windowId);
        this._injectPointerButtonAt(mgr, targetRel, windowId, relX, relY, button, false);
        if (i + 1 < count) {
          await this._sleepMs(40);
        }
      }
    };

    run()
      .then(() => invocation.return_value(null))
      .catch((err) => this._returnDbusError(invocation, err));
  }

  InjectPointerDragAsync(
    params: [number, number, number, number, number, number, number, number],
    invocation: any
  ): void {
    const [rawWindowId, rawFromX, rawFromY, rawToX, rawToY, rawButton, rawSteps, rawDurationMs] =
      params;
    const windowId = Number(rawWindowId);
    const fromX = Number(rawFromX);
    const fromY = Number(rawFromY);
    const toX = Number(rawToX);
    const toY = Number(rawToY);
    const button = Number(rawButton) || 1;
    const steps = Math.max(2, Math.min(40, Math.floor(Number(rawSteps) || 10)));
    const durationMs = Math.max(20, Math.min(2000, Math.floor(Number(rawDurationMs) || 120)));
    const stepDelayMs = Math.max(4, Math.round(durationMs / steps));

    const run = async () => {
      const mgr = this._getAiSeatManager();
      const targetStart = this._requireAiWritable(windowId);
      this._injectPointerButtonAt(mgr, targetStart, windowId, fromX, fromY, button, true);
      await this._sleepMs(stepDelayMs);

      for (let i = 1; i <= steps; i++) {
        const targetStep = this._requireAiWritable(windowId);
        const t = i / steps;
        const curX = fromX + (toX - fromX) * t;
        const curY = fromY + (toY - fromY) * t;
        if (mgr) {
          mgr.inject_pointer_move(windowId, curX, curY);
        } else {
          this._callbacks.onAiCursorMoved(
            windowId,
            targetStep.geometry[0] + curX,
            targetStep.geometry[1] + curY,
            true
          );
        }
        await this._sleepMs(stepDelayMs);
      }

      const targetEnd = this._requireAiWritable(windowId);
      this._injectPointerButtonAt(mgr, targetEnd, windowId, toX, toY, button, false);
    };

    run()
      .then(() => invocation.return_value(null))
      .catch((err) => this._returnDbusError(invocation, err));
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

  private _isVsCodeApp(appId: string): boolean {
    const low = (appId || '').trim().toLowerCase().replace(/\.desktop$/, '');
    if (!low) return false;
    const base = low.includes('.') ? low.slice(low.lastIndexOf('.') + 1) : low;
    return (
      low.includes('vscode') ||
      low.includes('vscodium') ||
      base === 'code' ||
      base === 'code-oss' ||
      base === 'code-insiders' ||
      base === 'codium' ||
      base === 'cursor' ||
      base === 'windsurf' ||
      base === 'positron' ||
      base === 'kiro' ||
      base === 'antigravity'
    );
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
      await this._sleepMs(40);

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
      const postPasteMs = text.length > 4096 ? 340 : text.length > 512 ? 240 : 180;
      await this._sleepMs(postPasteMs);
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

  /**
   * SEC-05-safe atomic copy from an explicitly AI-owned or AI-shared window.
   *
   * Saves the human seat0 clipboard locally inside Layer 2 (never returned to AI),
   * overwrites it with an unguessable sentinel, injects optional Ctrl+A + Ctrl+C
   * (Ctrl+Shift+C on terminals) via seat1, returns ONLY text freshly written by the
   * target window (empty string if sentinel is unchanged), and restores the human
   * clipboard in `finally`.
   */
  private async _copyTextFromWindowAtomic(
    windowId: number,
    target: WindowInfo,
    selectAll: boolean
  ): Promise<string> {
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

    const sentinel = `__MUTA_COPY_SENTINEL_${GLib.uuid_string_random()}_${Date.now()}__`;
    let copiedText: string | null = null;

    try {
      cb.set_text(St.ClipboardType.CLIPBOARD, sentinel);
      mgr.sync_clipboard_to_window?.(windowId);
      await this._sleepMs(25);

      this._requireAiWritable(windowId);

      const useShift = this._isTerminalApp(target.appId);
      let didSelectAll = false;
      if (selectAll && !useShift) {
        mgr.inject_key_event(windowId, XKB_KEY_Control_L, true);
        mgr.inject_key_event(windowId, XKB_KEY_a, true);
        mgr.inject_key_event(windowId, XKB_KEY_a, false);
        mgr.inject_key_event(windowId, XKB_KEY_Control_L, false);
        didSelectAll = true;
        await this._sleepMs(30);
        this._requireAiWritable(windowId);
      }

      mgr.inject_key_event(windowId, XKB_KEY_Control_L, true);
      if (useShift) {
        mgr.inject_key_event(windowId, XKB_KEY_Shift_L, true);
      }
      mgr.inject_key_event(windowId, XKB_KEY_c, true);
      mgr.inject_key_event(windowId, XKB_KEY_c, false);
      if (useShift) {
        mgr.inject_key_event(windowId, XKB_KEY_Shift_L, false);
      }
      mgr.inject_key_event(windowId, XKB_KEY_Control_L, false);

      // Poll until the target app replaces our sentinel (fast path ~20-40ms, max ~340ms)
      for (let attempt = 0; attempt < 17; attempt++) {
        await this._sleepMs(20);
        const cur = await this._clipboardGetText(200);
        if (cur !== null && cur !== sentinel) {
          copiedText = cur;
          break;
        }
      }

      // Immediately collapse the Ctrl+A selection so the editor is not left highlighted in blue.
      // On VS Code / Monaco forks, Ctrl+U (`cursorUndo`) restores the exact prior cursor & scroll
      // position without jumping to line 1; on other apps, fall back to safe Left-arrow collapse.
      if (didSelectAll) {
        try {
          this._requireAiWritable(windowId);
          if (this._isVsCodeApp(target.appId)) {
            mgr.inject_key_event(windowId, XKB_KEY_Control_L, true);
            mgr.inject_key_event(windowId, XKB_KEY_u, true);
            mgr.inject_key_event(windowId, XKB_KEY_u, false);
            mgr.inject_key_event(windowId, XKB_KEY_Control_L, false);
          } else {
            mgr.inject_key_event(windowId, XKB_KEY_Left, true);
            mgr.inject_key_event(windowId, XKB_KEY_Left, false);
          }
        } catch {
          // Human may have intervened; skip deselection safely
        }
      }

      if (copiedText !== null) {
        try {
          const encoded = new TextEncoder().encode(copiedText);
          mgr.set_clipboard?.('text/plain;charset=utf-8', new GLib.Bytes(encoded));
        } catch {
          // Best-effort mirror into seat1 isolated clipboard
        }
        return copiedText;
      }
      return '';
    } finally {
      try {
        const cur = await this._clipboardGetText(250);
        if (cur === sentinel || (copiedText !== null && cur === copiedText)) {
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

    // Multiline text (\n/\r) or longer blocks (>= 40 chars) paste verbatim via serialized
    // atomic clipboard paste: avoids zwp_text_input_v3 newline stripping in Chromium/Electron,
    // prevents VS Code auto-closing brackets / auto-indent corruption, and prevents race
    // conditions with subsequent key events.
    const preferAtomicPaste =
      text.includes('\n') || text.includes('\r') || text.length >= 40;

    const run = this._pasteQueue.then(async () => {
      const freshTarget = this._requireAiWritable(windowId);
      if (preferAtomicPaste) {
        await this._commitTextViaClipboardPaste(windowId, freshTarget, text);
        return;
      }

      try {
        mgr.commit_text(windowId, text);
        // Allow Wayland/Electron async IME commit_string pipeline to settle before a
        // subsequent Return/key event arrives from desktop_batch_actions.
        await this._sleepMs(35);
        return;
      } catch (err: any) {
        const msg = String(err?.message ?? err);
        const isFallbackNeeded =
          msg.includes('ERR_UNSUPPORTED_TEXT_FALLBACK') ||
          msg.includes('text-input-v3');
        if (!isFallbackNeeded) {
          throw err;
        }
      }

      await this._commitTextViaClipboardPaste(windowId, freshTarget, text);
    });

    this._pasteQueue = run.catch(() => {});
    run
      .then(() => invocation.return_value(null))
      .catch((err) => this._returnDbusError(invocation, err));
  }

  CopyTextFromWindowAsync(params: [number, boolean], invocation: any): void {
    const [rawWindowId, rawSelectAll] = params;
    const windowId = Number(rawWindowId);
    const selectAll = Boolean(rawSelectAll);
    try {
      this._requireAiWritable(windowId);
    } catch (err) {
      this._returnDbusError(invocation, err);
      return;
    }

    const run = this._pasteQueue.then(async () => {
      const freshTarget = this._requireAiWritable(windowId);
      return this._copyTextFromWindowAtomic(windowId, freshTarget, selectAll);
    });
    this._pasteQueue = run.then(
      () => {},
      () => {}
    );
    run
      .then((text) => invocation.return_value(new GLib.Variant('(s)', [text])))
      .catch((err) => this._returnDbusError(invocation, err));
  }

  GetClipboardAsync(params: [string], invocation: any): void {
    const [mime] = params;
    try {
      // Strictly isolated seat1 clipboard only (§3.3) — NEVER reads human seat0 St.Clipboard.
      const mgr = this._getAiSeatManager();
      let data: Uint8Array;
      if (mgr && typeof mgr.get_clipboard === 'function') {
        const bytes = mgr.get_clipboard(mime);
        data = bytes ? new Uint8Array(bytes.get_data()) : new Uint8Array();
      } else {
        data = this._clipboard.get(mime) ?? new Uint8Array();
      }
      invocation.return_value(new GLib.Variant('(ay)', [data]));
    } catch (err) {
      this._returnDbusError(invocation, err);
    }
  }

  SetClipboard(mime: string, data: Uint8Array): void {
    // Strictly isolated seat1 clipboard only (§3.3) — NEVER overwrites human seat0 St.Clipboard.
    const arr = data instanceof Uint8Array ? data : new Uint8Array(data);
    const mgr = this._getAiSeatManager();
    if (mgr && typeof mgr.set_clipboard === 'function') {
      mgr.set_clipboard(mime, new GLib.Bytes(arr));
    } else {
      this._clipboard.set(mime, arr);
    }
  }

  EmergencyResetSeat(): void {
    this._emergencyLocked = true;
    if (this._boostActive) {
      this.setBoostMode(false);
    }
    this._cancelBoostAutoResume();
    this._cancelAllAutoResume();
    this._getAiSeatManager()?.emergency_reset_seat();
    // Pause BOTH OWNER_AI and OWNER_SHARED windows locally as well
    for (const w of this.getManagedWindows()) {
      if (w.owner === 'OWNER_SHARED' || w.owner === 'OWNER_AI') {
        const st = this._stateForWindow(w.metaWindow);
        st.paused = true;
        this._emitWindowStateChanged(w.id, st.owner, st.readable, true);
      }
    }
    this._callbacks.onAiCursorMoved(0, 0, 0, false);
    this._callbacks.onWindowsChanged();
  }

  private _requireBoostWritable(): void {
    if (!this._boostActive) {
      throw new GLib.Error(
        Gio.DBusError,
        Gio.DBusError.ACCESS_DENIED,
        'ERR_PERMISSION_DENIED: This operation requires Boost mode'
      );
    }
    if (this._boostPaused) {
      throw new GLib.Error(
        Gio.DBusError,
        Gio.DBusError.FAILED,
        'ERR_PAUSED_BY_USER: Boost mode is currently paused by user intervention'
      );
    }
  }

  ResolvePortalOwner(appId: string, parentWindow: string): string {
    const wins = this.getManagedWindows(true);
    const pw = (parentWindow || '').trim();

    // 1. Exact Wayland xdg_foreign handle resolution via Mutter Layer 1
    if (pw.startsWith('wayland:')) {
      const handle = pw.slice('wayland:'.length).trim();
      const mgr = this._getAiSeatManager();
      if (handle && mgr && typeof mgr.lookup_window_by_wayland_handle === 'function') {
        try {
          const wid = Number(mgr.lookup_window_by_wayland_handle(handle) || 0);
          if (wid > 0) {
            const hit = wins.find((w) => w.id === wid);
            if (hit) return this.isProtectedApp(hit.appId) ? 'OWNER_USER' : hit.owner;
          }
        } catch {
          // Ignore lookup failure and fall through to conservative checks
        }
      }
    }

    // 2. Exact X11 XID handle resolution
    if (pw.startsWith('x11:')) {
      const xid = Number.parseInt(pw.slice(4), 16);
      if (!Number.isNaN(xid) && xid > 0) {
        const hit = wins.find((w) => {
          try {
            return Number(w.metaWindow.get_xwindow?.() ?? 0) === xid;
          } catch {
            return false;
          }
        });
        if (hit) return this.isProtectedApp(hit.appId) ? 'OWNER_USER' : hit.owner;
      }
    }

    // 3. App ID resolution (fail-closed if any matching window of that app is AI/Shared)
    const cleanApp = (appId || '').trim().replace(/\.desktop$/i, '').toLowerCase();
    if (cleanApp) {
      if (this.isProtectedApp(cleanApp)) return 'OWNER_USER';
      const matching = wins.filter((w) => {
        const wa = (w.appId || '').trim().replace(/\.desktop$/i, '').toLowerCase();
        return wa === cleanApp || wa.endsWith(`.${cleanApp}`);
      });
      if (matching.length > 0) {
        const aiActive = matching.find(
          (w) => w.owner === 'OWNER_AI' || (w.owner === 'OWNER_SHARED' && !w.paused)
        );
        if (aiActive) return aiActive.owner;
        const focused = global.display.get_focus_window?.();
        const focusedId = focused ? this._windowId(focused) : 0;
        const fMatch = matching.find((w) => w.id === focusedId);
        if (fMatch) return fMatch.owner;
        return matching[0].owner;
      }
    }

    // 4. Ambiguous request (no resolvable parent_window handle and no matching app_id):
    //    Fail-closed whenever any AI or active Shared window exists so an AI process
    //    cannot bypass the restricted FileChooser by omitting parent_window/app_id.
    const anyActiveAi = wins.find(
      (w) =>
        !this.isProtectedApp(w.appId) &&
        (w.owner === 'OWNER_AI' || (w.owner === 'OWNER_SHARED' && !w.paused))
    );
    if (anyActiveAi) {
      return anyActiveAi.owner;
    }

    const focused = global.display.get_focus_window?.();
    if (focused) {
      const fApp = focused.get_gtk_application_id?.() || focused.get_wm_class?.() || '';
      if (this.isProtectedApp(fApp)) return 'OWNER_USER';
      return this._stateForWindow(focused).owner;
    }
    return this._boostActive && !this._boostPaused ? 'OWNER_SHARED' : 'OWNER_USER';
  }

  private _isWindowOrAncestorExcluded(metaWindow: any): boolean {
    let cur = metaWindow;
    let depth = 0;
    while (cur && depth++ < 8) {
      const appId = cur.get_gtk_application_id?.() || cur.get_wm_class?.() || '';
      if (this._isBoostExcludedApp(appId)) {
        return true;
      }
      cur = cur.get_transient_for?.() ?? null;
    }
    return false;
  }

  CaptureScreenAsync(params: [number], invocation: any): void {
    try {
      this._requireBoostWritable();
    } catch (err) {
      this._returnDbusError(invocation, err);
      return;
    }

    // Refuse screen capture while a GNOME Shell system modal (e.g. Polkit / Keyring auth) is active
    if (Number(Main.modalCount || 0) > 0) {
      invocation.return_dbus_error(
        'org.muta.AiDesktop.Error.ERR_PERMISSION_DENIED',
        'ERR_PERMISSION_DENIED: Screen capture blocked while system modal/authentication dialog is active'
      );
      return;
    }

    const [monitorIndex] = params;
    const monitors = Main.layoutManager?.monitors ?? [];
    const mon =
      monitorIndex >= 0 && monitorIndex < monitors.length
        ? monitors[monitorIndex]
        : null;

    const originX = mon ? mon.x : 0;
    const originY = mon ? mon.y : 0;
    const logicalW = mon ? mon.width : Number(global.stage?.width ?? 0);
    const logicalH = mon ? mon.height : Number(global.stage?.height ?? 0);

    // Scan ALL mapped window actors (including OWNER_USER dialogs, popups, skip_taskbar,
    // gcr-prompter, and transient children of protected/password-manager apps).
    const protectedLogicalRects: Array<{ x: number; y: number; width: number; height: number }> = [];
    for (const actor of global.get_window_actors()) {
      if (!actor || actor.is_destroyed?.() || !actor.visible) continue;
      const mw = actor.get_meta_window?.();
      if (!mw || mw.minimized) continue;
      if (!this._isWindowOrAncestorExcluded(mw)) continue;
      const rect = mw.get_buffer_rect?.() ?? mw.get_frame_rect?.();
      if (!rect || rect.width <= 0 || rect.height <= 0) continue;
      protectedLogicalRects.push({
        x: rect.x - originX,
        y: rect.y - originY,
        width: rect.width,
        height: rect.height,
      });
    }

    const screenshot = new Shell.Screenshot();
    const stream = Gio.MemoryOutputStream.new_resizable();
    const onDone = (_obj: any, res: any, isArea: boolean) => {
      try {
        if (isArea) {
          screenshot.screenshot_area_finish(res);
        } else {
          screenshot.screenshot_finish(res);
        }
        stream.close(null);
        const bytes = stream.steal_as_bytes();
        let data: Uint8Array = bytes ? new Uint8Array(bytes.get_data() as any) : new Uint8Array();
        let scaledRects: Array<{ x: number; y: number; width: number; height: number }> = [];

        // Perform HiDPI-scaled blackout redaction directly in Layer 2 before bytes cross D-Bus.
        if (protectedLogicalRects.length > 0 && bytes) {
          const inStream = Gio.MemoryInputStream.new_from_bytes(bytes);
          const pixbuf = GdkPixbuf.Pixbuf.new_from_stream(inStream, null);
          const imgW = Number(pixbuf.get_width());
          const imgH = Number(pixbuf.get_height());
          const scaleX = logicalW > 0 ? imgW / logicalW : 1.0;
          const scaleY = logicalH > 0 ? imgH / logicalH : 1.0;

          for (const r of protectedLogicalRects) {
            const x0 = Math.max(0, Math.floor(r.x * scaleX));
            const y0 = Math.max(0, Math.floor(r.y * scaleY));
            const x1 = Math.min(imgW, Math.ceil((r.x + r.width) * scaleX));
            const y1 = Math.min(imgH, Math.ceil((r.y + r.height) * scaleY));
            const pw = x1 - x0;
            const ph = y1 - y0;
            if (pw > 0 && ph > 0) {
              const mask = GdkPixbuf.Pixbuf.new(
                GdkPixbuf.Colorspace.RGB,
                pixbuf.get_has_alpha(),
                8,
                pw,
                ph
              );
              mask.fill(0x000000ff);
              mask.copy_area(0, 0, pw, ph, pixbuf, x0, y0);
              scaledRects.push({ x: x0, y: y0, width: pw, height: ph });
            }
          }

          const [ok, redactedBuf] = pixbuf.save_to_bufferv('png', [], []);
          if (!ok || !redactedBuf) {
            throw new Error('ERR_FAILED: Failed to encode redacted screen capture');
          }
          data = new Uint8Array(redactedBuf);
        }

        invocation.return_value(
          new GLib.Variant('(ays)', [data, JSON.stringify(scaledRects)])
        );
      } catch (err) {
        this._returnDbusError(invocation, err);
      }
    };

    try {
      if (mon) {
        screenshot.screenshot_area(mon.x, mon.y, mon.width, mon.height, stream, (o: any, r: any) =>
          onDone(o, r, true)
        );
      } else {
        screenshot.screenshot(false, stream, (o: any, r: any) => onDone(o, r, false));
      }
    } catch (err) {
      this._returnDbusError(invocation, err);
    }
  }

  ManageWindow(windowId: number, action: string, rawParams: Record<string, any>): boolean {
    this._requireBoostWritable();
    const unpack = (k: string): any => {
      const v = rawParams?.[k];
      return typeof v?.deepUnpack === 'function' ? v.deepUnpack() : v;
    };

    const act = (action || '').trim().toLowerCase();
    const wm = global.workspace_manager;
    if (act === 'switch_workspace') {
      const idx = Number(unpack('workspace_index') ?? 0);
      if (wm && idx >= 0 && idx < wm.get_n_workspaces()) {
        wm.get_workspace_by_index(idx)?.activate(global.get_current_time());
        return true;
      }
      return false;
    }

    const target = this.getManagedWindows(true).find((w) => w.id === Number(windowId));
    if (!target || this._isBoostExcludedApp(target.appId)) {
      throw new GLib.Error(
        Gio.DBusError,
        Gio.DBusError.ACCESS_DENIED,
        'ERR_PERMISSION_DENIED: Window not found or protected'
      );
    }
    const mw = target.metaWindow;
    const now = global.get_current_time();

    switch (act) {
      case 'move': {
        const x = Number(unpack('x') ?? target.geometry[0]);
        const y = Number(unpack('y') ?? target.geometry[1]);
        mw.move_frame(true, Math.round(x), Math.round(y));
        break;
      }
      case 'resize': {
        const x = Number(unpack('x') ?? target.geometry[0]);
        const y = Number(unpack('y') ?? target.geometry[1]);
        const w = Math.max(100, Number(unpack('width') ?? target.geometry[2]));
        const h = Math.max(80, Number(unpack('height') ?? target.geometry[3]));
        mw.move_resize_frame(true, Math.round(x), Math.round(y), Math.round(w), Math.round(h));
        break;
      }
      case 'minimize':
        mw.minimize();
        break;
      case 'unminimize':
        mw.unminimize();
        break;
      case 'maximize':
        mw.maximize(Meta.MaximizeFlags.BOTH);
        break;
      case 'unmaximize':
        mw.unmaximize(Meta.MaximizeFlags.BOTH);
        break;
      case 'raise':
        mw.unminimize();
        mw.raise();
        break;
      case 'close':
        mw.delete(now);
        break;
      case 'move_workspace': {
        const idx = Number(unpack('workspace_index') ?? 0);
        if (wm && idx >= 0 && idx < wm.get_n_workspaces()) {
          mw.change_workspace_by_index(idx, false);
        } else {
          return false;
        }
        break;
      }
      default:
        return false;
    }
    this._scheduleWindowsChanged();
    return true;
  }

  TriggerGlobalShortcut(keys: string[]): boolean {
    this._requireBoostWritable();
    const norm = (keys || []).map((k) => String(k || '').trim().toLowerCase()).filter(Boolean);
    const keySet = new Set(norm);
    const hasSuper = keySet.has('super') || keySet.has('super_l') || keySet.has('meta');
    const hasAlt = keySet.has('alt') || keySet.has('alt_l');
    const hasCtrl = keySet.has('ctrl') || keySet.has('control') || keySet.has('control_l');
    const hasShift = keySet.has('shift') || keySet.has('shift_l');
    const wm = global.workspace_manager;
    const now = global.get_current_time();

    if (norm.length === 1 && (hasSuper || norm[0] === 'overview')) {
      if (Main.overview.visible) Main.overview.hide();
      else Main.overview.show();
      return true;
    }
    if (norm.length === 1 && norm[0] === 'escape') {
      if (Main.overview.visible) {
        Main.overview.hide();
        return true;
      }
      return false;
    }
    if (hasSuper && keySet.has('a')) {
      Main.overview.showApps();
      return true;
    }
    if (hasAlt && keySet.has('tab')) {
      const ws = wm?.get_active_workspace();
      const wins = this.getManagedWindows().filter(
        (w) => !this._isBoostExcludedApp(w.appId) && (!ws || w.metaWindow.get_workspace?.() === ws)
      );
      if (wins.length === 0) return false;
      const focused = global.display.get_focus_window?.();
      const curIdx = focused ? wins.findIndex((w) => w.id === this._windowId(focused)) : -1;
      const delta = hasShift ? -1 : 1;
      const next = wins[(curIdx + delta + wins.length) % wins.length];
      next.metaWindow.unminimize();
      next.metaWindow.raise();
      return true;
    }
    if (
      (hasSuper && (keySet.has('page_down') || keySet.has('right'))) ||
      (hasCtrl && hasAlt && (keySet.has('right') || keySet.has('down')))
    ) {
      if (!wm) return false;
      const cur = wm.get_active_workspace_index();
      if (cur + 1 < wm.get_n_workspaces()) {
        wm.get_workspace_by_index(cur + 1)?.activate(now);
        return true;
      }
      return false;
    }
    if (
      (hasSuper && (keySet.has('page_up') || keySet.has('left'))) ||
      (hasCtrl && hasAlt && (keySet.has('left') || keySet.has('up')))
    ) {
      if (!wm) return false;
      const cur = wm.get_active_workspace_index();
      if (cur > 0) {
        wm.get_workspace_by_index(cur - 1)?.activate(now);
        return true;
      }
      return false;
    }
    if ((hasSuper || (hasCtrl && hasAlt)) && keySet.has('d')) {
      const ws = wm?.get_active_workspace();
      const wins = this.getManagedWindows().filter(
        (w) => !this._isBoostExcludedApp(w.appId) && (!ws || w.metaWindow.get_workspace?.() === ws)
      );
      const anyVisible = wins.some((w) => !w.metaWindow.minimized);
      for (const w of wins) {
        if (anyVisible) w.metaWindow.minimize();
        else w.metaWindow.unminimize();
      }
      return true;
    }
    return false;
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
