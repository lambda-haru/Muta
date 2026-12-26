import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import St from 'gi://St';
import { Extension } from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';

import { CompositorDbusService } from './compositorDbus.js';
import { DaemonClient } from './daemonClient.js';
import { MutaSidebar } from './sidebar.js';
import { WindowMenuPatch } from './windowMenuPatch.js';
import { WindowOverlayManager } from './windowOverlay.js';

export default class MutaExtension extends Extension {
  private _settings: any = null;
  private _daemon: DaemonClient | null = null;
  private _compositor: CompositorDbusService | null = null;
  private _overlays: WindowOverlayManager | null = null;
  private _sidebar: MutaSidebar | null = null;
  private _windowMenuPatch: WindowMenuPatch | null = null;
  private _indicator: any = null;
  private _active = false;

  private _isMutaSession(): boolean {
    const desktop = GLib.getenv('XDG_CURRENT_DESKTOP') || '';
    if (desktop.split(':').includes('Muta')) return true;
    if (GLib.getenv('MUTA_DEVKIT')) return true;
    return typeof (Meta.Window.prototype as any).get_ai_owner === 'function';
  }

  override enable(): void {
    // Stay completely dormant when the user logs into a stock (non-Muta) GNOME session.
    if (!this._isMutaSession()) {
      this._active = false;
      return;
    }
    this._active = true;
    this._settings = this.getSettings();
    this._daemon = new DaemonClient();
    this._overlays = new WindowOverlayManager();

    this._compositor = new CompositorDbusService({
      onWindowsChanged: () => {
        const wins = this._compositor?.getManagedWindows() ?? [];
        this._overlays?.syncWindows(wins);
        this._sidebar?.render();
      },
      onWindowMapped: (metaWindow) => {
        this._sidebar?.handleWindowMapped(metaWindow);
      },
      onApprovalRequested: (req) => this._sidebar?.addApprovalRequest(req),
      onDisconnectPrompt: (reason, ids) => this._sidebar?.showDisconnectPrompt(reason, ids),
      onChatMessage: (role, text, meta) => this._sidebar?.appendChatMessage(role, text, meta),
      onAiCursorMoved: (wid, x, y, visible) => {
        const win = this._compositor?.getManagedWindows().find((w) => w.id === wid);
        this._overlays?.updateAiCursor(win, x, y, visible);
      },
    });

    this._sidebar = new MutaSidebar(this._settings, this._compositor, this._daemon);

    this._daemon.connectSignals({
      onPolicyChanged: (pol) => this._sidebar?.setPolicy(pol),
      onChatMessage: (role, text, meta) => this._sidebar?.appendChatMessage(role, text, meta),
      onDaemonReady: () => this._sidebar?.refreshFromDaemon(),
    });

    this._overlays.enable();
    this._compositor.enable();
    this._sidebar.enable();
    this._windowMenuPatch = new WindowMenuPatch(this._compositor, this._sidebar);
    this._windowMenuPatch.enable();

    this._indicator = new PanelMenu.Button(0.0, 'Muta AI Desktop', true);
    this._indicator.add_child(new St.Label({ text: 'Muta', y_align: 2 }));
    this._indicator.connect('button-press-event', () => {
      this._sidebar?.toggleVisibility();
    });
    Main.panel.addToStatusArea(this.uuid, this._indicator);
    this._sidebar.setIndicatorActor(this._indicator);

    this._bindKeybindings();
    this._overlays.syncWindows(this._compositor.getManagedWindows());
  }

  override disable(): void {
    if (!this._active) return;
    this._active = false;
    const isSessionLock = Boolean(
      Main.sessionMode?.isLocked ||
      Main.sessionMode?.currentMode === 'unlock-dialog' ||
      Main.sessionMode?.parentMode === 'unlock-dialog'
    );
    this._unbindKeybindings();
    this._windowMenuPatch?.disable();
    this._windowMenuPatch = null;
    this._indicator?.destroy();
    this._indicator = null;
    this._sidebar?.disable(isSessionLock);
    this._sidebar = null;
    this._compositor?.disable();
    this._compositor = null;
    this._overlays?.disable();
    this._overlays = null;
    this._daemon?.destroy();
    this._daemon = null;
    this._settings = null;
  }

  private _bindKeybindings(): void {
    const mode = Shell.ActionMode.NORMAL | Shell.ActionMode.OVERVIEW;
    Main.wm.addKeybinding('toggle-sidebar', this._settings, Meta.KeyBindingFlags.NONE, mode, () => {
      this._sidebar?.toggleVisibility();
    });
    Main.wm.addKeybinding('cycle-window-owner', this._settings, Meta.KeyBindingFlags.NONE, mode, () => {
      this._compositor?.cycleFocusedWindowOwner();
    });
    Main.wm.addKeybinding('emergency-stop', this._settings, Meta.KeyBindingFlags.NONE, mode, () => {
      this._compositor?.EmergencyResetSeat();
      Main.notify('Muta Emergency Stop', 'AI seat1 input stopped immediately.');
    });
  }

  private _unbindKeybindings(): void {
    Main.wm.removeKeybinding('toggle-sidebar');
    Main.wm.removeKeybinding('cycle-window-owner');
    Main.wm.removeKeybinding('emergency-stop');
  }
}
