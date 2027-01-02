import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import St from 'gi://St';
import { Extension } from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';

import { CompositorDbusService } from './compositorDbus.js';
import { DaemonClient } from './daemonClient.js';
import { tr } from './i18n.js';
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
  private _indicatorLabel: any = null;
  private _displayWakeCaptureId = 0;
  private _displayOff = false;
  private _clamshellEnabled = false;
  private _boostActive = false;
  private _boostPaused = false;
  private _active = false;

  private _isMutaSession(): boolean {
    const desktop = GLib.getenv('XDG_CURRENT_DESKTOP') || '';
    if (desktop.split(':').includes('Muta')) return true;
    if (GLib.getenv('MUTA_DEVKIT')) return true;
    return typeof (Meta.Window.prototype as any).get_ai_owner === 'function';
  }

  private _updateIndicator(): void {
    if (!this._indicatorLabel || this._indicatorLabel.is_destroyed?.()) return;
    const lang = this._sidebar?.getResolvedLang() ?? 'en';
    if (this._boostActive) {
      this._indicatorLabel.text = this._boostPaused
        ? tr(lang, 'indicator.boost_paused')
        : tr(lang, 'indicator.boost');
      this._indicatorLabel.style_class = this._boostPaused
        ? 'muta-indicator-boost-paused'
        : 'muta-indicator-boost';
    } else if (this._clamshellEnabled) {
      this._indicatorLabel.text = tr(lang, 'indicator.clamshell');
      this._indicatorLabel.style_class = 'muta-indicator-clamshell';
    } else {
      this._indicatorLabel.text = 'Muta';
      this._indicatorLabel.style_class = '';
    }
  }

  private _setDisplayWakeMonitor(active: boolean): void {
    if (active && !this._displayWakeCaptureId) {
      // Hardware seat0 events traverse global.stage; seat1 Wayland injection does NOT,
      // so this wakes the display immediately on human input while letting AI run screen-off.
      this._displayWakeCaptureId = global.stage.connect('captured-event', (_stage: any, event: any) => {
        if (!this._displayOff) return Clutter.EVENT_PROPAGATE;
        const et = event.type();
        if (
          et === Clutter.EventType.MOTION ||
          et === Clutter.EventType.BUTTON_PRESS ||
          et === Clutter.EventType.KEY_PRESS ||
          et === Clutter.EventType.TOUCH_BEGIN
        ) {
          this._displayOff = false;
          this._setDisplayWakeMonitor(false);
          this._sidebar?.setPowerState(this._clamshellEnabled, false);
          this._daemon?.setDisplayPowerSave(false).catch(() => {});
        }
        return Clutter.EVENT_PROPAGATE;
      });
    } else if (!active && this._displayWakeCaptureId) {
      try {
        global.stage.disconnect(this._displayWakeCaptureId);
      } catch {
        // Ignore
      }
      this._displayWakeCaptureId = 0;
    }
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
        this._overlays?.syncWindows(
          wins,
          this._compositor?.isReadScopeAll() ?? false,
          (w) => this._compositor?.isWindowBlockedFromAiRead(w) ?? false
        );
        this._sidebar?.onWindowsChanged();
      },
      onWindowMapped: (metaWindow) => {
        this._sidebar?.handleWindowMapped(metaWindow);
      },
      onBoostStateChanged: (active, paused) => {
        this._boostActive = active;
        this._boostPaused = paused;
        this._sidebar?.setBoostState(active, paused);
        this._daemon?.setBoostState(active, paused).catch(() => {});
        this._updateIndicator();
      },
      shouldDeferBoostWindow: (win) => this._sidebar?.shouldDeferBoostWindow(win) ?? false,
      onBoostActivated: (deferred) => this._sidebar?.handleBoostActivated(deferred),
      onBoostDeactivated: () => this._sidebar?.handleBoostDeactivated(),
      shouldDeferContextWindow: (win, targetOwner) =>
        this._sidebar?.shouldDeferContextWindow(win, targetOwner) ?? false,
      onDeferredContextWindows: (items) => this._sidebar?.handleDeferredContextWindows(items),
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
      onPolicyChanged: (pol) => {
        this._sidebar?.setPolicy(pol);
        this._updateIndicator();
      },
      onInstructionsChanged: (inst) => {
        this._sidebar?.setInstructions(inst);
      },
      onChatMessage: (role, text, meta) => this._sidebar?.appendChatMessage(role, text, meta),
      onThreadStateChanged: (tid, st) => this._sidebar?.handleThreadStateChanged(tid, st),
      onUserQuestionRequested: (qid, tid, payload) =>
        this._sidebar?.handleUserQuestionRequested(qid, tid, payload),
      onUserQuestionResolved: (qid, tid) => this._sidebar?.handleUserQuestionResolved(qid, tid),
      onBoostStateChanged: (active, paused) => {
        this._boostActive = active;
        this._boostPaused = paused;
        this._sidebar?.setBoostState(active, paused);
        this._updateIndicator();
      },
      onPowerStateChanged: (clamshell, displayOff) => {
        this._clamshellEnabled = clamshell;
        this._displayOff = displayOff;
        this._setDisplayWakeMonitor(displayOff);
        this._sidebar?.setPowerState(clamshell, displayOff);
        this._updateIndicator();
      },
      onDaemonReady: () => {
        this._daemon?.setSessionLocked(false).catch(() => {});
        this._sidebar?.refreshFromDaemon();
      },
    });

    this._daemon.setSessionLocked(false).catch(() => {});

    this._overlays.enable();
    this._compositor.setOverlayManager(this._overlays);
    this._overlays.setOnOverlayChanged(() => this._sidebar?.onWindowsChanged());
    this._compositor.enable();
    this._sidebar.enable();
    this._windowMenuPatch = new WindowMenuPatch(this._compositor, this._sidebar);
    this._windowMenuPatch.enable();

    this._indicator = new PanelMenu.Button(0.0, 'Muta AI Desktop', true);
    this._indicatorLabel = new St.Label({ text: 'Muta', y_align: 2 });
    this._indicator.add_child(this._indicatorLabel);
    this._indicator.connect('button-press-event', () => {
      this._sidebar?.toggleVisibility();
    });
    Main.panel.addToStatusArea(this.uuid, this._indicator);
    this._sidebar.setIndicatorActor(this._indicator);

    this._bindKeybindings();
    this._overlays.syncWindows(
      this._compositor.getManagedWindows(),
      this._compositor.isReadScopeAll(),
      (w) => this._compositor?.isWindowBlockedFromAiRead(w) ?? false
    );
  }

  override disable(): void {
    if (!this._active) return;
    this._active = false;
    this._setDisplayWakeMonitor(false);
    const isSessionLock = Boolean(
      Main.sessionMode?.isLocked ||
      Main.sessionMode?.currentMode === 'unlock-dialog' ||
      Main.sessionMode?.parentMode === 'unlock-dialog'
    );
    if (isSessionLock) {
      this._daemon?.setSessionLocked(true).catch(() => {});
    }
    this._unbindKeybindings();
    this._windowMenuPatch?.disable();
    this._windowMenuPatch = null;
    this._indicator?.destroy();
    this._indicator = null;
    this._indicatorLabel = null;
    this._sidebar?.disable(isSessionLock);
    this._sidebar = null;
    this._compositor?.setOverlayManager(null);
    this._compositor?.disable(isSessionLock);
    this._compositor = null;
    this._overlays?.setOnOverlayChanged(null);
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
      this._sidebar?.cycleWindowOwnerViaHandover();
    });
    Main.wm.addKeybinding('emergency-stop', this._settings, Meta.KeyBindingFlags.NONE, mode, () => {
      this._compositor?.emergencyResetSeat();
      this._daemon?.stopAllChats().catch(() => {});
      Main.notify('Muta Emergency Stop', 'AI seat1 input and all active chat tasks stopped immediately.');
    });
  }

  private _unbindKeybindings(): void {
    Main.wm.removeKeybinding('toggle-sidebar');
    Main.wm.removeKeybinding('cycle-window-owner');
    Main.wm.removeKeybinding('emergency-stop');
  }
}
