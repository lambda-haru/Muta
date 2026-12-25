import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

import type { CompositorDbusService } from './compositorDbus.js';
import type { DaemonClient } from './daemonClient.js';
import { renderMarkdownWidget } from './markdown.js';
import type {
  AiOwner,
  ApprovalRequest,
  ChatMessage,
  Decision,
  DirMode,
  PolicyConfig,
  PolicyProfile,
  WindowInfo,
} from './types.js';

type SidebarTab = 'windows' | 'policy' | 'console' | 'chat';

export class MutaSidebar {
  private _settings: any;
  private _compositor: CompositorDbusService;
  private _daemon: DaemonClient;

  private _root: any = null;
  private _edgeTrigger: any = null;
  private _modeBtn: any = null;
  private _pinBtn: any = null;
  private _scopeBtn: any = null;
  private _profileBtn: any = null;
  private _bodyScroll: any = null;
  private _bodyBox: any = null;
  private _footerBox: any = null;
  private _chatEntry: any = null;
  private _chatContextLabel: any = null;
  private _approvalBox: any = null;
  private _tabButtons = new Map<SidebarTab, any>();

  private _activeTab: SidebarTab = 'windows';
  private _pushMode = false;
  private _pinned = false;
  private _visible = true;
  private _width = 380;

  private _policy: PolicyConfig | null = null;
  private _activeDriver = 'mock';
  private _availableDrivers: string[] = ['agy', 'mock'];
  private _approvals: ApprovalRequest[] = [];
  private _chatLog: ChatMessage[] = [];
  private _consoleLog = '';
  private _monitorsChangedId = 0;
  private _stageCaptureId = 0;
  private _focusWindowId = 0;
  private _overviewShowingId = 0;
  private _overviewHiddenId = 0;
  private _fullscreenChangedId = 0;
  private _autoHideTimeoutId = 0;
  private _indicatorActor: any = null;

  constructor(settings: any, compositor: CompositorDbusService, daemon: DaemonClient) {
    this._settings = settings;
    this._compositor = compositor;
    this._daemon = daemon;
  }

  setIndicatorActor(actor: any): void {
    this._indicatorActor = actor;
  }

  enable(): void {
    this._pushMode = this._settings.get_string('sidebar-mode') === 'push';
    this._pinned = this._settings.get_boolean('overlay-pinned');
    this._width = this._settings.get_int('sidebar-width') || 380;
    this._visible = this._settings.get_boolean('sidebar-visible');

    this._root = new St.BoxLayout({
      style_class: 'muta-sidebar',
      vertical: true,
      reactive: true,
      track_hover: true,
    });

    this._root.connect('enter-event', () => {
      this._cancelAutoHide();
      return Clutter.EVENT_PROPAGATE;
    });
    this._root.connect('leave-event', () => {
      this._scheduleAutoHide();
      return Clutter.EVENT_PROPAGATE;
    });

    this._buildHeader();
    this._buildTabs();

    this._approvalBox = new St.BoxLayout({ vertical: true, style_class: 'muta-section' });
    this._root.add_child(this._approvalBox);

    this._bodyScroll = new St.ScrollView({
      x_expand: true,
      y_expand: true,
      overlay_scrollbars: true,
    });
    this._bodyBox = new St.BoxLayout({ vertical: true, style_class: 'muta-section' });
    this._bodyScroll.set_child(this._bodyBox);
    this._root.add_child(this._bodyScroll);

    this._buildChatFooter();

    // Thin right-edge hover handle to summon Overlay sidebar when retracted
    this._edgeTrigger = new St.Widget({
      style_class: 'muta-edge-trigger',
      reactive: true,
      track_hover: true,
    });
    this._edgeTrigger.connect('enter-event', () => {
      this.showOverlay();
      return Clutter.EVENT_PROPAGATE;
    });
    this._edgeTrigger.connect('button-press-event', () => {
      this.showOverlay();
      return Clutter.EVENT_STOP;
    });
    Main.layoutManager.addChrome(this._edgeTrigger, {
      affectsStruts: false,
      trackFullscreen: false,
    });

    this._attachChrome();
    this._updateGeometry();

    this._monitorsChangedId = Main.layoutManager.connect('monitors-changed', () => {
      this._updateGeometry();
      this._applyVisibility();
    });

    // Keep Overlay out of the way of GNOME Overview (Super key) and handle fullscreen cleanly
    this._overviewShowingId = Main.overview.connect('showing', () => {
      if (!this._pushMode && !this._pinned) {
        this._visible = false;
        this._settings.set_boolean('sidebar-visible', false);
      }
      this._applyVisibility();
    });
    this._overviewHiddenId = Main.overview.connect('hidden', () => {
      this._applyVisibility();
    });
    this._fullscreenChangedId = global.display.connect('in-fullscreen-changed', () => {
      this._applyVisibility();
    });

    // Click anywhere outside the unpinned Overlay sidebar -> immediately retract it
    this._stageCaptureId = global.stage.connect('captured-event', (_stage: any, event: any) => {
      if (!this._visible || this._pushMode || this._pinned || !this._root) {
        return Clutter.EVENT_PROPAGATE;
      }
      if (event.type() !== Clutter.EventType.BUTTON_PRESS) {
        return Clutter.EVENT_PROPAGATE;
      }
      const [ex, ey] = event.get_coords();
      if (this._isPointInsideActor(this._root, ex, ey)) {
        return Clutter.EVENT_PROPAGATE;
      }
      // Let top-bar Muta button handle its own toggle without double-toggling
      if (this._indicatorActor && this._isPointInsideActor(this._indicatorActor, ex, ey)) {
        return Clutter.EVENT_PROPAGATE;
      }
      this.hideOverlay();
      return Clutter.EVENT_PROPAGATE;
    });

    // Focusing another application window also dismisses an unpinned Overlay sidebar
    this._focusWindowId = global.display.connect('notify::focus-window', () => {
      if (!this._visible || this._pushMode || this._pinned || this._approvals.length > 0) {
        return;
      }
      const [px, py] = global.get_pointer();
      if (this._root && !this._isPointInsideActor(this._root, px, py)) {
        this.hideOverlay();
      }
    });

    this._applyVisibility();

    this._refreshPolicy();
    this.render();
  }

  disable(): void {
    this._cancelAutoHide();
    if (this._overviewShowingId) {
      Main.overview.disconnect(this._overviewShowingId);
      this._overviewShowingId = 0;
    }
    if (this._overviewHiddenId) {
      Main.overview.disconnect(this._overviewHiddenId);
      this._overviewHiddenId = 0;
    }
    if (this._fullscreenChangedId) {
      global.display.disconnect(this._fullscreenChangedId);
      this._fullscreenChangedId = 0;
    }
    if (this._focusWindowId) {
      global.display.disconnect(this._focusWindowId);
      this._focusWindowId = 0;
    }
    if (this._stageCaptureId) {
      global.stage.disconnect(this._stageCaptureId);
      this._stageCaptureId = 0;
    }
    if (this._monitorsChangedId) {
      Main.layoutManager.disconnect(this._monitorsChangedId);
      this._monitorsChangedId = 0;
    }
    if (this._edgeTrigger) {
      Main.layoutManager.removeChrome(this._edgeTrigger);
      this._edgeTrigger.destroy();
      this._edgeTrigger = null;
    }
    if (this._root) {
      Main.layoutManager.removeChrome(this._root);
      this._root.destroy();
      this._root = null;
    }
  }

  toggleVisibility(): void {
    if (!this._root) return;
    if (this._visible) {
      this.hideOverlay();
    } else {
      this.showOverlay();
    }
  }

  showOverlay(): void {
    this._cancelAutoHide();
    const changed = !this._visible;
    this._visible = true;
    if (changed) {
      this._settings.set_boolean('sidebar-visible', true);
      if (this._pushMode) {
        this._reattachChrome();
      }
    }
    this._applyVisibility();
  }

  hideOverlay(): void {
    this._cancelAutoHide();
    const changed = this._visible;
    this._visible = false;
    if (changed) {
      this._settings.set_boolean('sidebar-visible', false);
      if (this._pushMode) {
        this._reattachChrome();
      }
    }
    this._applyVisibility();
  }

  private _isPointInsideActor(actor: any, x: number, y: number): boolean {
    if (!actor || !actor.visible) return false;
    const [ax, ay] = actor.get_transformed_position();
    const [aw, ah] = actor.get_transformed_size();
    return x >= ax && x <= ax + aw && y >= ay && y <= ay + ah;
  }

  private _applyVisibility(): void {
    if (!this._root) return;
    const inOverview = Boolean(Main.overview?.visible);
    const inFullscreen = Boolean(Main.layoutManager.primaryMonitor?.inFullscreen);

    if (inFullscreen || (inOverview && !this._pushMode && !this._pinned)) {
      this._root.reactive = false;
      this._root.hide();
      this._edgeTrigger?.hide();
      return;
    }

    if (this._visible) {
      this._root.reactive = true;
      this._root.show();
      this._edgeTrigger?.hide();
    } else {
      this._root.reactive = false;
      this._root.hide();
      // Show thin right-edge hover handle whenever sidebar is hidden in Overlay mode (outside Overview)
      if (!this._pushMode && !inOverview) {
        this._edgeTrigger?.show();
      } else {
        this._edgeTrigger?.hide();
      }
    }
  }

  private _hasFocusedTextInput(): boolean {
    if (!this._root) return false;
    const focus = global.stage.get_key_focus?.();
    if (!focus) return false;
    return this._root.contains(focus) && (focus instanceof Clutter.Text || focus instanceof St.Entry);
  }

  private _cancelAutoHide(): void {
    if (this._autoHideTimeoutId) {
      GLib.source_remove(this._autoHideTimeoutId);
      this._autoHideTimeoutId = 0;
    }
  }

  private _scheduleAutoHide(): void {
    this._cancelAutoHide();
    if (this._pushMode || this._pinned || !this._visible) return;
    this._autoHideTimeoutId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 350, () => {
      this._autoHideTimeoutId = 0;
      if (this._pushMode || this._pinned || !this._visible || !this._root) {
        return GLib.SOURCE_REMOVE;
      }
      const [px, py] = global.get_pointer();
      if (this._isPointInsideActor(this._root, px, py) || this._hasFocusedTextInput() || this._approvals.length > 0) {
        return GLib.SOURCE_REMOVE;
      }
      this.hideOverlay();
      return GLib.SOURCE_REMOVE;
    });
  }

  setPolicy(policy: PolicyConfig): void {
    this._policy = policy;
    this._compositor.setReadScopeAll(policy.windows.ai_read_scope === 'all_windows');
    this._updateHeaderLabels();
    if (this._activeTab === 'policy') {
      this.render();
    }
  }

  addApprovalRequest(req: ApprovalRequest): void {
    this._approvals.push(req);
    this._renderApprovals();
    this.showOverlay();
  }

  showDisconnectPrompt(reason: string, aiWindowIds: number[]): void {
    this.addApprovalRequest({
      reqId: '__disconnect__',
      category: 'agent_disconnect',
      summary: `Agent disconnected: ${reason} (${aiWindowIds.length} AI windows)`,
      detail: { action_approve: 'Reclaim all to USER', action_deny: 'Wait for reconnect' },
    });
  }

  appendChatMessage(role: string, text: string, meta: Record<string, string> = {}): void {
    const now = new Date();
    const hh = String(now.getHours()).padStart(2, '0');
    const mm = String(now.getMinutes()).padStart(2, '0');
    this._chatLog.push({ role, text, meta, timestamp: `${hh}:${mm}` });
    if (this._chatLog.length > 100) {
      this._chatLog.shift();
    }
    if (this._activeTab === 'chat') {
      this.render();
    }
  }

  render(): void {
    if (!this._bodyBox) return;
    this._bodyBox.destroy_all_children();
    this._updateHeaderLabels();

    if (this._footerBox) {
      this._footerBox.visible = this._activeTab === 'chat';
    }

    if (this._activeTab === 'windows') {
      this._renderWindowsTab();
    } else if (this._activeTab === 'policy') {
      this._renderPolicyTab();
    } else if (this._activeTab === 'console') {
      this._renderConsoleTab();
    } else {
      this._renderChatTab();
    }
  }

  private _buildChatFooter(): void {
    this._footerBox = new St.BoxLayout({
      vertical: true,
      style_class: 'muta-chat-composer',
      visible: false,
    });

    this._chatContextLabel = new St.Label({
      text: 'Context: 0 windows shared with AI',
      style_class: 'muta-chat-context',
    });
    this._footerBox.add_child(this._chatContextLabel);

    const inputRow = new St.BoxLayout({ style_class: 'muta-tabs' });
    this._chatEntry = new St.Entry({
      hint_text: 'Message Muta AI...',
      style_class: 'muta-chat-entry',
      x_expand: true,
      can_focus: true,
    });

    const send = () => {
      const text = this._chatEntry.get_text().trim();
      if (!text) return;
      this._chatEntry.set_text('');
      this.appendChatMessage('user', text);
      const aiIds = this._compositor
        .getManagedWindows()
        .filter((w) => w.owner !== 'OWNER_USER' || w.readable)
        .map((w) => w.id);
      this._daemon.submitChat(text, aiIds).catch((err) => {
        this.appendChatMessage('system', `Failed to send: ${err}`);
      });
    };

    this._chatEntry.clutter_text.connect('activate', send);
    const sendBtn = new St.Button({ label: 'Send', style_class: 'muta-chat-send' });
    sendBtn.connect('clicked', send);

    inputRow.add_child(this._chatEntry);
    inputRow.add_child(sendBtn);
    this._footerBox.add_child(inputRow);
    this._root.add_child(this._footerBox);
  }

  private _scrollBodyToBottom(): void {
    GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
      try {
        const vadj = this._bodyScroll?.vadjustment ?? this._bodyScroll?.get_vscroll_bar?.()?.adjustment;
        if (vadj) {
          vadj.value = vadj.upper;
        }
      } catch {
        // Ignore if scrollview destroyed
      }
      return GLib.SOURCE_REMOVE;
    });
  }

  private _attachChrome(): void {
    if (!this._root) return;
    Main.layoutManager.addChrome(this._root, {
      affectsStruts: this._visible && this._pushMode,
      trackFullscreen: false,
    });
  }

  private _reattachChrome(): void {
    if (!this._root) return;
    Main.layoutManager.removeChrome(this._root);
    this._attachChrome();
    this._updateGeometry();
  }

  private _updateGeometry(): void {
    if (!this._root) return;
    const monitor = Main.layoutManager.primaryMonitor;
    if (!monitor) return;
    const topBarHeight = Main.panel?.height ?? 32;
    this._root.set_position(monitor.x + monitor.width - this._width, monitor.y + topBarHeight);
    this._root.set_size(this._width, monitor.height - topBarHeight);
    if (this._edgeTrigger) {
      const triggerW = 6;
      this._edgeTrigger.set_position(monitor.x + monitor.width - triggerW, monitor.y + topBarHeight);
      this._edgeTrigger.set_size(triggerW, monitor.height - topBarHeight);
    }
  }

  private _buildHeader(): void {
    const header = new St.BoxLayout({ vertical: true, style_class: 'muta-header' });
    const row1 = new St.BoxLayout({ x_expand: true });
    const title = new St.Label({ text: 'Muta AI Desktop', style_class: 'muta-title', x_expand: true });

    const killBtn = new St.Button({ label: 'KILL', style_class: 'muta-btn-kill' });
    killBtn.connect('clicked', () => {
      this._compositor.EmergencyResetSeat();
      Main.notify('Muta Emergency Stop', 'AI seat1 input reset & shared windows paused.');
    });

    row1.add_child(title);
    row1.add_child(killBtn);

    const row2 = new St.BoxLayout({ style_class: 'muta-tabs' });
    this._modeBtn = new St.Button({ style_class: 'muta-btn' });
    this._modeBtn.connect('clicked', () => {
      this._pushMode = !this._pushMode;
      this._settings.set_string('sidebar-mode', this._pushMode ? 'push' : 'overlay');
      this._cancelAutoHide();
      this._reattachChrome();
      this._applyVisibility();
      this._updateHeaderLabels();
    });

    this._pinBtn = new St.Button({ style_class: 'muta-btn' });
    this._pinBtn.connect('clicked', () => {
      this._pinned = !this._pinned;
      this._settings.set_boolean('overlay-pinned', this._pinned);
      this._cancelAutoHide();
      this._updateHeaderLabels();
    });

    this._scopeBtn = new St.Button({ style_class: 'muta-btn' });
    this._scopeBtn.connect('clicked', () => {
      if (!this._policy) return;
      const nextScope =
        this._policy.windows.ai_read_scope === 'all_windows' ? 'flagged_only' : 'all_windows';
      const updated: PolicyConfig = JSON.parse(JSON.stringify(this._policy));
      updated.windows.ai_read_scope = nextScope;
      this._daemon.updatePolicy(updated).catch((e) => logError(e, 'Muta: update scope failed'));
    });

    this._profileBtn = new St.Button({ style_class: 'muta-btn' });
    this._profileBtn.connect('clicked', () => {
      const order: PolicyProfile[] = ['strict', 'balanced', 'autonomous'];
      const cur = this._policy?.profile ?? 'balanced';
      const next = order[(order.indexOf(cur) + 1) % order.length];
      this._daemon.setPolicyProfile(next).catch((e) => logError(e, 'Muta: set profile failed'));
    });

    row2.add_child(this._modeBtn);
    row2.add_child(this._pinBtn);
    row2.add_child(this._scopeBtn);
    row2.add_child(this._profileBtn);

    header.add_child(row1);
    header.add_child(row2);
    this._root.add_child(header);
  }

  private _updateHeaderLabels(): void {
    if (this._modeBtn) {
      this._modeBtn.label = this._pushMode ? 'Push' : 'Overlay';
    }
    if (this._pinBtn) {
      this._pinBtn.visible = !this._pushMode;
      this._pinBtn.label = this._pinned ? 'Pin: ON' : 'Pin: OFF';
      this._pinBtn.style_class = this._pinned ? 'muta-btn muta-btn-active' : 'muta-btn';
    }
    if (this._scopeBtn) {
      const scope = this._policy?.windows.ai_read_scope ?? 'flagged_only';
      this._scopeBtn.label = scope === 'all_windows' ? 'Read: All' : 'Read: Flagged';
    }
    if (this._profileBtn) {
      this._profileBtn.label = `${this._policy?.profile ?? 'offline'}`;
    }
  }

  private _buildTabs(): void {
    const row = new St.BoxLayout({ style_class: 'muta-tabs' });
    const tabs: Array<[SidebarTab, string]> = [
      ['windows', 'Windows'],
      ['policy', 'Policy'],
      ['console', 'Console'],
      ['chat', 'Chat'],
    ];
    for (const [id, label] of tabs) {
      const btn = new St.Button({ label, style_class: 'muta-btn', x_expand: true });
      btn.connect('clicked', () => {
        this._activeTab = id;
        this._updateTabStyles();
        this.render();
      });
      this._tabButtons.set(id, btn);
      row.add_child(btn);
    }
    this._updateTabStyles();
    this._root.add_child(row);
  }

  private _updateTabStyles(): void {
    for (const [id, btn] of this._tabButtons.entries()) {
      btn.style_class = id === this._activeTab ? 'muta-btn muta-btn-active' : 'muta-btn';
    }
  }

  private _renderApprovals(): void {
    if (!this._approvalBox) return;
    this._approvalBox.destroy_all_children();

    for (const req of this._approvals) {
      const card = new St.BoxLayout({ vertical: true, style_class: 'muta-card-approval' });
      card.add_child(new St.Label({ text: `[${req.category}] ${req.summary}` }));

      const actions = new St.BoxLayout({ style_class: 'muta-tabs' });
      const approveBtn = new St.Button({
        label: req.detail.action_approve || 'Approve',
        style_class: 'muta-btn muta-btn-active',
      });
      const denyBtn = new St.Button({
        label: req.detail.action_deny || 'Deny',
        style_class: 'muta-btn',
      });

      const resolve = (ok: boolean) => {
        this._approvals = this._approvals.filter((r) => r.reqId !== req.reqId);
        this._renderApprovals();
        if (req.reqId === '__disconnect__') {
          this._compositor.emitDisconnectActionChosen(ok ? 'reclaim_all' : 'wait_reconnect');
          if (ok) {
            for (const w of this._compositor.getManagedWindows()) {
              if (w.owner !== 'OWNER_USER') {
                this._compositor.setWindowOwner(w.id, 'OWNER_USER');
              }
            }
          }
          return;
        }
        this._compositor.emitApprovalResolved(req.reqId, ok);
        this._daemon.resolveApproval(req.reqId, ok).catch(() => {});
      };

      approveBtn.connect('clicked', () => resolve(true));
      denyBtn.connect('clicked', () => resolve(false));
      actions.add_child(approveBtn);
      actions.add_child(denyBtn);
      card.add_child(actions);
      this._approvalBox.add_child(card);
    }
  }

  private _renderWindowsTab(): void {
    const windows = this._compositor.getManagedWindows();
    this._bodyBox.add_child(
      new St.Label({ text: `Managed Windows (${windows.length})`, style_class: 'muta-section-title' })
    );

    for (const w of windows) {
      this._bodyBox.add_child(this._createWindowCard(w));
    }
  }

  private _createWindowCard(w: WindowInfo): any {
    let cardClass = 'muta-card';
    if (w.owner === 'OWNER_AI') cardClass += ' muta-card-ai';
    else if (w.owner === 'OWNER_SHARED') cardClass += w.paused ? ' muta-card-paused' : ' muta-card-shared';

    const card = new St.BoxLayout({ vertical: true, style_class: cardClass });
    const top = new St.BoxLayout({ x_expand: true });
    const titleLabel = new St.Label({
      text: `${w.title}${w.isXwayland ? ' [X11]' : ''}`,
      x_expand: true,
    });
    const badgeClass =
      w.owner === 'OWNER_AI'
        ? 'muta-badge muta-badge-ai'
        : w.owner === 'OWNER_SHARED'
          ? 'muta-badge muta-badge-shared'
          : w.readable
            ? 'muta-badge muta-badge-readable'
            : 'muta-badge muta-badge-user';
    const isMin = Boolean(w.metaWindow?.minimized);
    const badge = new St.Label({
      text: `${w.paused ? 'PAUSED' : w.owner.replace('OWNER_', '')}${isMin ? ' · MIN' : ''}`,
      style_class: badgeClass,
    });
    top.add_child(titleLabel);
    top.add_child(badge);
    card.add_child(top);

    // ClutterClone live preview for OWNER_AI / OWNER_SHARED windows (§3.1)
    if (w.owner !== 'OWNER_USER' && w.metaWindow) {
      const actor = w.metaWindow.get_compositor_private?.();
      if (actor && !actor.is_destroyed?.()) {
        const [, , gw, gh] = w.geometry;
        const [actorW, actorH] = actor.get_size?.() ?? [actor.width, actor.height];
        const srcW = actorW > 0 ? actorW : gw;
        const srcH = actorH > 0 ? actorH : gh;
        if (srcW > 0 && srcH > 0) {
          const maxW = Math.max(200, this._width - 44);
          const maxH = 220;
          const scale = Math.min(maxW / srcW, maxH / srcH, 1.0);
          const drawW = Math.max(1, Math.round(srcW * scale));
          const drawH = Math.max(1, Math.round(srcH * scale));

          const previewBox = new St.Bin({
            style_class: 'muta-preview-box',
            x_expand: true,
            x_align: Clutter.ActorAlign.CENTER,
            y_align: Clutter.ActorAlign.CENTER,
          });
          const clone = new Clutter.Clone({
            source: actor,
            x_expand: false,
            y_expand: false,
          });
          clone.set_size(drawW, drawH);
          previewBox.set_child(clone);
          card.add_child(previewBox);
        }
      }
    }

    const controls = new St.BoxLayout({ style_class: 'muta-tabs' });
    const owners: Array<[AiOwner, string]> = [
      ['OWNER_USER', 'User'],
      ['OWNER_AI', 'AI'],
      ['OWNER_SHARED', 'Shared'],
    ];
    for (const [ownerVal, lbl] of owners) {
      const b = new St.Button({
        label: lbl,
        style_class: w.owner === ownerVal ? 'muta-btn muta-btn-active' : 'muta-btn',
      });
      b.connect('clicked', () => this._compositor.setWindowOwner(w.id, ownerVal));
      controls.add_child(b);
    }

    if (w.metaWindow) {
      const minBtn = new St.Button({
        label: isMin ? 'Restore' : 'Min',
        style_class: isMin ? 'muta-btn muta-btn-active' : 'muta-btn',
      });
      minBtn.connect('clicked', () => {
        if (w.metaWindow.minimized) {
          w.metaWindow.unminimize();
        } else {
          w.metaWindow.minimize();
        }
      });
      controls.add_child(minBtn);
    }

    if (w.owner === 'OWNER_USER') {
      const rBtn = new St.Button({
        label: w.readable ? 'Readable: ON' : 'Readable: OFF',
        style_class: w.readable ? 'muta-btn muta-btn-active' : 'muta-btn',
      });
      rBtn.connect('clicked', () => this._compositor.setWindowReadable(w.id, !w.readable));
      controls.add_child(rBtn);
    } else if (w.owner === 'OWNER_SHARED' && w.paused) {
      const resumeBtn = new St.Button({ label: 'Resume AI', style_class: 'muta-btn muta-btn-active' });
      resumeBtn.connect('clicked', () => this._compositor.resumeSharedWindow(w.id));
      controls.add_child(resumeBtn);
    }

    card.add_child(controls);
    return card;
  }

  private _renderPolicyTab(): void {
    this._bodyBox.add_child(
      new St.Label({ text: 'Flexible Permission Policy (~/.config/muta/policy.toml)', style_class: 'muta-section-title' })
    );

    if (!this._policy) {
      const retry = new St.Button({ label: 'Connect to muta-daemon', style_class: 'muta-btn' });
      retry.connect('clicked', () => this._refreshPolicy());
      this._bodyBox.add_child(new St.Label({ text: 'muta-daemon is not running yet.' }));
      this._bodyBox.add_child(retry);
      return;
    }

    const pol = this._policy;
    const cycleDecision = (cur: Decision): Decision =>
      cur === 'allow' ? 'ask' : cur === 'ask' ? 'deny' : 'allow';

    const makeToggleRow = (label: string, value: Decision, apply: (next: Decision) => void) => {
      const row = new St.BoxLayout({ style_class: 'muta-card' });
      row.add_child(new St.Label({ text: label, x_expand: true }));
      const btn = new St.Button({ label: value.toUpperCase(), style_class: 'muta-btn muta-btn-active' });
      btn.connect('clicked', () => {
        const next = cycleDecision(value);
        apply(next);
      });
      row.add_child(btn);
      this._bodyBox.add_child(row);
    };

    makeToggleRow('Console Network', pol.console.network, (next) => {
      const u: PolicyConfig = JSON.parse(JSON.stringify(pol));
      u.console.network = next;
      this._daemon.updatePolicy(u).catch((e) => logError(e));
    });
    makeToggleRow('Console Commands (default)', pol.console.default_command, (next) => {
      const u: PolicyConfig = JSON.parse(JSON.stringify(pol));
      u.console.default_command = next;
      this._daemon.updatePolicy(u).catch((e) => logError(e));
    });
    makeToggleRow('GUI Input (default)', pol.gui.default_input, (next) => {
      const u: PolicyConfig = JSON.parse(JSON.stringify(pol));
      u.gui.default_input = next;
      this._daemon.updatePolicy(u).catch((e) => logError(e));
    });
    makeToggleRow('Clipboard Write', pol.gui.clipboard_write, (next) => {
      const u: PolicyConfig = JSON.parse(JSON.stringify(pol));
      u.gui.clipboard_write = next;
      this._daemon.updatePolicy(u).catch((e) => logError(e));
    });
    makeToggleRow('Sensitive Shortcuts', pol.gui.sensitive_shortcut_decision, (next) => {
      const u: PolicyConfig = JSON.parse(JSON.stringify(pol));
      u.gui.sensitive_shortcut_decision = next;
      this._daemon.updatePolicy(u).catch((e) => logError(e));
    });

    // Allowed Directories editor
    this._bodyBox.add_child(
      new St.Label({ text: 'Allowed Directories (bwrap)', style_class: 'muta-section-title' })
    );

    const addRow = new St.BoxLayout({ style_class: 'muta-tabs' });
    const dirEntry = new St.Entry({
      hint_text: '/path/to/dir',
      style_class: 'muta-entry',
      x_expand: true,
    });
    const addBtn = new St.Button({ label: '+ RW', style_class: 'muta-btn muta-btn-active' });
    addBtn.connect('clicked', () => {
      const p = dirEntry.get_text().trim();
      if (!p) return;
      const u: PolicyConfig = JSON.parse(JSON.stringify(pol));
      u.directories.push({ path: p, mode: 'rw' });
      this._daemon.updatePolicy(u).catch((e) => logError(e));
    });
    addRow.add_child(dirEntry);
    addRow.add_child(addBtn);
    this._bodyBox.add_child(addRow);

    for (let i = 0; i < pol.directories.length; i++) {
      const d = pol.directories[i];
      const row = new St.BoxLayout({ style_class: 'muta-card' });
      row.add_child(new St.Label({ text: d.path, x_expand: true }));
      const modeBtn = new St.Button({ label: d.mode.toUpperCase(), style_class: 'muta-btn' });
      modeBtn.connect('clicked', () => {
        const order: DirMode[] = ['rw', 'ro', 'deny'];
        const u: PolicyConfig = JSON.parse(JSON.stringify(pol));
        u.directories[i].mode = order[(order.indexOf(d.mode) + 1) % order.length];
        this._daemon.updatePolicy(u).catch((e) => logError(e));
      });
      const rmBtn = new St.Button({ label: '×', style_class: 'muta-btn' });
      rmBtn.connect('clicked', () => {
        const u: PolicyConfig = JSON.parse(JSON.stringify(pol));
        u.directories.splice(i, 1);
        this._daemon.updatePolicy(u).catch((e) => logError(e));
      });
      row.add_child(modeBtn);
      row.add_child(rmBtn);
      this._bodyBox.add_child(row);
    }
  }

  private _renderConsoleTab(): void {
    const header = new St.BoxLayout({ style_class: 'muta-tabs' });
    header.add_child(
      new St.Label({ text: 'Dedicated bwrap Console', style_class: 'muta-section-title', x_expand: true })
    );
    const openTermBtn = new St.Button({ label: '端末で開く (ptyxis)', style_class: 'muta-btn muta-btn-active' });
    openTermBtn.connect('clicked', () => {
      this._daemon.consoleOpenExternalTerminal('default').catch((e) => {
        this._consoleLog += `\n[error] ${e}\n`;
        this.render();
      });
    });
    header.add_child(openTermBtn);
    this._bodyBox.add_child(header);

    const logLabel = new St.Label({
      text: this._consoleLog || '(Ready. Run a command below or open in ptyxis.)',
      style_class: 'muta-console-log',
      x_expand: true,
    });
    logLabel.clutter_text.line_wrap = true;
    this._bodyBox.add_child(logLabel);

    const inputRow = new St.BoxLayout({ style_class: 'muta-tabs' });
    const entry = new St.Entry({
      hint_text: 'Enter shell command...',
      style_class: 'muta-entry',
      x_expand: true,
    });
    const runCmd = () => {
      const cmd = entry.get_text().trim();
      if (!cmd) return;
      entry.set_text('');
      this._consoleLog += `$ ${cmd}\n`;
      this.render();
      this._daemon
        .consoleExec('default', cmd)
        .then((res) => {
          if (res.stdout) this._consoleLog += `${res.stdout}\n`;
          if (res.stderr) this._consoleLog += `[stderr] ${res.stderr}\n`;
          this._consoleLog += `[exit=${res.exitCode} cwd=${res.cwd}]\n`;
          this.render();
        })
        .catch((err) => {
          this._consoleLog += `[error] ${err}\n`;
          this.render();
        });
    };
    entry.clutter_text.connect('activate', runCmd);
    const runBtn = new St.Button({ label: 'Run', style_class: 'muta-btn muta-btn-active' });
    runBtn.connect('clicked', runCmd);

    inputRow.add_child(entry);
    inputRow.add_child(runBtn);
    this._bodyBox.add_child(inputRow);
  }

  private _renderChatTab(): void {
    const header = new St.BoxLayout({ style_class: 'muta-tabs' });
    header.add_child(
      new St.Label({ text: 'Muta AI Chat', style_class: 'muta-section-title', x_expand: true })
    );
    const driverBtn = new St.Button({
      label: `Driver: ${this._activeDriver}`,
      style_class: this._activeDriver === 'agy' ? 'muta-btn muta-btn-active' : 'muta-btn',
    });
    driverBtn.connect('clicked', () => {
      const idx = this._availableDrivers.indexOf(this._activeDriver);
      const next = this._availableDrivers[(idx + 1) % this._availableDrivers.length] || 'mock';
      this._daemon
        .setAgentDriver(next)
        .then(() => {
          this._activeDriver = next;
          this.render();
        })
        .catch((e) => logError(e, 'Muta: switch agent driver failed'));
    });
    header.add_child(driverBtn);

    const clearBtn = new St.Button({ label: 'Clear', style_class: 'muta-btn' });
    clearBtn.connect('clicked', () => {
      this._chatLog = [];
      this._daemon.resetChatSession().catch(() => {});
      this.render();
    });
    header.add_child(clearBtn);
    this._bodyBox.add_child(header);

    const visibleWinCount = this._compositor
      .getManagedWindows()
      .filter((w) => w.owner !== 'OWNER_USER' || w.readable).length;
    if (this._chatContextLabel) {
      this._chatContextLabel.text = `Context: ${visibleWinCount} window(s) visible to AI`;
    }

    if (this._chatLog.length === 0) {
      const empty = new St.Label({
        text: 'Send a message below to instruct the Muta AI agent.',
        style_class: 'muta-chat-empty',
        x_expand: true,
      });
      empty.clutter_text.line_wrap = true;
      this._bodyBox.add_child(empty);
      return;
    }

    for (const msg of this._chatLog) {
      const isUser = msg.role === 'user';
      const isSystem = msg.role === 'system';

      const row = new St.Bin({
        style_class: 'muta-chat-row',
        x_expand: true,
        x_align: isUser
          ? Clutter.ActorAlign.END
          : isSystem
            ? Clutter.ActorAlign.CENTER
            : Clutter.ActorAlign.START,
      });

      const bubble = new St.BoxLayout({
        vertical: true,
        style_class: isUser
          ? 'muta-chat-bubble-user'
          : isSystem
            ? 'muta-chat-bubble-sys'
            : 'muta-chat-bubble-ai',
      });

      if (!isSystem) {
        const metaRow = new St.BoxLayout({ x_expand: true });
        metaRow.add_child(
          new St.Label({
            text: isUser ? 'You' : 'Muta AI',
            style_class: 'muta-chat-meta',
            x_expand: true,
          })
        );
        if (msg.timestamp) {
          metaRow.add_child(new St.Label({ text: msg.timestamp, style_class: 'muta-chat-time' }));
        }
        bubble.add_child(metaRow);
      }

      if (isUser || isSystem) {
        const body = new St.Label({ text: msg.text, style_class: 'muta-chat-text' });
        body.clutter_text.line_wrap = true;
        body.clutter_text.ellipsize = 0;
        bubble.add_child(body);
      } else {
        bubble.add_child(renderMarkdownWidget(msg.text));
      }

      row.set_child(bubble);
      this._bodyBox.add_child(row);
    }

    this._scrollBodyToBottom();
  }

  private _refreshPolicy(): void {
    this._daemon
      .getPolicy()
      .then((pol) => this.setPolicy(pol))
      .catch(() => {
        this._policy = null;
        this._updateHeaderLabels();
      });
    this._daemon
      .getAgentDriver()
      .then(({ active, available }) => {
        this._activeDriver = active;
        if (available.length > 0) this._availableDrivers = available;
        if (this._activeTab === 'chat') this.render();
      })
      .catch(() => {});
  }
}
