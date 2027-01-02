import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import St from 'gi://St';
import * as Layout from 'resource:///org/gnome/shell/ui/layout.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

import type { CompositorDbusService } from './compositorDbus.js';
import type { DaemonClient } from './daemonClient.js';
import { classifyHighPrivilege, HandoverManager } from './handover.js';
import { resolveUiLang, tr, type ResolvedLang } from './i18n.js';
import { renderMarkdownWidget } from './markdown.js';
import {
  DEFAULT_DARK_THEME,
  getThemeSignature,
  getThemeStyleClasses,
  resolveSidebarTheme,
  type SidebarThemePalette,
} from './theme.js';
import type {
  ActivityLogItem,
  AiOwner,
  ApprovalRequest,
  BoostSandboxMode,
  ChatMessage,
  ChatThreadInstructions,
  HandoverMode,
  InstructionsConfig,
  PolicyConfig,
  PolicyProfile,
  QueuedChatMessage,
  SandboxDirMode,
  ThreadRuntimeState,
  UserQuestionRequest,
  WindowConflictItem,
  WindowContextEntry,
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
      sandboxAppLabel?: string;
      sandboxSupportedNative?: boolean;
      sandboxFallbackReason?: string;
      errorMsg?: string;
    }
  | {
      type: 'reclaim_busy';
      window: WindowInfo;
      processes: string[];
    };

type SidebarTab = 'windows' | 'console' | 'chat';

export class MutaSidebar {
  private _settings: any;
  private _compositor: CompositorDbusService;
  private _daemon: DaemonClient;
  private _handover: HandoverManager;
  private _pendingHandover: PendingHandoverPrompt | null = null;

  private _root: any = null;
  private _edgeTrigger: any = null;
  private _pressureBarrier: any = null;
  private _pressureTriggerId = 0;
  private _edgeBarrier: any = null;
  private _pinBtn: any = null;
  private _moreBtn: any = null;
  private _settingsBtn: any = null;
  private _quickMenuBox: any = null;
  private _quickMenuOpen = false;
  private _bodyScroll: any = null;
  private _bodyBox: any = null;
  private _chatTopBar: any = null;
  private _chatHistBtn: any = null;
  private _chatNewBtn: any = null;
  private _chatTopTitle: any = null;
  private _consoleTopBar: any = null;
  private _consoleTopTitle: any = null;
  private _consoleOpenTermBtn: any = null;
  private _footerBox: any = null;
  private _chatComposerCard: any = null;
  private _chatQueueBox: any = null;
  private _chatInputRow: any = null;
  private _chatInputScroll: any = null;
  private _chatEntry: any = null;
  private _consoleFooter: any = null;
  private _consoleEntry: any = null;
  private _consoleRunBtn: any = null;
  private _chatContextBox: any = null;
  private _contextOverlayBox: any = null;
  private _contextOverlayOpen = false;
  private _contextOverlayShowTimerId = 0;
  private _contextOverlayHideTimerId = 0;
  private _contextOverlayPosIdleId = 0;
  private _chatContextWindows: WindowInfo[] = [];
  private _chatContextNeedsOverlay = false;
  private _chatPickerBox: any = null;
  private _chatModelBtn: any = null;
  private _chatEffortBtn: any = null;
  private _chatInstBtn: any = null;
  private _instEntry: any = null;
  private _instEntryScroll: any = null;
  private _instStatusLabel: any = null;
  private _chatSendBtn: any = null;
  private _chatSendIcon: any = null;
  private _boostBannerBox: any = null;
  private _approvalBox: any = null;
  private _tabBar: any = null;
  private _tabButtons = new Map<SidebarTab, any>();

  private _activeTab: SidebarTab = 'windows';
  private _lang: ResolvedLang = resolveUiLang('auto');
  private _fontSize = 12;
  private _pushMode = false;
  private _pinned = false;
  private _visible = true;
  private _width = 380;
  private _chatUnread = false;
  private _boostActive = false;
  private _boostPaused = false;
  private _boostConfirmPending = false;
  private _pendingBoostSandboxMode: BoostSandboxMode = 'follow_policy';
  private _boostSwappingIds = new Set<number>();
  private _clamshellEnabled = false;
  private _displayOff = false;

  private _policy: PolicyConfig | null = null;
  private _activeDriver = 'agy';
  private _availableDrivers: string[] = [
    'agy',
    'codex',
    'claude',
    'gemini-api',
    'claude-api',
    'openai-compat',
    'mock',
  ];
  private _activeModel = '';
  private _availableModels: Array<{ id: string; label: string; base?: string; effort?: string }> = [
    { id: '', label: 'Auto (Default)', base: 'Auto (Default)', effort: '' },
  ];
  private _driverInfos: Array<{ name: string; label: string; available: boolean; hint: string; model: string }> = [];
  private _pickerOpen = false;
  private _instructionsDrawerOpen = false;
  private _instructionsConfig: InstructionsConfig = {
    system_prompt_mode: 'append',
    system_prompt_override: '',
    rules: [],
  };
  private _threadInstructions: ChatThreadInstructions = {
    disable_global: false,
    rule_overrides: {},
    custom_text: '',
    allow_overlay: null,
    autonomous_mode: null,
  };
  private _instEntryDirty = false;
  private _instSaveTimerId = 0;
  private _modelsLoading = false;
  private _isThinking = false;
  private _thinkingText = 'Thinking';
  private _thinkingDotCount = 1;
  private _thinkingTimerId = 0;
  private _thinkingLabel: any = null;
  private _approvals: ApprovalRequest[] = [];
  private _chatLog: ChatMessage[] = [];
  private _chatTotalCount = 0;
  private _chatLoadedStartIndex = 0;
  private _loadingOlderMessages = false;
  private _expandedActivityIds = new Set<string>();
  private _threadStates = new Map<string, ThreadRuntimeState>();
  private _questionDraftById = new Map<string, string>();
  private _pendingWindowConflict: {
    threadId: string;
    text: string;
    attachedWindowIds: number[];
    conflicts: WindowConflictItem[];
  } | null = null;
  private _activeThreadId = '';
  private _activeThreadTitle = '新しいチャット';
  private _chatThreads: Array<{
    id: string;
    title: string;
    updated_at: number;
    last_used_at?: number;
    updated_label: string;
    pinned?: boolean;
    expires_in_days?: number | null;
    driver: string;
    model: string;
    has_backend_session: boolean;
    message_count: number;
    window_count?: number;
    window_contexts?: WindowContextEntry[];
    has_custom_instructions?: boolean;
    instructions?: ChatThreadInstructions;
    runtime_state?: string;
    unread?: boolean;
    has_pending_question?: boolean;
    queued_count?: number;
    preview: string;
  }> = [];
  private _shellLoginSessionId = '';
  private _globalWindows = new Map<number, WindowContextEntry>();
  private _sessionWindows = new Map<number, WindowContextEntry>();
  private _pendingGlobalIds = new Set<number>();
  private _applyingWindowContext = false;
  private _contextBootstrapped = false;
  private _historyOpen = false;
  private _selectingThreadId = '';
  private _historyRenderSig = '';
  private _historyCardPressing = false;
  private _historyRefreshGen = 0;
  private _consoleLogsBySession = new Map<string, string>();
  private _consoleScrollPending = false;
  private _lastBodyScrollVal = 0;
  private _monitorsChangedId = 0;
  private _stageCaptureId = 0;
  private _keyFocusId = 0;
  private _focusWindowId = 0;
  private _overviewShowingId = 0;
  private _overviewHiddenId = 0;
  private _fullscreenChangedId = 0;
  private _grabOpBeginId = 0;
  private _grabOpEndId = 0;
  private _inWindowGrab = false;
  private _edgeResumeTimerId = 0;
  private _uiGroupChildAddedId = 0;
  private _raiseIdleId = 0;
  private _autoHideTimeoutId = 0;
  private _indicatorActor: any = null;
  private _theme: SidebarThemePalette = DEFAULT_DARK_THEME;
  private _themeSig = '';
  private _themeSignals: Array<{ obj: any; id: number }> = [];

  constructor(settings: any, compositor: CompositorDbusService, daemon: DaemonClient) {
    this._settings = settings;
    this._compositor = compositor;
    this._daemon = daemon;
    this._shellLoginSessionId = this._computeLoginSessionId();
    this._handover = new HandoverManager(compositor, daemon, () => this.render());
  }

  private _computeLoginSessionId(): string {
    try {
      const dec = new TextDecoder();
      const [ok1, bootBytes] = GLib.file_get_contents('/proc/sys/kernel/random/boot_id');
      const bootId = ok1 ? dec.decode(bootBytes).trim() : '';
      const [ok2, statBytes] = GLib.file_get_contents('/proc/self/stat');
      let procKey = '';
      if (ok2) {
        const statStr = dec.decode(statBytes);
        const rparen = statStr.lastIndexOf(')');
        if (rparen > 0) {
          const pid = statStr.slice(0, statStr.indexOf(' ')).trim();
          const fields = statStr.slice(rparen + 2).trim().split(/\s+/);
          const startTime = fields[19] || '';
          procKey = `${pid}:${startTime}`;
        }
      }
      const xdg = GLib.getenv('XDG_SESSION_ID') || '';
      return `${bootId}:${xdg}:${procKey}`;
    } catch {
      return `shell-${Date.now()}`;
    }
  }

  handleWindowMapped(metaWindow: any): void {
    this._handover.handleWindowMapped(metaWindow, this._policy, (unmatchedWin) => {
      if (!this._compositor.isBoostActive()) return;
      const mode = this._policy?.boost?.sandbox_mode ?? 'follow_policy';
      if (mode === 'unrestricted') return;
      const winId = Number(unmatchedWin.get_id?.() ?? 0);
      if (!winId || this._boostSwappingIds.has(winId)) return;
      const wtype = unmatchedWin.get_window_type?.();
      if (wtype !== Meta.WindowType.NORMAL || unmatchedWin.is_skip_taskbar?.()) return;
      const appId = unmatchedWin.get_gtk_application_id?.() || unmatchedWin.get_wm_class?.() || '';
      if (this._compositor.isProtectedApp(appId)) return;
      const cls = classifyHighPrivilege(appId, this._policy);
      if (!cls.isHighPrivilege || (cls.kind !== 'nautilus' && cls.kind !== 'terminal')) return;

      // Brief settle so the newly opened window's initial geometry and shell CWD are ready
      this._boostSwappingIds.add(winId);
      GLib.timeout_add(GLib.PRIORITY_DEFAULT, 180, () => {
        this._boostSwappingIds.delete(winId);
        if (!this._compositor.isBoostActive()) return GLib.SOURCE_REMOVE;
        const fresh = this._compositor.getManagedWindows().find((w) => w.id === winId);
        if (fresh && this.shouldDeferBoostWindow(fresh)) {
          this.handleBoostActivated([fresh]);
        }
        return GLib.SOURCE_REMOVE;
      });
    });
  }

  private _activeConsoleSessionId(): string {
    const tid = (this._activeThreadId || '').trim();
    if (!tid) return 'default';
    const clean = `thread_${tid}`.replace(/[^A-Za-z0-9_.-]/g, '_').slice(0, 48);
    return clean || 'default';
  }

  private _getActiveConsoleLog(): string {
    return this._consoleLogsBySession.get(this._activeConsoleSessionId()) || '';
  }

  private _appendActiveConsoleLog(text: string, sessionId = this._activeConsoleSessionId()): void {
    const prev = this._consoleLogsBySession.get(sessionId) || '';
    this._consoleLogsBySession.set(sessionId, prev + text);
  }

  shouldDeferContextWindow(win: WindowInfo, targetOwner: AiOwner): boolean {
    if (targetOwner === 'OWNER_USER') return false;
    if (this._handover.getSandboxMeta(win.id) || this._handover.isParkedOriginal(win.id)) {
      return false;
    }
    const pol = this._policy;
    if (targetOwner === 'OWNER_SHARED' && pol && !pol.windows.apply_handover_to_shared) {
      return false;
    }
    const cls = classifyHighPrivilege(win.appId, pol);
    if (!cls.isHighPrivilege || !cls.kind) {
      return false;
    }
    const mode: HandoverMode =
      cls.kind === 'nautilus'
        ? (pol?.windows.nautilus_handover_mode ?? 'ask')
        : cls.kind === 'terminal'
          ? (pol?.windows.terminal_handover_mode ?? 'ask')
          : 'direct';
    if (mode === 'direct' && pol && !pol.windows.warn_high_privilege_confirm) {
      return false;
    }
    return true;
  }

  handleDeferredContextWindows(items: Array<{ win: WindowInfo; targetOwner: AiOwner }>): void {
    if (!Array.isArray(items) || items.length === 0) return;
    // Route restored high-privilege non-sandboxed windows through normal HandoverManager flow (SEC-20)
    const first = items[0];
    this._requestWindowOwnerChange(first.win, first.targetOwner);
  }

  shouldDeferBoostWindow(win: WindowInfo): boolean {
    const mode = this._policy?.boost?.sandbox_mode ?? 'follow_policy';
    if (mode === 'unrestricted') return false;
    if (
      this._handover.getSandboxMeta(win.id) ||
      this._handover.isParkedOriginal(win.id) ||
      this._boostSwappingIds.has(win.id)
    ) {
      return false;
    }
    const cls = classifyHighPrivilege(win.appId, this._policy);
    return cls.isHighPrivilege && (cls.kind === 'nautilus' || cls.kind === 'terminal');
  }

  handleBoostActivated(deferredWindows: WindowInfo[]): void {
    const mode = this._policy?.boost?.sandbox_mode ?? 'follow_policy';
    if (mode === 'unrestricted') return;

    const firstAllowedDir =
      this._policy?.directories?.find((d) => d.mode === 'rw' || d.mode === 'ro')?.path || '/tmp';
    const fallbackDir = mode === 'home_plus_policy' ? GLib.get_home_dir() : firstAllowedDir;
    const defaultDirMode: SandboxDirMode =
      mode === 'home_plus_policy' ? 'rw' : (this._policy?.windows?.sandbox_default_dir_mode ?? 'rw');

    for (const w of deferredWindows) {
      if (
        this._handover.getSandboxMeta(w.id) ||
        this._handover.isParkedOriginal(w.id) ||
        this._boostSwappingIds.has(w.id)
      ) {
        continue;
      }
      const cls = classifyHighPrivilege(w.appId, this._policy);
      if (!cls.isHighPrivilege || (cls.kind !== 'nautilus' && cls.kind !== 'terminal')) {
        continue;
      }
      const kind = cls.kind;
      this._boostSwappingIds.add(w.id);
      this._daemon
        .detectWindowDirectory(w.id, w.pid ?? 0, w.appId, w.title)
        .then((info) => {
          if (!this._compositor.isBoostActive()) return;
          const targetDir = info.confident && info.path ? info.path : fallbackDir;
          return this._handover.launchSandboxedSwap(w, kind, targetDir, defaultDirMode, 'OWNER_SHARED', true);
        })
        .catch((err) => {
          logError(err, `Muta: Boost auto-sandbox swap failed for ${w.appId}`);
        })
        .finally(() => {
          this._boostSwappingIds.delete(w.id);
        });
    }
  }

  handleBoostDeactivated(): void {
    this._boostSwappingIds.clear();
    this._handover.reclaimBoostSandboxes();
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
    this._buildQuickMenu();
    this._buildContextOverlay();
    this._boostBannerBox = new St.BoxLayout({
      vertical: true,
      style_class: 'muta-sidebar-pad',
      visible: false,
      x_expand: true,
    });
    this._root.add_child(this._boostBannerBox);
    this._buildChatTopBar();
    this._buildTabs();

    this._approvalBox = new St.BoxLayout({
      vertical: true,
      style_class: 'muta-section muta-sidebar-pad',
    });
    this._root.add_child(this._approvalBox);

    this._buildConsoleTopBar();

    this._bodyScroll = new St.ScrollView({
      style_class: 'muta-body-scroll',
      x_expand: true,
      y_expand: true,
      hscrollbar_policy: St.PolicyType.NEVER,
      vscrollbar_policy: St.PolicyType.AUTOMATIC,
      overlay_scrollbars: true,
      enable_mouse_scrolling: true,
    });
    this._bodyBox = new St.BoxLayout({
      vertical: true,
      style_class: 'muta-section muta-body-content',
      x_expand: true,
    });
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
      if (this._isPointerDraggingOrGrabbed()) {
        return Clutter.EVENT_PROPAGATE;
      }
      this.showOverlay();
      return Clutter.EVENT_PROPAGATE;
    });
    this._edgeTrigger.connect('button-press-event', () => {
      if (this._inWindowGrab || global.display?.is_grabbed?.()) {
        return Clutter.EVENT_PROPAGATE;
      }
      this.showOverlay();
      return Clutter.EVENT_STOP;
    });
    Main.layoutManager.addChrome(this._edgeTrigger, {
      affectsStruts: false,
      trackFullscreen: false,
    });

    this._attachChrome();
    this._syncSystemTheme(false);
    this._connectThemeSignals();
    this._applyFontScale();
    this._updateGeometry();

    this._monitorsChangedId = Main.layoutManager.connect('monitors-changed', () => {
      this._updateGeometry();
      this._applyVisibility();
    });

    // Keep sidebar above other shell chrome (e.g. Ubuntu Dock at bottom) even when
    // extensions re-track themselves via addChrome(), while staying below top_window_group
    // so IBus candidate popups, panel menus, and modal dialogs remain on top.
    this._uiGroupChildAddedId = Main.layoutManager.uiGroup.connect(
      'child-added',
      (_container: any, actor: any) => {
        if (
          !this._root ||
          actor === this._root ||
          actor === this._quickMenuBox ||
          actor === this._contextOverlayBox ||
          actor === global.top_window_group
        ) {
          return;
        }
        this._queueRaiseSidebarAboveChrome();
      }
    );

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

    // Suspend right-edge barrier/trigger during window move/resize/tiling drags so
    // pushing a window to the right screen edge for tiling never summons the sidebar
    // or cancels the grab.
    this._grabOpBeginId = global.display.connect('grab-op-begin', () => {
      this._inWindowGrab = true;
      this._cancelEdgeResumeTimer();
      this._destroyEdgeBarrier();
      this._edgeTrigger?.hide();
    });
    this._grabOpEndId = global.display.connect('grab-op-end', () => {
      this._inWindowGrab = false;
      this._cancelEdgeResumeTimer();
      this._edgeResumeTimerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 350, () => {
        this._edgeResumeTimerId = 0;
        this._applyVisibility();
        return GLib.SOURCE_REMOVE;
      });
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
      // Clicking inside the floating quick-menu overlay keeps both menu and sidebar open
      if (this._quickMenuOpen && this._quickMenuBox && this._isPointInsideActor(this._quickMenuBox, ex, ey)) {
        return Clutter.EVENT_PROPAGATE;
      }
      // Clicking inside the floating context overlay keeps sidebar open
      if (
        this._contextOverlayOpen &&
        this._contextOverlayBox &&
        this._isPointInsideActor(this._contextOverlayBox, ex, ey)
      ) {
        return Clutter.EVENT_PROPAGATE;
      }
      if (this._contextOverlayOpen) {
        this._hideContextOverlay();
      }
      // Clicking anywhere else (except the ⋮ button itself) closes the floating quick-menu overlay
      if (
        this._quickMenuOpen &&
        !(this._moreBtn && this._isPointInsideActor(this._moreBtn, ex, ey))
      ) {
        this._closeQuickMenu();
      }
      // Clicking outside the model picker popup (except the model pill toggle itself) closes it
      if (
        this._pickerOpen &&
        !(this._chatPickerBox && this._isPointInsideActor(this._chatPickerBox, ex, ey)) &&
        !(this._chatModelBtn && this._isPointInsideActor(this._chatModelBtn, ex, ey))
      ) {
        this._closeModelPicker();
      }
      // Clicking outside the instructions drawer closes it (ignoring IBus/IME popups while editing)
      if (
        this._instructionsDrawerOpen &&
        !(this._chatPickerBox && this._isPointInsideActor(this._chatPickerBox, ex, ey)) &&
        !(this._chatInstBtn && this._isPointInsideActor(this._chatInstBtn, ex, ey))
      ) {
        let isImePopup = false;
        let cur: any = event.get_source?.() ?? null;
        while (cur) {
          const cls = typeof cur.get_style_class_name === 'function' ? (cur.get_style_class_name() || '') : '';
          if (cls.includes('candidate-popup') || cls.includes('popup-menu')) {
            isImePopup = true;
            break;
          }
          cur = cur.get_parent?.() ?? null;
        }
        if (!isImePopup) {
          this._closeInstructionsDrawer();
        }
      }
      if (this._isPointInsideActor(this._root, ex, ey)) {
        if (this._hasFocusedTextInput()) {
          let cur: any = event.get_source?.() ?? null;
          let insideInput = false;
          while (cur && cur !== this._root) {
            if (
              cur instanceof St.Entry ||
              cur instanceof Clutter.Text ||
              cur === this._chatInputRow ||
              cur === this._instEntryScroll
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
        this._pendingHandover !== null ||
        this._boostConfirmPending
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

    // Focusing another application window also dismisses open popups and an unpinned Overlay sidebar
    this._focusWindowId = global.display.connect('notify::focus-window', () => {
      if (this._pickerOpen) {
        this._closeModelPicker();
      }
      if (this._instructionsDrawerOpen) {
        this._closeInstructionsDrawer();
      }
      if (this._quickMenuOpen) {
        this._closeQuickMenu();
      }
      if (this._contextOverlayOpen) {
        this._hideContextOverlay();
      }
      if (!this._visible || this._pushMode || this._pinned || this._approvals.length > 0 || this._pendingHandover !== null || this._boostConfirmPending) {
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

  disable(preserveSandboxes = false): void {
    this._flushThreadInstructionsNow();
    this._cancelInstSaveTimer();
    this._disconnectThemeSignals();
    this._cancelAutoHide();
    this._cancelEdgeResumeTimer();
    this._inWindowGrab = false;
    this._stopThinkingTimer();
    this._handover.destroy(preserveSandboxes);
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
    if (this._grabOpBeginId) {
      global.display.disconnect(this._grabOpBeginId);
      this._grabOpBeginId = 0;
    }
    if (this._grabOpEndId) {
      global.display.disconnect(this._grabOpEndId);
      this._grabOpEndId = 0;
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
    if (this._uiGroupChildAddedId) {
      Main.layoutManager.uiGroup.disconnect(this._uiGroupChildAddedId);
      this._uiGroupChildAddedId = 0;
    }
    if (this._raiseIdleId) {
      GLib.source_remove(this._raiseIdleId);
      this._raiseIdleId = 0;
    }
    this._hideContextOverlay();
    if (this._contextOverlayBox) {
      this._contextOverlayBox.get_parent()?.remove_child(this._contextOverlayBox);
      this._contextOverlayBox.destroy();
      this._contextOverlayBox = null;
    }
    if (this._quickMenuBox) {
      this._quickMenuBox.get_parent()?.remove_child(this._quickMenuBox);
      this._quickMenuBox.destroy();
      this._quickMenuBox = null;
    }
    this._destroyEdgeBarrier();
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
    this._chatSendIcon = null;
    this._tabBar = null;
  }

  private _syncSystemTheme(rerenderIfChanged = false): void {
    let stSettings: any = null;
    let themeContext: any = null;
    try {
      stSettings = St.Settings.get();
    } catch {
      stSettings = null;
    }
    try {
      themeContext = St.ThemeContext.get_for_stage(global.stage);
    } catch {
      themeContext = null;
    }

    const nextTheme = resolveSidebarTheme(stSettings, themeContext, St.SystemColorScheme);
    const nextSig = getThemeSignature(nextTheme);
    const changed = nextSig !== this._themeSig;
    this._theme = nextTheme;
    this._themeSig = nextSig;

    const themeCls = getThemeStyleClasses(nextTheme);
    const applyCls = (actor: any, baseCls: string) => {
      if (!actor || actor.is_destroyed?.()) return;
      const full = `${baseCls} ${themeCls}`;
      if (actor.style_class !== full) {
        actor.style_class = full;
      }
    };
    applyCls(this._root, 'muta-sidebar');
    applyCls(this._quickMenuBox, 'muta-quick-menu');
    applyCls(this._contextOverlayBox, 'muta-context-overlay');
    applyCls(this._edgeTrigger, 'muta-edge-trigger');

    if (rerenderIfChanged && changed && this._activeTab === 'chat' && !this._historyOpen) {
      this.render();
    }
  }

  private _connectThemeSignals(): void {
    this._disconnectThemeSignals();
    const bind = (obj: any, sig: string) => {
      if (!obj || typeof obj.connect !== 'function') return;
      try {
        const id = obj.connect(sig, () => this._syncSystemTheme(true));
        this._themeSignals.push({ obj, id });
      } catch {
        // Ignore unsupported signal
      }
    };
    try {
      const stSettings = St.Settings.get();
      bind(stSettings, 'notify::color-scheme');
      bind(stSettings, 'notify::gtk-theme');
      bind(stSettings, 'notify::accent-color');
      bind(stSettings, 'notify::high-contrast');
    } catch {
      // Ignore if St.Settings unavailable
    }
    try {
      const themeContext = St.ThemeContext.get_for_stage(global.stage);
      bind(themeContext, 'changed');
    } catch {
      // Ignore
    }
  }

  private _disconnectThemeSignals(): void {
    for (const s of this._themeSignals) {
      try {
        s.obj.disconnect(s.id);
      } catch {
        // Ignore if already disposed
      }
    }
    this._themeSignals = [];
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
    this._closeQuickMenu();
    this._hideContextOverlay();
    this._closeModelPicker();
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

  private _supportsPressureBarrier(): boolean {
    try {
      const caps = global.backend?.capabilities ?? 0;
      const bit = Meta.BackendCapabilities?.BARRIERS ?? 0;
      return Boolean(caps & bit);
    } catch {
      return false;
    }
  }

  private _hasAdjacentRightMonitor(monitor: any): boolean {
    const monitors = Main.layoutManager?.monitors ?? [];
    const rightX = monitor.x + monitor.width;
    return monitors.some(
      (m: any) =>
        m !== monitor &&
        Math.abs(m.x - rightX) <= 2 &&
        m.y < monitor.y + monitor.height &&
        m.y + m.height > monitor.y
    );
  }

  private _destroyEdgeBarrier(): void {
    if (this._edgeBarrier) {
      try {
        this._pressureBarrier?.removeBarrier(this._edgeBarrier);
      } catch {
        // Ignore if already removed
      }
      try {
        this._edgeBarrier.destroy();
      } catch {
        // Ignore if already destroyed
      }
      this._edgeBarrier = null;
    }
    if (this._pressureBarrier) {
      if (this._pressureTriggerId) {
        try {
          this._pressureBarrier.disconnect(this._pressureTriggerId);
        } catch {
          // Ignore
        }
        this._pressureTriggerId = 0;
      }
      try {
        this._pressureBarrier.destroy();
      } catch {
        // Ignore
      }
      this._pressureBarrier = null;
    }
  }

  private _cancelEdgeResumeTimer(): void {
    if (this._edgeResumeTimerId) {
      GLib.source_remove(this._edgeResumeTimerId);
      this._edgeResumeTimerId = 0;
    }
  }

  private _isPointerDraggingOrGrabbed(): boolean {
    if (this._inWindowGrab || this._edgeResumeTimerId !== 0) {
      return true;
    }
    try {
      if (global.display?.is_grabbed?.()) {
        return true;
      }
    } catch {
      // Ignore
    }
    try {
      const [, , mods] = global.get_pointer();
      const btnMask =
        Clutter.ModifierType.BUTTON1_MASK |
        Clutter.ModifierType.BUTTON2_MASK |
        Clutter.ModifierType.BUTTON3_MASK;
      if ((mods & btnMask) !== 0) {
        return true;
      }
    } catch {
      // Ignore
    }
    return false;
  }

  private _setupEdgeBarrier(monitor: any): boolean {
    this._destroyEdgeBarrier();
    if (!monitor || !this._supportsPressureBarrier() || this._hasAdjacentRightMonitor(monitor)) {
      return false;
    }
    const topBarHeight = Main.panel?.height ?? 32;
    const x = monitor.x + monitor.width;
    const y1 = monitor.y + topBarHeight + 1;
    const y2 = monitor.y + monitor.height - 1;
    if (y2 <= y1) {
      return false;
    }
    try {
      // 100 px push pressure within 1000 ms (matches Ubuntu Dock default feel)
      this._pressureBarrier = new Layout.PressureBarrier(100, 1000, Shell.ActionMode.NORMAL);
      this._pressureTriggerId = this._pressureBarrier.connect('trigger', () => {
        if (
          this._visible ||
          this._pushMode ||
          Main.overview?.visible ||
          Main.layoutManager.primaryMonitor?.inFullscreen ||
          this._isPointerDraggingOrGrabbed()
        ) {
          return;
        }
        this.showOverlay();
        // Auto-retract if the pointer immediately pulls away before enter-event fires
        this._scheduleAutoHide();
      });
      this._edgeBarrier = new Meta.Barrier({
        backend: global.backend,
        x1: x,
        x2: x,
        y1,
        y2,
        directions: Meta.BarrierDirection.NEGATIVE_X,
      });
      this._pressureBarrier.addBarrier(this._edgeBarrier);
      return true;
    } catch (e) {
      logError(e, 'Muta: Failed to initialize right-edge PressureBarrier');
      this._destroyEdgeBarrier();
      return false;
    }
  }

  private _applyVisibility(): void {
    if (!this._root) return;
    const monitor = Main.layoutManager.primaryMonitor;
    const inOverview = Boolean(Main.overview?.visible);
    const inFullscreen = Boolean(monitor?.inFullscreen);

    if (inFullscreen || (inOverview && !this._pushMode && !this._pinned)) {
      this._hideContextOverlay();
      this._root.reactive = false;
      this._root.hide();
      this._destroyEdgeBarrier();
      this._edgeTrigger?.hide();
      return;
    }

    if (this._visible) {
      this._root.reactive = true;
      this._root.show();
      this._raiseSidebarAboveChrome();
      this._destroyEdgeBarrier();
      this._edgeTrigger?.hide();
    } else {
      this._hideContextOverlay();
      this._root.reactive = false;
      this._root.hide();
      // In Overlay mode (outside Overview and outside window drags), summon via right-edge cursor pressure barrier
      // (falls back to thin hover strip only when barriers are unavailable, e.g. devkit/multi-monitor seam)
      if (!this._pushMode && !inOverview && !this._inWindowGrab && this._edgeResumeTimerId === 0) {
        if (this._setupEdgeBarrier(monitor)) {
          this._edgeTrigger?.hide();
        } else {
          this._edgeTrigger?.show();
        }
      } else {
        this._destroyEdgeBarrier();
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
        (this._quickMenuOpen && this._isPointInsideActor(this._quickMenuBox, px, py)) ||
        (this._contextOverlayOpen && this._isPointInsideActor(this._contextOverlayBox, px, py)) ||
        this._hasFocusedTextInput() ||
        this._approvals.length > 0 ||
        this._pendingHandover !== null ||
        this._boostConfirmPending
      ) {
        return GLib.SOURCE_REMOVE;
      }
      this.hideOverlay();
      return GLib.SOURCE_REMOVE;
    });
  }

  getResolvedLang(): ResolvedLang {
    return this._lang;
  }

  private _t(key: string, params?: Record<string, string | number>): string {
    return tr(this._lang, key, params);
  }

  private _applyFontScale(): void {
    if (!this._root || this._root.is_destroyed?.()) return;
    const clamped = Math.max(10, Math.min(20, Math.round(this._fontSize || 12)));
    const css = `font-size: ${clamped}px;`;
    this._root.set_style(css);
    if (this._quickMenuBox && !this._quickMenuBox.is_destroyed?.()) {
      this._quickMenuBox.set_style(css);
    }
    if (this._contextOverlayBox && !this._contextOverlayBox.is_destroyed?.()) {
      this._contextOverlayBox.set_style(css);
    }
  }

  private _refreshLocalizedStaticControls(): void {
    if (this._chatEntry && !this._chatEntry.is_destroyed?.()) {
      this._chatEntry.hint_text = this._t('chat.entry_hint');
    }
    if (this._consoleEntry && !this._consoleEntry.is_destroyed?.()) {
      this._consoleEntry.hint_text = this._t('con.hint');
    }
    if (this._consoleRunBtn && !this._consoleRunBtn.is_destroyed?.()) {
      this._consoleRunBtn.label = this._t('con.run');
    }
    if (this._consoleTopTitle && !this._consoleTopTitle.is_destroyed?.()) {
      const sid = this._activeConsoleSessionId();
      if (sid === 'default') {
        this._consoleTopTitle.text = this._t('con.title');
      } else {
        const shortSid = sid.length > 18 ? `${sid.slice(0, 17)}…` : sid;
        this._consoleTopTitle.text = this._t('con.title_thread', { id: shortSid });
      }
    }
    if (this._consoleOpenTermBtn && !this._consoleOpenTermBtn.is_destroyed?.()) {
      this._consoleOpenTermBtn.label = this._t('con.open_term');
    }
    if (this._chatNewBtn && !this._chatNewBtn.is_destroyed?.()) {
      this._chatNewBtn.label = `+ ${this._t('chat.new')}`;
    }
    this._updateChatComposerControls();
  }

  private _persistUiPatch(patch: Partial<NonNullable<PolicyConfig['ui']>>): void {
    if (!this._policy) return;
    const updated: PolicyConfig = JSON.parse(JSON.stringify(this._policy));
    updated.ui = {
      language: updated.ui?.language ?? 'auto',
      sidebar_mode: updated.ui?.sidebar_mode ?? (this._pushMode ? 'push' : 'overlay'),
      overlay_pinned: updated.ui?.overlay_pinned ?? this._pinned,
      sidebar_width: updated.ui?.sidebar_width ?? this._width,
      font_size: updated.ui?.font_size ?? this._fontSize,
      ...patch,
    };
    this._daemon.updatePolicy(updated).catch((e) => logError(e, 'Muta: update UI policy failed'));
  }

  setBoostState(active: boolean, paused: boolean): void {
    this._boostActive = active;
    this._boostPaused = paused;
    if (!active) {
      this._boostConfirmPending = false;
    }
    this._renderBoostBanner();
    this._renderQuickMenu();
    this._renderApprovals();
    this._updateChatComposerControls();
    if (this._instructionsDrawerOpen && !this._isInstEntryFocused()) {
      this._renderActiveDrawer();
    }
  }

  setInstructions(instructions: InstructionsConfig): void {
    this._instructionsConfig = {
      system_prompt_mode: instructions?.system_prompt_mode ?? 'append',
      system_prompt_override: instructions?.system_prompt_override ?? '',
      rules: Array.isArray(instructions?.rules) ? instructions.rules : [],
      total_bytes: instructions?.total_bytes,
      max_bytes: instructions?.max_bytes,
      warn_bytes: instructions?.warn_bytes,
      driver_name: instructions?.driver_name,
      driver_kind: instructions?.driver_kind,
    };
    this._updateChatComposerControls();
    if (this._instructionsDrawerOpen && !this._isInstEntryFocused()) {
      this._renderActiveDrawer();
    }
  }

  setPowerState(clamshell: boolean, displayOff: boolean): void {
    this._clamshellEnabled = clamshell;
    this._displayOff = displayOff;
    this._renderQuickMenu();
  }

  private _renderBoostBanner(): void {
    if (!this._boostBannerBox || this._boostBannerBox.is_destroyed?.()) return;
    this._boostBannerBox.destroy_all_children();
    this._boostBannerBox.visible = this._boostActive;
    if (!this._boostActive) return;

    const card = new St.BoxLayout({
      vertical: true,
      style_class: this._boostPaused ? 'muta-boost-banner muta-boost-banner-paused' : 'muta-boost-banner',
      x_expand: true,
    });
    const mode: BoostSandboxMode = this._policy?.boost?.sandbox_mode ?? 'follow_policy';
    const modeRow = new St.BoxLayout({ style_class: 'muta-tabs', x_expand: true });
    const modes: BoostSandboxMode[] = ['follow_policy', 'home_plus_policy', 'unrestricted'];
    for (const m of modes) {
      const active = m === mode;
      const mBtn = new St.Button({
        label: this._t(`boost.sandbox.short.${m}`),
        style_class: active
          ? m === 'unrestricted'
            ? 'muta-btn muta-btn-warn'
            : 'muta-btn muta-btn-active'
          : 'muta-btn',
        x_expand: true,
      });
      mBtn.connect('clicked', () => {
        if (!this._policy || m === mode) return;
        const prevMode = mode;
        const updated: PolicyConfig = JSON.parse(JSON.stringify(this._policy));
        updated.boost = { sandbox_mode: m };
        this._policy = updated;
        this._renderBoostBanner();
        this._daemon
          .updatePolicy(updated)
          .then(() => {
            if (!this._compositor.isBoostActive()) return;
            if (prevMode !== 'unrestricted' && m === 'unrestricted') {
              // Leaving sandboxed Boost -> restore original host Nautilus/terminals and share them directly
              this.handleBoostDeactivated();
              GLib.timeout_add(GLib.PRIORITY_DEFAULT, 120, () => {
                if (!this._compositor.isBoostActive()) return GLib.SOURCE_REMOVE;
                for (const w of this._compositor.getManagedWindows()) {
                  if (!this._compositor.isBoostExcludedApp(w.appId) && w.owner === 'OWNER_USER') {
                    this._compositor.setWindowOwner(w.id, 'OWNER_SHARED');
                    if (this._compositor.isBoostPaused()) {
                      this._compositor.pauseSharedWindow(w.id);
                    }
                  }
                }
                return GLib.SOURCE_REMOVE;
              });
            } else if (prevMode === 'unrestricted' && m !== 'unrestricted') {
              // Entering sandboxed Boost -> auto-swap open host Nautilus/terminals into bwrap sandboxes
              const toSwap: WindowInfo[] = [];
              for (const w of this._compositor.getManagedWindows()) {
                if (this.shouldDeferBoostWindow(w)) {
                  this._compositor.setWindowOwner(w.id, 'OWNER_USER');
                  toSwap.push(w);
                }
              }
              if (toSwap.length > 0) {
                this.handleBoostActivated(toSwap);
              }
            }
          })
          .catch((e) => logError(e, 'Muta: update boost sandbox_mode failed'));
      });
      modeRow.add_child(mBtn);
    }
    card.add_child(
      new St.Label({
        text: this._boostPaused ? this._t('boost.banner.paused') : this._t('boost.banner.active'),
        style_class: 'muta-boost-banner-title',
        x_expand: true,
      })
    );
    card.add_child(modeRow);
    const btnRow = new St.BoxLayout({ style_class: 'muta-tabs', x_expand: true });
    const pauseResumeBtn = new St.Button({
      label: this._boostPaused ? this._t('boost.btn.resume') : this._t('boost.btn.pause'),
      style_class: this._boostPaused ? 'muta-btn muta-btn-active' : 'muta-btn',
      x_expand: true,
    });
    pauseResumeBtn.connect('clicked', () => {
      if (this._boostPaused) {
        this._compositor.resumeBoost();
      } else {
        this._compositor.pauseBoost();
      }
    });
    const stopBtn = new St.Button({
      label: this._t('boost.btn.stop'),
      style_class: 'muta-btn muta-btn-kill',
      x_expand: true,
    });
    stopBtn.connect('clicked', () => {
      this._compositor.setBoostMode(false);
      Main.notify('Muta Boost', this._t('boost.notify.off'));
    });
    btnRow.add_child(pauseResumeBtn);
    btnRow.add_child(stopBtn);
    card.add_child(btnRow);
    this._boostBannerBox.add_child(card);
  }

  setPolicy(policy: PolicyConfig): void {
    const prevDriver = this._policy?.agent?.driver ?? this._activeDriver;
    this._policy = policy;
    this._compositor.setReadScopeAll(policy.windows.ai_read_scope === 'all_windows');
    this._compositor.setSharedAutoResumeSec(policy.windows.shared_auto_resume_sec ?? 0);
    this._compositor.setSharedPassthroughApps(policy.windows.shared_passthrough_apps ?? []);
    this._compositor.setInheritMode(policy.windows.inherit_ai_spawned_windows ?? 'sandboxed_only');
    this._compositor.setDeniedReadAppPatterns(
      (policy.windows.app_read_rules ?? [])
        .filter((r) => r.decision === 'deny')
        .map((r) => r.app_id_pattern)
    );
    if (this._instructionsDrawerOpen && !this._isInstEntryFocused()) {
      this._renderInstructionsDrawer();
    }

    let geomChanged = false;
    let chromeChanged = false;
    let chatLayoutChanged = false;
    const ui = policy.ui;
    if (ui) {
      const nextLang = resolveUiLang(ui.language ?? 'auto');
      if (nextLang !== this._lang) {
        this._lang = nextLang;
        this._refreshLocalizedStaticControls();
        chatLayoutChanged = true;
      }
      const nextFont = Math.max(10, Math.min(20, Number(ui.font_size || 12)));
      if (nextFont !== this._fontSize) {
        this._fontSize = nextFont;
        this._applyFontScale();
        chatLayoutChanged = true;
      }
      const nextWidth = Math.max(280, Math.min(720, Number(ui.sidebar_width || 380)));
      if (nextWidth !== this._width) {
        this._width = nextWidth;
        this._settings.set_int('sidebar-width', nextWidth);
        geomChanged = true;
        chatLayoutChanged = true;
      }
      const nextPush = ui.sidebar_mode === 'push';
      if (nextPush !== this._pushMode) {
        this._pushMode = nextPush;
        this._settings.set_string('sidebar-mode', nextPush ? 'push' : 'overlay');
        chromeChanged = true;
      }
      const nextPin = Boolean(ui.overlay_pinned);
      if (nextPin !== this._pinned) {
        this._pinned = nextPin;
        this._settings.set_boolean('overlay-pinned', nextPin);
      }
    }

    if (chromeChanged) {
      this._cancelAutoHide();
      this._reattachChrome();
      this._applyVisibility();
    } else if (geomChanged) {
      this._updateGeometry();
    }

    if (policy.agent?.driver && policy.agent.driver !== prevDriver) {
      this._activeDriver = policy.agent.driver;
      this._loadAgentModels(false);
    } else if (policy.agent?.model !== undefined && policy.agent.model !== this._activeModel) {
      this._activeModel = policy.agent.model;
      this._updateChatComposerControls();
    }

    this._updateHeaderLabels();
    this._renderBoostBanner();
    this._renderQuickMenu();
    this._renderApprovals();
    if (this._activeTab !== 'chat' || chatLayoutChanged) {
      this.render();
    } else {
      this._updateTabStyles();
      this._renderChatContextChips();
      this._updateChatComposerControls();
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

  private _activeThreadState(): ThreadRuntimeState | null {
    return this._activeThreadId ? (this._threadStates.get(this._activeThreadId) ?? null) : null;
  }

  private _backgroundLockedWindowIds(): Set<number> {
    const locked = new Set<number>();
    for (const [tid, st] of this._threadStates.entries()) {
      if (tid === this._activeThreadId) continue;
      if (st.state !== 'running' && st.state !== 'waiting_user') continue;
      for (const wid of st.locked_window_ids || []) {
        locked.add(Number(wid));
      }
    }
    return locked;
  }

  private _syncThinkingFromActiveState(): void {
    const st = this._activeThreadState();
    if (st && st.state === 'running') {
      this._startThinking(st.thinking_text || 'Thinking', false);
    } else {
      this._stopThinking();
    }
    this._renderChatQueueCards();
    this._updateChatComposerControls();
  }

  handleThreadStateChanged(threadId: string, state: ThreadRuntimeState): void {
    if (!threadId) return;
    this._threadStates.set(threadId, state);

    const cached = this._chatThreads.find((t) => t.id === threadId);
    if (cached) {
      cached.runtime_state = state.state;
      cached.unread = Boolean(state.unread);
      cached.has_pending_question = Boolean(state.pending_question);
      cached.queued_count = (state.queued_messages || []).length;
    }

    if (threadId === this._activeThreadId) {
      if (state.state === 'running') {
        this._startThinking(state.thinking_text || 'Thinking', false);
      } else {
        this._stopThinking();
      }
      this._renderChatQueueCards();
      this._updateChatComposerControls();
      if (this._activeTab === 'chat' && !this._historyOpen) {
        this.render();
      }
    } else {
      if (state.unread || state.pending_question) {
        this._chatUnread = true;
      }
      if (this._historyOpen) {
        this._historyRenderSig = '';
        this.render();
      }
    }
    this._updateTabStyles();
  }

  handleUserQuestionRequested(_questionId: string, threadId: string, payload: UserQuestionRequest): void {
    const isViewingTarget =
      this._visible &&
      this._activeTab === 'chat' &&
      !this._historyOpen &&
      threadId === this._activeThreadId;
    if (!isViewingTarget) {
      this._chatUnread = true;
      const snippet = (payload.prompt || '').replace(/\s+/g, ' ').slice(0, 140);
      Main.notify(this._t('chat.ask_notify_title'), snippet);
    }
    this._updateTabStyles();
    if (threadId === this._activeThreadId && this._activeTab === 'chat' && !this._historyOpen) {
      this.render();
    } else if (this._historyOpen) {
      this._historyRenderSig = '';
      this.render();
    }
  }

  handleUserQuestionResolved(questionId: string, threadId: string): void {
    this._questionDraftById.delete(questionId);
    this._updateTabStyles();
    if (threadId === this._activeThreadId && this._activeTab === 'chat' && !this._historyOpen) {
      this.render();
    } else if (this._historyOpen) {
      this._historyRenderSig = '';
      this.render();
    }
  }

  private _startThinking(labelText: string, shouldRender = true): void {
    this._stopThinkingTimer();
    this._isThinking = true;
    this._thinkingText = labelText.replace(/\.+$/, '').trim() || 'Thinking';
    this._thinkingDotCount = 1;
    this._updateChatComposerControls();
    if (shouldRender && this._activeTab === 'chat' && !this._historyOpen) {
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

  appendChatMessage(role: string, text: string, meta: Record<string, any> = {}): void {
    const incomingThread = String(meta.thread_id || '');
    if (incomingThread && this._activeThreadId && incomingThread !== this._activeThreadId) {
      if (role !== 'user' && meta.status !== 'running') {
        this._chatUnread = true;
        this._updateTabStyles();
        this._refreshChatThreads();
      }
      return;
    }
    if (incomingThread && !this._activeThreadId) {
      this._activeThreadId = incomingThread;
    }

    if (role === 'system' && meta.status === 'running') {
      this._startThinking(text, false);
      if (this._thinkingLabel && !this._thinkingLabel.is_destroyed?.()) {
        this._thinkingLabel.text = `${this._thinkingText}${'.'.repeat(this._thinkingDotCount)}`;
      } else if (this._activeTab === 'chat' && !this._historyOpen) {
        this.render();
      }
      return;
    }
    if (role !== 'user') {
      const st = this._activeThreadState();
      if (!st || st.state !== 'running') {
        this._stopThinking();
      }
      if (this._activeTab !== 'chat') {
        this._chatUnread = true;
      }
    }
    const now = new Date();
    const hh = String(now.getHours()).padStart(2, '0');
    const mm = String(now.getMinutes()).padStart(2, '0');
    const cleanMeta: Record<string, string> = {};
    for (const [k, v] of Object.entries(meta || {})) {
      if (k === 'activity_log' || k === 'question_card') continue;
      cleanMeta[k] = String(v);
    }
    const msgObj: ChatMessage = {
      id: `live_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`,
      role,
      text,
      meta: cleanMeta,
      timestamp: `${hh}:${mm}`,
    };
    if (Array.isArray(meta.activity_log) && meta.activity_log.length > 0) {
      msgObj.activity_log = meta.activity_log as ActivityLogItem[];
    }
    if (meta.question_card && typeof meta.question_card === 'object') {
      msgObj.question_card = meta.question_card;
    }
    this._chatLog.push(msgObj);
    this._chatTotalCount += 1;
    this._updateTabStyles();
    if (this._activeTab === 'chat' && !this._historyOpen) {
      this.render();
    }
  }

  private _makeWindowEntry(w: WindowInfo): WindowContextEntry {
    return {
      window_id: w.id,
      owner: w.owner,
      readable: w.readable || w.owner !== 'OWNER_USER',
      app_id: w.appId,
      title: w.title,
      login_session: this._shellLoginSessionId,
    };
  }

  private _filterLiveEntries(raw: WindowContextEntry[] | undefined): WindowContextEntry[] {
    if (!Array.isArray(raw) || raw.length === 0) return [];
    const liveById = new Map<number, WindowInfo>();
    for (const w of this._compositor.getManagedWindows()) {
      if (!this._handover.isParkedOriginal(w.id) && !this._compositor.isBoostExcludedApp(w.appId)) {
        liveById.set(w.id, w);
      }
    }
    const out: WindowContextEntry[] = [];
    for (const e of raw) {
      if (!e || e.login_session !== this._shellLoginSessionId) continue;
      const live = liveById.get(Number(e.window_id));
      if (!live) continue;
      if (e.app_id && live.appId && e.app_id !== live.appId) continue;
      if (e.owner === 'OWNER_USER' && !e.readable) continue;
      out.push({
        window_id: live.id,
        owner: e.owner,
        readable: Boolean(e.readable) || e.owner !== 'OWNER_USER',
        app_id: live.appId,
        title: live.title,
        login_session: this._shellLoginSessionId,
      });
    }
    return out;
  }

  private _buildEffectiveWindowMap(): Map<number, { owner: AiOwner; readable: boolean }> {
    const target = new Map<number, { owner: AiOwner; readable: boolean }>();
    for (const [wid, e] of this._sessionWindows.entries()) {
      target.set(wid, { owner: e.owner, readable: e.readable || e.owner !== 'OWNER_USER' });
    }
    // Global windows ALWAYS take precedence with fixed permissions across all sessions
    for (const [wid, e] of this._globalWindows.entries()) {
      target.set(wid, { owner: e.owner, readable: e.readable || e.owner !== 'OWNER_USER' });
    }
    return target;
  }

  private _applyActiveWindowContextToCompositor(): void {
    const target = this._buildEffectiveWindowMap();
    if (this._compositor.isBoostActive()) {
      this._compositor.replaceBoostSnapshot(target);
      return;
    }
    const bgProtected = this._backgroundLockedWindowIds();
    this._applyingWindowContext = true;
    try {
      this._compositor.applyWindowContextMap(target, bgProtected);
    } finally {
      this._applyingWindowContext = false;
    }
  }

  private _persistSessionWindows(threadId = this._activeThreadId): void {
    if (!threadId) return;
    const list = Array.from(this._sessionWindows.values());
    const cached = this._chatThreads.find((t) => t.id === threadId);
    if (cached) {
      cached.window_contexts = list;
      cached.window_count = list.length;
    }
    this._daemon.setChatWindows(threadId, list).catch(() => {});
  }

  private _persistGlobalWindows(): void {
    const list = Array.from(this._globalWindows.values());
    this._daemon.setGlobalWindows(list).catch(() => {});
  }

  private _syncLiveWindowsToActiveContext(): void {
    if (this._applyingWindowContext || !this._contextBootstrapped || this._compositor.isBoostActive()) {
      return;
    }

    const liveWins = this._compositor
      .getManagedWindows()
      .filter((w) => !this._handover.isParkedOriginal(w.id) && !this._compositor.isBoostExcludedApp(w.appId));
    const liveIds = new Set<number>(liveWins.map((w) => w.id));

    let globalDirty = false;
    let sessionDirty = false;

    for (const wid of Array.from(this._globalWindows.keys())) {
      if (!liveIds.has(wid)) {
        this._globalWindows.delete(wid);
        this._pendingGlobalIds.delete(wid);
        globalDirty = true;
      }
    }
    for (const wid of Array.from(this._sessionWindows.keys())) {
      if (!liveIds.has(wid)) {
        this._sessionWindows.delete(wid);
        sessionDirty = true;
      }
    }

    const bgLocked = this._backgroundLockedWindowIds();
    for (const w of liveWins) {
      // Never attribute windows actively locked by a background running thread into the active viewed thread
      if (bgLocked.has(w.id)) {
        continue;
      }
      const isActive = w.owner !== 'OWNER_USER' || w.readable;
      if (this._pendingGlobalIds.has(w.id) && isActive) {
        this._pendingGlobalIds.delete(w.id);
        this._globalWindows.set(w.id, this._makeWindowEntry(w));
        globalDirty = true;
        if (this._sessionWindows.delete(w.id)) {
          sessionDirty = true;
        }
        continue;
      }

      const prevGlobal = this._globalWindows.get(w.id);
      if (prevGlobal) {
        if (!isActive) {
          this._globalWindows.delete(w.id);
          globalDirty = true;
        } else if (
          prevGlobal.owner !== w.owner ||
          prevGlobal.readable !== (w.readable || w.owner !== 'OWNER_USER') ||
          prevGlobal.title !== w.title
        ) {
          this._globalWindows.set(w.id, this._makeWindowEntry(w));
          globalDirty = true;
        }
        if (this._sessionWindows.delete(w.id)) {
          sessionDirty = true;
        }
        continue;
      }

      const prevSession = this._sessionWindows.get(w.id);
      if (isActive) {
        if (
          !prevSession ||
          prevSession.owner !== w.owner ||
          prevSession.readable !== (w.readable || w.owner !== 'OWNER_USER') ||
          prevSession.title !== w.title
        ) {
          this._sessionWindows.set(w.id, this._makeWindowEntry(w));
          sessionDirty = true;
        }
      } else if (prevSession) {
        this._sessionWindows.delete(w.id);
        sessionDirty = true;
      }
    }

    if (globalDirty) {
      this._persistGlobalWindows();
    }
    if (sessionDirty) {
      this._persistSessionWindows();
    }
  }

  private _toggleWindowGlobal(w: WindowInfo): void {
    if (this._compositor.isBoostExcludedApp(w.appId)) return;

    if (this._globalWindows.has(w.id)) {
      // Turning Global OFF keeps the window in the current session only (stopped from following other sessions)
      this._globalWindows.delete(w.id);
      this._pendingGlobalIds.delete(w.id);
      if (w.owner !== 'OWNER_USER' || w.readable) {
        this._sessionWindows.set(w.id, this._makeWindowEntry(w));
      }
      this._persistGlobalWindows();
      this._persistSessionWindows();
      this.render();
      this._renderChatContextChips();
      return;
    }

    // Turning Global ON: if currently USER/unreadable, hand over as OWNER_SHARED + Global automatically
    if (w.owner === 'OWNER_USER' && !w.readable) {
      this._pendingGlobalIds.add(w.id);
      this._requestWindowOwnerChange(w, 'OWNER_SHARED');
      return;
    }

    this._sessionWindows.delete(w.id);
    this._globalWindows.set(w.id, this._makeWindowEntry(w));
    this._persistGlobalWindows();
    this._persistSessionWindows();
    this.render();
    this._renderChatContextChips();
  }

  private _detachWindowFromSession(w: WindowInfo): void {
    if (this._globalWindows.has(w.id) || this._compositor.isBoostActive()) return;
    if (w.owner !== 'OWNER_USER') {
      this._compositor.setWindowReadable(w.id, false);
      this._requestWindowOwnerChange(w, 'OWNER_USER');
    } else if (w.readable) {
      this._compositor.setWindowReadable(w.id, false);
    }
  }

  private _liveWindowCountForThread(t: {
    id: string;
    window_contexts?: WindowContextEntry[];
  }): number {
    if (t.id === this._activeThreadId) {
      return this._sessionWindows.size + this._globalWindows.size;
    }
    const sessionIds = new Set<number>(
      this._filterLiveEntries(t.window_contexts).map((e) => e.window_id)
    );
    for (const gid of this._globalWindows.keys()) {
      sessionIds.add(gid);
    }
    return sessionIds.size;
  }

  private _normalizeThreadInstructions(raw?: ChatThreadInstructions): ChatThreadInstructions {
    const overrides: Record<string, boolean> = {};
    if (raw && raw.rule_overrides && typeof raw.rule_overrides === 'object') {
      for (const [k, v] of Object.entries(raw.rule_overrides)) {
        if (k) overrides[k] = Boolean(v);
      }
    }
    const rawOverlay = raw?.allow_overlay;
    const allowOverlay: boolean | null =
      rawOverlay === true ? true : rawOverlay === false ? false : null;
    const rawAuto = raw?.autonomous_mode;
    const autonomousMode: boolean | null =
      rawAuto === true ? true : rawAuto === false ? false : null;
    return {
      disable_global: Boolean(raw?.disable_global),
      rule_overrides: overrides,
      custom_text: String(raw?.custom_text ?? ''),
      allow_overlay: allowOverlay,
      autonomous_mode: autonomousMode,
    };
  }

  private _getGlobalOverlayDefault(): boolean {
    return this._policy?.windows?.ai_overlay_default !== false;
  }

  private _getEffectiveOverlayAllowed(): boolean {
    const ov = this._threadInstructions.allow_overlay;
    if (ov === true || ov === false) return ov;
    return this._getGlobalOverlayDefault();
  }

  private _getGlobalAutonomousDefault(): boolean {
    return Boolean(this._policy?.agent?.autonomous_default);
  }

  private _getEffectiveAutonomousMode(): boolean {
    const am = this._threadInstructions.autonomous_mode;
    if (am === true || am === false) return am;
    return this._getGlobalAutonomousDefault();
  }

  private _isInstEntryFocused(): boolean {
    if (!this._instEntry || this._instEntry.is_destroyed?.()) return false;
    const focus = global.stage.get_key_focus?.();
    return Boolean(focus && (focus === this._instEntry || focus === this._instEntry.clutter_text));
  }

  private _cancelInstSaveTimer(): void {
    if (this._instSaveTimerId) {
      GLib.source_remove(this._instSaveTimerId);
      this._instSaveTimerId = 0;
    }
  }

  private _setInstStatusText(key: string): void {
    if (this._instStatusLabel && !this._instStatusLabel.is_destroyed?.()) {
      this._instStatusLabel.text = key ? this._t(key) : '';
    }
  }

  private _scheduleThreadInstructionsSave(): void {
    this._cancelInstSaveTimer();
    this._setInstStatusText('chat.inst_saving');
    this._instSaveTimerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 600, () => {
      this._instSaveTimerId = 0;
      this._flushThreadInstructionsNow();
      return GLib.SOURCE_REMOVE;
    });
  }

  private _flushThreadInstructionsNow(targetThreadId?: string, force = false): Promise<void> {
    this._cancelInstSaveTimer();
    if (this._instEntry && !this._instEntry.is_destroyed?.()) {
      const liveText = this._instEntry.get_text();
      if (liveText !== this._threadInstructions.custom_text) {
        this._threadInstructions.custom_text = liveText;
        this._instEntryDirty = true;
      }
    }
    const tid = targetThreadId ?? this._activeThreadId;
    if (!tid || (!this._instEntryDirty && !force)) {
      return Promise.resolve();
    }
    this._instEntryDirty = false;
    const snapshot: ChatThreadInstructions = {
      disable_global: Boolean(this._threadInstructions.disable_global),
      rule_overrides: { ...this._threadInstructions.rule_overrides },
      custom_text: this._threadInstructions.custom_text,
      allow_overlay:
        this._threadInstructions.allow_overlay === true
          ? true
          : this._threadInstructions.allow_overlay === false
            ? false
            : null,
      autonomous_mode:
        this._threadInstructions.autonomous_mode === true
          ? true
          : this._threadInstructions.autonomous_mode === false
            ? false
            : null,
    };
    this._setInstStatusText('chat.inst_saving');
    return this._daemon
      .setChatInstructions(tid, snapshot)
      .then(() => {
        this._setInstStatusText('chat.inst_saved');
        this._updateChatComposerControls();
      })
      .catch((e) => {
        logError(e, 'Muta: setChatInstructions failed');
      });
  }

  private _activeInstructionSummary(): {
    activeCount: number;
    hasThreadCustom: boolean;
    hasOverrides: boolean;
    modeModified: boolean;
  } {
    const rules = this._instructionsConfig.rules || [];
    const ti = this._threadInstructions;
    let activeCount = 0;
    if (!ti.disable_global) {
      for (const r of rules) {
        const eff = Object.prototype.hasOwnProperty.call(ti.rule_overrides, r.id)
          ? ti.rule_overrides[r.id]
          : r.enabled;
        if (!eff) continue;
        if (r.scope === 'boost' && !this._boostActive) continue;
        if (!String(r.content || '').trim()) continue;
        activeCount++;
      }
    }
    const hasCustomText = Boolean(ti.custom_text.trim());
    if (hasCustomText) {
      activeCount++;
    }
    const hasOverlayOverride =
      ti.allow_overlay === true || ti.allow_overlay === false;
    const hasAutoOverride =
      ti.autonomous_mode === true || ti.autonomous_mode === false;
    const hasOverrides =
      ti.disable_global ||
      Object.keys(ti.rule_overrides).length > 0 ||
      hasOverlayOverride ||
      hasAutoOverride;
    const hasThreadCustom = hasOverrides || hasCustomText;
    const modeModified = this._instructionsConfig.system_prompt_mode !== 'append';
    return { activeCount, hasThreadCustom, hasOverrides, modeModified };
  }

  private _applyLoadedThread(
    thread: {
      id: string;
      title: string;
      messages: ChatMessage[];
      window_contexts?: WindowContextEntry[];
      instructions?: ChatThreadInstructions;
      runtime?: ThreadRuntimeState;
    },
    applyWindows = true
  ): void {
    this._activeThreadId = thread.id || '';
    this._activeThreadTitle = thread.title || '新しいチャット';
    const allMsgs: ChatMessage[] = (thread.messages || []).map((m, idx) => ({
      id: m.id || `m_${idx}`,
      role: m.role,
      text: m.text,
      timestamp: m.timestamp || '',
      meta: m.meta || {},
      activity_log: Array.isArray(m.activity_log) ? m.activity_log : undefined,
      question_card: m.question_card && typeof m.question_card === 'object' ? m.question_card : undefined,
    }));
    const INITIAL_PAGE = 50;
    this._chatTotalCount = allMsgs.length;
    if (allMsgs.length > INITIAL_PAGE) {
      this._chatLoadedStartIndex = allMsgs.length - INITIAL_PAGE;
      this._chatLog = allMsgs.slice(this._chatLoadedStartIndex);
    } else {
      this._chatLoadedStartIndex = 0;
      this._chatLog = allMsgs;
    }
    this._loadingOlderMessages = false;
    this._pendingWindowConflict = null;

    if (thread.runtime && this._activeThreadId) {
      this._threadStates.set(this._activeThreadId, thread.runtime);
    }

    this._cancelInstSaveTimer();
    this._instEntryDirty = false;
    this._threadInstructions = this._normalizeThreadInstructions(thread.instructions);

    if (applyWindows) {
      const restored = this._filterLiveEntries(thread.window_contexts);
      this._sessionWindows.clear();
      for (const e of restored) {
        if (!this._globalWindows.has(e.window_id)) {
          this._sessionWindows.set(e.window_id, e);
        }
      }
      this._applyActiveWindowContextToCompositor();
    }

    this._syncThinkingFromActiveState();
    this._updateChatTopBar();
    this._updateChatComposerControls();
    if (this._instructionsDrawerOpen) {
      this._renderActiveDrawer();
    }
    this.render();
  }

  private _loadOlderChatMessages(): void {
    if (this._loadingOlderMessages || this._chatLoadedStartIndex <= 0 || !this._activeThreadId) {
      return;
    }
    this._loadingOlderMessages = true;
    const tid = this._activeThreadId;
    const beforeIdx = this._chatLoadedStartIndex;
    this._daemon
      .getChatThreadMessages(tid, beforeIdx, 50)
      .then((page) => {
        if (tid !== this._activeThreadId) return;
        const older = (page.messages || []).map((m, idx) => ({
          id: m.id || `m_${page.start_index + idx}`,
          role: m.role,
          text: m.text,
          timestamp: m.timestamp || '',
          meta: m.meta || {},
          activity_log: Array.isArray(m.activity_log) ? m.activity_log : undefined,
          question_card: m.question_card && typeof m.question_card === 'object' ? m.question_card : undefined,
        }));
        this._chatLog = [...older, ...this._chatLog];
        this._chatLoadedStartIndex = page.start_index;
        this._chatTotalCount = Math.max(this._chatTotalCount, page.total_count);
      })
      .catch((e) => logError(e, 'Muta: getChatThreadMessages failed'))
      .finally(() => {
        this._loadingOlderMessages = false;
        if (this._activeTab === 'chat' && !this._historyOpen) {
          this.render();
        }
      });
  }

  private _loadActiveChatThread(initialBootstrap = false): void {
    Promise.all([
      this._daemon.getGlobalWindows().catch(() => [] as WindowContextEntry[]),
      this._daemon.getChatThread(''),
    ])
      .then(([globals, t]) => {
        if (initialBootstrap || !this._contextBootstrapped) {
          this._globalWindows.clear();
          for (const e of this._filterLiveEntries(globals)) {
            this._globalWindows.set(e.window_id, e);
          }
          const restoredSession = this._filterLiveEntries(t.window_contexts);
          const hasPersistedForThisLogin =
            this._globalWindows.size > 0 || restoredSession.length > 0;

          if (!this._contextBootstrapped && !hasPersistedForThisLogin && !this._compositor.isBoostActive()) {
            // Preserve any windows already manually assigned before daemon finished starting
            this._contextBootstrapped = true;
            this._applyLoadedThread(t, false);
            this._syncLiveWindowsToActiveContext();
            return;
          }
          this._contextBootstrapped = true;
          this._applyLoadedThread(t, true);
          return;
        }
        this._applyLoadedThread(t, true);
      })
      .catch(() => {
        this._contextBootstrapped = true;
      });
  }

  private _computeChatThreadsSignature(
    activeId: string,
    threads: typeof this._chatThreads
  ): string {
    return JSON.stringify([
      activeId,
      Array.from(this._globalWindows.keys()),
      threads.map((t) => {
        const rt = this._threadStates.get(t.id);
        return [
          t.id,
          t.title,
          t.updated_at,
          t.message_count,
          this._liveWindowCountForThread(t),
          t.preview,
          t.driver,
          t.has_backend_session,
          Boolean(t.has_custom_instructions),
          Boolean(t.pinned),
          t.expires_in_days ?? null,
          rt?.state ?? t.runtime_state ?? 'idle',
          Boolean(rt?.unread ?? t.unread),
          Boolean(rt?.pending_question ?? t.has_pending_question),
        ];
      }),
    ]);
  }

  private _selectChatThread(threadId: string): void {
    if (!threadId || this._selectingThreadId === threadId) return;
    this._flushThreadInstructionsNow(this._activeThreadId);
    if (this._instructionsDrawerOpen) {
      this._instructionsDrawerOpen = false;
      this._renderActiveDrawer();
    }
    if (this._activeThreadId && this._contextBootstrapped && !this._compositor.isBoostActive()) {
      this._persistSessionWindows(this._activeThreadId);
    }
    this._selectingThreadId = threadId;
    this._historyCardPressing = false;
    this._historyRefreshGen++;
    this._stopThinking();
    this._daemon
      .selectChatThread(threadId)
      .then((loaded) => {
        if (this._selectingThreadId !== threadId) return;
        this._selectingThreadId = '';
        this._historyOpen = false;
        this._applyLoadedThread(loaded, true);
      })
      .catch((e) => {
        if (this._selectingThreadId === threadId) {
          this._selectingThreadId = '';
        }
        logError(e, 'Muta: selectChatThread failed');
      });
  }

  private _refreshChatThreads(): void {
    const gen = ++this._historyRefreshGen;
    this._daemon
      .listChatThreads()
      .then((res) => {
        if (gen !== this._historyRefreshGen || this._selectingThreadId) return;
        const nextActiveId = res.active_id || this._activeThreadId;
        const nextThreads = Array.isArray(res.threads) ? res.threads : [];
        const nextSig = this._computeChatThreadsSignature(nextActiveId, nextThreads);
        const changed = nextSig !== this._historyRenderSig;
        if (res.active_id) this._activeThreadId = res.active_id;
        this._chatThreads = nextThreads;
        if (changed && !this._historyCardPressing && this._historyOpen) {
          this.render();
        }
      })
      .catch(() => {});
  }

  private _startNewChatThread(): void {
    this._flushThreadInstructionsNow(this._activeThreadId);
    if (this._activeThreadId && this._contextBootstrapped && !this._compositor.isBoostActive()) {
      this._persistSessionWindows(this._activeThreadId);
    }
    this._stopThinking();
    this._selectingThreadId = '';
    this._historyRefreshGen++;
    this._historyOpen = false;
    this._pickerOpen = false;
    this._instructionsDrawerOpen = false;
    this._renderActiveDrawer();
    this._daemon
      .createChatThread()
      .then((t) => {
        this._applyLoadedThread(t, true);
        this._refreshChatThreads();
      })
      .catch(() => {
        this._chatLog = [];
        this._activeThreadTitle = '新しいチャット';
        this._threadInstructions = this._normalizeThreadInstructions();
        this._sessionWindows.clear();
        this._applyActiveWindowContextToCompositor();
        this._updateChatComposerControls();
        this.render();
      });
  }

  /** Lightweight window-list change hook so Chat Markdown/Math widgets are not rebuilt on window events. */
  onWindowsChanged(): void {
    this._syncLiveWindowsToActiveContext();
    this._updateTabStyles();
    if (this._historyOpen) {
      if (!this._historyCardPressing) {
        this.render();
      }
      return;
    }
    if (this._activeTab === 'windows') {
      this.render();
    } else if (this._activeTab === 'chat') {
      this._renderChatContextChips();
    }
  }

  render(): void {
    if (!this._bodyBox) return;
    const prevVadj =
      this._bodyScroll?.vadjustment ?? this._bodyScroll?.get_vscroll_bar?.()?.adjustment;
    this._lastBodyScrollVal = prevVadj ? prevVadj.value : 0;
    this._bodyBox.destroy_all_children();
    this._updateHeaderLabels();
    this._updateChatTopBar();
    this._updateTabStyles();
    this._refreshLocalizedStaticControls();

    if (this._chatTopBar) {
      this._chatTopBar.visible = true;
    }
    if (this._tabBar) {
      this._tabBar.visible = !this._historyOpen;
    }
    if (this._consoleTopBar) {
      this._consoleTopBar.visible = this._activeTab === 'console' && !this._historyOpen;
    }
    if (this._footerBox) {
      this._footerBox.visible = this._activeTab === 'chat' && !this._historyOpen;
    }
    if (this._consoleFooter) {
      this._consoleFooter.visible = this._activeTab === 'console' && !this._historyOpen;
    }

    if (this._historyOpen) {
      this._hideContextOverlay();
      this._renderChatHistoryView();
      return;
    }

    if (this._activeTab === 'windows') {
      this._renderWindowsTab();
    } else if (this._activeTab === 'console') {
      this._renderConsoleTab();
    } else {
      this._renderChatTab();
    }
  }

  private _sendChatPrompt(rawText: string, conflictMode: 'ask' | 'wait' | 'exclude' = 'ask'): void {
    const text = rawText.trim();
    if (!text) return;
    const savePromise = this._flushThreadInstructionsNow();
    if (this._chatEntry && conflictMode === 'ask') {
      this._chatEntry.set_text('');
    }
    this._pickerOpen = false;
    this._instructionsDrawerOpen = false;
    this._historyOpen = false;
    this._pendingWindowConflict = null;
    this._renderActiveDrawer();
    this._updateChatComposerControls();

    const activeState = this._activeThreadState();
    const tid = this._activeThreadId;

    // 1. If waiting for a user question/action, route chat input directly as the answer!
    if (activeState?.pending_question && tid) {
      const q = activeState.pending_question;
      const status = q.kind === 'action' ? 'completed' : 'answered';
      this._daemon
        .resolveUserQuestion(q.question_id, { status, answer: text, selected_choice: '' })
        .catch((err) => {
          this.appendChatMessage('system', `Failed to send reply: ${err}`, { status: 'error' });
        });
      return;
    }

    // 2. If active thread is currently running, append to mid-run queue card (never cancels!)
    if (activeState?.state === 'running' && tid) {
      this._daemon
        .queueChatMessage(tid, text)
        .catch((err) => {
          this.appendChatMessage('system', `Failed to queue message: ${err}`, { status: 'error' });
        });
      return;
    }

    // 3. Normal or queued start: compute attached windows (excluding windows locked by background threads only when user chooses 'exclude')
    const aiIds = this._compositor
      .getManagedWindows()
      .filter((w) => {
        if (this._handover.isParkedOriginal(w.id) || this._compositor.isBoostExcludedApp(w.appId)) {
          return false;
        }
        if (this._compositor.isBoostActive()) {
          return w.owner !== 'OWNER_USER' || w.readable;
        }
        return this._sessionWindows.has(w.id) || this._globalWindows.has(w.id) || (w.owner !== 'OWNER_USER' || w.readable);
      })
      .map((w) => w.id);

    savePromise.finally(() => {
      this._daemon
        .submitChatToThread(tid, text, aiIds, conflictMode)
        .then((res) => {
          if (res.status === 'window_conflict' && Array.isArray(res.conflicts) && res.conflicts.length > 0) {
            this._pendingWindowConflict = {
              threadId: res.thread_id || tid,
              text,
              attachedWindowIds: aiIds,
              conflicts: res.conflicts,
            };
            this.render();
            return;
          }
          if (res.thread_id && !this._activeThreadId) {
            this._activeThreadId = res.thread_id;
          }
          if (res.status === 'started' || res.status === 'queued') {
            if (this._activeThreadTitle === '新しいチャット') {
              const oneLine = text.replace(/\s+/g, ' ');
              this._activeThreadTitle = oneLine.length <= 42 ? oneLine : `${oneLine.slice(0, 41)}…`;
            }
            this.appendChatMessage('user', text, { thread_id: this._activeThreadId });
          }
        })
        .catch((err) => {
          this._stopThinking();
          this.appendChatMessage('system', `Failed to send: ${err}`, { status: 'error' });
        });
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
    if (this._chatInstBtn && !this._chatInstBtn.is_destroyed?.()) {
      const summary = this._activeInstructionSummary();
      const baseLbl = this._t('chat.inst_pill');
      const countPart = summary.activeCount > 0 ? ` (${summary.activeCount})` : '';
      const dotPart = summary.hasThreadCustom ? ' •' : '';
      this._chatInstBtn.label = `${baseLbl}${countPart}${dotPart} ${this._instructionsDrawerOpen ? '▴' : '▾'}`;
      const highlighted = summary.activeCount > 0 || summary.hasThreadCustom || summary.modeModified;
      this._chatInstBtn.style_class = highlighted
        ? 'muta-inst-pill muta-inst-pill-active'
        : 'muta-inst-pill';
    }
    if (this._chatSendBtn && !this._chatSendBtn.is_destroyed?.()) {
      const hasDraft = Boolean(this._chatEntry && !this._chatEntry.is_destroyed?.() && this._chatEntry.get_text().trim().length > 0);
      const showStop = this._isThinking && !hasDraft;
      if (this._chatSendIcon && !this._chatSendIcon.is_destroyed?.()) {
        this._chatSendIcon.icon_name = showStop
          ? 'media-playback-stop-symbolic'
          : 'go-up-symbolic';
      }
      this._chatSendBtn.style_class = showStop
        ? 'muta-chat-send muta-chat-send-stop'
        : 'muta-chat-send';
    }
  }

  private _estimateTextPx(text: string, fontSizePx: number): number {
    let units = 0;
    for (const ch of text) {
      const cp = ch.codePointAt(0) ?? 32;
      units += cp > 0x2e80 ? 1.02 : 0.6;
    }
    return Math.ceil(units * fontSizePx);
  }

  private _truncateToPx(text: string, maxPx: number, fontSizePx: number): { text: string; truncated: boolean } {
    if (this._estimateTextPx(text, fontSizePx) <= maxPx) {
      return { text, truncated: false };
    }
    const ellipsisPx = Math.ceil(fontSizePx * 0.9);
    const budget = Math.max(fontSizePx * 2, maxPx - ellipsisPx);
    let acc = 0;
    let out = '';
    for (const ch of text) {
      const cp = ch.codePointAt(0) ?? 32;
      const w = (cp > 0x2e80 ? 1.02 : 0.6) * fontSizePx;
      if (acc + w > budget && out.length > 0) {
        return { text: `${out}…`, truncated: true };
      }
      out += ch;
      acc += w;
    }
    return { text, truncated: false };
  }

  private _renderChatContextChips(): void {
    if (!this._chatContextBox || this._chatContextBox.is_destroyed?.()) return;
    this._chatContextBox.destroy_all_children();

    const visibleWins = this._compositor
      .getManagedWindows()
      .filter((w) => !this._handover.isParkedOriginal(w.id) && (w.owner !== 'OWNER_USER' || w.readable));

    this._chatContextWindows = visibleWins;

    if (visibleWins.length === 0) {
      this._chatContextNeedsOverlay = false;
      this._hideContextOverlay();
      this._chatContextBox.add_child(
        new St.Label({
          text: this._t('chat.ctx_none'),
          style_class: 'muta-chat-context-muted',
        })
      );
      return;
    }

    const chipFontPx = Math.max(9, this._fontSize * 0.84);
    const availPx = Math.max(180, this._width - 24);
    const baseChipChromePx = 30; // horizontal padding + border + dot + inner spacing
    const gapPx = 5;
    const moreBadgeReservePx = 38;
    const isBoost = this._compositor.isBoostActive();
    const maxChipTextPx =
      visibleWins.length === 1
        ? Math.max(90, availPx - baseChipChromePx - 20)
        : Math.max(58, Math.min(108, Math.floor((availPx - moreBadgeReservePx) / 2) - baseChipChromePx - 12));

    let usedPx = 0;
    let shownCount = 0;
    let anyTruncated = false;

    for (let idx = 0; idx < visibleWins.length; idx++) {
      const w = visibleWins[idx];
      const isGlobal = this._globalWindows.has(w.id);
      const canDetach = !isGlobal && !isBoost;
      const chipChromePx = baseChipChromePx + (isGlobal ? 15 : 0) + (canDetach ? 16 : 0);
      const remainingAfter = visibleWins.length - (idx + 1);
      const reserve = remainingAfter > 0 ? moreBadgeReservePx + gapPx : 0;
      const roomForThis = availPx - usedPx - reserve - (shownCount > 0 ? gapPx : 0);

      if (shownCount > 0 && roomForThis < chipChromePx + chipFontPx * 3) {
        break;
      }

      const maxTextForThis = Math.max(
        chipFontPx * 3,
        Math.min(maxChipTextPx, roomForThis - chipChromePx)
      );
      const { text: shortTitle, truncated } = this._truncateToPx(w.title, maxTextForThis, chipFontPx);
      if (truncated) anyTruncated = true;

      const dotCls =
        w.owner === 'OWNER_AI'
          ? 'muta-chip-dot-ai'
          : w.owner === 'OWNER_SHARED'
            ? w.paused
              ? 'muta-chip-dot-paused'
              : 'muta-chip-dot-shared'
            : 'muta-chip-dot-read';

      const chip = new St.BoxLayout({
        style_class: isGlobal ? 'muta-context-chip muta-context-chip-global' : 'muta-context-chip',
      });
      chip.add_child(new St.Label({ text: '●', style_class: dotCls }));
      if (isGlobal) {
        chip.add_child(new St.Label({ text: '🌐', style_class: 'muta-context-chip-global-icon' }));
      }
      chip.add_child(new St.Label({ text: shortTitle, style_class: 'muta-context-chip-label' }));
      if (canDetach) {
        const rmBtn = new St.Button({
          label: '×',
          style_class: 'muta-context-chip-remove',
          y_align: Clutter.ActorAlign.CENTER,
        });
        rmBtn.connect('clicked', () => this._detachWindowFromSession(w));
        chip.add_child(rmBtn);
      }
      this._chatContextBox.add_child(chip);

      usedPx += (shownCount > 0 ? gapPx : 0) + chipChromePx + this._estimateTextPx(shortTitle, chipFontPx);
      shownCount++;
    }

    const hiddenCount = visibleWins.length - shownCount;
    if (hiddenCount > 0) {
      this._chatContextBox.add_child(
        new St.Label({
          text: `+${hiddenCount}`,
          style_class: 'muta-context-more-chip',
        })
      );
    }

    this._chatContextNeedsOverlay = hiddenCount > 0 || anyTruncated;
    if (!this._chatContextNeedsOverlay) {
      this._hideContextOverlay();
    } else if (this._contextOverlayOpen) {
      this._renderContextOverlay();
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

  private _closeModelPicker(): void {
    if (!this._pickerOpen) return;
    this._pickerOpen = false;
    this._updateChatComposerControls();
    this._renderActiveDrawer();
  }

  private _closeInstructionsDrawer(): void {
    if (!this._instructionsDrawerOpen) return;
    this._flushThreadInstructionsNow();
    this._instructionsDrawerOpen = false;
    this._instEntry = null;
    this._instEntryScroll = null;
    this._instStatusLabel = null;
    this._updateChatComposerControls();
    this._renderActiveDrawer();
  }

  private _renderActiveDrawer(): void {
    if (this._pickerOpen) {
      this._renderModelPicker();
    } else if (this._instructionsDrawerOpen) {
      this._renderInstructionsDrawer();
    } else if (this._chatPickerBox && !this._chatPickerBox.is_destroyed?.()) {
      this._chatPickerBox.visible = false;
      this._chatPickerBox.destroy_all_children();
      this._instEntry = null;
      this._instEntryScroll = null;
      this._instStatusLabel = null;
    }
  }

  private _renderInstructionsDrawer(): void {
    if (!this._chatPickerBox || this._chatPickerBox.is_destroyed?.()) return;
    this._chatPickerBox.visible = this._instructionsDrawerOpen;
    this._chatPickerBox.destroy_all_children();
    this._instEntry = null;
    this._instEntryScroll = null;
    this._instStatusLabel = null;
    if (!this._instructionsDrawerOpen) return;

    const ti = this._threadInstructions;
    const rules = this._instructionsConfig.rules || [];

    // 1. Header: Title + Open Global Settings + Close
    const top = new St.BoxLayout({ style_class: 'muta-picker-header', x_expand: true });
    top.add_child(
      new St.Label({
        text: this._t('chat.inst_drawer_title'),
        style_class: 'muta-picker-title',
        x_expand: true,
        y_align: Clutter.ActorAlign.CENTER,
      })
    );
    const settingsBtn = new St.Button({
      child: new St.Icon({ icon_name: 'preferences-system-symbolic', style_class: 'muta-picker-icon' }),
      style_class: 'muta-picker-icon-btn',
    });
    settingsBtn.connect('clicked', () => {
      this._closeInstructionsDrawer();
      this._daemon.openSettings('instructions').catch((e) => logError(e, 'Muta: openSettings failed'));
    });
    const closeBtn = new St.Button({
      child: new St.Icon({ icon_name: 'window-close-symbolic', style_class: 'muta-picker-icon' }),
      style_class: 'muta-picker-icon-btn',
    });
    closeBtn.connect('clicked', () => this._closeInstructionsDrawer());
    top.add_child(settingsBtn);
    top.add_child(closeBtn);
    this._chatPickerBox.add_child(top);

    // 1b. Per-chat Window Overlay permission toggle (inherits global Settings default when null)
    const globalOverlayDefault = this._getGlobalOverlayDefault();
    const effOverlayAllowed = this._getEffectiveOverlayAllowed();
    const hasOverlayDelta = ti.allow_overlay === true || ti.allow_overlay === false;
    const overlayBtn = new St.Button({
      style_class: effOverlayAllowed ? 'muta-picker-item muta-picker-item-active' : 'muta-picker-item',
      x_expand: true,
    });
    const overlayRow = new St.BoxLayout({ style_class: 'muta-inst-rule-row', x_expand: true });
    overlayRow.add_child(
      new St.Label({
        text: effOverlayAllowed ? '☑' : '☐',
        style_class: effOverlayAllowed ? 'muta-picker-check' : 'muta-inst-check-off',
        y_align: Clutter.ActorAlign.CENTER,
      })
    );
    overlayRow.add_child(
      new St.Label({
        text: this._t('chat.inst_overlay_label'),
        style_class: 'muta-picker-item-label',
        x_expand: true,
        y_align: Clutter.ActorAlign.CENTER,
      })
    );
    overlayRow.add_child(
      new St.Label({
        text: effOverlayAllowed ? this._t('chat.inst_overlay_on') : this._t('chat.inst_overlay_off'),
        style_class: effOverlayAllowed
          ? 'muta-inst-tag muta-inst-tag-overlay-on'
          : 'muta-inst-tag muta-inst-tag-overlay-off',
        y_align: Clutter.ActorAlign.CENTER,
      })
    );
    if (hasOverlayDelta) {
      overlayRow.add_child(
        new St.Label({
          text: this._t('chat.inst_custom_tag'),
          style_class: 'muta-inst-tag',
          y_align: Clutter.ActorAlign.CENTER,
        })
      );
    }
    overlayBtn.set_child(overlayRow);
    overlayBtn.connect('clicked', () => {
      const nextVal = !effOverlayAllowed;
      ti.allow_overlay = nextVal === globalOverlayDefault ? null : nextVal;
      this._instEntryDirty = true;
      this._flushThreadInstructionsNow(this._activeThreadId, true);
      this._renderInstructionsDrawer();
    });
    this._chatPickerBox.add_child(overlayBtn);

    // 1c. Per-chat Autonomous Task Completion Mode toggle (inherits global Settings default when null)
    const globalAutoDefault = this._getGlobalAutonomousDefault();
    const effAutoMode = this._getEffectiveAutonomousMode();
    const hasAutoDelta = ti.autonomous_mode === true || ti.autonomous_mode === false;
    const autoBtn = new St.Button({
      style_class: effAutoMode ? 'muta-picker-item muta-picker-item-active' : 'muta-picker-item',
      x_expand: true,
    });
    const autoRow = new St.BoxLayout({ style_class: 'muta-inst-rule-row', x_expand: true });
    autoRow.add_child(
      new St.Label({
        text: effAutoMode ? '☑' : '☐',
        style_class: effAutoMode ? 'muta-picker-check' : 'muta-inst-check-off',
        y_align: Clutter.ActorAlign.CENTER,
      })
    );
    autoRow.add_child(
      new St.Label({
        text: this._t('chat.inst_auto_label'),
        style_class: 'muta-picker-item-label',
        x_expand: true,
        y_align: Clutter.ActorAlign.CENTER,
      })
    );
    autoRow.add_child(
      new St.Label({
        text: effAutoMode ? this._t('chat.inst_auto_on') : this._t('chat.inst_auto_off'),
        style_class: effAutoMode
          ? 'muta-inst-tag muta-inst-tag-auto-on'
          : 'muta-inst-tag muta-inst-tag-auto-off',
        y_align: Clutter.ActorAlign.CENTER,
      })
    );
    if (hasAutoDelta) {
      autoRow.add_child(
        new St.Label({
          text: this._t('chat.inst_custom_tag'),
          style_class: 'muta-inst-tag',
          y_align: Clutter.ActorAlign.CENTER,
        })
      );
    }
    autoBtn.set_child(autoRow);
    autoBtn.connect('clicked', () => {
      const nextVal = !effAutoMode;
      ti.autonomous_mode = nextVal === globalAutoDefault ? null : nextVal;
      this._instEntryDirty = true;
      this._flushThreadInstructionsNow(this._activeThreadId, true);
      this._renderInstructionsDrawer();
    });
    this._chatPickerBox.add_child(autoBtn);

    // 2. Global Rules section with per-thread delta toggles & one-click Mute Global / Reset
    const rulesHeader = new St.BoxLayout({ style_class: 'muta-inst-section-head', x_expand: true });
    rulesHeader.add_child(
      new St.Label({
        text: this._t('chat.inst_global_label'),
        style_class: 'muta-picker-sublabel',
        x_expand: true,
        y_align: Clutter.ActorAlign.CENTER,
      })
    );
    const hasOverrides =
      ti.disable_global || Object.keys(ti.rule_overrides).length > 0 || hasOverlayDelta || hasAutoDelta;
    if (hasOverrides) {
      const resetBtn = new St.Button({
        label: this._t('chat.inst_reset_global'),
        style_class: 'muta-inst-mini-btn',
      });
      resetBtn.connect('clicked', () => {
        ti.disable_global = false;
        ti.rule_overrides = {};
        ti.allow_overlay = null;
        ti.autonomous_mode = null;
        this._instEntryDirty = true;
        this._flushThreadInstructionsNow(this._activeThreadId, true);
        this._renderInstructionsDrawer();
      });
      rulesHeader.add_child(resetBtn);
    }
    if (rules.length > 0) {
      const muteBtn = new St.Button({
        label: this._t('chat.inst_mute_global'),
        style_class: ti.disable_global ? 'muta-inst-mini-btn muta-inst-mini-btn-active' : 'muta-inst-mini-btn',
      });
      muteBtn.connect('clicked', () => {
        ti.disable_global = !ti.disable_global;
        this._instEntryDirty = true;
        this._flushThreadInstructionsNow(this._activeThreadId, true);
        this._renderInstructionsDrawer();
      });
      rulesHeader.add_child(muteBtn);
    }
    this._chatPickerBox.add_child(rulesHeader);

    if (rules.length === 0) {
      const emptyBtn = new St.Button({
        style_class: 'muta-inst-empty-btn',
        x_expand: true,
      });
      const emptyLbl = new St.Label({
        text: this._t('chat.inst_global_empty'),
        style_class: 'muta-inst-empty-label',
        x_expand: true,
      });
      emptyLbl.clutter_text.line_wrap = true;
      emptyBtn.set_child(emptyLbl);
      emptyBtn.connect('clicked', () => {
        this._closeInstructionsDrawer();
        this._daemon.openSettings('instructions').catch((e) => logError(e, 'Muta: openSettings failed'));
      });
      this._chatPickerBox.add_child(emptyBtn);
    } else if (ti.disable_global) {
      const mutedLbl = new St.Label({
        text: this._t('chat.inst_muted_note'),
        style_class: 'muta-inst-empty-label',
        x_expand: true,
      });
      mutedLbl.clutter_text.line_wrap = true;
      this._chatPickerBox.add_child(mutedLbl);
    } else {
      const rulesScroll = new St.ScrollView({
        style_class: 'muta-inst-rules-scroll',
        x_expand: true,
        overlay_scrollbars: true,
      });
      const rulesList = new St.BoxLayout({ vertical: true, style_class: 'muta-picker-list', x_expand: true });
      for (const r of rules) {
        const hasDelta = Object.prototype.hasOwnProperty.call(ti.rule_overrides, r.id);
        const effEnabled = hasDelta ? ti.rule_overrides[r.id] : r.enabled;
        const itemBtn = new St.Button({
          style_class: effEnabled ? 'muta-picker-item muta-picker-item-active' : 'muta-picker-item',
          x_expand: true,
        });
        const row = new St.BoxLayout({ style_class: 'muta-inst-rule-row', x_expand: true });
        row.add_child(
          new St.Label({
            text: effEnabled ? '☑' : '☐',
            style_class: effEnabled ? 'muta-picker-check' : 'muta-inst-check-off',
            y_align: Clutter.ActorAlign.CENTER,
          })
        );
        const nameLbl = new St.Label({
          text: r.name,
          style_class: 'muta-picker-item-label',
          x_expand: true,
          y_align: Clutter.ActorAlign.CENTER,
        });
        nameLbl.clutter_text.line_wrap = false;
        row.add_child(nameLbl);
        if (r.scope === 'boost') {
          row.add_child(
            new St.Label({
              text: this._t('chat.inst_boost_tag'),
              style_class: this._boostActive
                ? 'muta-inst-tag muta-inst-tag-boost-on'
                : 'muta-inst-tag muta-inst-tag-boost',
              y_align: Clutter.ActorAlign.CENTER,
            })
          );
        }
        if (hasDelta) {
          row.add_child(
            new St.Label({
              text: this._t('chat.inst_custom_tag'),
              style_class: 'muta-inst-tag',
              y_align: Clutter.ActorAlign.CENTER,
            })
          );
        }
        itemBtn.set_child(row);
        itemBtn.connect('clicked', () => {
          const nextVal = !effEnabled;
          if (nextVal === r.enabled) {
            delete ti.rule_overrides[r.id];
          } else {
            ti.rule_overrides[r.id] = nextVal;
          }
          this._instEntryDirty = true;
          this._flushThreadInstructionsNow(this._activeThreadId, true);
          this._renderInstructionsDrawer();
        });
        rulesList.add_child(itemBtn);
      }
      rulesScroll.set_child(rulesList);
      this._chatPickerBox.add_child(rulesScroll);
    }

    // 3. Thread-Specific Addendum Section (Enter = newline, debounced auto-save + Clear button)
    const threadSec = new St.BoxLayout({
      vertical: true,
      style_class: 'muta-picker-effort-box',
      x_expand: true,
    });
    const threadHdr = new St.BoxLayout({ style_class: 'muta-inst-section-head', x_expand: true });
    threadHdr.add_child(
      new St.Label({
        text: this._t('chat.inst_thread_label'),
        style_class: 'muta-picker-sublabel',
        x_expand: true,
        y_align: Clutter.ActorAlign.CENTER,
      })
    );
    this._instStatusLabel = new St.Label({
      text: ti.custom_text.trim() ? this._t('chat.inst_saved') : '',
      style_class: 'muta-inst-status-label',
      y_align: Clutter.ActorAlign.CENTER,
    });
    threadHdr.add_child(this._instStatusLabel);

    const clearBtn = new St.Button({
      label: this._t('chat.inst_clear'),
      style_class: 'muta-inst-mini-btn',
      visible: Boolean(ti.custom_text.length > 0),
    });
    clearBtn.connect('clicked', () => {
      ti.custom_text = '';
      if (this._instEntry && !this._instEntry.is_destroyed?.()) {
        this._instEntry.set_text('');
      }
      clearBtn.visible = false;
      this._instEntryDirty = true;
      this._flushThreadInstructionsNow(this._activeThreadId, true);
    });
    threadHdr.add_child(clearBtn);
    threadSec.add_child(threadHdr);

    this._instEntryScroll = new St.ScrollView({
      style_class: 'muta-inst-entry-scroll',
      x_expand: true,
      y_expand: false,
      hscrollbar_policy: St.PolicyType.NEVER,
      vscrollbar_policy: St.PolicyType.AUTOMATIC,
      overlay_scrollbars: true,
      reactive: true,
    });
    this._instEntryScroll.connect('button-press-event', () => {
      this._instEntry?.clutter_text?.grab_key_focus();
      return Clutter.EVENT_PROPAGATE;
    });

    const entryWrap = new St.BoxLayout({ vertical: true, x_expand: true, y_expand: false });
    this._instEntry = new St.Entry({
      text: ti.custom_text,
      hint_text: this._t('chat.inst_thread_hint'),
      style_class: 'muta-inst-entry',
      x_expand: true,
      y_expand: false,
      y_align: Clutter.ActorAlign.START,
      can_focus: true,
      reactive: true,
    });
    const ct = this._instEntry.clutter_text;
    ct.single_line_mode = false;
    ct.activatable = false; // Enter inserts newline; IBus IME commit still handled first
    ct.line_wrap = true;
    ct.line_wrap_mode = 2; // Pango.WrapMode.WORD_CHAR
    ct.ellipsize = 0; // Pango.EllipsizeMode.NONE
    ct.y_align = Clutter.ActorAlign.START;
    try {
      this._instEntry.hint_actor?.set_y_align?.(Clutter.ActorAlign.START);
    } catch {
      // Ignore if hint_actor unavailable
    }

    this._instEntry.connect('button-press-event', () => {
      this._instEntry?.clutter_text?.grab_key_focus();
      return Clutter.EVENT_PROPAGATE;
    });
    ct.connect('text-changed', () => {
      if (!this._instEntry || this._instEntry.is_destroyed?.()) return;
      const val = this._instEntry.get_text();
      if (val === this._threadInstructions.custom_text) return;
      this._threadInstructions.custom_text = val;
      this._instEntryDirty = true;
      clearBtn.visible = val.length > 0;
      this._updateChatComposerControls();
      this._scheduleThreadInstructionsSave();
    });
    ct.connect('key-focus-out', () => {
      this._flushThreadInstructionsNow();
    });
    ct.connect_after('key-press-event', (_actor: any, ev: any) => {
      if (ev.get_key_symbol() === Clutter.KEY_Escape) {
        global.stage.set_key_focus(null);
        this._closeInstructionsDrawer();
        return Clutter.EVENT_STOP;
      }
      return Clutter.EVENT_PROPAGATE;
    });

    entryWrap.add_child(this._instEntry);
    this._instEntryScroll.set_child(entryWrap);
    threadSec.add_child(this._instEntryScroll);
    this._chatPickerBox.add_child(threadSec);
  }

  private _renderModelPicker(): void {
    if (!this._chatPickerBox || this._chatPickerBox.is_destroyed?.()) return;
    if (!this._pickerOpen) {
      if (this._instructionsDrawerOpen) {
        this._renderInstructionsDrawer();
      } else {
        this._chatPickerBox.visible = false;
        this._chatPickerBox.destroy_all_children();
      }
      return;
    }
    this._chatPickerBox.visible = true;
    this._chatPickerBox.destroy_all_children();

    // 1. Header + Refresh (Platform switching lives in Settings window)
    const top = new St.BoxLayout({ style_class: 'muta-picker-header', x_expand: true });
    top.add_child(
      new St.Label({ text: this._t('chat.picker_title'), style_class: 'muta-picker-title', x_expand: true })
    );
    const refreshBtn = new St.Button({
      child: this._modelsLoading
        ? new St.Label({ text: '…', y_align: Clutter.ActorAlign.CENTER })
        : new St.Icon({ icon_name: 'view-refresh-symbolic', style_class: 'muta-picker-icon' }),
      style_class: 'muta-picker-icon-btn',
    });
    refreshBtn.connect('clicked', () => this._loadAgentModels(true));
    const closeBtn = new St.Button({
      child: new St.Icon({ icon_name: 'window-close-symbolic', style_class: 'muta-picker-icon' }),
      style_class: 'muta-picker-icon-btn',
    });
    closeBtn.connect('clicked', () => {
      this._pickerOpen = false;
      this._updateChatComposerControls();
      this._renderModelPicker();
    });
    top.add_child(refreshBtn);
    top.add_child(closeBtn);
    this._chatPickerBox.add_child(top);

    // 2. Base Model List (grouped, separated from Thinking Level)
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
          this._selectModelId(preferred.id, !hasMultipleEfforts);
        }
      });
      listBox.add_child(itemBtn);
    }
    scroll.set_child(listBox);
    this._chatPickerBox.add_child(scroll);

    // 3. Dedicated Thinking Level segmented selector for the active base model
    const effortVariants = this._activeEffortVariants();
    if (effortVariants.length > 1) {
      const effSection = new St.BoxLayout({
        vertical: true,
        style_class: 'muta-picker-effort-box',
        x_expand: true,
      });
      effSection.add_child(
        new St.Label({ text: this._t('chat.thinking_level'), style_class: 'muta-picker-sublabel' })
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

  private _renderChatQueueCards(): void {
    if (!this._chatQueueBox || this._chatQueueBox.is_destroyed?.()) return;
    this._chatQueueBox.destroy_all_children();
    const st = this._activeThreadState();
    const items: QueuedChatMessage[] = st?.queued_messages || [];
    this._chatQueueBox.visible = items.length > 0;
    if (items.length === 0) return;

    this._chatQueueBox.add_child(
      new St.Label({
        text: this._t('chat.queued_header', { n: items.length }),
        style_class: 'muta-queue-header',
        x_expand: true,
      })
    );

    const tid = this._activeThreadId;
    items.forEach((item, idx) => {
      const card = new St.BoxLayout({ style_class: 'muta-queue-card', x_expand: true });
      card.add_child(
        new St.Label({
          text: `#${idx + 1}`,
          style_class: 'muta-queue-idx',
          y_align: Clutter.ActorAlign.CENTER,
        })
      );
      const previewText = item.text.replace(/\s+/g, ' ').trim();
      const shortPreview = previewText.length > 80 ? `${previewText.slice(0, 79)}…` : previewText;
      const lbl = new St.Label({
        text: shortPreview,
        style_class: 'muta-queue-text',
        x_expand: true,
        y_align: Clutter.ActorAlign.CENTER,
      });
      lbl.clutter_text.line_wrap = true;
      lbl.clutter_text.line_wrap_mode = 2;
      lbl.clutter_text.ellipsize = 0;
      card.add_child(lbl);

      const steerBtn = new St.Button({
        label: this._t('chat.queued_send_now'),
        style_class: 'muta-queue-steer-btn',
        y_align: Clutter.ActorAlign.CENTER,
      });
      steerBtn.connect('clicked', () => {
        if (!tid) return;
        this._daemon
          .steerChatThread(tid, item.id)
          .catch((e) => logError(e, 'Muta: steerChatThread failed'));
      });
      card.add_child(steerBtn);

      const delBtn = new St.Button({
        label: '×',
        style_class: 'muta-queue-del-btn',
        y_align: Clutter.ActorAlign.CENTER,
      });
      delBtn.connect('clicked', () => {
        if (!tid) return;
        this._daemon
          .cancelQueuedMessage(tid, item.id)
          .catch((e) => logError(e, 'Muta: cancelQueuedMessage failed'));
      });
      card.add_child(delBtn);

      this._chatQueueBox.add_child(card);
    });
  }

  private _buildChatFooter(): void {
    this._footerBox = new St.BoxLayout({
      vertical: true,
      style_class: 'muta-chat-composer',
      visible: false,
      x_expand: true,
      y_expand: false,
    });

    // Window context chips row (hover shows full floating overlay when truncated or +N)
    this._chatContextBox = new St.BoxLayout({
      style_class: 'muta-chat-context-row',
      x_expand: true,
      reactive: true,
      track_hover: true,
    });
    this._chatContextBox.connect('enter-event', () => {
      this._cancelContextOverlayHide();
      if (
        this._chatContextNeedsOverlay &&
        this._visible &&
        !this._pickerOpen &&
        !this._instructionsDrawerOpen &&
        !this._historyOpen &&
        !this._quickMenuOpen
      ) {
        this._scheduleContextOverlayShow();
      }
      return Clutter.EVENT_PROPAGATE;
    });
    this._chatContextBox.connect('leave-event', () => {
      this._cancelContextOverlayShow();
      this._scheduleContextOverlayHide();
      return Clutter.EVENT_PROPAGATE;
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

    // Mid-run append queue cards (with immediate steer & cancel buttons)
    this._chatQueueBox = new St.BoxLayout({
      vertical: true,
      style_class: 'muta-chat-queue-box',
      visible: false,
      x_expand: true,
    });
    this._footerBox.add_child(this._chatQueueBox);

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
      y_expand: false,
      reactive: true,
    });
    this._chatInputRow = inputRow;
    inputRow.connect('button-press-event', (_actor: any, ev: any) => {
      if (ev.get_source?.() !== this._chatSendBtn) {
        this._chatEntry?.clutter_text?.grab_key_focus();
      }
      return Clutter.EVENT_PROPAGATE;
    });

    this._chatInputScroll = new St.ScrollView({
      style_class: 'muta-chat-entry-scroll',
      x_expand: true,
      y_expand: false,
      hscrollbar_policy: St.PolicyType.NEVER,
      vscrollbar_policy: St.PolicyType.AUTOMATIC,
      overlay_scrollbars: true,
      reactive: true,
    });
    this._chatInputScroll.connect('button-press-event', () => {
      this._chatEntry?.clutter_text?.grab_key_focus();
      return Clutter.EVENT_PROPAGATE;
    });

    const entryWrap = new St.BoxLayout({
      vertical: true,
      x_expand: true,
      y_expand: false,
    });

    this._chatEntry = new St.Entry({
      hint_text: this._t('chat.entry_hint'),
      style_class: 'muta-chat-entry',
      x_expand: true,
      y_expand: false,
      y_align: Clutter.ActorAlign.START,
      can_focus: true,
      reactive: true,
    });
    const ct = this._chatEntry.clutter_text;
    ct.single_line_mode = false;
    ct.activatable = true;
    ct.line_wrap = true;
    ct.line_wrap_mode = 2; // Pango.WrapMode.WORD_CHAR
    ct.ellipsize = 0; // Pango.EllipsizeMode.NONE
    ct.y_align = Clutter.ActorAlign.START;
    try {
      this._chatEntry.hint_actor?.set_y_align?.(Clutter.ActorAlign.START);
    } catch {
      // Ignore if hint_actor unavailable
    }

    this._chatEntry.connect('button-press-event', () => {
      this._chatEntry.clutter_text.grab_key_focus();
      return Clutter.EVENT_PROPAGATE;
    });
    ct.connect('key-focus-in', () => {
      if (this._chatComposerCard && !this._chatComposerCard.is_destroyed?.()) {
        this._chatComposerCard.style_class = 'muta-composer-card muta-composer-card-focused';
      }
    });
    ct.connect('key-focus-out', () => {
      if (this._chatComposerCard && !this._chatComposerCard.is_destroyed?.()) {
        this._chatComposerCard.style_class = 'muta-composer-card';
      }
    });
    ct.connect('text-changed', () => {
      this._updateChatComposerControls();
      GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
        try {
          const vadj =
            this._chatInputScroll?.vadjustment ??
            this._chatInputScroll?.get_vscroll_bar?.()?.adjustment;
          if (vadj && vadj.upper > vadj.page_size) {
            vadj.value = vadj.upper - vadj.page_size;
          }
        } catch {
          // Ignore if destroyed
        }
        return GLib.SOURCE_REMOVE;
      });
    });

    const onSubmitOrStop = () => {
      const raw = this._chatEntry.get_text();
      if (raw.trim().length > 0) {
        this._sendChatPrompt(raw);
        return;
      }
      if (this._isThinking) {
        if (this._activeThreadId) {
          this._daemon.stopChatThread(this._activeThreadId).catch(() => {});
        } else {
          this._daemon.stopChat().catch(() => {});
        }
        this._stopThinking();
      }
    };

    // Use ClutterText's built-in `activate` signal (plain Enter with modifier 0)
    // instead of intercepting `key-press-event` before ClutterText's default handler,
    // so IME/IBus (e.g. Japanese conversion commit on Enter) always filters the key first.
    // Shift+Enter does not match the modifier-0 `activate` binding and falls through
    // to ClutterText's multi-line newline insertion (`single_line_mode = false`).
    ct.connect('activate', () => {
      const raw = this._chatEntry.get_text();
      if (raw.trim().length > 0) {
        this._sendChatPrompt(raw);
      }
    });
    ct.connect_after('key-press-event', (_actor: any, ev: any) => {
      if (ev.get_key_symbol() === Clutter.KEY_Escape) {
        global.stage.set_key_focus(null);
        return Clutter.EVENT_STOP;
      }
      return Clutter.EVENT_PROPAGATE;
    });

    this._chatSendIcon = new St.Icon({
      icon_name: 'go-up-symbolic',
      style_class: 'muta-send-icon',
      x_align: Clutter.ActorAlign.CENTER,
      y_align: Clutter.ActorAlign.CENTER,
    });
    this._chatSendBtn = new St.Button({
      child: this._chatSendIcon,
      style_class: 'muta-chat-send',
      y_align: Clutter.ActorAlign.END,
    });
    this._chatSendBtn.connect('clicked', onSubmitOrStop);

    entryWrap.add_child(this._chatEntry);
    this._chatInputScroll.set_child(entryWrap);
    inputRow.add_child(this._chatInputScroll);
    inputRow.add_child(this._chatSendBtn);
    card.add_child(inputRow);

    // Bottom micro-toolbar inside composer: Model selector pill + New Chat
    const bar = new St.BoxLayout({ style_class: 'muta-composer-bar', x_expand: true });
    this._chatModelBtn = new St.Button({
      label: this._currentModelLabel(),
      style_class: 'muta-model-pill',
    });
    this._chatModelBtn.connect('clicked', () => {
      if (this._instructionsDrawerOpen) {
        this._flushThreadInstructionsNow();
        this._instructionsDrawerOpen = false;
      }
      this._pickerOpen = !this._pickerOpen;
      if (this._pickerOpen) {
        this._hideContextOverlay();
      }
      this._updateChatComposerControls();
      if (this._pickerOpen && this._availableModels.length <= 1) {
        this._loadAgentModels(false);
      } else {
        this._renderActiveDrawer();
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

    // Custom Instructions drawer pill on the right of composer bar
    this._chatInstBtn = new St.Button({
      label: `${this._t('chat.inst_pill')} ▾`,
      style_class: 'muta-inst-pill',
    });
    this._chatInstBtn.connect('clicked', () => {
      if (this._instructionsDrawerOpen) {
        this._closeInstructionsDrawer();
        return;
      }
      this._pickerOpen = false;
      this._hideContextOverlay();
      this._instructionsDrawerOpen = true;
      this._updateChatComposerControls();
      this._renderActiveDrawer();
    });
    bar.add_child(this._chatInstBtn);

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
    this._consoleEntry.clutter_text.connect_after('key-press-event', (_actor: any, ev: any) => {
      if (ev.get_key_symbol() === Clutter.KEY_Escape) {
        global.stage.set_key_focus(null);
        return Clutter.EVENT_STOP;
      }
      return Clutter.EVENT_PROPAGATE;
    });
    const runCmd = () => {
      const cmd = this._consoleEntry.get_text().trim();
      if (!cmd) return;
      const sid = this._activeConsoleSessionId();
      this._consoleEntry.set_text('');
      this._appendActiveConsoleLog(`$ ${cmd}\n`, sid);
      this._consoleScrollPending = true;
      this.render();
      this._daemon
        .consoleExec(sid, cmd)
        .then((res) => {
          if (res.stdout) this._appendActiveConsoleLog(`${res.stdout}\n`, sid);
          if (res.stderr) this._appendActiveConsoleLog(`[stderr] ${res.stderr}\n`, sid);
          this._appendActiveConsoleLog(`[exit=${res.exitCode} cwd=${res.cwd}]\n`, sid);
          if (sid === this._activeConsoleSessionId()) {
            this._consoleScrollPending = true;
            this.render();
          }
        })
        .catch((err) => {
          this._appendActiveConsoleLog(`[error] ${err}\n`, sid);
          if (sid === this._activeConsoleSessionId()) {
            this._consoleScrollPending = true;
            this.render();
          }
        });
    };
    this._consoleEntry.clutter_text.connect('activate', runCmd);
    this._consoleRunBtn = new St.Button({
      label: this._t('con.run'),
      style_class: 'muta-btn muta-btn-active',
    });
    this._consoleRunBtn.connect('clicked', runCmd);

    inputRow.add_child(this._consoleEntry);
    inputRow.add_child(this._consoleRunBtn);
    this._consoleFooter.add_child(inputRow);
    this._root.add_child(this._consoleFooter);
  }

  private _scrollBodyToBottom(): void {
    GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
      try {
        const vadj = this._bodyScroll?.vadjustment ?? this._bodyScroll?.get_vscroll_bar?.()?.adjustment;
        if (vadj) {
          vadj.value = Math.max(0, vadj.upper - vadj.page_size);
        }
      } catch {
        // Ignore if scrollview destroyed
      }
      return GLib.SOURCE_REMOVE;
    });
  }

  private _restoreBodyScroll(val: number): void {
    GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
      try {
        const vadj = this._bodyScroll?.vadjustment ?? this._bodyScroll?.get_vscroll_bar?.()?.adjustment;
        if (vadj) {
          const maxVal = Math.max(0, vadj.upper - vadj.page_size);
          vadj.value = Math.min(val, maxVal);
        }
      } catch {
        // Ignore if scrollview destroyed
      }
      return GLib.SOURCE_REMOVE;
    });
  }

  private _raiseSidebarAboveChrome(): void {
    if (!this._root || this._root.is_destroyed?.()) return;
    const uiGroup = Main.layoutManager.uiGroup;
    if (!uiGroup || !uiGroup.contains(this._root)) return;
    if (uiGroup.contains(global.top_window_group)) {
      uiGroup.set_child_below_sibling(this._root, global.top_window_group);
    } else {
      uiGroup.set_child_above_sibling(this._root, null);
    }
    if (this._quickMenuBox && !this._quickMenuBox.is_destroyed?.() && uiGroup.contains(this._quickMenuBox)) {
      uiGroup.set_child_above_sibling(this._quickMenuBox, this._root);
    }
    if (
      this._contextOverlayBox &&
      !this._contextOverlayBox.is_destroyed?.() &&
      uiGroup.contains(this._contextOverlayBox)
    ) {
      uiGroup.set_child_above_sibling(this._contextOverlayBox, this._root);
    }
  }

  private _queueRaiseSidebarAboveChrome(): void {
    if (this._raiseIdleId) return;
    this._raiseIdleId = GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
      this._raiseIdleId = 0;
      this._raiseSidebarAboveChrome();
      return GLib.SOURCE_REMOVE;
    });
  }

  private _attachChrome(): void {
    if (!this._root) return;
    Main.layoutManager.addChrome(this._root, {
      affectsStruts: this._visible && this._pushMode,
      trackFullscreen: false,
    });
    this._raiseSidebarAboveChrome();
  }

  private _reattachChrome(): void {
    if (!this._root) return;
    Main.layoutManager.removeChrome(this._root);
    this._attachChrome();
    this._applyFontScale();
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
    if (this._quickMenuOpen) {
      this._positionQuickMenu();
    }
    if (this._contextOverlayOpen) {
      this._positionContextOverlay();
    }
  }

  private _buildHeader(): void {
    const header = new St.BoxLayout({ style_class: 'muta-header', x_expand: true });
    const title = new St.Label({
      text: 'Muta',
      style_class: 'muta-title',
      x_expand: true,
      y_align: Clutter.ActorAlign.CENTER,
    });

    this._pinBtn = new St.Button({
      child: new St.Icon({
        icon_name: 'view-pin-symbolic',
        style_class: 'muta-hdr-icon',
        x_align: Clutter.ActorAlign.CENTER,
        y_align: Clutter.ActorAlign.CENTER,
      }),
      style_class: 'muta-hdr-icon-btn',
      y_align: Clutter.ActorAlign.CENTER,
    });
    this._pinBtn.connect('clicked', () => {
      this._pinned = !this._pinned;
      this._settings.set_boolean('overlay-pinned', this._pinned);
      this._cancelAutoHide();
      this._updateHeaderLabels();
      this._persistUiPatch({ overlay_pinned: this._pinned });
    });

    this._moreBtn = new St.Button({
      child: new St.Icon({
        icon_name: 'view-more-symbolic',
        style_class: 'muta-hdr-icon',
        x_align: Clutter.ActorAlign.CENTER,
        y_align: Clutter.ActorAlign.CENTER,
      }),
      style_class: 'muta-hdr-icon-btn',
      y_align: Clutter.ActorAlign.CENTER,
    });
    this._moreBtn.connect('clicked', () => {
      this._quickMenuOpen = !this._quickMenuOpen;
      if (this._quickMenuOpen) {
        this._hideContextOverlay();
      }
      this._updateHeaderLabels();
      this._renderQuickMenu();
    });

    this._settingsBtn = new St.Button({
      child: new St.Icon({
        icon_name: 'preferences-system-symbolic',
        style_class: 'muta-hdr-icon',
        x_align: Clutter.ActorAlign.CENTER,
        y_align: Clutter.ActorAlign.CENTER,
      }),
      style_class: 'muta-hdr-icon-btn',
      y_align: Clutter.ActorAlign.CENTER,
    });
    this._settingsBtn.connect('clicked', () => {
      this._quickMenuOpen = false;
      this._renderQuickMenu();
      this._daemon.openSettings('general').catch((e) => logError(e, 'Muta: openSettings failed'));
    });

    const killBtn = new St.Button({
      label: this._t('hdr.kill'),
      style_class: 'muta-btn-kill',
      y_align: Clutter.ActorAlign.CENTER,
    });
    killBtn.connect('clicked', () => {
      this._daemon.stopAllChats().catch(() => {});
      this._compositor.emergencyResetSeat();
      Main.notify(this._t('hdr.kill_notify_title'), this._t('hdr.kill_notify_body'));
    });

    header.add_child(title);
    header.add_child(this._pinBtn);
    header.add_child(this._moreBtn);
    header.add_child(this._settingsBtn);
    header.add_child(killBtn);
    this._root.add_child(header);
  }

  private _buildContextOverlay(): void {
    this._contextOverlayBox = new St.BoxLayout({
      vertical: true,
      style_class: 'muta-context-overlay',
      visible: false,
      reactive: true,
      track_hover: true,
    });
    this._contextOverlayBox.connect('enter-event', () => {
      this._cancelContextOverlayHide();
      this._cancelAutoHide();
      return Clutter.EVENT_PROPAGATE;
    });
    this._contextOverlayBox.connect('leave-event', () => {
      this._scheduleContextOverlayHide();
      this._scheduleAutoHide();
      return Clutter.EVENT_PROPAGATE;
    });
    Main.layoutManager.uiGroup.add_child(this._contextOverlayBox);
  }

  private _cancelContextOverlayShow(): void {
    if (this._contextOverlayShowTimerId) {
      GLib.source_remove(this._contextOverlayShowTimerId);
      this._contextOverlayShowTimerId = 0;
    }
  }

  private _cancelContextOverlayHide(): void {
    if (this._contextOverlayHideTimerId) {
      GLib.source_remove(this._contextOverlayHideTimerId);
      this._contextOverlayHideTimerId = 0;
    }
  }

  private _scheduleContextOverlayShow(): void {
    if (this._contextOverlayOpen || this._contextOverlayShowTimerId) return;
    this._contextOverlayShowTimerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 150, () => {
      this._contextOverlayShowTimerId = 0;
      if (
        !this._visible ||
        !this._chatContextNeedsOverlay ||
        this._pickerOpen ||
        this._historyOpen ||
        this._quickMenuOpen ||
        this._activeTab !== 'chat'
      ) {
        return GLib.SOURCE_REMOVE;
      }
      const [px, py] = global.get_pointer();
      if (this._chatContextBox && this._isPointInsideActor(this._chatContextBox, px, py)) {
        this._contextOverlayOpen = true;
        this._renderContextOverlay();
      }
      return GLib.SOURCE_REMOVE;
    });
  }

  private _scheduleContextOverlayHide(): void {
    this._cancelContextOverlayHide();
    if (!this._contextOverlayOpen) return;
    this._contextOverlayHideTimerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 180, () => {
      this._contextOverlayHideTimerId = 0;
      if (!this._contextOverlayOpen) return GLib.SOURCE_REMOVE;
      const [px, py] = global.get_pointer();
      const onRow = this._chatContextBox && this._isPointInsideActor(this._chatContextBox, px, py);
      const onBox = this._contextOverlayBox && this._isPointInsideActor(this._contextOverlayBox, px, py);
      if (!onRow && !onBox) {
        this._hideContextOverlay();
      }
      return GLib.SOURCE_REMOVE;
    });
  }

  private _hideContextOverlay(): void {
    this._cancelContextOverlayShow();
    this._cancelContextOverlayHide();
    if (this._contextOverlayPosIdleId) {
      GLib.source_remove(this._contextOverlayPosIdleId);
      this._contextOverlayPosIdleId = 0;
    }
    this._contextOverlayOpen = false;
    if (this._contextOverlayBox && !this._contextOverlayBox.is_destroyed?.()) {
      this._contextOverlayBox.visible = false;
    }
  }

  private _positionContextOverlay(): void {
    if (!this._contextOverlayBox || !this._root || this._contextOverlayBox.is_destroyed?.()) return;
    const monitor = Main.layoutManager.primaryMonitor;
    const topBarHeight = Main.panel?.height ?? 32;
    const scale = St.ThemeContext.get_for_stage(global.stage)?.scale_factor || 1;
    const padH = Math.round(10 * scale);
    const gapV = Math.round(6 * scale);
    const [rx] = this._root.get_transformed_position();
    const [rw] = this._root.get_transformed_size();
    const overlayW = Math.max(Math.round(220 * scale), Math.round(rw - padH * 2));
    this._contextOverlayBox.set_width(overlayW);

    const anchor =
      this._chatContextBox && !this._chatContextBox.is_destroyed?.()
        ? this._chatContextBox
        : this._footerBox;
    const [, anchorY] = anchor?.get_transformed_position?.() ?? [0, (monitor?.y ?? 0) + (monitor?.height ?? 600) - 120];
    const [, natH] = this._contextOverlayBox.get_preferred_height(overlayW);
    const boxH = Math.max(Math.round(48 * scale), Math.min(Math.round(320 * scale), Math.ceil(natH || 120 * scale)));
    const minY = (monitor?.y ?? 0) + topBarHeight + Math.round(8 * scale);
    const targetY = Math.max(minY, Math.round(anchorY - boxH - gapV));

    this._contextOverlayBox.set_position(Math.round(rx + padH), targetY);
    try {
      const parent = this._contextOverlayBox.get_parent();
      parent?.set_child_above_sibling(this._contextOverlayBox, this._root);
    } catch {
      // Ignore stacking error
    }
  }

  private _renderContextOverlay(): void {
    if (!this._contextOverlayBox || this._contextOverlayBox.is_destroyed?.()) return;
    const show =
      this._contextOverlayOpen &&
      this._visible &&
      this._activeTab === 'chat' &&
      !this._historyOpen &&
      !this._pickerOpen &&
      this._chatContextWindows.length > 0;
    this._contextOverlayBox.visible = show;
    this._contextOverlayBox.destroy_all_children();
    if (!show) return;

    this._applyFontScale();

    this._contextOverlayBox.add_child(
      new St.Label({
        text: this._t('chat.ctx_overlay_title', { n: this._chatContextWindows.length }),
        style_class: 'muta-context-overlay-title',
        x_expand: true,
      })
    );

    const scroll = new St.ScrollView({
      style_class: 'muta-context-overlay-scroll',
      x_expand: true,
      hscrollbar_policy: St.PolicyType.NEVER,
      vscrollbar_policy: St.PolicyType.AUTOMATIC,
      overlay_scrollbars: true,
      enable_mouse_scrolling: true,
    });
    const listBox = new St.BoxLayout({
      vertical: true,
      style_class: 'muta-context-overlay-list',
      x_expand: true,
    });

    for (const w of this._chatContextWindows) {
      const dotCls =
        w.owner === 'OWNER_AI'
          ? 'muta-chip-dot-ai'
          : w.owner === 'OWNER_SHARED'
            ? w.paused
              ? 'muta-chip-dot-paused'
              : 'muta-chip-dot-shared'
            : 'muta-chip-dot-read';
      const badgeText =
        w.owner === 'OWNER_AI'
          ? 'AI'
          : w.owner === 'OWNER_SHARED'
            ? w.paused
              ? 'Paused'
              : 'Shared'
            : 'Read';
      const badgeCls =
        w.owner === 'OWNER_AI'
          ? 'muta-context-overlay-badge muta-badge-ai'
          : w.owner === 'OWNER_SHARED'
            ? w.paused
              ? 'muta-context-overlay-badge muta-badge-fullhost'
              : 'muta-context-overlay-badge muta-badge-shared'
            : 'muta-context-overlay-badge muta-badge-readable';

      const isGlobal = this._globalWindows.has(w.id);
      const canDetach = !isGlobal && !this._compositor.isBoostActive();
      const row = new St.BoxLayout({ style_class: 'muta-context-overlay-row', x_expand: true });
      row.add_child(
        new St.Label({
          text: '●',
          style_class: dotCls,
          y_align: Clutter.ActorAlign.START,
        })
      );
      if (isGlobal) {
        row.add_child(
          new St.Label({
            text: '🌐',
            style_class: 'muta-context-overlay-badge muta-badge-global',
            y_align: Clutter.ActorAlign.START,
          })
        );
      }
      row.add_child(
        new St.Label({
          text: badgeText,
          style_class: badgeCls,
          y_align: Clutter.ActorAlign.START,
        })
      );
      const titleLbl = new St.Label({
        text: w.title,
        style_class: 'muta-context-overlay-label',
        x_expand: true,
      });
      titleLbl.clutter_text.line_wrap = true;
      titleLbl.clutter_text.line_wrap_mode = 2; // Pango.WrapMode.WORD_CHAR
      titleLbl.clutter_text.ellipsize = 0; // Pango.EllipsizeMode.NONE
      row.add_child(titleLbl);
      if (canDetach) {
        const rmBtn = new St.Button({
          label: '×',
          style_class: 'muta-context-overlay-remove',
          y_align: Clutter.ActorAlign.START,
        });
        rmBtn.connect('clicked', () => this._detachWindowFromSession(w));
        row.add_child(rmBtn);
      }
      listBox.add_child(row);
    }

    scroll.set_child(listBox);
    this._contextOverlayBox.add_child(scroll);
    this._positionContextOverlay();

    if (this._contextOverlayPosIdleId) {
      GLib.source_remove(this._contextOverlayPosIdleId);
    }
    this._contextOverlayPosIdleId = GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
      this._contextOverlayPosIdleId = 0;
      if (this._contextOverlayOpen) {
        this._positionContextOverlay();
      }
      return GLib.SOURCE_REMOVE;
    });
  }

  private _buildQuickMenu(): void {
    this._quickMenuBox = new St.BoxLayout({
      vertical: true,
      style_class: 'muta-quick-menu',
      visible: false,
      reactive: true,
      track_hover: true,
    });
    this._quickMenuBox.connect('enter-event', () => {
      this._cancelAutoHide();
      return Clutter.EVENT_PROPAGATE;
    });
    this._quickMenuBox.connect('leave-event', () => {
      this._scheduleAutoHide();
      return Clutter.EVENT_PROPAGATE;
    });
    Main.layoutManager.uiGroup.add_child(this._quickMenuBox);
  }

  private _closeQuickMenu(): void {
    if (!this._quickMenuOpen) return;
    this._quickMenuOpen = false;
    this._updateHeaderLabels();
    if (this._quickMenuBox && !this._quickMenuBox.is_destroyed?.()) {
      this._quickMenuBox.visible = false;
    }
  }

  private _positionQuickMenu(): void {
    if (!this._quickMenuBox || !this._root || this._quickMenuBox.is_destroyed?.()) return;
    const [rx, ry] = this._root.get_transformed_position();
    const [rw] = this._root.get_transformed_size();
    const menuW = Math.max(210, Math.min(270, Math.round(rw - 20)));
    let topY = ry + 42;
    if (this._moreBtn && !this._moreBtn.is_destroyed?.()) {
      const [, by] = this._moreBtn.get_transformed_position();
      const [, bh] = this._moreBtn.get_transformed_size();
      if (bh > 0) topY = by + bh + 6;
    }
    this._quickMenuBox.set_width(menuW);
    this._quickMenuBox.set_position(Math.round(rx + rw - menuW - 10), Math.round(topY));
    try {
      const parent = this._quickMenuBox.get_parent();
      parent?.set_child_above_sibling(this._quickMenuBox, null);
    } catch {
      // Ignore stacking error
    }
  }

  private _renderQuickMenu(): void {
    if (!this._quickMenuBox || this._quickMenuBox.is_destroyed?.()) return;
    this._quickMenuBox.visible = this._quickMenuOpen && this._visible;
    this._quickMenuBox.destroy_all_children();
    if (!this._quickMenuOpen || !this._visible) return;
    this._applyFontScale();
    this._positionQuickMenu();

    const addRow = (label: string, btnText: string, active: boolean, onClick: () => void) => {
      const row = new St.BoxLayout({ style_class: 'muta-quick-row', x_expand: true });
      row.add_child(
        new St.Label({
          text: label,
          style_class: 'muta-quick-label',
          x_expand: true,
          y_align: Clutter.ActorAlign.CENTER,
        })
      );
      const btn = new St.Button({
        label: btnText,
        style_class: active ? 'muta-btn muta-btn-active' : 'muta-btn',
      });
      btn.connect('clicked', onClick);
      row.add_child(btn);
      this._quickMenuBox.add_child(row);
    };

    addRow(
      this._t('quick.mode'),
      this._pushMode ? this._t('quick.mode.push') : this._t('quick.mode.overlay'),
      this._pushMode,
      () => {
        this._pushMode = !this._pushMode;
        this._settings.set_string('sidebar-mode', this._pushMode ? 'push' : 'overlay');
        this._cancelAutoHide();
        this._reattachChrome();
        this._applyVisibility();
        this._updateHeaderLabels();
        this._renderQuickMenu();
        this._persistUiPatch({ sidebar_mode: this._pushMode ? 'push' : 'overlay' });
      }
    );

    const scopeAll = this._policy?.windows.ai_read_scope === 'all_windows';
    addRow(
      this._t('quick.scope'),
      scopeAll ? this._t('quick.scope.all') : this._t('quick.scope.flagged'),
      scopeAll,
      () => {
        if (!this._policy) return;
        const updated: PolicyConfig = JSON.parse(JSON.stringify(this._policy));
        updated.windows.ai_read_scope = scopeAll ? 'flagged_only' : 'all_windows';
        this._daemon.updatePolicy(updated).catch((e) => logError(e, 'Muta: update scope failed'));
      }
    );

    const curProf = this._policy?.profile ?? 'balanced';
    addRow(this._t('quick.profile'), curProf, true, () => {
      const order: PolicyProfile[] = ['strict', 'balanced', 'autonomous'];
      const next = order[(order.indexOf(curProf) + 1) % order.length];
      this._daemon.setPolicyProfile(next).catch((e) => logError(e, 'Muta: set profile failed'));
    });

    addRow(
      this._t('quick.boost'),
      this._boostActive ? this._t('quick.boost.on') : this._t('quick.boost.off'),
      this._boostActive,
      () => {
        this._closeQuickMenu();
        if (this._boostActive) {
          this._compositor.setBoostMode(false);
          Main.notify('Muta Boost', this._t('boost.notify.off'));
        } else {
          this._pendingBoostSandboxMode = this._policy?.boost?.sandbox_mode ?? 'follow_policy';
          this._boostConfirmPending = true;
          this._renderApprovals();
          this.showOverlay();
        }
      }
    );

    addRow(
      this._t('quick.clamshell'),
      this._clamshellEnabled ? this._t('quick.clamshell.on') : this._t('quick.clamshell.off'),
      this._clamshellEnabled,
      () => {
        const next = !this._clamshellEnabled;
        this._daemon
          .setClamshellMode(next)
          .then(() => {
            this._clamshellEnabled = next;
            this._renderQuickMenu();
          })
          .catch((e) => logError(e, 'Muta: setClamshellMode failed'));
      }
    );

    addRow(
      this._t('quick.display_off'),
      this._displayOff ? this._t('quick.display_off.wake') : this._t('quick.display_off.btn'),
      this._displayOff,
      () => {
        const next = !this._displayOff;
        this._closeQuickMenu();
        this._daemon
          .setDisplayPowerSave(next)
          .then(() => {
            this._displayOff = next;
            this._renderQuickMenu();
          })
          .catch((e) => logError(e, 'Muta: setDisplayPowerSave failed'));
      }
    );
  }

  private _updateHeaderLabels(): void {
    if (this._pinBtn && !this._pinBtn.is_destroyed?.()) {
      this._pinBtn.visible = !this._pushMode;
      this._pinBtn.style_class = this._pinned
        ? 'muta-hdr-icon-btn muta-hdr-icon-btn-active'
        : 'muta-hdr-icon-btn';
    }
    if (this._moreBtn && !this._moreBtn.is_destroyed?.()) {
      this._moreBtn.style_class = this._quickMenuOpen
        ? 'muta-hdr-icon-btn muta-hdr-icon-btn-active'
        : 'muta-hdr-icon-btn';
    }
  }

  private _buildTabs(): void {
    const row = new St.BoxLayout({ style_class: 'muta-tabbar', x_expand: true });
    this._tabBar = row;
    const tabs: SidebarTab[] = ['windows', 'console', 'chat'];
    for (const id of tabs) {
      const btn = new St.Button({ style_class: 'muta-tab-btn', x_expand: true });
      btn.connect('clicked', () => {
        this._activeTab = id;
        this._historyOpen = false;
        if (id === 'chat') {
          this._chatUnread = false;
        } else if (id === 'console') {
          this._consoleScrollPending = true;
        }
        this._quickMenuOpen = false;
        this._hideContextOverlay();
        this._closeModelPicker();
        this._renderQuickMenu();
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
    const aiCount = this._compositor
      .getManagedWindows()
      .filter((w) => !this._handover.isParkedOriginal(w.id) && (w.owner !== 'OWNER_USER' || w.readable)).length;

    let anyWaitingQuestion = false;
    let anyActiveThread = this._isThinking;
    for (const st of this._threadStates.values()) {
      if (st.pending_question) anyWaitingQuestion = true;
      if (st.state === 'running' || st.state === 'queued') anyActiveThread = true;
    }
    const chatBadge = anyWaitingQuestion
      ? ' ❓'
      : anyActiveThread || this._chatUnread
        ? ' ●'
        : '';

    const labels: Record<SidebarTab, string> = {
      windows: `▣ ${this._t('tab.windows')}${aiCount > 0 ? ` (${aiCount})` : ''}`,
      console: `▸ ${this._t('tab.console')}`,
      chat: `✦ ${this._t('tab.chat')}${chatBadge}`,
    };
    for (const [id, btn] of this._tabButtons.entries()) {
      if (!btn || btn.is_destroyed?.()) continue;
      btn.label = labels[id];
      btn.style_class = id === this._activeTab ? 'muta-tab-btn muta-tab-btn-active' : 'muta-tab-btn';
    }
  }

  private _renderApprovals(): void {
    if (!this._approvalBox) return;
    this._approvalBox.destroy_all_children();

    // Render Boost Mode confirmation card if requested
    if (this._boostConfirmPending) {
      const bcard = new St.BoxLayout({
        vertical: true,
        style_class: 'muta-card-boost-confirm',
        x_expand: true,
      });
      bcard.add_child(
        new St.Label({
          text: this._t('boost.confirm.title'),
          style_class: 'muta-boost-banner-title',
          x_expand: true,
        })
      );
      const bdesc = new St.Label({
        text: this._t('boost.confirm.desc'),
        style_class: 'muta-handover-sub',
        x_expand: true,
      });
      bdesc.clutter_text.line_wrap = true;
      bdesc.clutter_text.line_wrap_mode = 2;
      bdesc.clutter_text.ellipsize = 0;
      bcard.add_child(bdesc);

      const selMode = this._pendingBoostSandboxMode;
      bcard.add_child(
        new St.Label({
          text: this._t('boost.confirm.sandbox_label'),
          style_class: 'muta-boost-banner-sub',
          x_expand: true,
        })
      );

      const modeRow = new St.BoxLayout({ style_class: 'muta-tabs', x_expand: true });
      const modes: BoostSandboxMode[] = ['follow_policy', 'home_plus_policy', 'unrestricted'];
      for (const m of modes) {
        const isSel = m === selMode;
        const mBtn = new St.Button({
          label: this._t(`boost.sandbox.short.${m}`),
          style_class: isSel
            ? m === 'unrestricted'
              ? 'muta-btn muta-btn-warn'
              : 'muta-btn muta-btn-active'
            : 'muta-btn',
          x_expand: true,
        });
        mBtn.connect('clicked', () => {
          this._pendingBoostSandboxMode = m;
          this._renderApprovals();
        });
        modeRow.add_child(mBtn);
      }
      bcard.add_child(modeRow);

      const hintLbl = new St.Label({
        text: this._t(`boost.sandbox.hint.${selMode}`),
        style_class: selMode === 'unrestricted' ? 'muta-handover-warn' : 'muta-boost-banner-sub',
        x_expand: true,
      });
      hintLbl.clutter_text.line_wrap = true;
      hintLbl.clutter_text.line_wrap_mode = 2;
      hintLbl.clutter_text.ellipsize = 0;
      bcard.add_child(hintLbl);

      const brow = new St.BoxLayout({ style_class: 'muta-tabs', x_expand: true });
      const startBtn = new St.Button({
        label: this._t('boost.confirm.enable'),
        style_class: 'muta-btn muta-btn-boost',
        x_expand: true,
      });
      startBtn.connect('clicked', () => {
        const chosenMode = this._pendingBoostSandboxMode;
        this._boostConfirmPending = false;
        this._renderApprovals();

        const enableBoost = () => {
          this._compositor.setBoostMode(true);
          Main.notify('Muta Boost', this._t('boost.notify.on'));
        };

        if (this._policy && (this._policy.boost?.sandbox_mode ?? 'follow_policy') !== chosenMode) {
          const updated: PolicyConfig = JSON.parse(JSON.stringify(this._policy));
          updated.boost = { sandbox_mode: chosenMode };
          this._policy = updated;
          this._daemon
            .updatePolicy(updated)
            .catch((e) => logError(e, 'Muta: update boost sandbox_mode failed'))
            .finally(enableBoost);
        } else {
          enableBoost();
        }
      });
      const cancelBtn = new St.Button({
        label: this._t('boost.confirm.cancel'),
        style_class: 'muta-btn',
      });
      cancelBtn.connect('clicked', () => {
        this._boostConfirmPending = false;
        this._renderApprovals();
      });
      brow.add_child(startBtn);
      brow.add_child(cancelBtn);
      bcard.add_child(brow);
      this._approvalBox.add_child(bcard);
    }

    // Render high-privilege handover / busy reclaim confirmation card if active
    if (this._pendingHandover) {
      this._renderHandoverPromptCard(this._pendingHandover);
    }

    for (const req of this._approvals) {
      const card = new St.BoxLayout({ vertical: true, style_class: 'muta-card-approval' });
      const titleLbl = new St.Label({ text: `[${req.category}] ${req.summary}` });
      titleLbl.clutter_text.line_wrap = true;
      titleLbl.clutter_text.line_wrap_mode = 2;
      titleLbl.clutter_text.ellipsize = 0;
      card.add_child(titleLbl);

      const resolve = (ok: boolean, opts: Record<string, string> = {}) => {
        this._approvals = this._approvals.filter((r) => r.reqId !== req.reqId);
        this._renderApprovals();
        if (req.reqId === '__disconnect__') {
          this._compositor.emitDisconnectActionChosen(ok ? 'reclaim_all' : 'wait_reconnect');
          if (ok) {
            for (const w of this._compositor.getManagedWindows()) {
              if (w.owner !== 'OWNER_USER') {
                if (this._handover.getSandboxMeta(w.id)) {
                  this._handover.reclaimSandboxedWindow(w.id, w.metaWindow);
                } else {
                  this._compositor.setWindowOwner(w.id, 'OWNER_USER');
                }
              }
            }
          }
          return;
        }
        // Single resolution path via Daemon RPC (avoids duplicate audit log entries)
        this._daemon.resolveApproval(req.reqId, ok, opts).catch(() => {
          this._compositor.emitApprovalResolved(req.reqId, ok, opts);
        });
      };

      if (req.category === 'console.path') {
        if (req.detail.path) {
          card.add_child(
            new St.Label({
              text: req.detail.path,
              style_class: 'muta-sandbox-path',
              x_expand: true,
            })
          );
        }
        const row1 = new St.BoxLayout({ style_class: 'muta-tabs', x_expand: true });
        const roTemp = new St.Button({
          label: this._t('appr.path.ro_temp'),
          style_class: 'muta-btn muta-btn-active',
          x_expand: true,
        });
        roTemp.connect('clicked', () => resolve(true, { mode: 'ro', persist: 'false' }));
        const rwTemp = new St.Button({
          label: this._t('appr.path.rw_temp'),
          style_class: 'muta-btn muta-btn-warn',
          x_expand: true,
        });
        rwTemp.connect('clicked', () => resolve(true, { mode: 'rw', persist: 'false' }));
        row1.add_child(roTemp);
        row1.add_child(rwTemp);
        card.add_child(row1);

        const row2 = new St.BoxLayout({ style_class: 'muta-tabs', x_expand: true });
        const roPerm = new St.Button({
          label: this._t('appr.path.ro_persist'),
          style_class: 'muta-btn',
          x_expand: true,
        });
        roPerm.connect('clicked', () => resolve(true, { mode: 'ro', persist: 'true' }));
        const rwPerm = new St.Button({
          label: this._t('appr.path.rw_persist'),
          style_class: 'muta-btn',
          x_expand: true,
        });
        rwPerm.connect('clicked', () => resolve(true, { mode: 'rw', persist: 'true' }));
        const denyBtn = new St.Button({
          label: this._t('appr.deny'),
          style_class: 'muta-btn',
        });
        denyBtn.connect('clicked', () => resolve(false));
        row2.add_child(roPerm);
        row2.add_child(rwPerm);
        row2.add_child(denyBtn);
        card.add_child(row2);
        this._approvalBox.add_child(card);
        continue;
      }

      if (req.category === 'gui.user_clipboard' || req.detail.allow_thread_option === 'true') {
        const row1 = new St.BoxLayout({ style_class: 'muta-tabs', x_expand: true });
        const onceBtn = new St.Button({
          label: this._t('appr.allow_once'),
          style_class: 'muta-btn muta-btn-active',
          x_expand: true,
        });
        onceBtn.connect('clicked', () => resolve(true, { scope: 'once' }));
        row1.add_child(onceBtn);

        if (req.detail.has_thread === 'true') {
          const threadBtn = new St.Button({
            label: this._t('appr.allow_thread'),
            style_class: 'muta-btn',
            x_expand: true,
          });
          threadBtn.connect('clicked', () => resolve(true, { scope: 'thread' }));
          row1.add_child(threadBtn);
        }

        const denyBtn = new St.Button({
          label: this._t('appr.deny'),
          style_class: 'muta-btn',
        });
        denyBtn.connect('clicked', () => resolve(false));
        row1.add_child(denyBtn);
        card.add_child(row1);
        this._approvalBox.add_child(card);
        continue;
      }

      const actions = new St.BoxLayout({ style_class: 'muta-tabs' });
      const approveBtn = new St.Button({
        label: req.detail.action_approve || this._t('appr.approve'),
        style_class: 'muta-btn muta-btn-active',
      });
      const denyBtn = new St.Button({
        label: req.detail.action_deny || this._t('appr.deny'),
        style_class: 'muta-btn',
      });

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
        text: `⚠ ${this._t('ho.busy.title')}: ${prompt.window.title}`,
        style_class: 'muta-handover-title',
        x_expand: true,
      });
      const sub = new St.Label({
        text: this._t('ho.busy.sub', { procs: prompt.processes.join(', ') }),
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
        label: this._t('ho.busy.force'),
        style_class: 'muta-btn muta-btn-kill',
        x_expand: true,
      });
      forceBtn.connect('clicked', () => {
        const win = prompt.window;
        this._pendingHandover = null;
        this._renderApprovals();
        this._handover.reclaimSandboxedWindow(win.id, win.metaWindow);
      });
      const cancelBtn = new St.Button({ label: this._t('ho.btn.cancel'), style_class: 'muta-btn' });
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
        text: `⚠ ${this._t('ho.title')} (${targetLabel}): ${prompt.window.title}`,
        style_class: 'muta-handover-title',
        x_expand: true,
      })
    );
    const desc = new St.Label({
      text: canSandbox ? this._t('ho.desc.sandbox') : this._t('ho.desc.direct'),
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
        hint_text: this._t('ho.path.hint'),
        style_class: 'muta-entry',
        x_expand: true,
        can_focus: true,
      });
      card.add_child(pathEntry);
      if (!prompt.confident) {
        const note = new St.Label({
          text: this._t('ho.path.undetected'),
          style_class: 'muta-handover-warn',
          x_expand: true,
        });
        note.clutter_text.line_wrap = true;
        note.clutter_text.line_wrap_mode = 2;
        note.clutter_text.ellipsize = 0;
        card.add_child(note);
      }
      if (prompt.sandboxSupportedNative === false && prompt.sandboxAppLabel) {
        const fbNote = new St.Label({
          text: this._t('ho.fallback_terminal', {
            app: prompt.window.appId || prompt.window.title || 'Terminal',
            fallback: prompt.sandboxAppLabel,
          }),
          style_class: 'muta-handover-warn',
          x_expand: true,
        });
        fbNote.clutter_text.line_wrap = true;
        fbNote.clutter_text.line_wrap_mode = 2;
        fbNote.clutter_text.ellipsize = 0;
        card.add_child(fbNote);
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
          this._pendingHandover = { ...prompt, errorMsg: this._t('ho.path.empty_err') };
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
            this._pendingHandover = {
              ...prompt,
              detectedPath: chosenDir,
              errorMsg: `${this._t('ho.err.launch')}: ${err}`,
            };
            this._renderApprovals();
          });
      };

      const rwBtn = new St.Button({
        label: this._t('ho.btn.rw'),
        style_class: defMode === 'rw' ? 'muta-btn muta-btn-active' : 'muta-btn',
        x_expand: true,
      });
      rwBtn.connect('clicked', () => launchWith('rw'));

      const roBtn = new St.Button({
        label: this._t('ho.btn.ro'),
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
      label: `⚠ ${this._t('ho.btn.direct')}`,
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

    const cancelBtn = new St.Button({ label: this._t('ho.btn.cancel'), style_class: 'muta-btn' });
    cancelBtn.connect('clicked', () => {
      this._pendingGlobalIds.delete(prompt.window.id);
      this._pendingHandover = null;
      this._renderApprovals();
    });
    directRow.add_child(directBtn);
    directRow.add_child(cancelBtn);
    card.add_child(directRow);

    if (this._policy) {
      const suppressBtn = new St.Button({
        label: this._t('ho.btn.suppress'),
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

  requestWindowOwnerChange(w: WindowInfo, targetOwner: AiOwner): void {
    this._requestWindowOwnerChange(w, targetOwner);
  }

  cycleWindowOwnerViaHandover(): void {
    const target = this._compositor.getTargetWindowForShortcut();
    if (!target || this._compositor.isBoostExcludedApp(target.appId)) return;
    const next: AiOwner =
      target.owner === 'OWNER_USER'
        ? 'OWNER_AI'
        : target.owner === 'OWNER_AI'
          ? 'OWNER_SHARED'
          : 'OWNER_USER';
    this._requestWindowOwnerChange(target, next);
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
          sandboxAppLabel: info.sandbox_app_label,
          sandboxSupportedNative: info.sandbox_supported_native,
          sandboxFallbackReason: info.sandbox_fallback_reason,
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
    const headRow = new St.BoxLayout({ x_expand: true });
    headRow.add_child(
      new St.Label({
        text: `${this._t('win.title')} (${windows.length})`,
        style_class: 'muta-section-title',
        x_expand: true,
        y_align: Clutter.ActorAlign.CENTER,
      })
    );
    if (this._compositor.hasAnyWindowOverlay()) {
      const clearAllBtn = new St.Button({
        label: this._t('win.btn.clear_all_overlays'),
        style_class: 'muta-btn',
        y_align: Clutter.ActorAlign.CENTER,
      });
      clearAllBtn.connect('clicked', () => {
        this._compositor.clearWindowOverlayLocal(0);
      });
      headRow.add_child(clearAllBtn);
    }
    this._bodyBox.add_child(headRow);

    if (windows.length === 0) {
      this._bodyBox.add_child(
        new St.Label({ text: this._t('win.empty'), style_class: 'muta-chat-welcome-sub' })
      );
      return;
    }

    for (const w of windows) {
      this._bodyBox.add_child(this._createWindowCard(w));
    }
  }

  private _createWindowCard(w: WindowInfo): any {
    let cardClass = 'muta-card';
    if (w.owner === 'OWNER_AI') cardClass += ' muta-card-ai';
    else if (w.owner === 'OWNER_SHARED') cardClass += w.paused ? ' muta-card-paused' : ' muta-card-shared';
    else if (w.readable) cardClass += ' muta-card-readable';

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
    const isGlobal = this._globalWindows.has(w.id);
    const overlayCount = this._compositor.getWindowOverlayCount(w.id);
    const badge = new St.Label({
      text: `${w.paused ? 'PAUSED' : w.owner.replace('OWNER_', '')}${isMin ? ' · MIN' : ''}`,
      style_class: badgeClass,
    });
    top.add_child(titleLabel);
    if (overlayCount > 0) {
      top.add_child(
        new St.Label({
          text: this._t('win.badge.overlay', { n: overlayCount }),
          style_class: 'muta-badge muta-badge-overlay',
        })
      );
    }
    if (isGlobal) {
      top.add_child(
        new St.Label({
          text: this._t('win.badge.global'),
          style_class: 'muta-badge muta-badge-global',
        })
      );
    }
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

    const isProtected = this._compositor.isProtectedApp(w.appId);
    const isPolicyDenied = !isProtected && this._compositor.isBoostExcludedApp(w.appId);
    const isExcluded = isProtected || isPolicyDenied;
    const controls = new St.BoxLayout({ style_class: 'muta-tabs' });
    if (isExcluded) {
      controls.add_child(
        new St.Label({
          text: `🔒 ${this._t(isProtected ? 'win.protected' : 'win.denied')}`,
          style_class: 'muta-badge muta-badge-protected',
        })
      );
    } else {
      const owners: Array<[AiOwner, string]> = [
        ['OWNER_USER', this._t('win.btn.user')],
        ['OWNER_AI', this._t('win.btn.ai')],
        ['OWNER_SHARED', this._t('win.btn.shared')],
      ];
      for (const [ownerVal, lbl] of owners) {
        const b = new St.Button({
          label: lbl,
          style_class: w.owner === ownerVal ? 'muta-btn muta-btn-active' : 'muta-btn',
        });
        b.connect('clicked', () => this._requestWindowOwnerChange(w, ownerVal));
        controls.add_child(b);
      }
    }

    if (w.metaWindow) {
      const minBtn = new St.Button({
        label: isMin ? this._t('win.btn.unmin') : this._t('win.btn.min'),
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

    if (!isExcluded && w.owner === 'OWNER_USER') {
      const rBtn = new St.Button({
        label: w.readable ? `${this._t('win.btn.read')}: ON` : `${this._t('win.btn.read')}: OFF`,
        style_class: w.readable ? 'muta-btn muta-btn-active' : 'muta-btn',
      });
      rBtn.connect('clicked', () => this._compositor.setWindowReadable(w.id, !w.readable));
      controls.add_child(rBtn);
    } else if ((w.owner === 'OWNER_SHARED' || w.owner === 'OWNER_AI') && w.paused) {
      const resumeBtn = new St.Button({ label: 'Resume AI', style_class: 'muta-btn muta-btn-active' });
      resumeBtn.connect('clicked', () => this._compositor.resumeSharedWindow(w.id));
      controls.add_child(resumeBtn);
    }

    if (!isExcluded) {
      const gBtn = new St.Button({
        label: this._t('win.btn.global'),
        style_class: isGlobal ? 'muta-btn muta-btn-global-active' : 'muta-btn',
      });
      gBtn.connect('clicked', () => this._toggleWindowGlobal(w));
      controls.add_child(gBtn);
    }

    if (overlayCount > 0) {
      const clearOvBtn = new St.Button({
        label: this._t('win.btn.clear_overlay'),
        style_class: 'muta-btn',
      });
      clearOvBtn.connect('clicked', () => this._compositor.clearWindowOverlayLocal(w.id));
      controls.add_child(clearOvBtn);
    }

    card.add_child(controls);
    return card;
  }

  private _buildConsoleTopBar(): void {
    this._consoleTopBar = new St.BoxLayout({
      style_class: 'muta-chat-topbar',
      visible: false,
      x_expand: true,
    });
    this._consoleTopTitle = new St.Label({
      text: this._t('con.title'),
      style_class: 'muta-section-title',
      x_expand: true,
      y_align: Clutter.ActorAlign.CENTER,
    });
    this._consoleOpenTermBtn = new St.Button({
      label: this._t('con.open_term'),
      style_class: 'muta-btn muta-btn-active',
      y_align: Clutter.ActorAlign.CENTER,
    });
    this._consoleOpenTermBtn.connect('clicked', () => {
      const sid = this._activeConsoleSessionId();
      this._daemon.consoleOpenExternalTerminal(sid).catch((e) => {
        this._appendActiveConsoleLog(`\n[error] ${e}\n`, sid);
        if (sid === this._activeConsoleSessionId()) {
          this._consoleScrollPending = true;
          this.render();
        }
      });
    });
    this._consoleTopBar.add_child(this._consoleTopTitle);
    this._consoleTopBar.add_child(this._consoleOpenTermBtn);
    this._root.add_child(this._consoleTopBar);
  }

  private _renderConsoleTab(): void {
    const logBox = new St.BoxLayout({
      vertical: true,
      style_class: 'muta-console-log',
      x_expand: true,
    });
    const rawText = this._getActiveConsoleLog() || this._t('con.empty');
    const lines = rawText.split('\n');
    const CHUNK_LINES = 25;
    for (let i = 0; i < lines.length; i += CHUNK_LINES) {
      const chunk = lines.slice(i, i + CHUNK_LINES).join('\n');
      const lbl = new St.Label({
        text: chunk,
        style_class: 'muta-console-log-chunk',
        x_expand: true,
      });
      lbl.clutter_text.line_wrap = true;
      lbl.clutter_text.line_wrap_mode = 2; // Pango.WrapMode.WORD_CHAR
      lbl.clutter_text.ellipsize = 0; // Pango.EllipsizeMode.NONE
      logBox.add_child(lbl);
    }
    this._bodyBox.add_child(logBox);

    if (this._consoleScrollPending) {
      this._consoleScrollPending = false;
      this._scrollBodyToBottom();
    } else {
      this._restoreBodyScroll(this._lastBodyScrollVal);
    }
  }

  private _buildChatTopBar(): void {
    this._chatTopBar = new St.BoxLayout({
      style_class: 'muta-chat-topbar',
      visible: true,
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
        this._hideContextOverlay();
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

    this._chatNewBtn = new St.Button({
      label: `+ ${this._t('chat.new')}`,
      style_class: 'muta-chat-topbtn',
    });
    this._chatNewBtn.connect('clicked', () => this._startNewChatThread());
    this._chatTopBar.add_child(this._chatNewBtn);

    this._root.add_child(this._chatTopBar);
  }

  private _updateChatTopBar(): void {
    if (this._chatHistBtn && !this._chatHistBtn.is_destroyed?.()) {
      this._chatHistBtn.label = this._historyOpen
        ? `← ${this._t('chat.back')}`
        : `☰ ${this._t('chat.history')}`;
      this._chatHistBtn.style_class = this._historyOpen
        ? 'muta-chat-topbtn muta-chat-topbtn-active'
        : 'muta-chat-topbtn';
    }
    if (this._chatTopTitle && !this._chatTopTitle.is_destroyed?.()) {
      const displayTitle =
        !this._activeThreadTitle || this._activeThreadTitle === '新しいチャット'
          ? this._t('chat.new_title')
          : this._activeThreadTitle;
      this._chatTopTitle.text = this._historyOpen
        ? `${this._t('chat.history_title')} (${this._chatThreads.length})`
        : displayTitle.length > 22
          ? `${displayTitle.slice(0, 21)}…`
          : displayTitle;
    }
  }

  private _renderChatTab(): void {
    this._updateChatTopBar();
    this._renderChatContextChips();
    this._renderChatQueueCards();
    this._updateChatComposerControls();

    if (this._historyOpen) {
      this._renderChatHistoryView();
      return;
    }

    const activeState = this._activeThreadState();
    const hasConflict = Boolean(
      this._pendingWindowConflict &&
        (!this._pendingWindowConflict.threadId ||
          this._pendingWindowConflict.threadId === this._activeThreadId)
    );
    const hasPendingQuestion = Boolean(activeState?.pending_question);
    const isQueuedStart = activeState?.state === 'queued';

    if (
      this._chatLog.length === 0 &&
      !this._isThinking &&
      !hasPendingQuestion &&
      !isQueuedStart &&
      !hasConflict
    ) {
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
        text: this._t('chat.welcome_sub'),
        style_class: 'muta-chat-welcome-sub',
        x_expand: true,
      });
      sub.clutter_text.line_wrap = true;
      sub.clutter_text.line_wrap_mode = 2;
      sub.clutter_text.ellipsize = 0;
      welcome.add_child(sub);

      const prompts = [
        this._t('chat.starter.1'),
        this._t('chat.starter.2'),
        this._t('chat.starter.3'),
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

    // Pagination button to load older messages beyond the initial 50
    if (this._chatLoadedStartIndex > 0) {
      const olderBtn = new St.Button({
        label: this._loadingOlderMessages
          ? '…'
          : this._t('chat.load_older', { n: this._chatLoadedStartIndex }),
        style_class: 'muta-load-older-btn',
        x_expand: true,
      });
      olderBtn.connect('clicked', () => this._loadOlderChatMessages());
      stream.add_child(olderBtn);
    }

    const activityIcon = (item: ActivityLogItem): string => {
      if (item.status === 'error') return '⚠';
      if (item.kind === 'tool') return '⚙';
      if (item.kind === 'question') return '❓';
      if (item.kind === 'steer') return '⚡';
      if (item.kind === 'paused' || item.kind === 'paused_wait') return '⏸';
      if (item.kind === 'cycle') return '🔄';
      if (item.kind === 'verify') return '✓';
      if (item.kind === 'step') return '▸';
      if (item.kind === 'plan') return '📋';
      if (item.kind === 'note') return '💬';
      return '•';
    };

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
      const copyBtn = new St.Button({ label: this._t('chat.copy'), style_class: 'muta-chat-copy-btn' });
      const rawReply = msg.text;
      copyBtn.connect('clicked', () => {
        try {
          St.Clipboard.get_default().set_text(St.ClipboardType.CLIPBOARD, rawReply);
          copyBtn.label = this._t('chat.copied');
          GLib.timeout_add(GLib.PRIORITY_DEFAULT, 1500, () => {
            try {
              if (!copyBtn.is_destroyed?.()) copyBtn.label = this._t('chat.copy');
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

      // Collapsible persisted activity log above assistant reply
      if (Array.isArray(msg.activity_log) && msg.activity_log.length > 0) {
        const msgKey = msg.id || `${msg.timestamp}_${msg.text.slice(0, 16)}`;
        const isExpanded = this._expandedActivityIds.has(msgKey);
        const toggleBtn = new St.Button({
          label: `${isExpanded ? '▾' : '▸'} ${this._t('chat.activity_log_title', { n: msg.activity_log.length })}`,
          style_class: 'muta-activity-toggle',
          x_expand: true,
        });
        toggleBtn.connect('clicked', () => {
          if (this._expandedActivityIds.has(msgKey)) {
            this._expandedActivityIds.delete(msgKey);
          } else {
            this._expandedActivityIds.add(msgKey);
          }
          this.render();
        });
        aiCard.add_child(toggleBtn);

        if (isExpanded) {
          const logBox = new St.BoxLayout({
            vertical: true,
            style_class: 'muta-activity-list',
            x_expand: true,
          });
          for (const item of msg.activity_log) {
            const line = new St.Label({
              text: `${activityIcon(item)} ${item.text}`,
              style_class:
                item.status === 'error'
                  ? 'muta-activity-item muta-activity-item-err'
                  : 'muta-activity-item',
              x_expand: true,
            });
            line.clutter_text.line_wrap = true;
            line.clutter_text.line_wrap_mode = 2;
            line.clutter_text.ellipsize = 0;
            logBox.add_child(line);
          }
          aiCard.add_child(logBox);
        }
      }

      aiCard.add_child(
        renderMarkdownWidget(msg.text, {
          fontSize: this._fontSize,
          contentWidth: Math.max(200, this._width - 52),
          theme: this._theme,
          labels: {
            copy: this._t('chat.copy'),
            copied: this._t('chat.copied'),
            wrap: this._t('chat.wrap'),
          },
        })
      );
      stream.add_child(aiCard);
    }

    // Inline overlapping-window conflict card (Non-Boost parallel safety)
    if (hasConflict && this._pendingWindowConflict) {
      const conf = this._pendingWindowConflict;
      const confCard = new St.BoxLayout({
        vertical: true,
        style_class: 'muta-card-conflict',
        x_expand: true,
      });
      confCard.add_child(
        new St.Label({
          text: this._t('chat.conflict_title'),
          style_class: 'muta-handover-title',
          x_expand: true,
        })
      );
      const listStr = conf.conflicts
        .map((c) => {
          const wTitle =
            this._compositor.getManagedWindows().find((w) => w.id === c.window_id)?.title ||
            `#${c.window_id}`;
          return `• ${wTitle} (${c.holder_title || c.holder_thread_id})`;
        })
        .join('\n');
      const descLbl = new St.Label({
        text: this._t('chat.conflict_desc', { list: listStr }),
        style_class: 'muta-handover-sub',
        x_expand: true,
      });
      descLbl.clutter_text.line_wrap = true;
      descLbl.clutter_text.line_wrap_mode = 2;
      descLbl.clutter_text.ellipsize = 0;
      confCard.add_child(descLbl);

      const waitBtn = new St.Button({
        label: this._t('chat.conflict_wait'),
        style_class: 'muta-btn muta-btn-active',
        x_expand: true,
      });
      waitBtn.connect('clicked', () => {
        const pendingText = conf.text;
        this._pendingWindowConflict = null;
        this._sendChatPrompt(pendingText, 'wait');
      });
      const exclBtn = new St.Button({
        label: this._t('chat.conflict_exclude'),
        style_class: 'muta-btn',
        x_expand: true,
      });
      exclBtn.connect('clicked', () => {
        const pendingText = conf.text;
        this._pendingWindowConflict = null;
        this._sendChatPrompt(pendingText, 'exclude');
      });
      const cancelBtn = new St.Button({
        label: this._t('ho.btn.cancel'),
        style_class: 'muta-composer-ghost-btn',
        x_expand: true,
      });
      cancelBtn.connect('clicked', () => {
        const restoreText = conf.text;
        this._pendingWindowConflict = null;
        if (this._chatEntry && !this._chatEntry.is_destroyed?.() && !this._chatEntry.get_text()) {
          this._chatEntry.set_text(restoreText);
        }
        this.render();
      });
      confCard.add_child(waitBtn);
      confCard.add_child(exclBtn);
      confCard.add_child(cancelBtn);
      stream.add_child(confCard);
    }

    // Inline queued-start banner (Boost serial / concurrency limit / window wait)
    if (isQueuedStart && activeState) {
      const qCard = new St.BoxLayout({
        vertical: true,
        style_class: 'muta-card-queued-banner',
        x_expand: true,
      });
      const reasonKey =
        activeState.queue_reason === 'boost_serial'
          ? 'chat.queued_waiting_boost'
          : activeState.queue_reason === 'window_conflict'
            ? 'chat.queued_waiting_window'
            : 'chat.queued_waiting_limit';
      const qLbl = new St.Label({
        text: this._t(reasonKey),
        style_class: 'muta-handover-sub',
        x_expand: true,
      });
      qLbl.clutter_text.line_wrap = true;
      qLbl.clutter_text.line_wrap_mode = 2;
      qLbl.clutter_text.ellipsize = 0;
      qCard.add_child(qLbl);

      const cancelQBtn = new St.Button({
        label: this._t('ho.btn.cancel'),
        style_class: 'muta-btn',
        x_align: Clutter.ActorAlign.END,
      });
      cancelQBtn.connect('clicked', () => {
        if (this._activeThreadId) {
          this._daemon.stopChatThread(this._activeThreadId).catch(() => {});
        }
      });
      qCard.add_child(cancelQBtn);
      stream.add_child(qCard);
    }

    // Inline Human-in-the-Loop Question / Manual Action Handoff Card
    if (hasPendingQuestion && activeState?.pending_question) {
      const q = activeState.pending_question;
      const askCard = new St.BoxLayout({
        vertical: true,
        style_class: 'muta-card-ask',
        x_expand: true,
      });
      askCard.add_child(
        new St.Label({
          text: q.kind === 'action' ? this._t('chat.ask_action_title') : this._t('chat.ask_question_title'),
          style_class: 'muta-handover-title',
          x_expand: true,
        })
      );

      const promptLbl = new St.Label({
        text: q.prompt,
        style_class: 'muta-chat-text',
        x_expand: true,
      });
      promptLbl.clutter_text.line_wrap = true;
      promptLbl.clutter_text.line_wrap_mode = 2;
      promptLbl.clutter_text.ellipsize = 0;
      askCard.add_child(promptLbl);

      if (q.handoff_applied) {
        const winLabel = q.handoff_window_title || `#${q.window_id}`;
        const handoffKey =
          q.handoff_target_owner === 'OWNER_SHARED'
            ? 'chat.ask_handoff_shared'
            : 'chat.ask_handoff_private';
        const hBanner = new St.Label({
          text: this._t(handoffKey, { win: winLabel }),
          style_class: 'muta-ask-handoff-banner',
          x_expand: true,
        });
        hBanner.clutter_text.line_wrap = true;
        hBanner.clutter_text.line_wrap_mode = 2;
        hBanner.clutter_text.ellipsize = 0;
        askCard.add_child(hBanner);
      }

      const submitAnswer = (status: 'answered' | 'completed' | 'cancelled', answer: string, choice = '') => {
        this._questionDraftById.delete(q.question_id);
        this._daemon
          .resolveUserQuestion(q.question_id, { status, answer, selected_choice: choice })
          .catch((e) => logError(e, 'Muta: resolveUserQuestion failed'));
      };

      if (Array.isArray(q.choices) && q.choices.length > 0) {
        const choicesBox = new St.BoxLayout({
          vertical: true,
          style_class: 'muta-starter-list',
          x_expand: true,
        });
        for (const ch of q.choices) {
          const cBtn = new St.Button({ style_class: 'muta-ask-choice-btn', x_expand: true });
          const cLbl = new St.Label({ text: ch, style_class: 'muta-starter-label', x_expand: true });
          cLbl.clutter_text.line_wrap = true;
          cLbl.clutter_text.line_wrap_mode = 2;
          cLbl.clutter_text.ellipsize = 0;
          cBtn.set_child(cLbl);
          cBtn.connect('clicked', () =>
            submitAnswer(q.kind === 'action' ? 'completed' : 'answered', ch, ch)
          );
          choicesBox.add_child(cBtn);
        }
        askCard.add_child(choicesBox);
      }

      let askEntry: any = null;
      if (q.allow_free_text !== false) {
        askEntry = new St.Entry({
          text: this._questionDraftById.get(q.question_id) || '',
          hint_text: this._t('chat.ask_hint'),
          style_class: 'muta-entry muta-ask-entry',
          x_expand: true,
          can_focus: true,
          reactive: true,
        });
        askEntry.connect('button-press-event', () => {
          askEntry.clutter_text.grab_key_focus();
          return Clutter.EVENT_PROPAGATE;
        });
        askEntry.clutter_text.connect('text-changed', () => {
          this._questionDraftById.set(q.question_id, askEntry.get_text());
        });
        askEntry.clutter_text.connect('activate', () => {
          const val = askEntry.get_text().trim();
          if (val || q.kind === 'action') {
            submitAnswer(q.kind === 'action' ? 'completed' : 'answered', val);
          }
        });
        askCard.add_child(askEntry);
      }

      const btnRow = new St.BoxLayout({ style_class: 'muta-tabs', x_expand: true });
      const primaryLbl =
        q.action_label ||
        (q.kind === 'action' ? this._t('chat.ask_done_btn') : this._t('chat.ask_submit_btn'));
      const primaryBtn = new St.Button({
        label: primaryLbl,
        style_class: 'muta-btn muta-btn-active',
        x_expand: true,
      });
      primaryBtn.connect('clicked', () => {
        const val = askEntry ? askEntry.get_text().trim() : '';
        if (q.kind === 'question' && !val && (!q.choices || q.choices.length === 0)) {
          askEntry?.clutter_text?.grab_key_focus();
          return;
        }
        submitAnswer(q.kind === 'action' ? 'completed' : 'answered', val);
      });
      const cancelAskBtn = new St.Button({
        label: this._t('chat.ask_cancel_btn'),
        style_class: 'muta-btn',
      });
      cancelAskBtn.connect('clicked', () => submitAnswer('cancelled', ''));
      btnRow.add_child(primaryBtn);
      btnRow.add_child(cancelAskBtn);
      askCard.add_child(btnRow);
      stream.add_child(askCard);
    }

    // Ephemeral live thinking + streaming progress card (auto-removed when reply arrives)
    if (this._isThinking) {
      const thinkCard = new St.BoxLayout({
        vertical: true,
        style_class: 'muta-chat-thinking',
        x_expand: true,
      });
      const headRow = new St.BoxLayout({ style_class: 'muta-tabs', x_expand: true });
      headRow.add_child(new St.Label({ text: '✦', style_class: 'muta-chat-thinking-icon' }));
      this._thinkingLabel = new St.Label({
        text: `${this._thinkingText}${'.'.repeat(this._thinkingDotCount)}`,
        style_class: 'muta-chat-thinking-text',
        x_expand: true,
      });
      headRow.add_child(this._thinkingLabel);
      const stopBtn = new St.Button({
        label: `■ ${this._t('chat.stop')}`,
        style_class: 'muta-chat-stop-btn',
      });
      stopBtn.connect('clicked', () => {
        if (this._activeThreadId) {
          this._daemon.stopChatThread(this._activeThreadId).catch(() => {});
        } else {
          this._daemon.stopChat().catch(() => {});
        }
        this._stopThinking();
        this.render();
      });
      headRow.add_child(stopBtn);
      thinkCard.add_child(headRow);

      const liveItems = activeState?.progress_items || [];
      if (liveItems.length > 0) {
        const liveBox = new St.BoxLayout({
          vertical: true,
          style_class: 'muta-activity-live',
          x_expand: true,
        });
        const tail = liveItems.slice(-8);
        for (const item of tail) {
          const line = new St.Label({
            text: `${activityIcon(item)} ${item.text}`,
            style_class:
              item.status === 'error'
                ? 'muta-activity-item muta-activity-item-err'
                : 'muta-activity-item',
            x_expand: true,
          });
          line.clutter_text.line_wrap = true;
          line.clutter_text.line_wrap_mode = 2;
          line.clutter_text.ellipsize = 0;
          liveBox.add_child(line);
        }
        thinkCard.add_child(liveBox);
      }

      stream.add_child(thinkCard);
    } else {
      this._thinkingLabel = null;
    }

    this._bodyBox.add_child(stream);
    this._scrollBodyToBottom();
  }

  private _renderChatHistoryView(): void {
    this._historyCardPressing = false;
    this._historyRenderSig = this._computeChatThreadsSignature(this._activeThreadId, this._chatThreads);

    if (this._chatThreads.length === 0) {
      const empty = new St.Label({
        text: this._t('chat.history_empty'),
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
      const baseCardCls = isActive ? 'muta-history-card muta-history-card-active' : 'muta-history-card';
      const card = new St.BoxLayout({
        vertical: true,
        style_class: baseCardCls,
        x_expand: true,
        reactive: true,
        track_hover: true,
      });

      const head = new St.BoxLayout({ style_class: 'muta-history-head', x_expand: true });
      const titleRow = new St.BoxLayout({ style_class: 'muta-history-title-row', x_expand: true });
      if (isActive) {
        titleRow.add_child(new St.Label({ text: '●', style_class: 'muta-history-active-dot' }));
      }
      const titleLbl = new St.Label({
        text: t.title || '新しいチャット',
        style_class: 'muta-history-title',
        x_expand: true,
      });
      titleLbl.clutter_text.line_wrap = false;
      titleRow.add_child(titleLbl);
      head.add_child(titleRow);

      const rt = this._threadStates.get(t.id);
      const rtState = rt?.state ?? t.runtime_state ?? 'idle';
      const hasWaiting = Boolean(rt?.pending_question ?? t.has_pending_question) || rtState === 'waiting_user';
      const isUnread = !isActive && Boolean(rt?.unread ?? t.unread);
      if (hasWaiting) {
        head.add_child(
          new St.Label({
            text: this._t('chat.history_waiting'),
            style_class: 'muta-badge muta-history-status-waiting',
            y_align: Clutter.ActorAlign.CENTER,
          })
        );
      } else if (rtState === 'running') {
        head.add_child(
          new St.Label({
            text: this._t('chat.history_running'),
            style_class: 'muta-badge muta-history-status-running',
            y_align: Clutter.ActorAlign.CENTER,
          })
        );
      } else if (rtState === 'queued') {
        head.add_child(
          new St.Label({
            text: this._t('chat.history_queued'),
            style_class: 'muta-badge muta-history-status-queued',
            y_align: Clutter.ActorAlign.CENTER,
          })
        );
      } else if (isUnread) {
        head.add_child(
          new St.Label({
            text: this._t('chat.history_unread'),
            style_class: 'muta-badge muta-history-status-unread',
            y_align: Clutter.ActorAlign.CENTER,
          })
        );
      }

      const isPinned = Boolean(t.pinned);
      const pinBtn = new St.Button({
        label: this._t('chat.history_pin'),
        style_class: isPinned
          ? 'muta-history-pin-btn muta-history-pin-active'
          : 'muta-history-pin-btn',
      });
      pinBtn.connect('clicked', () => {
        this._historyCardPressing = false;
        this._daemon
          .setChatPinned(t.id, !isPinned)
          .then(() => {
            this._historyRenderSig = '';
            this._refreshChatThreads();
          })
          .catch((e) => logError(e, 'Muta: setChatPinned failed'));
      });
      head.add_child(pinBtn);

      const delBtn = new St.Button({ label: '×', style_class: 'muta-history-del-btn' });
      delBtn.connect('clicked', () => {
        this._historyCardPressing = false;
        this._daemon
          .deleteChatThread(t.id)
          .then(() => {
            this._historyRenderSig = '';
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
        const prevLbl = new St.Label({
          text: t.preview,
          style_class: 'muta-history-preview',
          x_expand: true,
        });
        prevLbl.clutter_text.line_wrap = true;
        prevLbl.clutter_text.line_wrap_mode = 2;
        prevLbl.clutter_text.ellipsize = 0;
        card.add_child(prevLbl);
      }

      const winCount = this._liveWindowCountForThread(t);
      const winPart = winCount > 0 ? ` · ${this._t('chat.history_wins', { n: winCount })}` : '';
      const instPart = t.has_custom_instructions ? ` · ${this._t('chat.history_inst')}` : '';
      const metaLine = `${t.updated_label} · ${this._t('chat.history_count', { n: t.message_count })}${winPart}${instPart} · ${t.driver}${t.has_backend_session ? ` · ${this._t('chat.history_ctx')}` : ''}`;
      const metaRow = new St.BoxLayout({ style_class: 'muta-tabs', x_expand: true });
      metaRow.add_child(new St.Label({ text: metaLine, style_class: 'muta-history-meta', x_expand: true }));
      if (!isPinned && typeof t.expires_in_days === 'number' && t.expires_in_days <= 7) {
        const ttlText =
          t.expires_in_days <= 0
            ? this._t('chat.history_expires_today')
            : this._t('chat.history_expires_days', { d: t.expires_in_days });
        metaRow.add_child(new St.Label({ text: ttlText, style_class: 'muta-history-ttl' }));
      }
      card.add_child(metaRow);

      // Make the entire card clickable (excluding pin & × delete buttons) with drag tolerance
      let pressed = false;
      let pressX = 0;
      let pressY = 0;
      const isInsideActionBtn = (ev: any): boolean => {
        let cur: any = ev.get_source?.() ?? null;
        while (cur) {
          if (cur === delBtn || cur === pinBtn) return true;
          if (cur === card) break;
          cur = cur.get_parent?.() ?? null;
        }
        const [ex, ey] = ev.get_coords();
        return this._isPointInsideActor(delBtn, ex, ey) || this._isPointInsideActor(pinBtn, ex, ey);
      };

      card.connect('button-press-event', (_actor: any, ev: any) => {
        if (ev.get_button() !== 1 || isInsideActionBtn(ev)) {
          return Clutter.EVENT_PROPAGATE;
        }
        pressed = true;
        this._historyCardPressing = true;
        [pressX, pressY] = ev.get_coords();
        card.style_class = `${baseCardCls} muta-history-card-pressed`;
        return Clutter.EVENT_PROPAGATE;
      });
      card.connect('leave-event', () => {
        if (pressed) {
          pressed = false;
          this._historyCardPressing = false;
          if (!card.is_destroyed?.()) card.style_class = baseCardCls;
        }
        return Clutter.EVENT_PROPAGATE;
      });
      card.connect('button-release-event', (_actor: any, ev: any) => {
        if (!pressed || ev.get_button() !== 1) {
          return Clutter.EVENT_PROPAGATE;
        }
        pressed = false;
        this._historyCardPressing = false;
        if (!card.is_destroyed?.()) card.style_class = baseCardCls;
        if (isInsideActionBtn(ev)) {
          return Clutter.EVENT_PROPAGATE;
        }
        const [rx, ry] = ev.get_coords();
        const moved = Math.hypot(rx - pressX, ry - pressY);
        if (moved <= 16 && this._isPointInsideActor(card, rx, ry)) {
          this._selectChatThread(t.id);
          return Clutter.EVENT_STOP;
        }
        return Clutter.EVENT_PROPAGATE;
      });

      list.add_child(card);
    }

    this._bodyBox.add_child(list);
  }

  refreshFromDaemon(): void {
    this._refreshPolicy();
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
      .getInstructions()
      .then((inst) => this.setInstructions(inst))
      .catch(() => {});
    this._daemon
      .getPowerState()
      .then((st) => this.setPowerState(st.clamshell, st.displayOff))
      .catch(() => {});
    this._daemon
      .getBoostState()
      .then((st) => this.setBoostState(st.active, st.paused))
      .catch(() => {});
    this._daemon
      .getThreadRuntimeStates()
      .then((res) => {
        this._threadStates.clear();
        for (const [tid, st] of Object.entries(res?.threads || {})) {
          this._threadStates.set(tid, st);
        }
        this._syncThinkingFromActiveState();
        this._updateTabStyles();
        if (this._activeTab === 'chat') {
          this.render();
        }
      })
      .catch(() => {});
    this._loadAgentModels(false);
    this._loadActiveChatThread(true);
    this._refreshChatThreads();
  }
}
