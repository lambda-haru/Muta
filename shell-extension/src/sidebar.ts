import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

import type { CompositorDbusService } from './compositorDbus.js';
import type { DaemonClient } from './daemonClient.js';
import { classifyHighPrivilege, HandoverManager } from './handover.js';
import { renderMarkdownWidget } from './markdown.js';
import type {
  AiOwner,
  ApprovalRequest,
  ChatMessage,
  Decision,
  DirMode,
  HandoverMode,
  InheritMode,
  PolicyConfig,
  PolicyProfile,
  SandboxDirMode,
  WindowInfo,
} from './types.js';

type PendingHandoverPrompt =
  | {
      type: 'handover';
      window: WindowInfo;
      kind: 'nautilus' | 'terminal' | 'other';
      targetOwner: AiOwner;
      detectedPath: string;
      confident: boolean;
      errorMsg?: string;
    }
  | {
      type: 'reclaim_busy';
      window: WindowInfo;
      processes: string[];
    };

type SidebarTab = 'windows' | 'policy' | 'console' | 'chat';

export class MutaSidebar {
  private _settings: any;
  private _compositor: CompositorDbusService;
  private _daemon: DaemonClient;
  private _handover: HandoverManager;
  private _pendingHandover: PendingHandoverPrompt | null = null;

  private _root: any = null;
  private _edgeTrigger: any = null;
  private _modeBtn: any = null;
  private _pinBtn: any = null;
  private _scopeBtn: any = null;
  private _profileBtn: any = null;
  private _bodyScroll: any = null;
  private _bodyBox: any = null;
  private _chatTopBar: any = null;
  private _chatHistBtn: any = null;
  private _chatTopTitle: any = null;
  private _footerBox: any = null;
  private _chatComposerCard: any = null;
  private _chatInputRow: any = null;
  private _chatEntry: any = null;
  private _consoleFooter: any = null;
  private _consoleEntry: any = null;
  private _chatContextBox: any = null;
  private _chatPickerBox: any = null;
  private _chatModelBtn: any = null;
  private _chatEffortBtn: any = null;
  private _chatSendBtn: any = null;
  private _approvalBox: any = null;
  private _tabButtons = new Map<SidebarTab, any>();

  private _activeTab: SidebarTab = 'windows';
  private _pushMode = false;
  private _pinned = false;
  private _visible = true;
  private _width = 380;

  private _policy: PolicyConfig | null = null;
  private _activeDriver = 'agy';
  private _availableDrivers: string[] = ['agy', 'codex', 'claude', 'gemini-api', 'mock'];
  private _activeModel = '';
  private _availableModels: Array<{ id: string; label: string; base?: string; effort?: string }> = [
    { id: '', label: 'Auto (Default)', base: 'Auto (Default)', effort: '' },
  ];
  private _driverInfos: Array<{ name: string; label: string; available: boolean; hint: string; model: string }> = [];
  private _pickerOpen = false;
  private _modelsLoading = false;
  private _isThinking = false;
  private _thinkingText = 'Thinking';
  private _thinkingDotCount = 1;
  private _thinkingTimerId = 0;
  private _thinkingLabel: any = null;
  private _approvals: ApprovalRequest[] = [];
  private _chatLog: ChatMessage[] = [];
  private _activeThreadId = '';
  private _activeThreadTitle = '新しいチャット';
  private _chatThreads: Array<{
    id: string;
    title: string;
    updated_at: number;
    updated_label: string;
    driver: string;
    model: string;
    has_backend_session: boolean;
    message_count: number;
    preview: string;
  }> = [];
  private _historyOpen = false;
  private _consoleLog = '';
  private _monitorsChangedId = 0;
  private _stageCaptureId = 0;
  private _keyFocusId = 0;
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
    this._handover = new HandoverManager(compositor, daemon, () => this.render());
  }

  handleWindowMapped(metaWindow: any): void {
    this._handover.handleWindowMapped(metaWindow, this._policy);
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

    this._buildChatTopBar();

    this._bodyScroll = new St.ScrollView({
      x_expand: true,
      y_expand: true,
      overlay_scrollbars: true,
    });
    this._bodyBox = new St.BoxLayout({ vertical: true, style_class: 'muta-section' });
    this._bodyScroll.set_child(this._bodyBox);
    this._root.add_child(this._bodyScroll);

    this._buildChatFooter();
    this._buildConsoleFooter();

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

    // Click inside sidebar outside text inputs -> blur focused entry;
    // Click outside unpinned Overlay sidebar -> immediately retract it
    this._stageCaptureId = global.stage.connect('captured-event', (_stage: any, event: any) => {
      if (!this._visible || !this._root) {
        return Clutter.EVENT_PROPAGATE;
      }
      if (event.type() !== Clutter.EventType.BUTTON_PRESS) {
        return Clutter.EVENT_PROPAGATE;
      }
      const [ex, ey] = event.get_coords();
      if (this._isPointInsideActor(this._root, ex, ey)) {
        if (this._hasFocusedTextInput()) {
          let cur: any = event.get_source?.() ?? null;
          let insideInput = false;
          while (cur && cur !== this._root) {
            if (
              cur instanceof St.Entry ||
              cur instanceof Clutter.Text ||
              cur === this._chatInputRow
            ) {
              insideInput = true;
              break;
            }
            cur = cur.get_parent?.() ?? null;
          }
          if (!insideInput) {
            global.stage.set_key_focus(null);
          }
        }
        return Clutter.EVENT_PROPAGATE;
      }
      if (this._pushMode || this._pinned) {
        return Clutter.EVENT_PROPAGATE;
      }
      // Let top-bar Muta button and panel (e.g. IME switcher) handle clicks without closing
      if (this._indicatorActor && this._isPointInsideActor(this._indicatorActor, ex, ey)) {
        return Clutter.EVENT_PROPAGATE;
      }
      if (Main.panel && this._isPointInsideActor(Main.panel, ex, ey)) {
        return Clutter.EVENT_PROPAGATE;
      }
      // Do not dismiss Overlay when clicking an IBus/IME candidate popup while typing in sidebar
      if (this._hasFocusedTextInput()) {
        let cur: any = event.get_source?.() ?? null;
        while (cur) {
          const cls = typeof cur.get_style_class_name === 'function' ? (cur.get_style_class_name() || '') : '';
          if (cls.includes('candidate-popup') || cls.includes('popup-menu')) {
            return Clutter.EVENT_PROPAGATE;
          }
          cur = cur.get_parent?.() ?? null;
        }
      }
      this.hideOverlay();
      return Clutter.EVENT_PROPAGATE;
    });

    // When a click on an outside Wayland window clears stage key focus (which Mutter handles
    // before stage captured-event), immediately retract an unpinned Overlay sidebar if pointer is outside.
    this._keyFocusId = global.stage.connect('notify::key-focus', () => {
      if (
        !this._visible ||
        this._pushMode ||
        this._pinned ||
        !this._root ||
        this._hasFocusedTextInput() ||
        this._approvals.length > 0 ||
        this._pendingHandover !== null
      ) {
        return;
      }
      const [px, py] = global.get_pointer();
      if (
        !this._isPointInsideActor(this._root, px, py) &&
        !(Main.panel && this._isPointInsideActor(Main.panel, px, py))
      ) {
        this.hideOverlay();
      }
    });

    // Focusing another application window also dismisses an unpinned Overlay sidebar
    this._focusWindowId = global.display.connect('notify::focus-window', () => {
      if (!this._visible || this._pushMode || this._pinned || this._approvals.length > 0 || this._pendingHandover !== null) {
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
    this._stopThinkingTimer();
    this._handover.destroy();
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
    if (this._keyFocusId) {
      global.stage.disconnect(this._keyFocusId);
      this._keyFocusId = 0;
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
    if (this._hasFocusedTextInput()) {
      global.stage.set_key_focus(null);
    }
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
      if (
        this._isPointInsideActor(this._root, px, py) ||
        this._hasFocusedTextInput() ||
        this._approvals.length > 0 ||
        this._pendingHandover !== null
      ) {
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

  private _stopThinkingTimer(): void {
    if (this._thinkingTimerId) {
      GLib.source_remove(this._thinkingTimerId);
      this._thinkingTimerId = 0;
    }
    this._thinkingLabel = null;
  }

  private _startThinking(labelText: string): void {
    this._stopThinkingTimer();
    this._isThinking = true;
    this._thinkingText = labelText.replace(/\.+$/, '').trim() || 'Thinking';
    this._thinkingDotCount = 1;
    this._updateChatComposerControls();
    if (this._activeTab === 'chat') {
      this.render();
    }
    this._thinkingTimerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 420, () => {
      if (!this._isThinking) {
        this._thinkingTimerId = 0;
        return GLib.SOURCE_REMOVE;
      }
      this._thinkingDotCount = (this._thinkingDotCount % 3) + 1;
      try {
        if (this._thinkingLabel && !this._thinkingLabel.is_destroyed?.()) {
          this._thinkingLabel.text = `${this._thinkingText}${'.'.repeat(this._thinkingDotCount)}`;
        }
      } catch {
        // Actor replaced during render
      }
      return GLib.SOURCE_CONTINUE;
    });
  }

  private _stopThinking(): void {
    this._isThinking = false;
    this._stopThinkingTimer();
    this._updateChatComposerControls();
  }

  appendChatMessage(role: string, text: string, meta: Record<string, string> = {}): void {
    const incomingThread = meta.thread_id || '';
    if (incomingThread && this._activeThreadId && incomingThread !== this._activeThreadId) {
      if (role !== 'user' && meta.status !== 'running') {
        this._refreshChatThreads();
      }
      return;
    }
    if (incomingThread && !this._activeThreadId) {
      this._activeThreadId = incomingThread;
    }

    if (role === 'system' && meta.status === 'running') {
      this._startThinking(text);
      return;
    }
    if (role !== 'user') {
      this._stopThinking();
    }
    const now = new Date();
    const hh = String(now.getHours()).padStart(2, '0');
    const mm = String(now.getMinutes()).padStart(2, '0');
    this._chatLog.push({ role, text, meta, timestamp: `${hh}:${mm}` });
    if (this._chatLog.length > 200) {
      this._chatLog.shift();
    }
    if (this._activeTab === 'chat' && !this._historyOpen) {
      this.render();
    }
  }

  private _applyLoadedThread(thread: {
    id: string;
    title: string;
    messages: Array<{ role: string; text: string; timestamp?: string; meta?: Record<string, string> }>;
  }): void {
    this._activeThreadId = thread.id || '';
    this._activeThreadTitle = thread.title || '新しいチャット';
    this._chatLog = (thread.messages || []).map((m) => ({
      role: m.role,
      text: m.text,
      timestamp: m.timestamp || '',
      meta: m.meta || {},
    }));
    if (this._activeTab === 'chat') {
      this.render();
    }
  }

  private _loadActiveChatThread(): void {
    this._daemon
      .getChatThread('')
      .then((t) => this._applyLoadedThread(t))
      .catch(() => {});
  }

  private _refreshChatThreads(): void {
    this._daemon
      .listChatThreads()
      .then((res) => {
        if (res.active_id) this._activeThreadId = res.active_id;
        this._chatThreads = Array.isArray(res.threads) ? res.threads : [];
        if (this._activeTab === 'chat' && this._historyOpen) {
          this.render();
        }
      })
      .catch(() => {});
  }

  private _startNewChatThread(): void {
    this._stopThinking();
    this._historyOpen = false;
    this._pickerOpen = false;
    this._daemon
      .createChatThread()
      .then((t) => {
        this._applyLoadedThread(t);
        this._refreshChatThreads();
      })
      .catch(() => {
        this._chatLog = [];
        this._activeThreadTitle = '新しいチャット';
        this.render();
      });
  }

  render(): void {
    if (!this._bodyBox) return;
    this._bodyBox.destroy_all_children();
    this._updateHeaderLabels();

    if (this._chatTopBar) {
      this._chatTopBar.visible = this._activeTab === 'chat';
    }
    if (this._footerBox) {
      this._footerBox.visible = this._activeTab === 'chat' && !this._historyOpen;
    }
    if (this._consoleFooter) {
      this._consoleFooter.visible = this._activeTab === 'console';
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

  private _sendChatPrompt(rawText: string): void {
    const text = rawText.trim();
    if (!text) return;
    if (this._chatEntry) {
      this._chatEntry.set_text('');
    }
    this._pickerOpen = false;
    this._historyOpen = false;
    this._renderModelPicker();
    if (this._activeThreadTitle === '新しいチャット') {
      const oneLine = text.replace(/\s+/g, ' ');
      this._activeThreadTitle = oneLine.length <= 42 ? oneLine : `${oneLine.slice(0, 41)}…`;
    }
    this.appendChatMessage('user', text);
    const aiIds = this._compositor
      .getManagedWindows()
      .filter((w) => w.owner !== 'OWNER_USER' || w.readable)
      .map((w) => w.id);
    this._daemon.submitChat(text, aiIds).catch((err) => {
      this._stopThinking();
      this.appendChatMessage('system', `Failed to send: ${err}`, { status: 'error' });
    });
  }

  private _groupModels(): Array<{
    base: string;
    variants: Array<{ id: string; label: string; effort: string }>;
  }> {
    const groups: Array<{ base: string; variants: Array<{ id: string; label: string; effort: string }> }> = [];
    const byBase = new Map<string, Array<{ id: string; label: string; effort: string }>>();
    for (const m of this._availableModels) {
      const base = (m.base || m.label).trim();
      const effort = (m.effort || '').trim();
      let list = byBase.get(base);
      if (!list) {
        list = [];
        byBase.set(base, list);
        groups.push({ base, variants: list });
      }
      list.push({ id: m.id, label: m.label, effort });
    }
    return groups;
  }

  private _activeModelEntry(): { id: string; label: string; base: string; effort: string } {
    const found = this._availableModels.find((m) => m.id === this._activeModel);
    if (found) {
      return {
        id: found.id,
        label: found.label,
        base: found.base || found.label,
        effort: found.effort || '',
      };
    }
    const fallbackName = this._activeModel || 'Auto';
    return { id: this._activeModel, label: fallbackName, base: fallbackName, effort: '' };
  }

  private _activeEffortVariants(): Array<{ id: string; label: string; effort: string }> {
    const cur = this._activeModelEntry();
    const grp = this._groupModels().find((g) => g.base === cur.base);
    if (!grp) return [];
    const withEffort = grp.variants.filter((v) => v.effort.length > 0);
    return withEffort.length > 1 ? withEffort : [];
  }

  private _selectModelId(modelId: string, closePicker = false): void {
    this._daemon
      .setAgentModel(modelId)
      .then(() => {
        this._activeModel = modelId;
        if (closePicker) this._pickerOpen = false;
        this._updateChatComposerControls();
        this._renderModelPicker();
      })
      .catch((e) => logError(e, 'Muta: setAgentModel failed'));
  }

  private _currentModelLabel(): string {
    const cur = this._activeModelEntry();
    const baseName = cur.base === 'Auto (Default)' ? `Auto · ${this._activeDriver}` : cur.base;
    const shortModel = baseName.length > 18 ? `${baseName.slice(0, 17)}…` : baseName;
    return `✦ ${shortModel} ${this._pickerOpen ? '▴' : '▾'}`;
  }

  private _updateChatComposerControls(): void {
    if (this._chatModelBtn && !this._chatModelBtn.is_destroyed?.()) {
      this._chatModelBtn.label = this._currentModelLabel();
    }
    if (this._chatEffortBtn && !this._chatEffortBtn.is_destroyed?.()) {
      const variants = this._activeEffortVariants();
      const cur = this._activeModelEntry();
      if (variants.length > 1 && cur.effort) {
        this._chatEffortBtn.visible = true;
        this._chatEffortBtn.label = `⚡ ${cur.effort}`;
      } else {
        this._chatEffortBtn.visible = false;
      }
    }
    if (this._chatSendBtn && !this._chatSendBtn.is_destroyed?.()) {
      this._chatSendBtn.label = this._isThinking ? '■' : '↑';
      this._chatSendBtn.style_class = this._isThinking
        ? 'muta-chat-send muta-chat-send-stop'
        : 'muta-chat-send';
    }
  }

  private _renderChatContextChips(): void {
    if (!this._chatContextBox || this._chatContextBox.is_destroyed?.()) return;
    this._chatContextBox.destroy_all_children();

    const visibleWins = this._compositor
      .getManagedWindows()
      .filter((w) => w.owner !== 'OWNER_USER' || w.readable);

    if (visibleWins.length === 0) {
      this._chatContextBox.add_child(
        new St.Label({
          text: 'AI ウィンドウ未割当（Windows タブで AI / Shared を選択）',
          style_class: 'muta-chat-context-muted',
        })
      );
      return;
    }

    const shown = visibleWins.slice(0, 3);
    for (const w of shown) {
      const dotCls =
        w.owner === 'OWNER_AI'
          ? 'muta-chip-dot-ai'
          : w.owner === 'OWNER_SHARED'
            ? 'muta-chip-dot-shared'
            : 'muta-chip-dot-read';
      const chip = new St.BoxLayout({ style_class: 'muta-context-chip' });
      chip.add_child(new St.Label({ text: '●', style_class: dotCls }));
      const shortTitle = w.title.length > 16 ? `${w.title.slice(0, 15)}…` : w.title;
      chip.add_child(new St.Label({ text: shortTitle, style_class: 'muta-context-chip-label' }));
      this._chatContextBox.add_child(chip);
    }
    if (visibleWins.length > shown.length) {
      this._chatContextBox.add_child(
        new St.Label({
          text: `+${visibleWins.length - shown.length}`,
          style_class: 'muta-chat-context-muted',
        })
      );
    }
  }

  private _loadAgentModels(refresh = false): void {
    this._modelsLoading = true;
    this._renderModelPicker();
    this._daemon
      .listAgentModels(refresh)
      .then((info) => {
        this._activeDriver = info.driver || this._activeDriver;
        this._activeModel = info.current_model ?? '';
        if (Array.isArray(info.models) && info.models.length > 0) {
          this._availableModels = info.models;
        }
        if (Array.isArray(info.drivers) && info.drivers.length > 0) {
          this._driverInfos = info.drivers;
          this._availableDrivers = info.drivers.map((d) => d.name);
        }
      })
      .catch(() => {})
      .finally(() => {
        this._modelsLoading = false;
        this._updateChatComposerControls();
        this._renderModelPicker();
      });
  }

  private _renderModelPicker(): void {
    if (!this._chatPickerBox || this._chatPickerBox.is_destroyed?.()) return;
    this._chatPickerBox.visible = this._pickerOpen;
    this._chatPickerBox.destroy_all_children();
    if (!this._pickerOpen) return;

    // 1. Header + Refresh
    const top = new St.BoxLayout({ style_class: 'muta-picker-header', x_expand: true });
    top.add_child(new St.Label({ text: 'System & Model', style_class: 'muta-picker-title', x_expand: true }));
    const refreshBtn = new St.Button({
      label: this._modelsLoading ? '…' : '↻',
      style_class: 'muta-picker-icon-btn',
    });
    refreshBtn.connect('clicked', () => this._loadAgentModels(true));
    const closeBtn = new St.Button({ label: '×', style_class: 'muta-picker-icon-btn' });
    closeBtn.connect('clicked', () => {
      this._pickerOpen = false;
      this._updateChatComposerControls();
      this._renderModelPicker();
    });
    top.add_child(refreshBtn);
    top.add_child(closeBtn);
    this._chatPickerBox.add_child(top);

    // 2. Backend/System selector row (2 compact rows so all 6 drivers fit cleanly)
    const drivers =
      this._driverInfos.length > 0
        ? this._driverInfos
        : this._availableDrivers.map((name) => ({
            name,
            label: name,
            available: name === 'agy' || name === 'mock',
            hint: '',
            model: '',
          }));

    const drvGrid = new St.BoxLayout({ vertical: true, style_class: 'muta-picker-drivers', x_expand: true });
    for (let i = 0; i < drivers.length; i += 3) {
      const row = new St.BoxLayout({ style_class: 'muta-tabs', x_expand: true });
      for (const drv of drivers.slice(i, i + 3)) {
        const isActive = drv.name === this._activeDriver;
        const dot = drv.available ? '● ' : '○ ';
        const btn = new St.Button({
          label: `${dot}${drv.name}`,
          style_class: isActive
            ? 'muta-picker-drv muta-picker-drv-active'
            : drv.available
              ? 'muta-picker-drv'
              : 'muta-picker-drv muta-picker-drv-unavail',
          x_expand: true,
        });
        btn.connect('clicked', () => {
          this._daemon
            .setAgentDriver(drv.name)
            .then(() => {
              this._activeDriver = drv.name;
              this._loadAgentModels(false);
            })
            .catch((e) => logError(e, 'Muta: setAgentDriver failed'));
        });
        row.add_child(btn);
      }
      drvGrid.add_child(row);
    }
    this._chatPickerBox.add_child(drvGrid);

    const activeDrvInfo = drivers.find((d) => d.name === this._activeDriver);
    if (activeDrvInfo && !activeDrvInfo.available && activeDrvInfo.hint) {
      const hintLbl = new St.Label({
        text: activeDrvInfo.hint,
        style_class: 'muta-picker-hint',
        x_expand: true,
      });
      hintLbl.clutter_text.line_wrap = true;
      hintLbl.clutter_text.line_wrap_mode = 2;
      hintLbl.clutter_text.ellipsize = 0;
      this._chatPickerBox.add_child(hintLbl);
    }

    // 3. Base Model List (grouped, separated from Thinking Level)
    const groups = this._groupModels();
    const activeEntry = this._activeModelEntry();

    const scroll = new St.ScrollView({
      style_class: 'muta-picker-scroll',
      x_expand: true,
      overlay_scrollbars: true,
    });
    const listBox = new St.BoxLayout({ vertical: true, style_class: 'muta-picker-list', x_expand: true });
    for (const grp of groups) {
      const selected = grp.base === activeEntry.base;
      const itemBtn = new St.Button({
        style_class: selected ? 'muta-picker-item muta-picker-item-active' : 'muta-picker-item',
        x_expand: true,
      });
      const itemRow = new St.BoxLayout({ x_expand: true });
      itemRow.add_child(
        new St.Label({
          text: grp.base,
          style_class: 'muta-picker-item-label',
          x_expand: true,
        })
      );
      if (selected) {
        itemRow.add_child(new St.Label({ text: '✓', style_class: 'muta-picker-check' }));
      }
      itemBtn.set_child(itemRow);
      itemBtn.connect('clicked', () => {
        // Preserve current thinking level if supported by the newly selected base model
        const matchSameEffort = activeEntry.effort
          ? grp.variants.find((v) => v.effort.toLowerCase() === activeEntry.effort.toLowerCase())
          : undefined;
        const preferred =
          matchSameEffort ||
          grp.variants.find((v) => v.effort === 'High') ||
          grp.variants.find((v) => v.effort === 'Medium') ||
          grp.variants[0];
        if (preferred) {
          const hasMultipleEfforts = grp.variants.filter((v) => v.effort.length > 0).length > 1;
          // Keep picker open if user may also want to adjust thinking level; close if single-variant
          this._selectModelId(preferred.id, !hasMultipleEfforts);
        }
      });
      listBox.add_child(itemBtn);
    }
    scroll.set_child(listBox);
    this._chatPickerBox.add_child(scroll);

    // 4. Dedicated Thinking Level segmented selector for the active base model
    const effortVariants = this._activeEffortVariants();
    if (effortVariants.length > 1) {
      const effSection = new St.BoxLayout({
        vertical: true,
        style_class: 'muta-picker-effort-box',
        x_expand: true,
      });
      effSection.add_child(
        new St.Label({ text: 'Thinking Level', style_class: 'muta-picker-sublabel' })
      );
      const effRow = new St.BoxLayout({ style_class: 'muta-tabs', x_expand: true });
      for (const v of effortVariants) {
        const isEffActive = v.id === this._activeModel;
        const eBtn = new St.Button({
          label: v.effort,
          style_class: isEffActive
            ? 'muta-effort-seg muta-effort-seg-active'
            : 'muta-effort-seg',
          x_expand: true,
        });
        eBtn.connect('clicked', () => this._selectModelId(v.id, false));
        effRow.add_child(eBtn);
      }
      effSection.add_child(effRow);
      this._chatPickerBox.add_child(effSection);
    }
  }

  private _buildChatFooter(): void {
    this._footerBox = new St.BoxLayout({
      vertical: true,
      style_class: 'muta-chat-composer',
      visible: false,
      x_expand: true,
    });

    // Window context chips row
    this._chatContextBox = new St.BoxLayout({
      style_class: 'muta-chat-context-row',
      x_expand: true,
    });
    this._footerBox.add_child(this._chatContextBox);

    // Inline collapsible System & Model picker drawer
    this._chatPickerBox = new St.BoxLayout({
      vertical: true,
      style_class: 'muta-picker-panel',
      visible: false,
      x_expand: true,
    });
    this._footerBox.add_child(this._chatPickerBox);

    // Unified rounded composer card
    const card = new St.BoxLayout({
      vertical: true,
      style_class: 'muta-composer-card',
      x_expand: true,
      reactive: true,
    });
    this._chatComposerCard = card;
    card.connect('button-press-event', (_actor: any, ev: any) => {
      if (ev.get_source?.() === card) {
        this._chatEntry?.clutter_text?.grab_key_focus();
      }
      return Clutter.EVENT_PROPAGATE;
    });

    const inputRow = new St.BoxLayout({
      style_class: 'muta-composer-input-row',
      x_expand: true,
      reactive: true,
    });
    this._chatInputRow = inputRow;
    inputRow.connect('button-press-event', (_actor: any, ev: any) => {
      if (ev.get_source?.() !== this._chatSendBtn) {
        this._chatEntry?.clutter_text?.grab_key_focus();
      }
      return Clutter.EVENT_PROPAGATE;
    });

    this._chatEntry = new St.Entry({
      hint_text: 'Muta AI に指示を送る...',
      style_class: 'muta-chat-entry',
      x_expand: true,
      y_expand: true,
      can_focus: true,
      reactive: true,
    });
    this._chatEntry.connect('button-press-event', () => {
      this._chatEntry.clutter_text.grab_key_focus();
      return Clutter.EVENT_PROPAGATE;
    });
    this._chatEntry.clutter_text.connect('key-focus-in', () => {
      if (this._chatComposerCard && !this._chatComposerCard.is_destroyed?.()) {
        this._chatComposerCard.style_class = 'muta-composer-card muta-composer-card-focused';
      }
    });
    this._chatEntry.clutter_text.connect('key-focus-out', () => {
      if (this._chatComposerCard && !this._chatComposerCard.is_destroyed?.()) {
        this._chatComposerCard.style_class = 'muta-composer-card';
      }
    });
    this._chatEntry.clutter_text.connect('key-press-event', (_actor: any, ev: any) => {
      if (ev.get_key_symbol() === Clutter.KEY_Escape) {
        global.stage.set_key_focus(null);
        return Clutter.EVENT_STOP;
      }
      return Clutter.EVENT_PROPAGATE;
    });

    const onSubmitOrStop = () => {
      if (this._isThinking) {
        this._daemon.stopChat().catch(() => {});
        this._stopThinking();
        return;
      }
      this._sendChatPrompt(this._chatEntry.get_text());
    };

    this._chatEntry.clutter_text.connect('activate', () => {
      if (!this._isThinking) {
        this._sendChatPrompt(this._chatEntry.get_text());
      }
    });
    this._chatSendBtn = new St.Button({
      label: '↑',
      style_class: 'muta-chat-send',
      y_align: Clutter.ActorAlign.CENTER,
    });
    this._chatSendBtn.connect('clicked', onSubmitOrStop);

    inputRow.add_child(this._chatEntry);
    inputRow.add_child(this._chatSendBtn);
    card.add_child(inputRow);

    // Bottom micro-toolbar inside composer: Model selector pill + New Chat
    const bar = new St.BoxLayout({ style_class: 'muta-composer-bar', x_expand: true });
    this._chatModelBtn = new St.Button({
      label: this._currentModelLabel(),
      style_class: 'muta-model-pill',
    });
    this._chatModelBtn.connect('clicked', () => {
      this._pickerOpen = !this._pickerOpen;
      this._updateChatComposerControls();
      if (this._pickerOpen && this._availableModels.length <= 1) {
        this._loadAgentModels(false);
      } else {
        this._renderModelPicker();
      }
    });
    bar.add_child(this._chatModelBtn);

    // Quick Thinking Level cycle pill right next to the model pill
    this._chatEffortBtn = new St.Button({
      label: '⚡ High',
      style_class: 'muta-effort-pill',
      visible: false,
    });
    this._chatEffortBtn.connect('clicked', () => {
      const variants = this._activeEffortVariants();
      if (variants.length <= 1) return;
      const idx = variants.findIndex((v) => v.id === this._activeModel);
      const next = variants[(idx + 1) % variants.length];
      if (next) this._selectModelId(next.id, false);
    });
    bar.add_child(this._chatEffortBtn);
    bar.add_child(new St.Widget({ x_expand: true }));

    card.add_child(bar);
    this._footerBox.add_child(card);
    this._root.add_child(this._footerBox);
  }

  private _buildConsoleFooter(): void {
    this._consoleFooter = new St.BoxLayout({
      style_class: 'muta-chat-composer',
      visible: false,
      x_expand: true,
    });
    const inputRow = new St.BoxLayout({ style_class: 'muta-tabs', x_expand: true });
    this._consoleEntry = new St.Entry({
      hint_text: 'Enter shell command...',
      style_class: 'muta-entry',
      x_expand: true,
      can_focus: true,
      reactive: true,
    });
    this._consoleEntry.connect('button-press-event', () => {
      this._consoleEntry.clutter_text.grab_key_focus();
      return Clutter.EVENT_PROPAGATE;
    });
    this._consoleEntry.clutter_text.connect('key-press-event', (_actor: any, ev: any) => {
      if (ev.get_key_symbol() === Clutter.KEY_Escape) {
        global.stage.set_key_focus(null);
        return Clutter.EVENT_STOP;
      }
      return Clutter.EVENT_PROPAGATE;
    });
    const runCmd = () => {
      const cmd = this._consoleEntry.get_text().trim();
      if (!cmd) return;
      this._consoleEntry.set_text('');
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
    this._consoleEntry.clutter_text.connect('activate', runCmd);
    const runBtn = new St.Button({ label: 'Run', style_class: 'muta-btn muta-btn-active' });
    runBtn.connect('clicked', runCmd);

    inputRow.add_child(this._consoleEntry);
    inputRow.add_child(runBtn);
    this._consoleFooter.add_child(inputRow);
    this._root.add_child(this._consoleFooter);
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

    // Render high-privilege handover / busy reclaim confirmation card if active
    if (this._pendingHandover) {
      this._renderHandoverPromptCard(this._pendingHandover);
    }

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

  private _renderHandoverPromptCard(prompt: PendingHandoverPrompt): void {
    const card = new St.BoxLayout({
      vertical: true,
      style_class: 'muta-card-handover',
      x_expand: true,
    });

    if (prompt.type === 'reclaim_busy') {
      const title = new St.Label({
        text: `⚠ 実行中コマンドあり: ${prompt.window.title}`,
        style_class: 'muta-handover-title',
        x_expand: true,
      });
      const sub = new St.Label({
        text: `隔離端末内で ${prompt.processes.join(', ')} が実行中です。終了して元のウィンドウへ戻しますか？`,
        style_class: 'muta-handover-sub',
        x_expand: true,
      });
      sub.clutter_text.line_wrap = true;
      sub.clutter_text.line_wrap_mode = 2;
      sub.clutter_text.ellipsize = 0;
      card.add_child(title);
      card.add_child(sub);

      const row = new St.BoxLayout({ style_class: 'muta-tabs', x_expand: true });
      const forceBtn = new St.Button({
        label: '終了して元へ戻す',
        style_class: 'muta-btn muta-btn-kill',
        x_expand: true,
      });
      forceBtn.connect('clicked', () => {
        const win = prompt.window;
        this._pendingHandover = null;
        this._renderApprovals();
        this._handover.reclaimSandboxedWindow(win.id, win.metaWindow);
      });
      const cancelBtn = new St.Button({ label: 'キャンセル', style_class: 'muta-btn' });
      cancelBtn.connect('clicked', () => {
        this._pendingHandover = null;
        this._renderApprovals();
      });
      row.add_child(forceBtn);
      row.add_child(cancelBtn);
      card.add_child(row);
      this._approvalBox.add_child(card);
      return;
    }

    const canSandbox = prompt.kind === 'nautilus' || prompt.kind === 'terminal';
    const defMode: SandboxDirMode = this._policy?.windows.sandbox_default_dir_mode ?? 'rw';
    const targetLabel = prompt.targetOwner === 'OWNER_SHARED' ? 'Shared' : 'AI';

    card.add_child(
      new St.Label({
        text: `⚠ 高権限アプリの譲渡 (${targetLabel}): ${prompt.window.title}`,
        style_class: 'muta-handover-title',
        x_expand: true,
      })
    );
    const desc = new St.Label({
      text: canSandbox
        ? 'そのまま渡すとホスト全体へアクセス可能になります。現在のフォルダのみに限定して隔離起動（置き換え）できます。'
        : 'そのまま渡すとホスト全体へアクセス可能になります。続行しますか？',
      style_class: 'muta-handover-sub',
      x_expand: true,
    });
    desc.clutter_text.line_wrap = true;
    desc.clutter_text.line_wrap_mode = 2;
    desc.clutter_text.ellipsize = 0;
    card.add_child(desc);

    let pathEntry: any = null;
    if (canSandbox) {
      pathEntry = new St.Entry({
        text: prompt.detectedPath || '',
        hint_text: '隔離マウントするディレクトリパス (例: /home/...)',
        style_class: 'muta-entry',
        x_expand: true,
        can_focus: true,
      });
      card.add_child(pathEntry);
      if (!prompt.confident) {
        const note = new St.Label({
          text: '現在のディレクトリを自動特定できませんでした。パスを確認・入力してください。',
          style_class: 'muta-handover-warn',
          x_expand: true,
        });
        note.clutter_text.line_wrap = true;
        note.clutter_text.line_wrap_mode = 2;
        note.clutter_text.ellipsize = 0;
        card.add_child(note);
      }
    }

    if (prompt.errorMsg) {
      const errLbl = new St.Label({
        text: prompt.errorMsg,
        style_class: 'muta-handover-err',
        x_expand: true,
      });
      errLbl.clutter_text.line_wrap = true;
      errLbl.clutter_text.line_wrap_mode = 2;
      errLbl.clutter_text.ellipsize = 0;
      card.add_child(errLbl);
    }

    if (canSandbox) {
      const sbxRow = new St.BoxLayout({ style_class: 'muta-tabs', x_expand: true });
      const launchWith = (mode: SandboxDirMode) => {
        const chosenDir = (pathEntry?.get_text() || '').trim();
        if (!chosenDir) {
          this._pendingHandover = { ...prompt, errorMsg: '隔離起動するディレクトリパスを入力してください。' };
          this._renderApprovals();
          return;
        }
        this._handover
          .launchSandboxedSwap(prompt.window, prompt.kind, chosenDir, mode, prompt.targetOwner)
          .then(() => {
            this._pendingHandover = null;
            this._renderApprovals();
            this.render();
          })
          .catch((err) => {
            this._pendingHandover = { ...prompt, detectedPath: chosenDir, errorMsg: `隔離起動失敗: ${err}` };
            this._renderApprovals();
          });
      };

      const rwBtn = new St.Button({
        label: '隔離起動 (RW)',
        style_class: defMode === 'rw' ? 'muta-btn muta-btn-active' : 'muta-btn',
        x_expand: true,
      });
      rwBtn.connect('clicked', () => launchWith('rw'));

      const roBtn = new St.Button({
        label: '隔離起動 (RO)',
        style_class: defMode === 'ro' ? 'muta-btn muta-btn-active' : 'muta-btn',
        x_expand: true,
      });
      roBtn.connect('clicked', () => launchWith('ro'));

      sbxRow.add_child(rwBtn);
      sbxRow.add_child(roBtn);
      card.add_child(sbxRow);
    }

    const directRow = new St.BoxLayout({ style_class: 'muta-tabs', x_expand: true });
    const directBtn = new St.Button({
      label: 'そのまま渡す (⚠ フル権限)',
      style_class: 'muta-btn muta-btn-warn',
      x_expand: true,
    });
    directBtn.connect('clicked', () => {
      const wid = prompt.window.id;
      const tgt = prompt.targetOwner;
      this._pendingHandover = null;
      this._renderApprovals();
      this._compositor.setWindowOwner(wid, tgt);
    });

    const cancelBtn = new St.Button({ label: 'キャンセル', style_class: 'muta-btn' });
    cancelBtn.connect('clicked', () => {
      this._pendingHandover = null;
      this._renderApprovals();
    });
    directRow.add_child(directBtn);
    directRow.add_child(cancelBtn);
    card.add_child(directRow);

    if (this._policy) {
      const suppressBtn = new St.Button({
        label: '次回からこの確認を表示しない (direct へ変更)',
        style_class: 'muta-composer-ghost-btn',
      });
      suppressBtn.connect('clicked', () => {
        if (!this._policy) return;
        const u: PolicyConfig = JSON.parse(JSON.stringify(this._policy));
        u.windows.warn_high_privilege_confirm = false;
        if (prompt.kind === 'nautilus') u.windows.nautilus_handover_mode = 'direct';
        if (prompt.kind === 'terminal') u.windows.terminal_handover_mode = 'direct';
        this._daemon.updatePolicy(u).catch((e) => logError(e));
        const wid = prompt.window.id;
        const tgt = prompt.targetOwner;
        this._pendingHandover = null;
        this._renderApprovals();
        this._compositor.setWindowOwner(wid, tgt);
      });
      card.add_child(suppressBtn);
    }

    this._approvalBox.add_child(card);
  }

  private _requestWindowOwnerChange(w: WindowInfo, targetOwner: AiOwner): void {
    if (w.owner === targetOwner) return;

    // Reclaiming back to USER
    if (targetOwner === 'OWNER_USER') {
      const sbxMeta = this._handover.getSandboxMeta(w.id);
      if (sbxMeta && sbxMeta.originalWindowId > 0) {
        this._handover
          .checkBusyForReclaim(w.id)
          .then((res) => {
            if (res.busy && res.processes.length > 0) {
              this._pendingHandover = {
                type: 'reclaim_busy',
                window: w,
                processes: res.processes,
              };
              this._renderApprovals();
              this.showOverlay();
            } else {
              this._handover.reclaimSandboxedWindow(w.id, w.metaWindow);
            }
          })
          .catch(() => {
            this._handover.reclaimSandboxedWindow(w.id, w.metaWindow);
          });
        return;
      }
      this._compositor.setWindowOwner(w.id, 'OWNER_USER');
      return;
    }

    // Already inside a sandbox window (e.g. AI <-> Shared): switch directly
    if (this._handover.getSandboxMeta(w.id)) {
      this._compositor.setWindowOwner(w.id, targetOwner);
      return;
    }

    const pol = this._policy;
    if (targetOwner === 'OWNER_SHARED' && pol && !pol.windows.apply_handover_to_shared) {
      this._compositor.setWindowOwner(w.id, targetOwner);
      return;
    }

    const cls = classifyHighPrivilege(w.appId, pol);
    if (!cls.isHighPrivilege || !cls.kind) {
      this._compositor.setWindowOwner(w.id, targetOwner);
      return;
    }

    const mode: HandoverMode =
      cls.kind === 'nautilus'
        ? (pol?.windows.nautilus_handover_mode ?? 'ask')
        : cls.kind === 'terminal'
          ? (pol?.windows.terminal_handover_mode ?? 'ask')
          : 'direct';

    if (mode === 'direct') {
      if (pol && !pol.windows.warn_high_privilege_confirm) {
        this._compositor.setWindowOwner(w.id, targetOwner);
        return;
      }
      this._pendingHandover = {
        type: 'handover',
        window: w,
        kind: cls.kind,
        targetOwner,
        detectedPath: '',
        confident: false,
      };
      this._renderApprovals();
      this.showOverlay();
      return;
    }

    // `ask` or `sandbox_clone`: detect directory via daemon first
    this._daemon
      .detectWindowDirectory(w.id, w.pid ?? 0, w.appId, w.title)
      .then((info) => {
        if (mode === 'sandbox_clone' && info.confident && info.path && (cls.kind === 'nautilus' || cls.kind === 'terminal')) {
          const dirMode: SandboxDirMode = pol?.windows.sandbox_default_dir_mode ?? 'rw';
          this._handover
            .launchSandboxedSwap(w, cls.kind, info.path, dirMode, targetOwner)
            .catch((err) => {
              this._pendingHandover = {
                type: 'handover',
                window: w,
                kind: cls.kind as 'nautilus' | 'terminal' | 'other',
                targetOwner,
                detectedPath: info.path || '',
                confident: false,
                errorMsg: `自動隔離起動に失敗しました: ${err}`,
              };
              this._renderApprovals();
              this.showOverlay();
            });
          return;
        }
        this._pendingHandover = {
          type: 'handover',
          window: w,
          kind: cls.kind as 'nautilus' | 'terminal' | 'other',
          targetOwner,
          detectedPath: info.path || '',
          confident: Boolean(info.confident && info.path),
        };
        this._renderApprovals();
        this.showOverlay();
      })
      .catch(() => {
        this._pendingHandover = {
          type: 'handover',
          window: w,
          kind: cls.kind as 'nautilus' | 'terminal' | 'other',
          targetOwner,
          detectedPath: '',
          confident: false,
        };
        this._renderApprovals();
        this.showOverlay();
      });
  }

  private _renderWindowsTab(): void {
    const windows = this._compositor
      .getManagedWindows()
      .filter((w) => !this._handover.isParkedOriginal(w.id));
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

    // Sandbox or High-Privilege Full-Host badge row
    const sbxMeta = this._handover.getSandboxMeta(w.id);
    if (sbxMeta) {
      const sbxRow = new St.BoxLayout({ style_class: 'muta-tabs', x_expand: true });
      sbxRow.add_child(
        new St.Label({
          text: `SANDBOX · ${sbxMeta.dirMode.toUpperCase()}`,
          style_class: 'muta-badge muta-badge-sandbox',
        })
      );
      const shortPath =
        sbxMeta.targetDir.length > 30 ? `…${sbxMeta.targetDir.slice(-29)}` : sbxMeta.targetDir;
      sbxRow.add_child(
        new St.Label({
          text: shortPath,
          style_class: 'muta-sandbox-path',
          x_expand: true,
        })
      );
      card.add_child(sbxRow);
    } else if (
      w.owner !== 'OWNER_USER' &&
      this._policy?.windows.warn_high_privilege_badge !== false &&
      classifyHighPrivilege(w.appId, this._policy).isHighPrivilege
    ) {
      const warnRow = new St.BoxLayout({ style_class: 'muta-tabs', x_expand: true });
      warnRow.add_child(
        new St.Label({
          text: '⚠ FULL HOST ACCESS',
          style_class: 'muta-badge muta-badge-fullhost',
        })
      );
      card.add_child(warnRow);
    }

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
      b.connect('clicked', () => this._requestWindowOwnerChange(w, ownerVal));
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

    // High-Privilege Handover & AI-Spawned Inheritance controls
    this._bodyBox.add_child(
      new St.Label({ text: 'High-Privilege Handover & Sandbox', style_class: 'muta-section-title' })
    );

    const makeCycleRow = <T extends string>(
      label: string,
      value: T,
      order: readonly T[],
      apply: (next: T) => void
    ) => {
      const row = new St.BoxLayout({ style_class: 'muta-card' });
      row.add_child(new St.Label({ text: label, x_expand: true }));
      const btn = new St.Button({ label: value.toUpperCase(), style_class: 'muta-btn muta-btn-active' });
      btn.connect('clicked', () => {
        const next = order[(order.indexOf(value) + 1) % order.length];
        apply(next);
      });
      row.add_child(btn);
      this._bodyBox.add_child(row);
    };

    const makeBoolRow = (label: string, value: boolean, apply: (next: boolean) => void) => {
      const row = new St.BoxLayout({ style_class: 'muta-card' });
      row.add_child(new St.Label({ text: label, x_expand: true }));
      const btn = new St.Button({
        label: value ? 'ON' : 'OFF',
        style_class: value ? 'muta-btn muta-btn-active' : 'muta-btn',
      });
      btn.connect('clicked', () => apply(!value));
      row.add_child(btn);
      this._bodyBox.add_child(row);
    };

    const handoverOrder: readonly HandoverMode[] = ['ask', 'sandbox_clone', 'direct'];
    makeCycleRow('Nautilus Handover', pol.windows.nautilus_handover_mode, handoverOrder, (next) => {
      const u: PolicyConfig = JSON.parse(JSON.stringify(pol));
      u.windows.nautilus_handover_mode = next;
      this._daemon.updatePolicy(u).catch((e) => logError(e));
    });
    makeCycleRow('Terminal Handover', pol.windows.terminal_handover_mode, handoverOrder, (next) => {
      const u: PolicyConfig = JSON.parse(JSON.stringify(pol));
      u.windows.terminal_handover_mode = next;
      this._daemon.updatePolicy(u).catch((e) => logError(e));
    });
    makeCycleRow<SandboxDirMode>(
      'Sandbox Default Mode',
      pol.windows.sandbox_default_dir_mode,
      ['rw', 'ro'],
      (next) => {
        const u: PolicyConfig = JSON.parse(JSON.stringify(pol));
        u.windows.sandbox_default_dir_mode = next;
        this._daemon.updatePolicy(u).catch((e) => logError(e));
      }
    );
    makeBoolRow('Apply Handover to Shared', pol.windows.apply_handover_to_shared, (next) => {
      const u: PolicyConfig = JSON.parse(JSON.stringify(pol));
      u.windows.apply_handover_to_shared = next;
      this._daemon.updatePolicy(u).catch((e) => logError(e));
    });
    makeBoolRow('Direct Handover Confirm', pol.windows.warn_high_privilege_confirm, (next) => {
      const u: PolicyConfig = JSON.parse(JSON.stringify(pol));
      u.windows.warn_high_privilege_confirm = next;
      this._daemon.updatePolicy(u).catch((e) => logError(e));
    });
    makeBoolRow('Full-Host Warning Badge', pol.windows.warn_high_privilege_badge, (next) => {
      const u: PolicyConfig = JSON.parse(JSON.stringify(pol));
      u.windows.warn_high_privilege_badge = next;
      this._daemon.updatePolicy(u).catch((e) => logError(e));
    });
    makeBoolRow('Mask Sensitive $HOME Dirs', pol.windows.mask_sensitive_home_dirs, (next) => {
      const u: PolicyConfig = JSON.parse(JSON.stringify(pol));
      u.windows.mask_sensitive_home_dirs = next;
      this._daemon.updatePolicy(u).catch((e) => logError(e));
    });
    const inheritOrder: readonly InheritMode[] = ['sandboxed_only', 'all_ai_spawned', 'off'];
    makeCycleRow('Inherit AI-Spawned Windows', pol.windows.inherit_ai_spawned_windows, inheritOrder, (next) => {
      const u: PolicyConfig = JSON.parse(JSON.stringify(pol));
      u.windows.inherit_ai_spawned_windows = next;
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
    const openTermBtn = new St.Button({ label: '端末で開く', style_class: 'muta-btn muta-btn-active' });
    openTermBtn.connect('clicked', () => {
      this._daemon.consoleOpenExternalTerminal('default').catch((e) => {
        this._consoleLog += `\n[error] ${e}\n`;
        this.render();
      });
    });
    header.add_child(openTermBtn);
    this._bodyBox.add_child(header);

    const logLabel = new St.Label({
      text: this._consoleLog || '(Ready. Run a command below or open in external terminal.)',
      style_class: 'muta-console-log',
      x_expand: true,
    });
    logLabel.clutter_text.line_wrap = true;
    this._bodyBox.add_child(logLabel);
    this._scrollBodyToBottom();
  }

  private _buildChatTopBar(): void {
    this._chatTopBar = new St.BoxLayout({
      style_class: 'muta-chat-topbar',
      visible: false,
      x_expand: true,
    });

    this._chatHistBtn = new St.Button({
      label: '☰ 履歴',
      style_class: 'muta-chat-topbtn',
    });
    this._chatHistBtn.connect('clicked', () => {
      this._historyOpen = !this._historyOpen;
      if (this._historyOpen) {
        this._pickerOpen = false;
        this._refreshChatThreads();
      }
      this.render();
    });
    this._chatTopBar.add_child(this._chatHistBtn);

    this._chatTopTitle = new St.Label({
      text: '新しいチャット',
      style_class: 'muta-chat-top-title',
      x_expand: true,
      y_align: Clutter.ActorAlign.CENTER,
    });
    this._chatTopBar.add_child(this._chatTopTitle);

    const newBtn = new St.Button({ label: '+ 新規', style_class: 'muta-chat-topbtn' });
    newBtn.connect('clicked', () => this._startNewChatThread());
    this._chatTopBar.add_child(newBtn);

    this._root.add_child(this._chatTopBar);
  }

  private _updateChatTopBar(): void {
    if (this._chatHistBtn && !this._chatHistBtn.is_destroyed?.()) {
      this._chatHistBtn.label = this._historyOpen ? '← 戻る' : '☰ 履歴';
      this._chatHistBtn.style_class = this._historyOpen
        ? 'muta-chat-topbtn muta-chat-topbtn-active'
        : 'muta-chat-topbtn';
    }
    if (this._chatTopTitle && !this._chatTopTitle.is_destroyed?.()) {
      this._chatTopTitle.text = this._historyOpen
        ? `チャット履歴 (${this._chatThreads.length})`
        : this._activeThreadTitle.length > 22
          ? `${this._activeThreadTitle.slice(0, 21)}…`
          : this._activeThreadTitle;
    }
  }

  private _renderChatTab(): void {
    this._updateChatTopBar();
    this._renderChatContextChips();
    this._updateChatComposerControls();

    if (this._historyOpen) {
      this._renderChatHistoryView();
      return;
    }

    if (this._chatLog.length === 0 && !this._isThinking) {
      const welcome = new St.BoxLayout({
        vertical: true,
        style_class: 'muta-chat-welcome',
        x_expand: true,
      });
      welcome.add_child(
        new St.Label({
          text: '✦ Muta AI',
          style_class: 'muta-chat-welcome-title',
        })
      );
      const sub = new St.Label({
        text: 'AI に渡したウィンドウの並列操作や、隔離コンソールでの作業を指示できます。',
        style_class: 'muta-chat-welcome-sub',
        x_expand: true,
      });
      sub.clutter_text.line_wrap = true;
      sub.clutter_text.line_wrap_mode = 2;
      sub.clutter_text.ellipsize = 0;
      welcome.add_child(sub);

      const prompts = [
        'AI に渡しているウィンドウ一覧と状態を確認して',
        'AI ウィンドウをキャプチャして内容を要約して',
        'コンソールで現在の作業ディレクトリを確認して',
      ];
      const chipBox = new St.BoxLayout({ vertical: true, style_class: 'muta-starter-list', x_expand: true });
      for (const p of prompts) {
        const chipBtn = new St.Button({ style_class: 'muta-starter-chip', x_expand: true });
        const lbl = new St.Label({ text: `→ ${p}`, style_class: 'muta-starter-label', x_expand: true });
        lbl.clutter_text.line_wrap = true;
        lbl.clutter_text.line_wrap_mode = 2;
        lbl.clutter_text.ellipsize = 0;
        chipBtn.set_child(lbl);
        chipBtn.connect('clicked', () => this._sendChatPrompt(p));
        chipBox.add_child(chipBtn);
      }
      welcome.add_child(chipBox);
      this._bodyBox.add_child(welcome);
      return;
    }

    const stream = new St.BoxLayout({
      vertical: true,
      style_class: 'muta-chat-stream',
      x_expand: true,
    });

    for (const msg of this._chatLog) {
      const isUser = msg.role === 'user';
      const isSystem = msg.role === 'system';

      if (isSystem) {
        const isErr = msg.meta?.status === 'error';
        const sysBox = new St.BoxLayout({
          style_class: isErr ? 'muta-chat-bubble-err' : 'muta-chat-bubble-sys',
          x_expand: true,
        });
        const lbl = new St.Label({ text: msg.text, style_class: 'muta-chat-sys-text', x_expand: true });
        lbl.clutter_text.line_wrap = true;
        lbl.clutter_text.line_wrap_mode = 2;
        lbl.clutter_text.ellipsize = 0;
        sysBox.add_child(lbl);
        stream.add_child(sysBox);
        continue;
      }

      if (isUser) {
        const isShort = msg.text.length <= 24 && !msg.text.includes('\n');
        const userRow = new St.BoxLayout({
          style_class: isShort ? 'muta-chat-user-row' : 'muta-chat-user-row muta-chat-user-row-wide',
          x_expand: true,
        });
        if (isShort) {
          userRow.add_child(new St.Widget({ x_expand: true }));
        }
        const bubble = new St.BoxLayout({
          vertical: true,
          style_class: 'muta-chat-bubble-user',
          x_expand: !isShort,
        });
        const body = new St.Label({
          text: msg.text,
          style_class: 'muta-chat-user-text',
          x_expand: !isShort,
        });
        body.clutter_text.line_wrap = !isShort;
        body.clutter_text.line_wrap_mode = 2;
        body.clutter_text.ellipsize = 0;
        bubble.add_child(body);
        if (msg.timestamp) {
          const ts = new St.Label({
            text: msg.timestamp,
            style_class: 'muta-chat-user-time',
            x_align: Clutter.ActorAlign.END,
          });
          bubble.add_child(ts);
        }
        userRow.add_child(bubble);
        stream.add_child(userRow);
        continue;
      }

      // Assistant message: full-width editorial card (avoids Clutter max-width height clipping)
      const aiCard = new St.BoxLayout({
        vertical: true,
        style_class: 'muta-chat-card-ai',
        x_expand: true,
      });

      const metaRow = new St.BoxLayout({ style_class: 'muta-chat-ai-header', x_expand: true });
      const modelTag = msg.meta?.model && msg.meta.model !== 'auto' ? ` · ${msg.meta.model}` : '';
      const shortModelTag = modelTag.length > 22 ? `${modelTag.slice(0, 21)}…` : modelTag;
      metaRow.add_child(
        new St.Label({
          text: `✦ Muta${shortModelTag}`,
          style_class: 'muta-chat-meta',
          x_expand: true,
        })
      );
      if (msg.timestamp) {
        metaRow.add_child(new St.Label({ text: msg.timestamp, style_class: 'muta-chat-time' }));
      }
      const copyBtn = new St.Button({ label: 'Copy', style_class: 'muta-chat-copy-btn' });
      const rawReply = msg.text;
      copyBtn.connect('clicked', () => {
        try {
          St.Clipboard.get_default().set_text(St.ClipboardType.CLIPBOARD, rawReply);
          copyBtn.label = 'Copied ✓';
          GLib.timeout_add(GLib.PRIORITY_DEFAULT, 1500, () => {
            try {
              if (!copyBtn.is_destroyed?.()) copyBtn.label = 'Copy';
            } catch {
              // Destroyed
            }
            return GLib.SOURCE_REMOVE;
          });
        } catch {
          copyBtn.label = 'Err';
        }
      });
      metaRow.add_child(copyBtn);
      aiCard.add_child(metaRow);

      aiCard.add_child(renderMarkdownWidget(msg.text));
      stream.add_child(aiCard);
    }

    // Ephemeral live thinking card (auto-removed when reply arrives)
    if (this._isThinking) {
      const thinkCard = new St.BoxLayout({
        style_class: 'muta-chat-thinking',
        x_expand: true,
      });
      thinkCard.add_child(new St.Label({ text: '✦', style_class: 'muta-chat-thinking-icon' }));
      this._thinkingLabel = new St.Label({
        text: `${this._thinkingText}${'.'.repeat(this._thinkingDotCount)}`,
        style_class: 'muta-chat-thinking-text',
        x_expand: true,
      });
      thinkCard.add_child(this._thinkingLabel);
      const stopBtn = new St.Button({ label: '■ Stop', style_class: 'muta-chat-stop-btn' });
      stopBtn.connect('clicked', () => {
        this._daemon.stopChat().catch(() => {});
        this._stopThinking();
        this.render();
      });
      thinkCard.add_child(stopBtn);
      stream.add_child(thinkCard);
    } else {
      this._thinkingLabel = null;
    }

    this._bodyBox.add_child(stream);
    this._scrollBodyToBottom();
  }

  private _renderChatHistoryView(): void {
    if (this._chatThreads.length === 0) {
      const empty = new St.Label({
        text: '保存されたチャット履歴はまだありません。',
        style_class: 'muta-chat-welcome-sub',
        x_expand: true,
      });
      empty.clutter_text.line_wrap = true;
      empty.clutter_text.line_wrap_mode = 2;
      empty.clutter_text.ellipsize = 0;
      this._bodyBox.add_child(empty);
      return;
    }

    const list = new St.BoxLayout({ vertical: true, style_class: 'muta-history-list', x_expand: true });
    for (const t of this._chatThreads) {
      const isActive = t.id === this._activeThreadId;
      const card = new St.BoxLayout({
        vertical: true,
        style_class: isActive ? 'muta-history-card muta-history-card-active' : 'muta-history-card',
        x_expand: true,
        reactive: true,
        track_hover: true,
      });

      const head = new St.BoxLayout({ style_class: 'muta-history-head', x_expand: true });
      const titleBtn = new St.Button({ style_class: 'muta-history-select-btn', x_expand: true });
      const titleRow = new St.BoxLayout({ style_class: 'muta-history-title-row', x_expand: true });
      if (isActive) {
        titleRow.add_child(new St.Label({ text: '●', style_class: 'muta-chip-dot-ai' }));
      }
      const titleLbl = new St.Label({
        text: t.title || '新しいチャット',
        style_class: 'muta-history-title',
        x_expand: true,
      });
      titleLbl.clutter_text.line_wrap = false;
      titleRow.add_child(titleLbl);
      titleBtn.set_child(titleRow);
      titleBtn.connect('clicked', () => {
        this._stopThinking();
        this._daemon
          .selectChatThread(t.id)
          .then((loaded) => {
            this._historyOpen = false;
            this._applyLoadedThread(loaded);
          })
          .catch((e) => logError(e, 'Muta: selectChatThread failed'));
      });
      head.add_child(titleBtn);

      const delBtn = new St.Button({ label: '×', style_class: 'muta-history-del-btn' });
      delBtn.connect('clicked', () => {
        this._daemon
          .deleteChatThread(t.id)
          .then(() => {
            this._refreshChatThreads();
            if (t.id === this._activeThreadId) {
              this._loadActiveChatThread();
            }
          })
          .catch((e) => logError(e, 'Muta: deleteChatThread failed'));
      });
      head.add_child(delBtn);
      card.add_child(head);

      if (t.preview) {
        const prevBtn = new St.Button({ style_class: 'muta-history-select-btn', x_expand: true });
        const prevLbl = new St.Label({
          text: t.preview,
          style_class: 'muta-history-preview',
          x_expand: true,
        });
        prevLbl.clutter_text.line_wrap = true;
        prevLbl.clutter_text.line_wrap_mode = 2;
        prevLbl.clutter_text.ellipsize = 0;
        prevBtn.set_child(prevLbl);
        prevBtn.connect('clicked', () => {
          this._stopThinking();
          this._daemon
            .selectChatThread(t.id)
            .then((loaded) => {
              this._historyOpen = false;
              this._applyLoadedThread(loaded);
            })
            .catch((e) => logError(e, 'Muta: selectChatThread failed'));
        });
        card.add_child(prevBtn);
      }

      const metaLine = `${t.updated_label} · ${t.message_count}件 · ${t.driver}${t.has_backend_session ? ' · 文脈継続可' : ''}`;
      card.add_child(new St.Label({ text: metaLine, style_class: 'muta-history-meta' }));
      list.add_child(card);
    }

    this._bodyBox.add_child(list);
  }

  private _refreshPolicy(): void {
    this._daemon
      .getPolicy()
      .then((pol) => this.setPolicy(pol))
      .catch(() => {
        this._policy = null;
        this._updateHeaderLabels();
      });
    this._loadAgentModels(false);
    this._loadActiveChatThread();
    this._refreshChatThreads();
  }
}
