import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

import type { WindowInfo } from './types.js';

interface BorderEntry {
  actor: any;
  metaWindow: any;
  signalIds: number[];
}

export class WindowOverlayManager {
  private _borders = new Map<number, BorderEntry>();
  private _aiCursor: any = null;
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
    Main.layoutManager.uiGroup.add_child(this._aiCursor);

    this._overviewShowingId = Main.overview.connect('showing', () => {
      this._inOverview = true;
      this._refreshAllBorders();
      this._aiCursor?.hide();
    });
    this._overviewHiddenId = Main.overview.connect('hidden', () => {
      this._inOverview = false;
      this._refreshAllBorders();
    });
    this._workspaceChangedId = global.workspace_manager.connect('active-workspace-changed', () => {
      this._refreshAllBorders();
    });
    this._restackedId = global.display.connect('restacked', () => {
      this._refreshAllBorders();
    });
  }

  disable(): void {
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
    entry.actor.set_position(rect.x, rect.y);
    entry.actor.set_size(rect.width, rect.height);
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

      entry.actor.set_style_class_name(styleClass);
      this._syncRect(entry);
    }

    for (const [id, entry] of this._borders.entries()) {
      if (!activeIds.has(id)) {
        this._destroyEntry(entry);
        this._borders.delete(id);
      }
    }
  }

  updateAiCursor(window: WindowInfo | undefined, relX: number, relY: number, visible: boolean): void {
    if (!this._aiCursor) return;
    if (!visible || !window || this._inOverview || !this._isWindowVisibleOnActiveView(window.metaWindow)) {
      this._aiCursor.hide();
      return;
    }
    const [wx, wy] = window.geometry;
    this._aiCursor.set_position(wx + relX - 7, wy + relY - 7);
    this._aiCursor.show();
  }
}
