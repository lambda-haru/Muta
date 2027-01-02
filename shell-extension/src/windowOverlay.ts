import GLib from 'gi://GLib';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

import {
  drawOverlayItems,
  prepareOverlayItem,
  summarizePreparedItem,
  type PreparedOverlayItem,
} from './overlayRenderer.js';
import type { OverlayItem, WindowInfo } from './types.js';

const MAX_ANNOTATION_ITEMS_PER_WINDOW = 64;
const MAX_ANNOTATION_WINDOWS = 32;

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

interface AnnotationEntry {
  windowId: number;
  actor: any;
  metaWindow: any;
  trackedWinActor: any;
  winActorVisibleSigId: number;
  signals: SignalHandle[];
  items: PreparedOverlayItem[];
  logicalW: number;
  logicalH: number;
  expiryTimerId: number;
}

// Half of the 4px CSS border width so the stroke straddles the window edge
// (2px outside + 2px inside), absorbing ±1-2px fractional-scaling / CSD rounding drift.
const BORDER_OUTSET_PX = 2;

export class WindowOverlayManager {
  private _borders = new Map<number, BorderEntry>();
  private _annotations = new Map<number, AnnotationEntry>();
  private _aiCursor: any = null;
  private _aiCursorWindowId = 0;
  private _aiCursorWindow: any = null;
  private _aiCursorHideTimerId = 0;
  private _globalSignals: SignalHandle[] = [];
  private _inOverview = false;
  private _unredirectDisabled = false;
  private _onOverlayChanged: (() => void) | null = null;

  setOnOverlayChanged(cb: (() => void) | null): void {
    this._onOverlayChanged = cb;
  }

  private _notifyOverlayChanged(): void {
    try {
      this._onOverlayChanged?.();
    } catch {
      // Ignore callback error
    }
  }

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

    for (const entry of this._annotations.values()) {
      this._destroyAnnotationEntry(entry);
    }
    this._annotations.clear();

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
      if (!anyVisible) {
        for (const entry of this._annotations.values()) {
          if (entry.actor && !entry.actor.is_destroyed?.() && entry.actor.visible) {
            anyVisible = true;
            break;
          }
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
    for (const entry of this._annotations.values()) {
      this._syncAnnotationRect(entry, false);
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

  syncWindows(
    windows: WindowInfo[],
    readScopeAll = false,
    isExcludedFromAi?: (win: WindowInfo) => boolean
  ): void {
    const activeIds = new Set<number>();
    const visibleToAiIds = new Set<number>();

    for (const w of windows) {
      const excluded = Boolean(isExcludedFromAi?.(w));
      if (!excluded && w.metaWindow && (w.owner !== 'OWNER_USER' || w.readable || readScopeAll)) {
        visibleToAiIds.add(w.id);
      }

      let styleClass = '';
      if (!excluded) {
        if (w.owner === 'OWNER_AI') {
          styleClass = 'muta-win-border-ai';
        } else if (w.owner === 'OWNER_SHARED') {
          styleClass = w.paused ? 'muta-win-border-paused' : 'muta-win-border-shared';
        } else if (w.readable) {
          styleClass = 'muta-win-border-readable';
        }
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

    // Automatically clear overlays on windows that closed or are no longer visible to AI
    let annotationsMutated = false;
    for (const [id, entry] of Array.from(this._annotations.entries())) {
      if (!visibleToAiIds.has(id)) {
        this._destroyAnnotationEntry(entry);
        this._annotations.delete(id);
        annotationsMutated = true;
      } else {
        this._syncAnnotationRect(entry, false);
      }
    }

    this._syncUnredirectInhibition();

    if (this._aiCursorWindowId && !activeIds.has(this._aiCursorWindowId)) {
      this._hideAiCursor();
    } else {
      this._syncAiCursorStacking();
    }

    if (annotationsMutated) {
      this._notifyOverlayChanged();
    }
  }

  // -------------------------------------------------------------------------
  // Per-Window Transparent Click-Through Annotation Overlays (Text/Image/Shapes)
  // -------------------------------------------------------------------------

  private _detachAnnotationWinActorSignal(entry: AnnotationEntry): void {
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

  private _ensureAnnotationWinActorSignal(entry: AnnotationEntry, winActor: any): void {
    if (entry.trackedWinActor === winActor) return;
    this._detachAnnotationWinActorSignal(entry);
    if (!winActor || winActor.is_destroyed?.()) return;
    try {
      entry.trackedWinActor = winActor;
      entry.winActorVisibleSigId = winActor.connect('notify::visible', () => {
        this._syncAnnotationRect(entry);
      });
    } catch {
      entry.trackedWinActor = null;
      entry.winActorVisibleSigId = 0;
    }
  }

  private _cancelAnnotationTimer(entry: AnnotationEntry): void {
    if (entry.expiryTimerId) {
      GLib.source_remove(entry.expiryTimerId);
      entry.expiryTimerId = 0;
    }
  }

  private _destroyAnnotationEntry(entry: AnnotationEntry): void {
    this._cancelAnnotationTimer(entry);
    this._detachAnnotationWinActorSignal(entry);
    for (const s of entry.signals) {
      try {
        s.obj.disconnect(s.id);
      } catch {
        // Ignore already disconnected signal
      }
    }
    entry.signals = [];
    entry.items = [];
    if (entry.actor && !entry.actor.is_destroyed?.()) {
      entry.actor.destroy();
    }
  }

  private _scheduleAnnotationExpiry(entry: AnnotationEntry): void {
    this._cancelAnnotationTimer(entry);
    const now = Date.now();
    let earliest = 0;
    for (const it of entry.items) {
      if (it.expiresAtMs > 0) {
        if (earliest === 0 || it.expiresAtMs < earliest) {
          earliest = it.expiresAtMs;
        }
      }
    }
    if (earliest <= 0) return;

    const delayMs = Math.max(16, Math.round(earliest - now));
    entry.expiryTimerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, delayMs, () => {
      entry.expiryTimerId = 0;
      const curNow = Date.now();
      const alive = entry.items.filter((it) => it.expiresAtMs <= 0 || it.expiresAtMs > curNow);
      if (alive.length === 0) {
        const stored = this._annotations.get(entry.windowId);
        if (stored === entry) {
          this._destroyAnnotationEntry(entry);
          this._annotations.delete(entry.windowId);
          this._syncUnredirectInhibition();
          this._notifyOverlayChanged();
        }
        return GLib.SOURCE_REMOVE;
      }
      if (alive.length !== entry.items.length) {
        entry.items = alive;
        entry.actor?.queue_repaint?.();
        this._notifyOverlayChanged();
      }
      this._scheduleAnnotationExpiry(entry);
      return GLib.SOURCE_REMOVE;
    });
  }

  private _syncAnnotationRect(entry: AnnotationEntry, syncUnredirect = true): void {
    const win = entry.metaWindow;
    const winActor = win?.get_compositor_private?.();
    this._ensureAnnotationWinActorSignal(entry, winActor);

    if (!this._isWindowVisibleOnActiveView(win) || entry.items.length === 0) {
      entry.actor.hide();
      if (syncUnredirect) this._syncUnredirectInhibition();
      return;
    }

    const borderEntry = this._borders.get(entry.windowId);
    const anchor =
      borderEntry?.actor && !borderEntry.actor.is_destroyed?.() && borderEntry.actor.get_parent?.() === global.window_group
        ? borderEntry.actor
        : winActor;

    if (anchor && anchor.get_parent?.() === global.window_group) {
      if (entry.actor.get_parent?.() !== global.window_group) {
        entry.actor.get_parent?.()?.remove_child?.(entry.actor);
        global.window_group.add_child(entry.actor);
      }
      try {
        global.window_group.set_child_above_sibling(entry.actor, anchor);
      } catch {
        // Ignore concurrent stacking change
      }
    }

    const rect = win.get_frame_rect();
    const w = Math.max(1, Math.round(rect.width));
    const h = Math.max(1, Math.round(rect.height));
    const sizeChanged = w !== entry.logicalW || h !== entry.logicalH;
    entry.logicalW = w;
    entry.logicalH = h;
    entry.actor.set_position(Math.round(rect.x), Math.round(rect.y));
    entry.actor.set_size(w, h);
    entry.actor.show();
    if (sizeChanged) {
      entry.actor.queue_repaint();
    }
    if (syncUnredirect) this._syncUnredirectInhibition();
  }

  private _createAnnotationEntry(win: WindowInfo): AnnotationEntry {
    const mw = win.metaWindow;
    const area = new St.DrawingArea({
      style_class: 'muta-ai-annotation-overlay',
      reactive: false,
      can_focus: false,
    });
    global.window_group.add_child(area);

    const entry: AnnotationEntry = {
      windowId: win.id,
      actor: area,
      metaWindow: mw,
      trackedWinActor: null,
      winActorVisibleSigId: 0,
      signals: [],
      items: [],
      logicalW: 0,
      logicalH: 0,
      expiryTimerId: 0,
    };

    area.connect('repaint', (drawingArea: any) => {
      const cr = drawingArea.get_context();
      try {
        const [surfW, surfH] = drawingArea.get_surface_size();
        const lw = entry.logicalW > 0 ? entry.logicalW : surfW;
        const lh = entry.logicalH > 0 ? entry.logicalH : surfH;
        if (surfW <= 0 || surfH <= 0 || lw <= 0 || lh <= 0 || entry.items.length === 0) {
          return;
        }
        cr.save();
        cr.scale(surfW / lw, surfH / lh);
        drawOverlayItems(cr, lw, lh, entry.items);
        cr.restore();
      } catch (err) {
        try {
          logError(err, 'Muta: Error repainting window annotation overlay');
        } catch {
          // Ignore
        }
      } finally {
        cr.$dispose?.();
      }
    });

    const onWindowSignal = () => this._syncAnnotationRect(entry);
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
        entry.signals.push({ obj: mw, id: mw.connect(sigName, onWindowSignal) });
      } catch {
        // Ignore unsupported signal
      }
    }
    try {
      entry.signals.push({
        obj: mw,
        id: mw.connect('unmanaged', () => {
          const cur = this._annotations.get(win.id);
          if (cur === entry) {
            this._destroyAnnotationEntry(cur);
            this._annotations.delete(win.id);
            this._syncUnredirectInhibition();
            this._notifyOverlayChanged();
          }
        }),
      });
    } catch {
      // Ignore
    }

    this._annotations.set(win.id, entry);
    return entry;
  }

  setWindowOverlay(
    win: WindowInfo,
    items: OverlayItem[],
    mode: 'set' | 'add' = 'set'
  ): Record<string, any> {
    const nowMs = Date.now();
    const prepared = items.map((spec) => prepareOverlayItem(spec, nowMs));

    let entry = this._annotations.get(win.id);
    if (mode === 'set' && prepared.length === 0) {
      if (entry) {
        this._destroyAnnotationEntry(entry);
        this._annotations.delete(win.id);
        this._syncUnredirectInhibition();
        this._notifyOverlayChanged();
      }
      return {
        ok: true,
        window_id: win.id,
        mode,
        item_count: 0,
        items: [],
        backend: 'gnome_shell_cairo',
      };
    }

    if (!entry) {
      if (this._annotations.size >= MAX_ANNOTATION_WINDOWS) {
        const oldestKey = this._annotations.keys().next().value;
        if (oldestKey !== undefined) {
          const oldEntry = this._annotations.get(oldestKey);
          if (oldEntry) this._destroyAnnotationEntry(oldEntry);
          this._annotations.delete(oldestKey);
        }
      }
      entry = this._createAnnotationEntry(win);
    }

    if (mode === 'add') {
      const merged = entry.items.filter((it) => it.expiresAtMs <= 0 || it.expiresAtMs > nowMs);
      const byId = new Map<string, number>();
      merged.forEach((it, i) => byId.set(it.spec.id, i));
      for (const item of prepared) {
        const idx = byId.get(item.spec.id);
        if (idx !== undefined) {
          merged[idx] = item;
        } else {
          byId.set(item.spec.id, merged.length);
          merged.push(item);
        }
      }
      entry.items =
        merged.length > MAX_ANNOTATION_ITEMS_PER_WINDOW
          ? merged.slice(-MAX_ANNOTATION_ITEMS_PER_WINDOW)
          : merged;
    } else {
      entry.items = prepared.slice(0, MAX_ANNOTATION_ITEMS_PER_WINDOW);
    }

    if (entry.items.length === 0) {
      this._destroyAnnotationEntry(entry);
      this._annotations.delete(win.id);
      this._syncUnredirectInhibition();
      this._notifyOverlayChanged();
      return {
        ok: true,
        window_id: win.id,
        mode,
        item_count: 0,
        items: [],
        backend: 'gnome_shell_cairo',
      };
    }

    this._scheduleAnnotationExpiry(entry);
    this._syncAnnotationRect(entry, true);
    entry.actor.queue_repaint();
    this._syncAiCursorStacking();
    this._notifyOverlayChanged();

    return {
      ok: true,
      window_id: win.id,
      mode,
      item_count: entry.items.length,
      items: entry.items.map((it) => summarizePreparedItem(it, nowMs)),
      backend: 'gnome_shell_cairo',
    };
  }

  clearWindowOverlay(windowId: number, itemIds: string[] = []): Record<string, any> {
    const nowMs = Date.now();
    const idSet = new Set(itemIds.filter(Boolean));

    if (windowId === 0) {
      const clearedWindows = this._annotations.size;
      let clearedItems = 0;
      for (const entry of this._annotations.values()) {
        clearedItems += entry.items.length;
        this._destroyAnnotationEntry(entry);
      }
      this._annotations.clear();
      this._syncUnredirectInhibition();
      if (clearedWindows > 0) {
        this._notifyOverlayChanged();
      }
      return {
        ok: true,
        window_id: 0,
        cleared_windows: clearedWindows,
        cleared_items: clearedItems,
        remaining_count: 0,
        backend: 'gnome_shell_cairo',
      };
    }

    const entry = this._annotations.get(windowId);
    if (!entry) {
      return {
        ok: true,
        window_id: windowId,
        cleared_items: 0,
        remaining_count: 0,
        items: [],
        backend: 'gnome_shell_cairo',
      };
    }

    if (idSet.size === 0) {
      const removed = entry.items.length;
      this._destroyAnnotationEntry(entry);
      this._annotations.delete(windowId);
      this._syncUnredirectInhibition();
      this._notifyOverlayChanged();
      return {
        ok: true,
        window_id: windowId,
        cleared_items: removed,
        remaining_count: 0,
        items: [],
        backend: 'gnome_shell_cairo',
      };
    }

    const kept = entry.items.filter((it) => !idSet.has(it.spec.id));
    const removed = entry.items.length - kept.length;
    if (kept.length === 0) {
      this._destroyAnnotationEntry(entry);
      this._annotations.delete(windowId);
      this._syncUnredirectInhibition();
      if (removed > 0) this._notifyOverlayChanged();
      return {
        ok: true,
        window_id: windowId,
        cleared_items: removed,
        remaining_count: 0,
        items: [],
        backend: 'gnome_shell_cairo',
      };
    }

    entry.items = kept;
    this._scheduleAnnotationExpiry(entry);
    entry.actor.queue_repaint();
    if (removed > 0) this._notifyOverlayChanged();
    return {
      ok: true,
      window_id: windowId,
      cleared_items: removed,
      remaining_count: kept.length,
      items: kept.map((it) => summarizePreparedItem(it, nowMs)),
      backend: 'gnome_shell_cairo',
    };
  }

  listWindowOverlays(windowId = 0, allowedIds?: Set<number>): Record<string, any> {
    const nowMs = Date.now();
    if (windowId > 0) {
      const entry = this._annotations.get(windowId);
      const items =
        entry && (!allowedIds || allowedIds.has(windowId))
          ? entry.items
              .filter((it) => it.expiresAtMs <= 0 || it.expiresAtMs > nowMs)
              .map((it) => summarizePreparedItem(it, nowMs))
          : [];
      return {
        window_id: windowId,
        item_count: items.length,
        items,
        backend: 'gnome_shell_cairo',
      };
    }

    const windows: Array<Record<string, any>> = [];
    for (const [wid, entry] of this._annotations.entries()) {
      if (allowedIds && !allowedIds.has(wid)) continue;
      const items = entry.items
        .filter((it) => it.expiresAtMs <= 0 || it.expiresAtMs > nowMs)
        .map((it) => summarizePreparedItem(it, nowMs));
      if (items.length > 0) {
        windows.push({
          window_id: wid,
          item_count: items.length,
          items,
        });
      }
    }
    return {
      windows,
      backend: 'gnome_shell_cairo',
    };
  }

  hasWindowOverlay(windowId: number): boolean {
    const entry = this._annotations.get(windowId);
    return Boolean(entry && entry.items.length > 0);
  }

  getWindowOverlayCount(windowId: number): number {
    const entry = this._annotations.get(windowId);
    return entry ? entry.items.length : 0;
  }

  hasAnyWindowOverlay(): boolean {
    for (const entry of this._annotations.values()) {
      if (entry.items.length > 0) return true;
    }
    return false;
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
    const annEntry = this._annotations.get(this._aiCursorWindowId);
    const borderEntry = this._borders.get(this._aiCursorWindowId);
    const anchor =
      (annEntry?.actor && !annEntry.actor.is_destroyed?.() ? annEntry.actor : null) ??
      borderEntry?.actor ??
      this._aiCursorWindow.get_compositor_private?.();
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
