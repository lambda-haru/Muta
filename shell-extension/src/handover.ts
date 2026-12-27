import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';

import type { CompositorDbusService } from './compositorDbus.js';
import type { DaemonClient } from './daemonClient.js';
import type { AiOwner, PolicyConfig, SandboxDirMode, WindowInfo } from './types.js';

export interface SandboxWindowMeta {
  sandboxId: string;
  kind: string;
  targetDir: string;
  dirMode: SandboxDirMode;
  targetOwner: AiOwner;
  originalWindowId: number;
  originalMetaWindow: any | null;
  sandboxMetaWindow?: any | null;
  createdByBoost?: boolean;
  lastX: number;
  lastY: number;
  positionSignalId?: number;
  unmanagedSignalId: number;
  origUnmanagedSignalId?: number;
}

// Preserved across GNOME Shell screen-lock / suspend (disable -> enable cycle)
// so sandboxed AI windows stay alive and parked originals stay hidden on unlock.
const _persistedSandboxes = new Map<number, SandboxWindowMeta>();
const _persistedParkedIds = new Set<number>();

interface PendingSwap {
  sandboxId: string;
  kind: string;
  targetDir: string;
  dirMode: SandboxDirMode;
  targetOwner: AiOwner;
  originalWindowId: number;
  originalMetaWindow: any;
  createdByBoost?: boolean;
  rect: [number, number, number, number];
}

const NAUTILUS_PATTERNS = ['*nautilus*', 'org.gnome.nautilus*'];
const TERMINAL_PATTERNS = [
  '*ptyxis*',
  'org.gnome.console*',
  '*kgx*',
  'org.gnome.terminal*',
  '*ghostty*',
  '*wezterm*',
  '*alacritty*',
  '*kitty*',
  'xterm*',
  '*konsole*',
  '*foot*',
];

export function matchesGlob(value: string, pattern: string): boolean {
  const escaped = pattern
    .toLowerCase()
    .replace(/[.+^${}()|[\]\\]/g, '\\$&')
    .replace(/\*/g, '.*')
    .replace(/\?/g, '.');
  return new RegExp(`^${escaped}$`).test(value.toLowerCase());
}

export function classifyHighPrivilege(
  appId: string,
  policy: PolicyConfig | null
): { isHighPrivilege: boolean; kind: 'nautilus' | 'terminal' | 'other' | '' } {
  const low = (appId || '').trim().toLowerCase();
  if (!low) return { isHighPrivilege: false, kind: '' };
  const patterns = policy?.windows?.high_privilege_apps ?? [
    'org.gnome.Nautilus*',
    '*nautilus*',
    'org.gnome.Ptyxis*',
    '*ptyxis*',
    'org.gnome.Console*',
    '*kgx*',
    'org.gnome.Terminal*',
    'com.mitchellh.ghostty*',
    'org.wezfurlong.wezterm*',
    '*alacritty*',
    '*kitty*',
    '*foot*',
    '*konsole*',
    'xterm*',
  ];
  const matched = patterns.some((p) => matchesGlob(low, p));
  if (!matched) return { isHighPrivilege: false, kind: '' };
  if (NAUTILUS_PATTERNS.some((p) => matchesGlob(low, p))) {
    return { isHighPrivilege: true, kind: 'nautilus' };
  }
  if (TERMINAL_PATTERNS.some((p) => matchesGlob(low, p))) {
    return { isHighPrivilege: true, kind: 'terminal' };
  }
  return { isHighPrivilege: true, kind: 'other' };
}

export class HandoverManager {
  private _compositor: CompositorDbusService;
  private _daemon: DaemonClient;
  private _onChanged: () => void;

  private _pendingSwaps = new Map<string, PendingSwap>();
  private _sandboxByWinId = new Map<number, SandboxWindowMeta>();
  private _parkedOriginalIds = new Set<number>();

  constructor(
    compositor: CompositorDbusService,
    daemon: DaemonClient,
    onChanged: () => void
  ) {
    this._compositor = compositor;
    this._daemon = daemon;
    this._onChanged = onChanged;
    this._hydratePersisted();
  }

  private _isWindowAlive(win: any): boolean {
    if (!win) return false;
    try {
      for (const actor of global.get_window_actors()) {
        if (!actor || actor.is_destroyed?.()) continue;
        if (actor.get_meta_window?.() === win) {
          return true;
        }
      }
    } catch {
      return false;
    }
    return false;
  }

  private _notifyAppWindowsChanged(metaWindow: any): void {
    if (!metaWindow) return;
    try {
      const app = Shell.WindowTracker.get_default().get_window_app(metaWindow);
      app?.emit('windows-changed');
    } catch {
      // Ignore if tracker/app unavailable
    }
  }

  private _disconnectMetaSignals(meta: SandboxWindowMeta): void {
    const sbWin = meta.sandboxMetaWindow;
    if (sbWin) {
      if (meta.positionSignalId) {
        try {
          sbWin.disconnect(meta.positionSignalId);
        } catch {
          // Ignore
        }
        meta.positionSignalId = 0;
      }
      if (meta.unmanagedSignalId) {
        try {
          sbWin.disconnect(meta.unmanagedSignalId);
        } catch {
          // Ignore
        }
        meta.unmanagedSignalId = 0;
      }
    }
    const orig = meta.originalMetaWindow;
    if (orig && meta.origUnmanagedSignalId) {
      try {
        orig.disconnect(meta.origUnmanagedSignalId);
      } catch {
        // Ignore
      }
      meta.origUnmanagedSignalId = 0;
    }
  }

  private _attachMetaSignals(winId: number, sbWin: any, meta: SandboxWindowMeta): void {
    meta.sandboxMetaWindow = sbWin;
    try {
      meta.positionSignalId = sbWin.connect('position-changed', () => {
        try {
          const r = sbWin.get_frame_rect();
          meta.lastX = r.x;
          meta.lastY = r.y;
        } catch {
          // Ignore
        }
      });
      meta.unmanagedSignalId = sbWin.connect('unmanaged', () => {
        if (this._sandboxByWinId.has(winId)) {
          this._sandboxByWinId.delete(winId);
          this._disconnectMetaSignals(meta);
          // Only terminate the sandbox bwrap process group when the LAST tracked toplevel
          // window belonging to this sandboxId closes (so closing a child terminal or extra
          // window inside a sandboxed Nautilus never kills the sibling Nautilus window).
          const hasLiveSibling = Array.from(this._sandboxByWinId.values()).some(
            (other) => other.sandboxId === meta.sandboxId
          );
          if (meta.sandboxId && !hasLiveSibling) {
            this._daemon.closeSandbox(meta.sandboxId).catch(() => {});
          }
          // When the user/app explicitly closes the primary swapped sandbox window itself
          // (rather than reclaiming it to User), close the hidden original window as well.
          if (meta.originalWindowId > 0) {
            this._closeOriginal(meta);
          }
          this._onChanged();
        }
      });
    } catch {
      // Ignore
    }

    const orig = meta.originalMetaWindow;
    if (orig && this._isWindowAlive(orig)) {
      try {
        meta.origUnmanagedSignalId = orig.connect('unmanaged', () => {
          meta.origUnmanagedSignalId = 0;
          meta.originalMetaWindow = null;
          this._parkedOriginalIds.delete(meta.originalWindowId);
        });
      } catch {
        // Ignore
      }
    }
  }

  private _hydratePersisted(): void {
    if (_persistedSandboxes.size === 0 && _persistedParkedIds.size === 0) return;

    for (const [winId, meta] of _persistedSandboxes.entries()) {
      const sbWin = meta.sandboxMetaWindow;
      if (sbWin && this._isWindowAlive(sbWin)) {
        this._sandboxByWinId.set(winId, meta);
        if (meta.originalWindowId && meta.originalMetaWindow && this._isWindowAlive(meta.originalMetaWindow)) {
          this._parkedOriginalIds.add(meta.originalWindowId);
        } else {
          meta.originalMetaWindow = null;
        }
        this._attachMetaSignals(winId, sbWin, meta);
      } else {
        // Sandbox exited while screen was locked -> restore parked original safely
        this._restoreOriginal(meta, false, true);
      }
    }
    _persistedSandboxes.clear();
    _persistedParkedIds.clear();
  }

  destroy(preserveSandboxes = false): void {
    if (preserveSandboxes) {
      // Screen lock / suspend: keep sandboxed AI windows alive and parked originals hidden
      _persistedSandboxes.clear();
      _persistedParkedIds.clear();
      for (const [winId, meta] of this._sandboxByWinId.entries()) {
        this._disconnectMetaSignals(meta);
        _persistedSandboxes.set(winId, meta);
      }
      for (const id of this._parkedOriginalIds) {
        _persistedParkedIds.add(id);
      }
      this._sandboxByWinId.clear();
      this._pendingSwaps.clear();
      this._parkedOriginalIds.clear();
      return;
    }

    _persistedSandboxes.clear();
    _persistedParkedIds.clear();
    for (const meta of this._sandboxByWinId.values()) {
      this._disconnectMetaSignals(meta);
      if (meta.sandboxId) {
        this._daemon.closeSandbox(meta.sandboxId).catch(() => {});
      }
      this._restoreOriginal(meta, false, false);
    }
    this._sandboxByWinId.clear();
    this._pendingSwaps.clear();
    this._parkedOriginalIds.clear();
  }

  isParkedOriginal(windowId: number): boolean {
    return this._parkedOriginalIds.has(windowId);
  }

  getSandboxMeta(windowId: number): SandboxWindowMeta | undefined {
    return this._sandboxByWinId.get(windowId);
  }

  async launchSandboxedSwap(
    origWin: WindowInfo,
    kind: string,
    targetDir: string,
    dirMode: SandboxDirMode,
    targetOwner: AiOwner,
    createdByBoost = false
  ): Promise<void> {
    // Hide the original window from the window list BEFORE spawning the sandboxed
    // window so when the sandboxed window maps and ShellApp emits 'windows-changed',
    // Ubuntu Dock / Dash immediately sees only 1 non-skipTaskbar window (1 dot, "Quit").
    try {
      origWin.metaWindow?.hide_from_window_list?.();
    } catch {
      // Ignore
    }

    let inst;
    try {
      inst = await this._daemon.launchSandboxedApp(
        kind,
        targetDir,
        dirMode,
        targetOwner,
        origWin.id,
        origWin.appId || ''
      );
    } catch (err) {
      try {
        origWin.metaWindow?.show_in_window_list?.();
        this._notifyAppWindowsChanged(origWin.metaWindow);
      } catch {
        // Ignore
      }
      throw err;
    }

    this._pendingSwaps.set(inst.sandbox_id, {
      sandboxId: inst.sandbox_id,
      kind,
      targetDir: inst.target_dir,
      dirMode,
      targetOwner,
      originalWindowId: origWin.id,
      originalMetaWindow: origWin.metaWindow,
      createdByBoost,
      rect: [...origWin.geometry] as [number, number, number, number],
    });
  }

  reclaimBoostSandboxes(): void {
    // Cancel any in-flight Boost swaps and unhide their original windows
    for (const [sid, pending] of Array.from(this._pendingSwaps.entries())) {
      if (!pending.createdByBoost) continue;
      this._pendingSwaps.delete(sid);
      try {
        pending.originalMetaWindow?.show_in_window_list?.();
        this._notifyAppWindowsChanged(pending.originalMetaWindow);
      } catch {
        // Ignore
      }
      this._daemon.closeSandbox(sid).catch(() => {});
    }

    // Reclaim every active Boost-swapped sandboxed window and restore its parked original
    for (const [winId, meta] of Array.from(this._sandboxByWinId.entries())) {
      if (meta.createdByBoost && meta.originalWindowId > 0) {
        this.reclaimSandboxedWindow(winId, meta.sandboxMetaWindow);
      }
    }
  }

  async checkBusyForReclaim(windowId: number): Promise<{ busy: boolean; processes: string[] }> {
    const meta = this._sandboxByWinId.get(windowId);
    if (!meta) return { busy: false, processes: [] };
    return this._daemon.checkSandboxBusy(meta.sandboxId);
  }

  reclaimSandboxedWindow(windowId: number, metaWindow?: any): void {
    const meta = this._sandboxByWinId.get(windowId);
    if (!meta) {
      this._compositor.setWindowOwner(windowId, 'OWNER_USER');
      return;
    }

    const sbWin = metaWindow ?? meta.sandboxMetaWindow;
    // Record latest position of sandbox window before closing it
    try {
      if (sbWin && typeof sbWin.get_frame_rect === 'function') {
        const r = sbWin.get_frame_rect();
        meta.lastX = r.x;
        meta.lastY = r.y;
      }
    } catch {
      // Ignore if window already closing
    }

    this._sandboxByWinId.delete(windowId);
    this._disconnectMetaSignals(meta);

    // Un-hide original BEFORE closing sandbox window so when sandbox unmaps and
    // ShellApp emits 'windows-changed', Dock transitions cleanly 1 -> 1 without flicker.
    this._restoreOriginal(meta, true, false);

    this._daemon.closeSandbox(meta.sandboxId).catch(() => {});
    try {
      sbWin?.delete?.(global.get_current_time());
    } catch {
      // Ignore
    }

    this._onChanged();
  }

  private _closeOriginal(meta: SandboxWindowMeta): void {
    if (!meta.originalWindowId) return;
    this._parkedOriginalIds.delete(meta.originalWindowId);
    const orig = meta.originalMetaWindow;
    meta.originalMetaWindow = null;
    if (!orig) return;

    // Defer out of the sandbox window's `unmanaged` callback so session shutdown /
    // wl_client_destroy never touches an unmanaging MetaWindow synchronously.
    GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
      if (!this._isWindowAlive(orig)) return GLib.SOURCE_REMOVE;
      try {
        orig.delete?.(global.get_current_time());
      } catch {
        return GLib.SOURCE_REMOVE;
      }

      // Safety net: if the original app refuses to close (e.g. a running-process or
      // unsaved-changes confirmation dialog), unhide it so the prompt is visible.
      GLib.timeout_add(GLib.PRIORITY_DEFAULT, 450, () => {
        if (!this._isWindowAlive(orig)) return GLib.SOURCE_REMOVE;
        try {
          if (orig.is_mapped_inhibited?.()) {
            orig.uninhibit_mapped?.();
          }
          orig.show_in_window_list?.();
          if (orig.minimized) {
            orig.unminimize();
          }
          if (typeof orig.move_frame === 'function') {
            orig.move_frame(true, Math.round(meta.lastX), Math.round(meta.lastY));
          }
          orig.activate?.(global.get_current_time());
          this._notifyAppWindowsChanged(orig);
        } catch {
          // Ignore
        }
        return GLib.SOURCE_REMOVE;
      });
      return GLib.SOURCE_REMOVE;
    });
  }

  private _restoreOriginal(meta: SandboxWindowMeta, activate: boolean, deferGeom: boolean): void {
    if (!meta.originalWindowId) return;
    this._parkedOriginalIds.delete(meta.originalWindowId);
    const orig = meta.originalMetaWindow;
    meta.originalMetaWindow = null;
    if (!orig || !this._isWindowAlive(orig)) return;

    try {
      if (orig.is_mapped_inhibited?.()) {
        orig.uninhibit_mapped?.();
      }
      orig.show_in_window_list?.();
      if (orig.minimized) {
        orig.unminimize();
      }
    } catch {
      return;
    }

    const finishRestore = () => {
      if (!this._isWindowAlive(orig)) return;
      try {
        if (typeof orig.move_frame === 'function') {
          orig.move_frame(true, Math.round(meta.lastX), Math.round(meta.lastY));
        }
        if (activate && typeof orig.activate === 'function') {
          orig.activate(global.get_current_time());
        }
        this._notifyAppWindowsChanged(orig);
      } catch {
        // Original window may have been closed externally
      }
    };

    if (deferGeom) {
      GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
        finishRestore();
        return GLib.SOURCE_REMOVE;
      });
    } else {
      finishRestore();
    }
  }

  handleWindowMapped(
    metaWindow: any,
    policy: PolicyConfig | null,
    onUnmatchedHostWindow?: (metaWindow: any) => void
  ): void {
    if (!metaWindow || typeof metaWindow.get_pid !== 'function') return;
    const wtype = metaWindow.get_window_type?.();
    // Ignore context menus, dropdowns, tooltips, and override-redirect popups completely:
    // registering a short-lived menu popup in _sandboxByWinId would fire closeSandbox()
    // when the menu dismisses (e.g. clicking "Open in Terminal" in sandboxed Nautilus!).
    const isNormal = wtype === Meta.WindowType.NORMAL;
    const isDialog = wtype === Meta.WindowType.DIALOG || wtype === Meta.WindowType.MODAL_DIALOG;
    if (!isNormal && !isDialog) return;

    const pid = Number(metaWindow.get_pid());
    const winId = Number(metaWindow.get_id?.() ?? 0);
    if (!pid || !winId) return;

    const aiPids = this._compositor
      .getManagedWindows()
      .filter((w) => w.owner === 'OWNER_AI' && w.id !== winId && (w.pid ?? 0) > 0)
      .map((w) => Number(w.pid));

    this._daemon
      .matchWindowPid(pid, aiPids)
      .then((res) => {
        if (!res.matched) {
          onUnmatchedHostWindow?.(metaWindow);
          return;
        }

        if (res.source === 'sandbox' && res.sandbox) {
          const sb = res.sandbox;
          const pending = this._pendingSwaps.get(sb.sandbox_id);

          if (pending) {
            this._pendingSwaps.delete(sb.sandbox_id);
            const [ox, oy, ow, oh] = pending.rect;
            const applyGeom = () => {
              try {
                if (typeof metaWindow.move_resize_frame === 'function') {
                  metaWindow.move_resize_frame(true, ox, oy, ow, oh);
                }
              } catch {
                // Ignore
              }
            };
            applyGeom();
            GLib.timeout_add(GLib.PRIORITY_DEFAULT, 140, () => {
              applyGeom();
              return GLib.SOURCE_REMOVE;
            });

            this._compositor.setWindowOwner(winId, pending.targetOwner);
            if (
              pending.targetOwner === 'OWNER_SHARED' &&
              this._compositor.isBoostActive() &&
              this._compositor.isBoostPaused()
            ) {
              this._compositor.pauseSharedWindow(winId);
            }

            const meta: SandboxWindowMeta = {
              sandboxId: sb.sandbox_id,
              kind: sb.kind,
              targetDir: sb.target_dir,
              dirMode: sb.dir_mode,
              targetOwner: pending.targetOwner,
              originalWindowId: pending.originalWindowId,
              originalMetaWindow: pending.originalMetaWindow,
              sandboxMetaWindow: metaWindow,
              createdByBoost: Boolean(pending.createdByBoost),
              lastX: ox,
              lastY: oy,
              positionSignalId: 0,
              unmanagedSignalId: 0,
              origUnmanagedSignalId: 0,
            };

            this._attachMetaSignals(winId, metaWindow, meta);
            this._sandboxByWinId.set(winId, meta);
            this._parkedOriginalIds.add(pending.originalWindowId);
            try {
              const orig = pending.originalMetaWindow;
              // Suppress mapping/rendering directly at the Mutter compositor level
              // (META_COMP_EFFECT_NONE -> immediate clutter_actor_hide with no minimize
              // animation or icon-geometry race) and keep hidden from Dock/Alt+Tab/Overview.
              if (orig && this._isWindowAlive(orig)) {
                orig.hide_from_window_list?.();
                if (typeof orig.inhibit_mapped === 'function') {
                  if (!orig.is_mapped_inhibited?.()) {
                    orig.inhibit_mapped();
                  }
                } else {
                  orig.minimize?.();
                }
                this._notifyAppWindowsChanged(orig);
              }
            } catch {
              // Ignore
            }
            this._onChanged();
            return;
          }

          // Window launched directly in a Muta sandbox (e.g. Boost desktop_launch_app for
          // Nautilus/Ptyxis, or child window/dialog opened from an active sandboxed Nautilus)
          const inheritMode = policy?.windows?.inherit_ai_spawned_windows ?? 'sandboxed_only';
          const isBoostLaunch = this._compositor.isBoostActive() && sb.target_owner === 'OWNER_SHARED';
          if (isBoostLaunch || inheritMode === 'sandboxed_only' || inheritMode === 'all_ai_spawned') {
            let owner: AiOwner =
              sb.target_owner === 'OWNER_SHARED' ? 'OWNER_SHARED' : 'OWNER_AI';
            // Prefer a live sibling window's current owner (e.g. user toggled AI <-> Shared
            // after launch) so child dialogs match the parent window's live border/ownership.
            for (const [sibId, sibMeta] of this._sandboxByWinId.entries()) {
              if (sibMeta.sandboxId === sb.sandbox_id) {
                const sibWin = this._compositor.getManagedWindows().find((w) => w.id === sibId);
                if (sibWin && (sibWin.owner === 'OWNER_AI' || sibWin.owner === 'OWNER_SHARED')) {
                  owner = sibWin.owner;
                  break;
                }
              }
            }
            this._compositor.setWindowOwner(winId, owner);
            if (
              owner === 'OWNER_SHARED' &&
              this._compositor.isBoostActive() &&
              this._compositor.isBoostPaused()
            ) {
              this._compositor.pauseSharedWindow(winId);
            }
            // Only register NORMAL toplevel windows in _sandboxByWinId so closing a transient
            // dialog inside a sandboxed app never terminates the parent sandbox.
            if (isNormal) {
              const directMeta: SandboxWindowMeta = {
                sandboxId: sb.sandbox_id,
                kind: sb.kind,
                targetDir: sb.target_dir,
                dirMode: sb.dir_mode,
                targetOwner: owner,
                originalWindowId: 0,
                originalMetaWindow: null,
                sandboxMetaWindow: metaWindow,
                createdByBoost: isBoostLaunch,
                lastX: 0,
                lastY: 0,
                positionSignalId: 0,
                unmanagedSignalId: 0,
                origUnmanagedSignalId: 0,
              };
              this._attachMetaSignals(winId, metaWindow, directMeta);
              this._sandboxByWinId.set(winId, directMeta);
            }
            this._onChanged();
          }
          return;
        }

        if (res.source === 'ai_process_tree') {
          const inheritMode = policy?.windows?.inherit_ai_spawned_windows ?? 'sandboxed_only';
          if (inheritMode === 'all_ai_spawned') {
            this._compositor.setWindowOwner(winId, 'OWNER_AI');
            this._onChanged();
          }
        }
      })
      .catch(() => {});
  }
}
