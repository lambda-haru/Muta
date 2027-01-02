import Meta from 'gi://Meta';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import { WindowMenu } from 'resource:///org/gnome/shell/ui/windowMenu.js';

import type { CompositorDbusService } from './compositorDbus.js';
import { tr } from './i18n.js';
import type { MutaSidebar } from './sidebar.js';

/**
 * Patches GNOME Shell's titlebar right-click WindowMenu to add a compact
 * "Muta AI" submenu right above Close (and renders a safe Move/Minimize/Reclaim-only
 * menu for OWNER_AI windows so Resize/Maximize remain inaccessible).
 */
export class WindowMenuPatch {
  private _compositor: CompositorDbusService;
  private _sidebar: MutaSidebar;
  private _origBuildMenu: ((this: any, window: any) => void) | null = null;

  constructor(compositor: CompositorDbusService, sidebar: MutaSidebar) {
    this._compositor = compositor;
    this._sidebar = sidebar;
  }

  enable(): void {
    if (this._origBuildMenu) return;
    const orig = WindowMenu.prototype._buildMenu;
    this._origBuildMenu = orig;

    const patcher = this;
    WindowMenu.prototype._buildMenu = function (this: any, window: any): void {
      const winId = typeof window?.get_id === 'function' ? Number(window.get_id()) : 0;
      const info = patcher._compositor.getManagedWindows().find((w) => w.id === winId);

      // Protected or policy-denied apps (e.g. Muta Settings, password managers) get the untouched standard menu
      if (!info || patcher._compositor.isBoostExcludedApp(info.appId)) {
        orig.call(this, window);
        return;
      }

      const lang = patcher._sidebar.getResolvedLang();
      const t = (key: string) => tr(lang, key);

      // OWNER_AI: build a dedicated safe menu (Minimize / Move / Muta AI submenu only;
      // Resize, Maximize, and Tile are omitted so AI window geometry stays intact)
      if (info.owner === 'OWNER_AI') {
        const minItem = this.addAction(t('wmenu.minimize'), () => {
          window.minimize();
        });
        if (!window.can_minimize?.()) {
          minItem.setSensitive(false);
        }

        const moveItem = this.addAction(t('wmenu.move'), (event: any) => {
          const backend = global.stage.get_context().get_backend();
          const sprite =
            backend.get_sprite(global.stage, event) || backend.get_pointer_sprite(global.stage);
          window.begin_grab_op(
            Meta.GrabOp.KEYBOARD_MOVING,
            sprite,
            event?.get_time?.() ?? global.get_current_time(),
            null
          );
        });
        if (!window.allows_move?.()) {
          moveItem.setSensitive(false);
        }

        this.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this.addMenuItem(patcher._buildMutaSubmenu(info, t));
        return;
      }

      // OWNER_USER or OWNER_SHARED: run stock GNOME menu, then insert separator + Muta AI submenu
      // right above the separator preceding "Close"
      orig.call(this, window);

      const items: any[] = typeof this._getMenuItems === 'function' ? this._getMenuItems() : [];
      // Stock WindowMenu appends [..., PopupSeparatorMenuItem, Close]
      const insertPos = items.length >= 2 ? items.length - 2 : items.length;
      const sep = new PopupMenu.PopupSeparatorMenuItem();
      const sub = patcher._buildMutaSubmenu(info, t);
      this.addMenuItem(sep, insertPos);
      this.addMenuItem(sub, insertPos + 1);
    };
  }

  disable(): void {
    if (this._origBuildMenu) {
      WindowMenu.prototype._buildMenu = this._origBuildMenu;
      this._origBuildMenu = null;
    }
  }

  private _buildMutaSubmenu(info: any, t: (key: string) => string): any {
    const sub = new PopupMenu.PopupSubMenuMenuItem(t('wmenu.muta'));
    const menu = sub.menu;

    if (info.owner === 'OWNER_USER') {
      menu.addAction(t('wmenu.to_ai'), () => {
        this._sidebar.requestWindowOwnerChange(info, 'OWNER_AI');
      });
      menu.addAction(t('wmenu.to_shared'), () => {
        this._sidebar.requestWindowOwnerChange(info, 'OWNER_SHARED');
      });
      const readItem = menu.addAction(t('wmenu.allow_read'), () => {
        this._compositor.setWindowReadable(info.id, !info.readable);
      });
      readItem.setOrnament(info.readable ? PopupMenu.Ornament.CHECK : PopupMenu.Ornament.NONE);
    } else if (info.owner === 'OWNER_AI') {
      menu.addAction(t('wmenu.to_user'), () => {
        this._sidebar.requestWindowOwnerChange(info, 'OWNER_USER');
      });
      menu.addAction(t('wmenu.switch_shared'), () => {
        this._sidebar.requestWindowOwnerChange(info, 'OWNER_SHARED');
      });
    } else if (info.owner === 'OWNER_SHARED') {
      if (info.paused) {
        menu.addAction(t('wmenu.resume_ai'), () => {
          this._compositor.resumeSharedWindow(info.id);
        });
      }
      menu.addAction(t('wmenu.to_user'), () => {
        this._sidebar.requestWindowOwnerChange(info, 'OWNER_USER');
      });
      menu.addAction(t('wmenu.switch_ai'), () => {
        this._sidebar.requestWindowOwnerChange(info, 'OWNER_AI');
      });
    }

    if (this._compositor.hasWindowOverlay(info.id)) {
      menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
      menu.addAction(t('wmenu.clear_overlay'), () => {
        this._compositor.clearWindowOverlayLocal(info.id);
      });
    }

    return sub;
  }
}
