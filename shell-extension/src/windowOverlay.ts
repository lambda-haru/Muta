import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

import type { WindowInfo } from './types.js';

export class WindowOverlayManager {
  private _borders = new Map<number, any>();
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
    for (const actor of this._borders.values()) {
      actor.destroy();
    }
    this._borders.clear();
    if (this._aiCursor) {
      this._aiCursor.destroy();
      this._aiCursor = null;
    }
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

      if (!styleClass || w.metaWindow?.minimized) {
        const existing = this._borders.get(w.id);
        if (existing) {
          existing.destroy();
          this._borders.delete(w.id);
        }
        continue;
      }

      activeIds.add(w.id);
      let border = this._borders.get(w.id);
      if (!border) {
        border = new St.Widget({ reactive: false });
        Main.layoutManager.uiGroup.add_child(border);
        this._borders.set(w.id, border);
      }

      const [x, y, width, height] = w.geometry;
      border.set_style_class_name(styleClass);
      border.set_position(x, y);
      border.set_size(width, height);
      border.show();
    }

    for (const [id, actor] of this._borders.entries()) {
      if (!activeIds.has(id)) {
        actor.destroy();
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
