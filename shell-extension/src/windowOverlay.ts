import GLib from 'gi://GLib';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

import type { WindowInfo } from './types.js';

interface SignalHandle {
  obj: any;
  id: number;
}

interface BorderEntry {
  actor: any;
  metaWindow: any;
  trackedWinActor: any;
  winActorVisibleSigId: number;
  baseStyleClass: string;
  signals: SignalHandle[];
}

// Half of the 4px CSS border width so the stroke straddles the window edge
// (2px outside + 2px inside), absorbing ±1-2px fractional-scaling / CSD rounding drift.
const BORDER_OUTSET_PX = 2;

export class WindowOverlayManager {
  private _borders = new Map<number, BorderEntry>();
  private _aiCursor: any = null;
  private _aiCursorWindowId = 0;
  private _aiCursorWindow: any = null;
  private _aiCursorHideTimerId = 0;
  private _globalSignals: SignalHandle[] = [];
  private _inOverview = false;
  private _unredirectDisabled = false;

  private _connectGlobal(obj: any, sig: string, cb: (...args: any[]) => any): void {
    if (!obj || typeof obj.connect !== 'function') return;
    try {
      const id = obj.connect(sig, cb);
      this._globalSignals.push({ obj, id });
    } catch {
      // Ignore unavailable signal
    }
  }

  enable(): void {
    this._inOverview = Boolean(Main.overview?.visible);

    this._aiCursor = new St.Widget({
      style_class: 'muta-ai-cursor',
      visible: false,
      reactive: false,
    });
    global.window_group.add_child(this._aiCursor);

    this._connectGlobal(Main.overview, 'showing', () => {
      this._inOverview = true;
      this._refreshAllBorders();
      this._hideAiCursor();
    });
    this._connectGlobal(Main.overview, 'hidden', () => {
      this._inOverview = false;
      this._refreshAllBorders();
    });
    this._connectGlobal(global.workspace_manager, 'active-workspace-changed', () => {
      this._refreshAllBorders();
      this._syncAiCursorStacking();
    });
    this._connectGlobal(global.display, 'restacked', () => {
      this._refreshAllBorders();
      this._syncAiCursorStacking();
    });
    this._connectGlobal(global.display, 'window-entered-monitor', () => {
      this._refreshAllBorders();
      this._syncAiCursorStacking();
    });
    this._connectGlobal(global.display, 'window-left-monitor', () => {
      this._refreshAllBorders();
      this._syncAiCursorStacking();
    });
    this._connectGlobal(Main.layoutManager, 'monitors-changed', () => {
      this._refreshAllBorders();
      this._syncAiCursorStacking();
    });
    // Mutter's sync_actor_stacking() can reorder window_group on map/unminimize/size-changed
    // without necessarily emitting display::restacked.
    for (const wmSig of ['map', 'unminimize', 'size-change', 'size-changed', 'switch-workspace']) {
      this._connectGlobal(global.window_manager, wmSig, () => {
        this._refreshAllBorders();
        this._syncAiCursorStacking();
      });
    }
  }

  disable(): void {
    this._cancelAiCursorTimer();
    for (const s of this._globalSignals) {
      try {
        s.obj.disconnect(s.id);
      } catch {
        // Ignore if already disposed
      }
    }
    this._globalSignals = [];

    for (const entry of this._borders.values()) {
      this._destroyEntry(entry);
    }
    this._borders.clear();
    if (this._aiCursor) {
      this._aiCursor.destroy();
      this._aiCursor = null;
    }
    this._setUnredirectDisabled(false);
  }

  private _setUnredirectDisabled(disabled: boolean): void {
    if (disabled === this._unredirectDisabled) return;
    if (disabled) {
      try {
        global.compositor?.disable_unredirect?.();
        this._unredirectDisabled = true;
      } catch {
        // Ignore if compositor API unavailable
      }
    } else {
      this._unredirectDisabled = false;
      try {
        global.compositor?.enable_unredirect?.();
      } catch {
        // Ignore
      }
    }
  }

  /**
   * Inhibit KMS direct scanout (unredirect) while at least one ownership border is visible.
   * On secondary displays (which lack the GNOME top bar), a maximized Electron/VSCode window
   * matches the monitor view_rect 1:1 and triggers direct scanout because non-MetaCullable
   * St.Widget borders are invisible to Mutter's occlusion culling, causing borders to vanish.
   */
  private _syncUnredirectInhibition(): void {
    let anyVisible = false;
    if (!this._inOverview) {
      for (const entry of this._borders.values()) {
        if (entry.actor && !entry.actor.is_destroyed?.() && entry.actor.visible) {
          anyVisible = true;
          break;
        }
      }
    }
    this._setUnredirectDisabled(anyVisible);
  }

  private _detachWinActorSignal(entry: BorderEntry): void {
    if (entry.trackedWinActor && entry.winActorVisibleSigId) {
      try {
        entry.trackedWinActor.disconnect(entry.winActorVisibleSigId);
      } catch {
        // Actor already finalized
      }
    }
    entry.trackedWinActor = null;
    entry.winActorVisibleSigId = 0;
  }

  private _ensureWinActorSignal(entry: BorderEntry, winActor: any): void {
    if (entry.trackedWinActor === winActor) return;
    this._detachWinActorSignal(entry);
    if (!winActor || winActor.is_destroyed?.()) return;
    try {
      entry.trackedWinActor = winActor;
      entry.winActorVisibleSigId = winActor.connect('notify::visible', () => {
        this._syncRect(entry);
      });
    } catch {
      entry.trackedWinActor = null;
      entry.winActorVisibleSigId = 0;
    }
  }

  private _destroyEntry(entry: BorderEntry): void {
    this._detachWinActorSignal(entry);
    for (const s of entry.signals) {
      try {
        s.obj.disconnect(s.id);
      } catch {
        // Window already finalized
      }
    }
    entry.signals = [];
    entry.actor.destroy();
  }

  private _refreshAllBorders(): void {
    for (const entry of this._borders.values()) {
      this._syncRect(entry, false);
    }
    this._syncUnredirectInhibition();
  }

  private _isWindowVisibleOnActiveView(win: any): boolean {
    if (!win || this._inOverview || win.minimized) return false;
    const winActor = win.get_compositor_private?.();
    if (!winActor || winActor.is_destroyed?.() || !winActor.visible) return false;
    const activeWs = global.workspace_manager.get_active_workspace?.();
    if (
      activeWs &&
      !win.is_on_all_workspaces?.() &&
      typeof win.located_on_workspace === 'function' &&
      !win.located_on_workspace(activeWs)
    ) {
      return false;
    }
    if (typeof win.showing_on_its_workspace === 'function' && !win.showing_on_its_workspace()) {
      return false;
    }
    return true;
  }

  private _syncRect(entry: BorderEntry, syncUnredirect = true): void {
    const win = entry.metaWindow;
    const winActor = win?.get_compositor_private?.();
    this._ensureWinActorSignal(entry, winActor);

    if (!this._isWindowVisibleOnActiveView(win)) {
      entry.actor.hide();
      if (syncUnredirect) this._syncUnredirectInhibition();
      return;
    }
    if (winActor && winActor.get_parent?.() === global.window_group) {
      if (entry.actor.get_parent?.() !== global.window_group) {
        entry.actor.get_parent?.()?.remove_child?.(entry.actor);
        global.window_group.add_child(entry.actor);
      }
      try {
        global.window_group.set_child_above_sibling(entry.actor, winActor);
      } catch {
        // Ignore if sibling changed concurrently
      }
    }

    const rect = win.get_frame_rect();
    const scaleFactor = St.ThemeContext.get_for_stage(global.stage)?.scale_factor || 1;
    const outset = Math.max(1, Math.round(BORDER_OUTSET_PX * scaleFactor));

    let x1 = rect.x - outset;
    let y1 = rect.y - outset;
    let x2 = rect.x + rect.width + outset;
    let y2 = rect.y + rect.height + outset;

    const isFullscreen = Boolean(win.is_fullscreen?.());
    const isMaxH = Boolean(win.maximized_horizontally);
    const isMaxV = Boolean(win.maximized_vertically);

    // Clamp outward expansion at monitor / workarea edges so maximized, fullscreen,
    // or edge-snapped windows (including XWayland/Electron windows with ±1-4px rounding
    // overhang) keep all 4 border edges inside the monitor without bleeding onto adjacent
    // displays or clipping off-screen.
    const monIdx = typeof win.get_monitor === 'function' ? win.get_monitor() : -1;
    if (monIdx >= 0) {
      const mon = global.display.get_monitor_geometry?.(monIdx);
      const wa = Main.layoutManager?.getWorkAreaForMonitor?.(monIdx) ?? mon;
      if (mon && wa) {
        const waX2 = wa.x + wa.width;
        const waY2 = wa.y + wa.height;
        const monX2 = mon.x + mon.width;
        const monY2 = mon.y + mon.height;
        const rectX2 = rect.x + rect.width;
        const rectY2 = rect.y + rect.height;
        const edgeTol = Math.max(4, outset * 2);

        if (isFullscreen) {
          x1 = Math.max(mon.x, x1);
          y1 = Math.max(mon.y, y1);
          x2 = Math.min(monX2, x2);
          y2 = Math.min(monY2, y2);
        } else {
          if (isMaxH || rect.x >= wa.x - edgeTol) x1 = Math.max(wa.x, x1);
          else if (rect.x >= mon.x - edgeTol) x1 = Math.max(mon.x, x1);

          if (isMaxV || rect.y >= wa.y - edgeTol) y1 = Math.max(wa.y, y1);
          else if (rect.y >= mon.y - edgeTol) y1 = Math.max(mon.y, y1);

          if (isMaxH || rectX2 <= waX2 + edgeTol) x2 = Math.min(waX2, x2);
          else if (rectX2 <= monX2 + edgeTol) x2 = Math.min(monX2, x2);

          if (isMaxV || rectY2 <= waY2 + edgeTol) y2 = Math.min(waY2, y2);
          else if (rectY2 <= monY2 + edgeTol) y2 = Math.min(monY2, y2);
        }
      }
    }

    const isSquare = Boolean((isMaxH && isMaxV) || isFullscreen);
    const fullStyleClass = isSquare
      ? `${entry.baseStyleClass} muta-win-border-square`
      : entry.baseStyleClass;
    if (entry.actor.get_style_class_name?.() !== fullStyleClass) {
      entry.actor.set_style_class_name(fullStyleClass);
    }

    entry.actor.set_position(x1, y1);
    entry.actor.set_size(Math.max(1, x2 - x1), Math.max(1, y2 - y1));
    entry.actor.show();
    if (syncUnredirect) this._syncUnredirectInhibition();
  }

  syncWindows(windows: WindowInfo[]): void {
    const activeIds = new Set<number>();

    for (const w of windows) {
      let styleClass = '';
      if (w.owner === 'OWNER_AI') {
        styleClass = 'muta-win-border-ai';
      } else if (w.owner === 'OWNER_SHARED') {
        styleClass = w.paused ? 'muta-win-border-paused' : 'muta-win-border-shared';
      } else if (w.readable) {
        styleClass = 'muta-win-border-readable';
      }

      if (!styleClass || !w.metaWindow) {
        const existing = this._borders.get(w.id);
        if (existing) {
          this._destroyEntry(existing);
          this._borders.delete(w.id);
        }
        continue;
      }

      activeIds.add(w.id);
      let entry = this._borders.get(w.id);
      if (!entry) {
        const border = new St.Widget({ reactive: false });
        global.window_group.add_child(border);
        const win = w.metaWindow;
        entry = {
          actor: border,
          metaWindow: win,
          trackedWinActor: null,
          winActorVisibleSigId: 0,
          baseStyleClass: styleClass,
          signals: [],
        };
        const curEntry = entry;
        const onWindowSignal = () => this._syncRect(curEntry);
        for (const sigName of [
          'position-changed',
          'size-changed',
          'workspace-changed',
          'raised',
          'shown',
          'highest-scale-monitor-changed',
          'notify::minimized',
          'notify::maximized-horizontally',
          'notify::maximized-vertically',
          'notify::fullscreen',
          'notify::main-monitor',
        ]) {
          try {
            entry.signals.push({ obj: win, id: win.connect(sigName, onWindowSignal) });
          } catch {
            // Ignore unsupported signal on older builds
          }
        }
        try {
          entry.signals.push({
            obj: win,
            id: win.connect('unmanaged', () => {
              const e = this._borders.get(w.id);
              if (e) {
                this._destroyEntry(e);
                this._borders.delete(w.id);
                this._syncUnredirectInhibition();
              }
            }),
          });
        } catch {
          // Ignore
        }
        this._borders.set(w.id, entry);
      }

      entry.baseStyleClass = styleClass;
      this._syncRect(entry, false);
    }

    for (const [id, entry] of this._borders.entries()) {
      if (!activeIds.has(id)) {
        this._destroyEntry(entry);
        this._borders.delete(id);
      }
    }

    this._syncUnredirectInhibition();

    if (this._aiCursorWindowId && !activeIds.has(this._aiCursorWindowId)) {
      this._hideAiCursor();
    } else {
      this._syncAiCursorStacking();
    }
  }

  private _cancelAiCursorTimer(): void {
    if (this._aiCursorHideTimerId) {
      GLib.source_remove(this._aiCursorHideTimerId);
      this._aiCursorHideTimerId = 0;
    }
  }

  private _hideAiCursor(): void {
    this._cancelAiCursorTimer();
    this._aiCursorWindowId = 0;
    this._aiCursorWindow = null;
    this._aiCursor?.hide();
  }

  private _syncAiCursorStacking(): void {
    if (!this._aiCursor || !this._aiCursor.visible || !this._aiCursorWindow) return;
    if (!this._isWindowVisibleOnActiveView(this._aiCursorWindow)) {
      this._aiCursor.hide();
      return;
    }
    const borderEntry = this._borders.get(this._aiCursorWindowId);
    const anchor = borderEntry?.actor ?? this._aiCursorWindow.get_compositor_private?.();
    if (anchor && anchor.get_parent?.() === global.window_group) {
      if (this._aiCursor.get_parent?.() !== global.window_group) {
        this._aiCursor.get_parent?.()?.remove_child?.(this._aiCursor);
        global.window_group.add_child(this._aiCursor);
      }
      try {
        global.window_group.set_child_above_sibling(this._aiCursor, anchor);
      } catch {
        // Ignore concurrent stacking change
      }
    }
  }

  updateAiCursor(window: WindowInfo | undefined, absX: number, absY: number, visible: boolean): void {
    if (!this._aiCursor) return;
    if (
      !visible ||
      !window ||
      window.owner === 'OWNER_USER' ||
      this._inOverview ||
      !this._isWindowVisibleOnActiveView(window.metaWindow)
    ) {
      this._hideAiCursor();
      return;
    }

    this._aiCursorWindowId = window.id;
    this._aiCursorWindow = window.metaWindow;

    // Coordinates emitted by MetaAiSeatManager::ai-cursor-moved are already stage-global
    const rect = window.metaWindow.get_frame_rect();
    const cx = Math.max(rect.x, Math.min(absX, rect.x + rect.width));
    const cy = Math.max(rect.y, Math.min(absY, rect.y + rect.height));
    this._aiCursor.set_position(Math.round(cx - 7), Math.round(cy - 7));
    this._aiCursor.show();
    this._syncAiCursorStacking();

    // Auto-hide virtual AI cursor shortly after pointer activity completes
    this._cancelAiCursorTimer();
    this._aiCursorHideTimerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 2000, () => {
      this._aiCursorHideTimerId = 0;
      this._hideAiCursor();
      return GLib.SOURCE_REMOVE;
    });
  }
}
