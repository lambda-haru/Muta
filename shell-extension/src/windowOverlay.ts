import GLib from 'gi://GLib';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

import type { WindowInfo } from './types.js';

interface BorderEntry {
  actor: any;
  metaWindow: any;
  baseStyleClass: string;
  signalIds: number[];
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
  private _overviewShowingId = 0;
  private _overviewHiddenId = 0;
  private _workspaceChangedId = 0;
  private _restackedId = 0;
  private _inOverview = false;

  enable(): void {
    this._inOverview = Boolean(Main.overview?.visible);

    this._aiCursor = new St.Widget({
      style_class: 'muta-ai-cursor',
      visible: false,
      reactive: false,
    });
    global.window_group.add_child(this._aiCursor);

    this._overviewShowingId = Main.overview.connect('showing', () => {
      this._inOverview = true;
      this._refreshAllBorders();
      this._hideAiCursor();
    });
    this._overviewHiddenId = Main.overview.connect('hidden', () => {
      this._inOverview = false;
      this._refreshAllBorders();
    });
    this._workspaceChangedId = global.workspace_manager.connect('active-workspace-changed', () => {
      this._refreshAllBorders();
      this._syncAiCursorStacking();
    });
    this._restackedId = global.display.connect('restacked', () => {
      this._refreshAllBorders();
      this._syncAiCursorStacking();
    });
  }

  disable(): void {
    this._cancelAiCursorTimer();
    if (this._overviewShowingId) {
      Main.overview.disconnect(this._overviewShowingId);
      this._overviewShowingId = 0;
    }
    if (this._overviewHiddenId) {
      Main.overview.disconnect(this._overviewHiddenId);
      this._overviewHiddenId = 0;
    }
    if (this._workspaceChangedId) {
      global.workspace_manager.disconnect(this._workspaceChangedId);
      this._workspaceChangedId = 0;
    }
    if (this._restackedId) {
      global.display.disconnect(this._restackedId);
      this._restackedId = 0;
    }

    for (const entry of this._borders.values()) {
      this._destroyEntry(entry);
    }
    this._borders.clear();
    if (this._aiCursor) {
      this._aiCursor.destroy();
      this._aiCursor = null;
    }
  }

  private _destroyEntry(entry: BorderEntry): void {
    for (const sid of entry.signalIds) {
      try {
        entry.metaWindow.disconnect(sid);
      } catch {
        // Window already finalized
      }
    }
    entry.actor.destroy();
  }

  private _refreshAllBorders(): void {
    for (const entry of this._borders.values()) {
      this._syncRect(entry);
    }
  }

  private _isWindowVisibleOnActiveView(win: any): boolean {
    if (!win || this._inOverview || win.minimized) return false;
    const winActor = win.get_compositor_private?.();
    if (!winActor || winActor.is_destroyed?.() || !winActor.visible) return false;
    const activeWs = global.workspace_manager.get_active_workspace?.();
    if (activeWs && typeof win.located_on_workspace === 'function' && !win.located_on_workspace(activeWs)) {
      return false;
    }
    if (typeof win.showing_on_its_workspace === 'function' && !win.showing_on_its_workspace()) {
      return false;
    }
    return true;
  }

  private _syncRect(entry: BorderEntry): void {
    const win = entry.metaWindow;
    if (!this._isWindowVisibleOnActiveView(win)) {
      entry.actor.hide();
      return;
    }
    const winActor = win.get_compositor_private?.();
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

    // Clamp outward expansion at monitor / workarea edges so maximized or snapped
    // windows keep the full border visible and never bleed onto adjacent monitors.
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

        if (rect.x >= wa.x) x1 = Math.max(wa.x, x1);
        else if (rect.x >= mon.x) x1 = Math.max(mon.x, x1);

        if (rect.y >= wa.y) y1 = Math.max(wa.y, y1);
        else if (rect.y >= mon.y) y1 = Math.max(mon.y, y1);

        if (rectX2 <= waX2) x2 = Math.min(waX2, x2);
        else if (rectX2 <= monX2) x2 = Math.min(monX2, x2);

        if (rectY2 <= waY2) y2 = Math.min(waY2, y2);
        else if (rectY2 <= monY2) y2 = Math.min(monY2, y2);
      }
    }

    const isSquare = Boolean(
      (win.maximized_horizontally && win.maximized_vertically) || win.is_fullscreen?.()
    );
    const fullStyleClass = isSquare
      ? `${entry.baseStyleClass} muta-win-border-square`
      : entry.baseStyleClass;
    if (entry.actor.get_style_class_name?.() !== fullStyleClass) {
      entry.actor.set_style_class_name(fullStyleClass);
    }

    entry.actor.set_position(x1, y1);
    entry.actor.set_size(Math.max(1, x2 - x1), Math.max(1, y2 - y1));
    entry.actor.show();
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
          baseStyleClass: styleClass,
          signalIds: [],
        };
        const curEntry = entry;
        entry.signalIds.push(win.connect('position-changed', () => this._syncRect(curEntry)));
        entry.signalIds.push(win.connect('size-changed', () => this._syncRect(curEntry)));
        entry.signalIds.push(win.connect('workspace-changed', () => this._syncRect(curEntry)));
        entry.signalIds.push(win.connect('notify::minimized', () => this._syncRect(curEntry)));
        entry.signalIds.push(
          win.connect('unmanaged', () => {
            const e = this._borders.get(w.id);
            if (e) {
              this._destroyEntry(e);
              this._borders.delete(w.id);
            }
          })
        );
        this._borders.set(w.id, entry);
      }

      entry.baseStyleClass = styleClass;
      this._syncRect(entry);
    }

    for (const [id, entry] of this._borders.entries()) {
      if (!activeIds.has(id)) {
        this._destroyEntry(entry);
        this._borders.delete(id);
      }
    }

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
