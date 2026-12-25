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

  enable(): void {
    this._aiCursor = new St.Widget({
      style_class: 'muta-ai-cursor',
      visible: false,
      reactive: false,
    });
    Main.layoutManager.uiGroup.add_child(this._aiCursor);
  }

  disable(): void {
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

  private _syncRect(entry: BorderEntry): void {
    const win = entry.metaWindow;
    if (!win || win.minimized) {
      entry.actor.hide();
      return;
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

      if (!styleClass || !w.metaWindow || w.metaWindow.minimized) {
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
        Main.layoutManager.uiGroup.add_child(border);
        const win = w.metaWindow;
        entry = {
          actor: border,
          metaWindow: win,
          signalIds: [],
        };
        const curEntry = entry;
        entry.signalIds.push(win.connect('position-changed', () => this._syncRect(curEntry)));
        entry.signalIds.push(win.connect('size-changed', () => this._syncRect(curEntry)));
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
    if (!visible || !window) {
      this._aiCursor.hide();
      return;
    }
    const [wx, wy] = window.geometry;
    this._aiCursor.set_position(wx + relX - 7, wy + relY - 7);
    this._aiCursor.show();
  }
}
