# Changelog

All notable changes to **Muta** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0/).

## [Unreleased]

## [0.7.0] - 2027-01-02

### Added
- **Multi-Thread Parallel Chat Execution, Window Locks, Steering & Autonomous Mode (`daemon/src/muta_daemon/thread_orchestrator.py`, `daemon/src/muta_daemon/chat_store.py`, `daemon/src/muta_daemon/agent_driver.py`, `daemon/src/muta_daemon/dbus_service.py`, `shell-extension/src/sidebar.ts`, `daemon/tests/test_autonomous_chat.py`)**:
  - Added `ChatThreadOrchestrator` supporting parallel background chat threads (configurable `agent.max_parallel_threads`), Boost-mode serial auto-queueing, per-thread window write locks with conflict resolution (`ask` / `wait` / `exclude`), per-thread console sessions (`thread_<id>`), mid-run message queueing & immediate interrupt-and-steer, pinned threads, and inactivity TTL pruning (`agent.history_ttl_days`).
  - Added human-in-the-loop `desktop_ask_user` (question / manual action with temporary ownership handoff) and `chat_report_progress` across Daemon, MCP, and Sidebar Chat UI, plus autonomous multi-cycle execution with configurable cycle cap (`agent.autonomous_max_cycles`, default `10`) and anti-injection history compaction.
- **Click-Through Transparent Window Overlays (`daemon/src/muta_daemon/overlay.py`, `shell-extension/src/overlayRenderer.ts`, `shell-extension/src/windowOverlay.ts`, `daemon/tests/test_overlay.py`, `shell-extension/tests/overlay_gjs_test.mjs`)**:
  - Added `desktop_window_overlay` (`set` / `add` / `remove` / `clear` / `list`) rendering Cairo/Pango/librsvg annotations (`text`, `rect`, `circle`, `arrow`, `line`, `image`/inline SVG) clipped to permitted windows with per-chat/global enable controls, TTL expiry, and Layer 2/3 SVG sanitization (`<style>` child-element rejection and `<use>` cycle/fanout guards).
- **Second Comprehensive Security & Functional Audit (`docs/AUDIT_v2.md`, `daemon/tests/test_security_and_audit_fixes.py`)**:
  - Re-verified all 24 items from `docs/AUDIT.md`, audited all post-`v0.3.0` features, and remediated all 23 detected/regressed findings (`SEC-13`–`SEC-25`, `FUNC-13`–`FUNC-22`) with automated regression tests.

### Security
- **Layer 1 Isolated `seat1` Clipboard, Auth Dialog & Environment Hardening (`patches/mutter/`, `scripts/build-mutter.sh`, `scripts/setup-dev.sh`)**:
  - Implemented `seat1`-isolated Wayland paste (`MetaAiBytesOffer`) and client selection capture in Mutter C so Wayland native windows never touch human `seat0` `St.Clipboard`; gated XWayland fallback and `desktop_clipboard(scope="user")` behind explicit interactive user approval (`once` / `thread` / `deny`) (`SEC-19`).
  - Blocked `OWNER_AI` auto-inheritance for authentication dialogs (Polkit / GCR / Keyring) and XWayland/`transient_for`/`xdg_activation` paths (`SEC-21`), prevented single-window Shared resume from clearing global emergency lock (`FUNC-17`), stripped `/opt/muta` from `LD_LIBRARY_PATH` / `GI_TYPELIB_PATH` in `MetaLaunchContext`, and kept `/opt/muta` owned by `root:root` (`SEC-25`).
- **Layer 2 `Compositor` Caller Auth, Thread Isolation & Handoff Privacy Blocklist (`shell-extension/src/compositorDbus.ts`, `shell-extension/src/windowOverlay.ts`, `shell-extension/src/windowMenuPatch.ts`, `shell-extension/src/sidebar.ts`)**:
  - Converted exported `Compositor` D-Bus methods to async `invocation`-verified dispatch restricting management/handoff/host-clipboard APIs to `muta-daemon` and AI APIs to verified `muta-daemon` / `muta-mcp` / thread-scoped `xdg-dbus-proxy`, and routed `applyWindowContextMap` through `_isBoostExcludedApp` and `HandoverManager` (`SEC-20`).
  - Enforced per-thread window write locks, `conflict_mode="exclude"` read/write blocks, per-thread `MUTA_THREAD_TOKEN` / `xdg-dbus-proxy` attribution, `thread_<id>` console isolation, and `ClearWindowOverlay(0)` scoping (`SEC-17`).
  - Hardened `desktop_ask_user` handoff across both `OWNER_AI` and `OWNER_SHARED` (including Boost Mode) with a global hard privacy blocklist (blocking all threads, `ai_read_scope="all_windows"`, AT-SPI2, external MCP, and blacking out rects in `CaptureScreen`), owner-epoch verification on restore, and never auto-reclaiming on `cancelled` or `StopChat` (`SEC-18`).
- **Layer 3/4 AT-SPI2, Lockscreen, CLI Sandbox, `$HOME` Masking & Portal Hardening (`daemon/src/muta_daemon/`, `mcp-server/src/muta_mcp/`)**:
  - Enforced compositor-authoritative window metadata and `excluded_windows` filtering in `GetA11ySnapshot` / `ReadA11yText` (`SEC-13`) and fail-closed behavior during screen lock or offline Compositor (`SEC-14`).
  - Mounted CLI agent workspaces read-only per thread, stacked `--ro-bind` guards over executable CLI config/hook/plugin paths in-place without copying credentials, sandboxed `agy models` inside `bwrap`, and restricted Codex `model_catalog_json` under `~/.codex/` (`SEC-15`).
  - Hardened `$HOME` RW persistence masking for uncreated dotfiles/symlinks (`SEC-16`), anti-injection compaction preserving Custom Instructions (`SEC-22`), split PTY `ConsoleSendInput` line reconstruction & network enforcement, `--clearenv` for GUI/portal `bwrap`, and fail-closed `OWNER_AI` resolution in `file_chooser_portal.py` (`SEC-24`).

### Fixed
- **Concurrency, Responsiveness & UI Consistency (`FUNC-13`–`FUNC-22`)**:
  - Moved overlay RPCs onto worker threads to prevent GLib MainLoop deadlocks (`FUNC-13`), added immediate cancellation for `batch_actions` sleeps, approvals, `console_exec`, and CLI stop (`SIGTERM -> SIGKILL`) (`FUNC-14`), released `_seat1_lock` during sleeps and approval waits (`FUNC-15`), serialized concurrent `ask_user` calls per thread (`FUNC-16`), purged orchestrator & thread console state on `DeleteChatThread` / TTL prune (`FUNC-19`), validated HTTP API base URLs with a 32 MiB response limit (`FUNC-20`), locked `deny`-rule apps in window menus/sidebar (`FUNC-21`), and synced Sidebar Console & external terminal attach to the active chat thread's `thread_<id>` session (`FUNC-22`).

## [0.6.1] - 2027-01-01

### Fixed
- **Chat Vertical Scroll Trapping on Horizontal Scrollbars (`shell-extension/src/markdown.ts`)**:
  - Intercepted `scroll-event` on `St.ScrollBar` child actors inside `createAutoHScrollView()` via `GObject.signal_stop_emission_by_name()` and returned `Clutter.EVENT_PROPAGATE`, preventing GNOME Shell's default `StScrollBar` handler from swallowing vertical wheel/touchpad scroll events when the pointer slowly passes over a code block, display math, or table horizontal scrollbar while keeping click/drag and intentional horizontal scrolling intact.
  - Ignored `CLUTTER_EVENT_FLAG_POINTER_EMULATED` compatibility scroll events in `createAutoHScrollView()` so smooth horizontal scrolling is not double-applied alongside emulated discrete events.

## [0.6.0] - 2027-01-01

### Added
- **Custom Instructions for Sidebar Chat (`daemon/src/muta_daemon/instructions.py`, `daemon/src/muta_daemon/chat_store.py`, `daemon/src/muta_daemon/agent_driver.py`, `daemon/src/muta_daemon/dbus_service.py`, `daemon/src/muta_daemon/settings_app.py`, `daemon/src/muta_daemon/i18n.py`, `shell-extension/src/sidebar.ts`, `shell-extension/src/daemonClient.ts`, `shell-extension/src/extension.ts`, `shell-extension/src/types.ts`, `shell-extension/src/i18n.ts`, `shell-extension/stylesheet.css`, `daemon/tests/test_instructions.py`)**:
  - Added an isolated global custom instructions engine persisted to `~/.config/muta/instructions.toml` (`0600` atomic writes, mtime hot-reload, 64 KB total limit), independent of `policy.toml` and permission profile switches, supporting multiple ordered named rules with individual ON/OFF toggles, `always` / `boost` scopes, and 3 built-in system prompt modes (`append`, `replace` with dedicated base text, and `disable`) while always preserving dynamic window/Boost context.
  - Added per-chat-thread instruction persistence in `ChatStore` (`disable_global`, live-inheriting per-rule `rule_overrides` deltas, and `custom_text`) and unified prompt composition across all Sidebar Chat drivers (`claude` via `--append-system-prompt`, `codex` via `-c developer_instructions=...`, `agy` via per-turn dynamic prompt injection, native system prompts on `gemini-api` / `claude-api` / `openai-compat`, and metadata reporting on `mock`).
  - Added privileged D-Bus APIs (`GetInstructions`, `UpdateInstructions`, `PreviewInstructions`, `SetChatInstructions`) and `InstructionsChanged` signal restricted to `_PRIVILEGED_DBUS_METHODS` and excluded from `AGENT_DBUS_PROXY_DAEMON_METHODS` so disabled/draft rules are never exposed to sandboxed agents.
  - Added a dedicated **Custom Instructions** page in `muta-settings` (GTK4 / libadwaita, JA/EN) with `Adw.Dialog` rule creation/editing, reordering, Boost badges, Normal/Boost effective prompt preview, built-in system prompt viewer/copy, and replacement editor.
  - Added a compact composer-bar `Rules` pill and inline collapsible drawer in the GNOME Shell sidebar (Dark / Light / High Contrast, JA/EN) for per-chat global-rule delta toggles, one-click mute/reset, auto-saved multi-line chat-specific addendum (Enter for newline), quick jump to `muta-settings`, and custom-instruction indicators in chat history cards.
  - Documented the Custom Instructions feature in `README.md` and `README.ja.md`, and added 10 unit/integration/security tests in `daemon/tests/test_instructions.py`.

## [0.5.0] - 2026-12-30

### Added
- **Unified GTK4 / Libadwaita Sidebar Theme (`shell-extension/src/theme.ts`, `shell-extension/src/sidebar.ts`, `shell-extension/src/markdown.ts`, `shell-extension/src/markdownParser.ts`, `shell-extension/src/mathUnicode.ts`, `shell-extension/src/codeHighlight.ts`, `shell-extension/stylesheet.css`)**:
  - Revamped the entire Muta sidebar theme (Header, Tabs, Windows, Console, Chat, History, Composer, Model Picker, Quick Menu, Context Overlay, Boost/Approval/Handover cards, scrollbars, and edge trigger) to match native GTK4 / Libadwaita styling while keeping all element placements unchanged.
  - Added live desktop theme synchronization via `St.Settings` (`color-scheme`, `gtk-theme`, `accent-color`, `high-contrast`) and `St.ThemeContext`, automatically adapting between Libadwaita Light/Dark surfaces, `-st-accent-color` / `-st-accent-fg-color`, and High Contrast borders, and switched header/composer/picker controls to GTK symbolic icons.
  - Added Light & Dark theme support across Chat Markdown (links, inline code, headings, tables, alerts), LaTeX math (Unicode and MathJax SVG foregrounds), and GtkSourceView-aligned Adwaita Dark / Light syntax highlighting palettes, with automated GJS theme tests (`shell-extension/tests/markdown_gjs_test.mjs`).
- **GUI-First Window Text Reading, Atomic Editing & Status Tools (`daemon/src/muta_daemon/a11y.py`, `daemon/src/muta_daemon/text_edit.py`, `daemon/src/muta_daemon/dbus_service.py`, `daemon/src/muta_daemon/agent_driver.py`, `shell-extension/src/compositorDbus.ts`, `mcp-server/src/muta_mcp/`)**:
  - Added `desktop_read_window_text` (D-Bus `ReadA11yText`) for non-destructive AT-SPI2 full-text reading with optional `line_numbers` / `start_line` / `end_line` slicing and strict password-field redaction.
  - Added SEC-05-safe atomic `CopyTextFromWindow` (`desktop_clipboard(action="copy_from_window")`) and `desktop_edit_window_text` (`old_text`/`new_text`, `start_line`/`end_line`, `insert_at_line`, or `full_text`) with strict pre-mutation validation, single-step `Ctrl+Z` paste, optional verification, and `save=False` default, plus `snapshot_id` + `ref` focusing in `desktop_type_text`.
  - Added `desktop_get_status` tool, selectable `format="jpeg"|"png"` for window/screen captures, expanded `desktop_batch_actions` schema, `ReadA11yText`/`CopyTextFromWindow` in the CLI agent `xdg-dbus-proxy` allowlist, GUI-first agent instructions, and regression/E2E tests (`daemon/tests/test_text_edit.py`, `mcp-server/tests/test_mcp_dbus_e2e.py`).
- **Per-Session & Global Window Context Persistence (`daemon/src/muta_daemon/chat_store.py`, `daemon/src/muta_daemon/dbus_service.py`, `shell-extension/src/sidebar.ts`, `shell-extension/src/compositorDbus.ts`, `shell-extension/src/daemonClient.ts`, `shell-extension/src/i18n.ts`, `daemon/tests/test_chat_window_context.py`)**:
  - Persisted AI/Shared/Readable window attachments per chat session (`SetChatWindows`) and across sessions via Global window pins (`GetGlobalWindows` / `SetGlobalWindows`, `🌐 Global` toggle in Windows tab, and `×` detach controls in Chat context chips/overlay), atomically restoring live session window state on thread switches (`applyWindowContextMap` / `replaceBoostSnapshot`).
  - Promoted `Default Command Policy` (`console.default_command`) into the top-level Console/Network/Clipboard settings group in `muta-settings` (`daemon/src/muta_daemon/settings_app.py`, `daemon/src/muta_daemon/i18n.py`).

### Fixed
- **Window Ownership Borders on Secondary Displays & Stacking (`shell-extension/src/windowOverlay.ts`)**:
  - Inhibited KMS direct scanout (`disable_unredirect` / `enable_unredirect`) while ownership borders are visible so maximized windows on secondary monitors never occlude borders, and tracked `window_manager` stacking, monitor change, and window actor visibility signals.
- **Console Disallowed-Path Scanning (`daemon/src/muta_daemon/console.py`, `daemon/tests/test_console.py`)**:
  - Stripped heredoc bodies before scanning shell commands for host paths, handled `$HOME`/`${HOME}` and quoted paths containing spaces or Japanese characters, and prevented falling back to `/` during mount approval.
- **Direct API Tool Loop & Redaction (`daemon/src/muta_daemon/agent_driver.py`, `daemon/src/muta_daemon/dbus_service.py`)**:
  - Improved Gemini SSE part merging, tool-loop limit wrap-up, clean history handling, screenshot pruning, and protected-window rectangle redaction (`_redact_protected_rects`).

## [0.4.1] - 2026-12-28

### Fixed
- **Chat History Card Click Reliability (`shell-extension/src/sidebar.ts`, `shell-extension/stylesheet.css`)**:
  - Made the entire history card clickable (excluding the `×` delete button) with pressed feedback and 16px pointer-jitter tolerance, eliminating unclickable dead zones on metadata rows, padding, and gaps between title/preview buttons.
  - Added thread-list diffing, monotonic refresh generation tracking (`_historyRefreshGen`), and active-press/selection guards in `_refreshChatThreads()` so opening History no longer destroys cards mid-click or overwrites `_activeThreadId` with stale responses.
- **Right-Edge Tiling Drag Interruption (`shell-extension/src/sidebar.ts`)**:
  - Suspended the right-edge `Meta.Barrier` and `_edgeTrigger` on `Meta.Display::grab-op-begin` and re-armed them 350ms after `grab-op-end`, and guarded edge triggers against `global.display.is_grabbed()` and held mouse buttons (`BUTTON1_MASK` / `BUTTON2_MASK` / `BUTTON3_MASK`), preventing window tiling, tab/file D&D, and text-selection drags to the right screen edge from summoning the sidebar or cancelling the drag.

## [0.4.0] - 2026-12-28

### Added
- **Chat UI LaTeX Math & Extended Markdown Rendering (`shell-extension/src/markdownParser.ts`, `shell-extension/src/markdown.ts`, `shell-extension/src/mathRenderer.ts`, `shell-extension/src/mathUnicode.ts`, `shell-extension/src/codeHighlight.ts`, `shell-extension/vendor-entry/`)**:
  - Added hybrid LaTeX math rendering supporting `$...$`, `$$...$$`, `\(...\)`, and `\[...\]` with currency/shell-variable (`$100`, `$HOME/$USER`, `\$`) and code-span guards: simple inline formulas render via Unicode + Pango, while complex inline formulas and display blocks render via lazy-loaded `mathjax-full` (pure-path SVG) + `librsvg` (`Rsvg.Handle`) with baseline-aligned `PangoCairo` shape rendering (`Pango.attr_shape_new`), HiDPI/font-size scaling, raw-LaTeX copy buttons, TeX length/macro guards, LRU caching, and monospace error fallbacks.
  - Added lazy-loaded `highlight.js` syntax highlighting (30 languages → Pango markup) with horizontal scrolling and a per-block `Wrap` toggle, plus 4+-backtick nested fences and `~~~` tilde fences.
  - Upgraded Markdown tables to `Clutter.GridLayout` with column alignment (`:---`, `:---:`, `---:`), pipe-in-code/math/escape splitting, and overflow-only horizontal scrolling; added GFM task lists (`- [ ]` / `- [x]`), multi-level nested lists with continuation lines, GitHub Alerts (`> [!NOTE]`, `[!TIP]`, `[!IMPORTANT]`, `[!WARNING]`, `[!CAUTION]`), `h1`–`h6`, and `_italic_`.
  - Added an automated `gjs -m` Markdown/MathJax/highlight.js test suite (`shell-extension/tests/markdown_gjs_test.mjs`, `npm --prefix shell-extension test`).
- **Chat Context Chips Dynamic Fit & Floating Hover Overlay (`shell-extension/src/sidebar.ts`, `shell-extension/src/i18n.ts`, `shell-extension/stylesheet.css`)**:
  - Dynamically sized Chat context chips to sidebar width and font size so chips never clip and `+N` always fits, revealing a scrollable floating `uiGroup` overlay above the composer on hover (when any title is truncated or `+N` is present) displaying all attached windows with status dots, ownership badges (`AI` / `Shared` / `Paused` / `Read`), and full titles.

### Fixed
- **Chat Redraw Isolation & Scrollbar Polish (`shell-extension/src/extension.ts`, `shell-extension/src/sidebar.ts`, `shell-extension/src/markdown.ts`, `shell-extension/stylesheet.css`)**:
  - Decoupled `onWindowsChanged()` and non-layout policy updates from rebuilding the Chat message stream so background window events only refresh context chips and tab badges.
  - Added `createAutoHScrollView()` (`EXTERNAL` ↔ `ALWAYS` synced to `hadjustment` overflow) so math, code, and table blocks hide horizontal scrollbars completely when content fits.
  - Aligned the Chat vertical scrollbar flush against the right edge of the screen by shifting sidebar horizontal padding onto inner chrome/content containers and removing default `StScrollBar > .vhandle` border inset.

## [0.3.3] - 2026-12-27

### Added
- **Atomic Pointer Click / Drag / ScrollAt APIs across Layers 1–4 (`patches/mutter/`, `shell-extension/src/compositorDbus.ts`, `daemon/`, `mcp-server/`)**:
  - Added Layer 1 C helpers `meta_ai_seat_manager_inject_pointer_button_at()` and `meta_ai_seat_manager_inject_pointer_scroll_at()` delivering back-to-back `motion + frame` followed by `button/axis + frame` in a single `wl_display_flush_clients()` burst (zero interleave gap while respecting XWayland's frame-buffered `wl_pointer.motion` semantics).
  - Added Layer 2 async D-Bus methods `InjectPointerClick`, `InjectPointerDrag` (multi-step interpolated drag), and `InjectPointerScrollAt` (multi-frame per-notch wheel scroll with `axis_source(WHEEL)` + `axis_value120` / `axis_discrete` + `axis`, clamped to `±20` notches) on `org.muta.AiDesktop.Compositor`, aborting immediately with `ERR_PAUSED_BY_USER` on human intervention without duplicate release events.
  - Added temporary `OWNER_SHARED` human `CLUTTER_MOTION` suppression during active AI button presses / 80ms post-action guard so stray human hover does not hijack XWayland or single-seat click/drag coordinates (human click/key/scroll still preempts immediately).
  - Routed MCP (`desktop_pointer_action`, `desktop_click_ref`, `desktop_batch_actions`) and Direct API drivers (`agent_driver.py`, `dbus_service.py`) through the new atomic APIs, added full `drag` (`to_x`/`to_y`) and `dx`/`dy` wheel-notch support to Direct API drivers (preserving legacy `scroll_dx`/`scroll_dy` compatibility), and added the 3 new methods to the CLI agent `xdg-dbus-proxy` allowlist.

### Fixed
- **Shared / Boost Trackpad Scroll Stutter (`shell-extension/src/compositorDbus.ts`)**:
  - Tracked already-paused notification state (`_pausedNotifiedWindows` / `_boostPaused`) so throttled 250ms `user-intervened` keep-alive events during continuous trackpad scrolling only reset the inactivity auto-resume timer instead of rebuilding the sidebar (`Clutter.Clone` previews), window borders, and D-Bus broadcasts 4 times per second.
- **XWayland Click & Multi-Notch Horizontal/Vertical Scroll Reliability (`patches/mutter/overlay/src/ai/meta-ai-wayland-seat.c`, `shell-extension/src/compositorDbus.ts`)**:
  - Emitted `wl_pointer.motion` in its own `wl_pointer.frame` before `wl_pointer.button` / `axis` so XWayland moves the X11 cursor prior to queuing `ButtonPress`/`ButtonRelease`, and split scroll requests into paced per-notch frames (minimum 2 sub-frames with quarter-notch `axis_value120` precision) so XInput2 clients reliably scroll even right after `XI_DeviceChanged`.

## [0.3.2] - 2026-12-27

### Fixed
- **Sandboxed Console & `$HOME` Masking (`daemon/src/muta_daemon/policy.py`, `daemon/src/muta_daemon/console.py`)**:
  - Skipped mounting non-existent `sensitive_home_dirs` paths (e.g. `~/.aws`) inside `append_bwrap_directory_mounts()`, fixing immediate `bwrap` crashes (`Can't mkdir ...: Read-only file system`) when `$HOME` is mounted `ro` and preventing empty directory creation on host `$HOME` when mounted `rw`.
  - Added startup liveness verification and `bwrap` stderr surfacing in `BwrapPtySession._start_process()` so failed sessions are never cached with opaque `Session default exited` errors, and guarded per-session rebuilds in `_reconfigure_sessions()` / `refresh_sandbox_mounts()`.
- **Sandboxed GUI User Fonts & Symlinked Cache Support (`daemon/src/muta_daemon/policy.py`, `daemon/src/muta_daemon/sandbox_app.py`, `daemon/src/muta_daemon/file_chooser_portal.py`)**:
  - Added `append_bwrap_gui_font_mounts()` exposing `~/.local/share/fonts`, `~/.fonts`, `~/.config/fontconfig`, `~/.cache/fontconfig`, and `~/.fonts.conf` read-only for sandboxed terminals, Nautilus, and restricted file chooser dialogs so user-installed monospace/Nerd Fonts render identically to the host instead of falling back to proportional CJK fonts in VTE.
  - Resolved symlinked `~/.cache` targets (e.g. `~/.cache -> /mnt/data/.cache`) when `$HOME` is mounted `ro` and overlaid `~/.cache/dconf` with a private writable `--tmpfs` to eliminate `dconf` read-only errors.
- **Layer 1 Shared Terminal IME Recovery (`patches/mutter/overlay/src/ai/meta-ai-wayland-seat.c`)**:
  - Re-asserted `seat0` keyboard and `zwp_text_input_v3` focus after `seat1` sends `wl_keyboard.leave` / `zwp_text_input_v3.leave` on a surface currently focused by `seat0` (and not `OWNER_AI`), preventing GTK4/VTE from disabling IBus/IME when temporarily reclaiming a `Shared` terminal after AI key injection.
- **Layer 2 Sandboxed Popups, Window Borders & Chat Context Chips (`shell-extension/src/handover.ts`, `shell-extension/src/windowOverlay.ts`, `shell-extension/src/sidebar.ts`, `shell-extension/stylesheet.css`)**:
  - Filtered non-`NORMAL`/`DIALOG` popup windows out of `HandoverManager.handleWindowMapped()`, kept dialogs out of `_sandboxByWinId`, and added sibling refcounting before calling `closeSandbox()` so dismissing right-click menus in sandboxed Nautilus/terminals no longer kills the parent sandbox; child dialogs now inherit the live sibling window's current owner.
  - Widened window ownership borders to `4px` outset by `2px × scale_factor` (straddling the window edge with `14px` floating / `0px` maximized radius and monitor/workarea clamping) to absorb ±1–2px fractional-scaling rounding drift without bleeding across monitors.
  - Unified readable (`#22c55e` green) and paused (`#f87171` red) dot colors in Chat context chips with window borders and Windows tab cards.

## [0.3.1] - 2026-12-27

### Added
- **Per-Terminal Wayland Sandbox Profiles & Honest Fallback (`daemon/src/muta_daemon/sandbox_app.py`, `shell-extension/src/`)**:
  - Passed `source_app_id` through `LaunchSandboxedApp` so native Wayland standalone terminals (`ptyxis`, `kgx`, `alacritty`, `kitty`, `foot`, `ghostty`, `wezterm`, `konsole`) launch their own binary inside `bwrap` with standalone/working-directory flags, `/sys/class/drm` + `QT_QPA_PLATFORM=wayland`, and read-only mounts of only that terminal's own config directory.
  - Explicitly classified X11-only (`xterm`) and server-coupled (`gnome-terminal`) terminals as unsupported for direct `bwrap` isolation, falling back cleanly to the first installed supported Wayland terminal (preferring Ptyxis) with an inline notice in the handover card.
  - Added multi-tab / single-instance terminal CWD disambiguation via window title matching in `detect_window_directory()`.
  - Documented the exact Sandboxed GUI Handover support scope in `README.md`, `README.ja.md`, and `muta-settings`.

## [0.3.0] - 2026-12-27

### Added
- **Boost Mode (Full-Desktop AI Control across Layers 1–4)**:
  - Toggleable from the sidebar quick menu (`⋮`) with a confirmation card and prominent active/paused banner + top-bar badge (`Muta ⚡BOOST` / `Muta ⚡PAUSED`).
  - Snapshots pre-Boost window ownership and switches all non-protected windows (excluding `muta-settings` and `app_read_rules`-denied password managers) to `OWNER_SHARED`, auto-enrolling newly mapped windows.
  - Global human mediation: any human (`seat0`) input pauses all Boost windows together, supporting both manual Resume and inactivity auto-resume (`windows.shared_auto_resume_sec`); stopping Boost or pressing `Super+Shift+Escape` immediately restores the pre-Boost ownership snapshot.
  - Configurable `boost.sandbox_mode` in `policy.toml` & `muta-settings` (`follow_policy` default, `home_plus_policy` adding `$HOME` RW with sensitive dir masking, or `unrestricted` disabling `bwrap` while keeping all hard security invariants).
  - Four Boost-only MCP tools (`desktop_launch_app`, `desktop_capture_screen` with automatic `muta-settings` / protected-window blackout redaction, `desktop_window_manage`, `desktop_global_shortcut` honoring `gui.sensitive_shortcuts`) plus `desktop://boost` resource.
- **Custom `FileChooser` Portal Backend (§3.3)**:
  - Implemented `org.freedesktop.impl.portal.desktop.muta` (`muta-filechooser-portal`) + `muta.portal` / `Muta-portals.conf` installation in `scripts/install-session.sh`.
  - Transparently proxies `OWNER_USER` requests to GNOME/GTK upstream portals while replacing `OWNER_AI`/`OWNER_SHARED` dialogs with a `bwrap`-sandboxed GTK4 restricted file picker exposing only policy-allowed directories and re-validating returned URIs.
- **Single-Process Child Window Attribution (§2.4)**:
  - Hooked `xdg_activation_v1` in Mutter Layer 1 (`meta-wayland-activation.c`) to propagate `OWNER_AI`/`OWNER_SHARED` from the requesting surface when `inherit_ai_spawned_windows != "off"`, plus recent-`seat1` PID attribution heuristic when `inherit_ai_spawned_windows == "all_ai_spawned"`.
- **Clamshell Mode & Display PowerSaveMode UI (§5.1, §5.2)**:
  - Added Clamshell (keep-awake) and Display Off (screen-off while AI continues running) toggles to the sidebar quick menu (`⋮`), top-bar Clamshell indicator (`Muta ☕`), and automatic display wake on any human (`seat0`) input while ignoring `seat1` AI input.
- **`OWNER_SHARED` Passthrough Mode Wiring (§2.3)**:
  - Wired `windows.shared_passthrough_apps` glob patterns in Layer 2 to call `MetaAiSeatManager.set_shared_mode(..., PASSTHROUGH)` so configured apps do not auto-pause AI on human input.
- **Console Disallowed-Path Auto-Approval & Remount (§4.2)**:
  - Added pre-execution path inspection and post-failure error detection in `ConsoleManager.exec`, surfacing an inline sidebar approval card (`RO (Temp)`, `RW (Temp)`, `RO (Persist)`, `RW (Persist)`, `Deny`), remounting `bwrap` preserving `cwd`, and automatically retrying the command.
- **MCP Real-Time Resource Notifications (§7.3.A)**:
  - Added background D-Bus signal listener in `muta-mcp` pushing real-time `notifications/resources/updated` (both `subscriptions/listen` and legacy `resources/subscribe`) on `WindowStateChanged`, `UserIntervened`, `PolicyChanged`, and `BoostStateChanged`.
- **Expanded Direct API / Local LLM Drivers & Settings UI Redesign**:
  - Added `claude-api` (Anthropic Messages API direct) and `openai-compat` (`llama-server`, Ollama, LM Studio, OpenAI, and custom endpoints with optional API key, `/v1/models` discovery, and manual model override) alongside `gemini-api`, sharing a unified 16-tool native Muta execution layer with multimodal screenshot vision support.
  - Added `GetProviderApiKeyStatus`, `SetProviderApiKey`, `TestAgentConnection`, and `LogGuiAudit` D-Bus methods on `org.muta.AiDesktop.Daemon`.
  - Redesigned `muta-settings` AI Platform page separating **CLI Agents** and **API / Local LLM** groups, removing the duplicate Gemini API key row, and adding contextual endpoint presets, Base URL, single-row API key management, manual model entry, and live connection testing.

### Security
- **CLI Agent OS Isolation (`SEC-01`)**: Isolated `agy`, `codex`, and `claude` CLI drivers inside `bubblewrap` (`bwrap`) with a neutral workspace (`~/.local/state/muta/agent-workspace`), `--clearenv`, privilege-escalation masking, and a method-allowlisted Muta-only `xdg-dbus-proxy` socket; restricted `claude` CLI with `--tools ""` and `--allowedTools "mcp__muta-desktop__*"` and JSON-escaped `codex` TOML `-c` arguments.
- **Unified Policy & Audit Enforcement (`SEC-02`, `SEC-04`, `SEC-10`, `SEC-11`)**:
  - Wired `window.read`, `gui.input`, `gui.shortcut` (with canonical shortcut normalization), and `HARD_PROTECTED_APPS` (`muta-settings`, `gcr-prompter`, `polkit` auth prompts) across Layer 1, Layer 2, Daemon, API tool execution, and Layer 4 MCP with audit logging (`audit.jsonl`).
  - Enforced `PolicyEngine` + `AuditLogger` on `console_interactive` (`ConsoleSendInput`), multiline/flag-order command detection, `sudo`/`pkexec`/`su` binary masking, `--clearenv` in `console.py`, and initial `--unshare-net` + approval-gated network enablement for `console.network = "ask"`.
  - Added Session D-Bus caller authentication (`enforce_dbus_caller_auth`) restricting privileged Daemon management methods to verified GNOME Shell / `muta-settings` callers.
- **Expanded `$HOME` Masking, Clipboard, Screen Redaction, Portal & File Permissions (`SEC-03`, `SEC-05`, `SEC-06`, `SEC-07`, `SEC-08`, `SEC-09`, `SEC-12`)**:
  - Unified `$HOME` RW sensitive masking across `console.py`, `sandbox_app.py`, and `file_chooser_portal.py`, adding shell rc / systemd / D-Bus / autostart / credential paths and blocking not-yet-existing sensitive paths.
  - Strictly isolated `GetClipboard` / `SetClipboard` to `seat1` only; moved HiDPI-scaled blackout redaction (covering all mapped excluded windows, transient dialogs, and `Main.modalCount > 0` auth prompts) into Layer 2 `CaptureScreenAsync`.
  - Added Layer 1 `xdg_foreign` lookup for Wayland `FileChooser` `wayland:<handle>` resolution with fail-closed fallback, routed `Super+Shift+A` through `HandoverManager`, enforced strict PID + geometry matching & collision rejection in AT-SPI2 (`a11y.py`), hardened `/opt/muta` to `root:root` (`go-w`) in `install-session.sh --system`, moved `run-devkit.sh` config to `$XDG_RUNTIME_DIR` (`0700`/`0600`), and enforced atomic `0700`/`0600` permissions on secrets, `policy.toml`, `audit.jsonl`, and `chats.json`.

### Fixed
- **Layer 1 Mutter C (`FUNC-01`, `FUNC-02`, `FUNC-03`, `FUNC-04`, `FUNC-06`)**: Added weak pointer + `meta_window_unmanage` cleanup for `ai_focus_window`, hooked `meta_ai_seat_manager_on_window_created` in `meta_display_notify_window_created`, detached `wl_seat` resources and removed dangling tablet seat registration in `meta_ai_wayland_seat_free`, normalized full-window captures to logical 1:1 HiDPI coordinates with scaled popup compositing, and separated global emergency kill lock from individual `OWNER_SHARED` resume.
- **Layer 2 Shell Extension (`FUNC-05`, `FUNC-06`, `FUNC-07`, `FUNC-11`)**: Preserved and paused Boost mode & ownership snapshot across screen lock/unlock, fixed `__disconnect__` reclaim for sandboxed windows, attached `unmanaged` cleanup signals on directly launched sandbox windows, and deduplicated approval resolution logging.
- **Layer 3 & Tooling (`FUNC-08`, `FUNC-09`, `FUNC-10`, `FUNC-12`)**: Added `session_id` validation, `bash -n` syntax pre-check, fast exit detection, and timeout session reset in `console.py`; fixed per-thread Claude `--resume` tracking, Codex thread history injection, concurrent submit cancellation, and Gemini `model_id` URL-quoting; added `Ctrl+H` hidden-files toggle (preserving sensitive masking) in restricted FileChooser picker; updated `scripts/bump-version.sh` to rebuild `shell-extension/dist/`.
- Added comprehensive audit regression test suite (`daemon/tests/test_security_and_audit_fixes.py`, `docs/AUDIT.md`).

## [0.2.2] - 2026-12-27

### Fixed
- **Layer 2 (`shell-extension/src/handover.ts`, `shell-extension/src/extension.ts`, `shell-extension/src/sidebar.ts`)**:
  - Use Mutter's compositor-level `MetaWindow.inhibit_mapped()` / `uninhibit_mapped()` (paired with `hide_from_window_list()` / `show_in_window_list()`) to completely suppress rendering and input of the parked original window during sandboxed handover without triggering GNOME Shell's minimize animation or icon-geometry `NaN` race.
  - Call `hide_from_window_list()` before spawning the sandboxed window (and `show_in_window_list()` before closing it on reclaim) plus notify `Shell.App` `windows-changed` so Ubuntu Dock / Dash accurately shows 1 dot and "Quit" (never "Quit 2 Windows").
  - Preserve active sandboxed AI windows and parked original window state across GNOME Shell screen-lock / suspend (`disable()` during `unlock-dialog` → `enable()` on unlock) instead of closing sandboxes on lock, and guard `_restoreOriginal()` against already-unmanaged windows during session shutdown (`wl_client_destroy`) to prevent SIGSEGV.
  - Close the hidden original window when the user or app directly closes a sandboxed (`OWNER_AI` / `OWNER_SHARED`) window instead of resurrecting it (while still restoring the original window on explicit "Reclaim / User" handover, and revealing it after 450ms only if the original app refuses close with a confirmation prompt).

## [0.2.1] - 2026-12-26

### Fixed
- **Layer 1 (`patches/mutter/`)**:
  - Prevented `OWNER_AI` windows from ever receiving `seat0` keyboard, IME (`ClutterInputMethod`), or pointer hover focus across all paths (mouse click, Alt+Tab, Dock, Overview, and handover). Clicking/selecting an `OWNER_AI` window now only unminimizes, switches workspace, raises, and allows safe WM actions (move, minimize, right-click Muta menu) while preserving the human user's active window & IME focus (or unfocusing on direct handover) and blocking hover tooltips/menus from interfering with AI.
  - Fixed `validate_ai_input_target()` rejecting AI operations with `ERR_SEAT_GRABBED` whenever *any* window was being dragged by the user; now only rejects when the user is actively dragging that exact `OWNER_SHARED` window (dragging other windows or repositioning `OWNER_AI` windows never interrupts AI).
- **Layer 1 & 2 (`patches/mutter/`, `shell-extension/src/compositorDbus.ts`)**: Fixed non-ASCII (e.g. Japanese) text input in `desktop_type_text` (`CommitText`) on apps without `zwp_text_input_v3` (VS Code, Electron, XWayland, terminals). `meta_ai_wayland_seat_type_utf8_fallback()` now pre-validates all characters instead of silently dropping unmappable ones, and Layer 2 falls back to a serialized atomic clipboard-paste (`Ctrl+V` / `Ctrl+Shift+V` for terminals) with automatic snapshot & restore of the user's clipboard and Wayland `wl_data_device` offer syncing (`meta_ai_seat_manager_sync_clipboard_to_window()`).
- **Layer 1 & 2 (`patches/mutter/`, `shell-extension/src/compositorDbus.ts`)**: Bridged `desktop_clipboard` (`SetClipboard` / `GetClipboard`) with Mutter's active clipboard (`St.Clipboard`) and Wayland `wl_data_device` offers (still gated by `gui.clipboard_read` / `gui.clipboard_write` policy) so `Ctrl+C` / `Ctrl+V` work seamlessly in XWayland and Wayland apps such as VS Code.
- **Layer 1 & 2 (`patches/mutter/`, `shell-extension/src/compositorDbus.ts`, `shell-extension/src/sidebar.ts`)**: Implemented `windows.shared_auto_resume_sec` inactivity auto-resume timer for paused `OWNER_SHARED` windows, resetting the countdown on continued human pointer/keyboard/IME input and cancelling on manual resume, owner change, window close, or emergency stop.
- **Layer 3 (`daemon/src/muta_daemon/agent_driver.py`)**: Switched `GeminiApiDriver` from non-streaming `generateContent` (60s read timeout) to `streamGenerateContent?alt=sse` with configurable read timeout (default 90s), live tool-execution status updates, immediate stop cancellation, clean history rollback on errors, and `transcribe` model filtering.
- **Layer 2 (`shell-extension/src/sidebar.ts`)**: Dismiss the Chat model picker popup automatically when clicking outside its bounds, focusing an external application window, switching tabs, or hiding the sidebar.
- **Layer 2 (`shell-extension/stylesheet.css`, `shell-extension/src/sidebar.ts`)**: Unified the AI-readable (`OWNER_USER` + `readable`) window border thickness to `3px` (matching AI/Shared/Paused borders) and changed its color (along with the sidebar card/badge) from faint light blue to solid green (`#22c55e`) for clear visibility.
- **Layer 2 (`shell-extension/src/handover.ts`)**: Completely hid parked original windows during sandboxed handover using `MetaWindow.hide_from_window_list()` (in addition to `minimize()`) so they no longer appear in the Dock, Alt+Tab, or Activities Overview until restored via `show_in_window_list()` on reclaim/close.
- **Layer 3 (`daemon/src/muta_daemon/sandbox_app.py`)**:
  - Fixed sandboxed Ptyxis launch failing due to an unsupported `--title-prefix` flag and `ptyxis-agent` attempting to invoke host `systemd-run --user --scope` inside the isolated `bwrap` namespace; now uses `--standalone --new-window -d <target_dir> -T <title>` and masks `systemd-run` with `--ro-bind /dev/null` so the interactive shell spawns directly inside the sandbox.
  - Added primary Nautilus directory detection via `org.freedesktop.FileManager1` (`OpenWindowsWithLocations` / `OpenLocations`) to obtain exact `file://` URIs regardless of locale, ellipsization, mount labels, or AT-SPI2 depth, with deeper AT-SPI2 pathbar fallback (`max_depth=24`, root child segment support) for disambiguation.

## [0.2.0] - 2026-12-26

### Added
- **Layer 3 (`daemon/src/muta_daemon/agent_driver.py`)**: Dynamic model discovery across all AI drivers:
  - `gemini-api`: Fetches live chat-capable `gemini-*` models from Gemini REST API (`GET /v1beta/models`) with pagination, strict non-chat modality filtering (excluding Nano Banana, image, Gemma, TTS, audio, computer-use, etc.), per-generation thinking controls (`thinkingConfig.thinkingLevel` for Gemini 3+, `thinkingConfig.thinkingBudget` for Gemini 2.5), caching, and automatic cache invalidation on `SetGeminiApiKey`.
  - `codex`: Reads Codex CLI's live catalog (`~/.codex/models_cache.json` / `model_catalog_json`, including `supported_reasoning_levels`), expands reasoning-capable OpenAI `/v1/models` and fallback models (`gpt-5*`, `o3*`, `o4*`, `codex*`) into `Low / Medium / High` thinking levels passed via `-c model_reasoning_effort=...`, and includes `config.toml`'s configured model.
  - `claude`: Fetches live models from Anthropic `GET /v1/models` when `ANTHROPIC_API_KEY` / `ANTHROPIC_AUTH_TOKEN` is configured, includes `~/.claude/settings.json`'s configured model, and exposes thinking effort levels (`Low / Medium / High / Max`) passed via `--effort`.

## [0.1.1] - 2026-12-26

### Fixed
- **Layer 1 (`patches/mutter/`)**: Fixed X11/XWayland apps losing IME (`fcitx5` / XIM / `ibus-x11`) input after focusing a Wayland window. `meta_wayland_text_input_set_focus()` now resets `text_input->enabled = FALSE` on surface leave, and `meta_wayland_text_input_update()` requires active `zwp_text_input_v3` resources (`!wl_list_empty(&text_input->focus_resource_list)`) before restoring `ClutterInputMethod` focus.
- **Session Installer (`scripts/install-session.sh`)**: Pre-register `muta@muta.local` directly in `org.gnome.shell enabled-extensions` (and ensure `disable-user-extensions` is `false`) so first-time GDM logins enable the sidebar immediately.

### Documentation
- Added first-login GNOME Shell Extensions enablement note to `README.md` and `README.ja.md`.
- Added `docs/VERSIONING.md` documenting SemVer, `CHANGELOG.md`, and release procedures.

## [0.1.0] - 2026-12-26

Initial public preview release of the 4-layer Mutter 50.1-based AI-integrated Wayland desktop environment.

### Added
- **Layer 1 — Custom Mutter 50.1 Dual-Seat Core (`patches/mutter/`)**
  - Dedicated virtual AI seat (`seat1`) running in parallel with the human seat (`seat0`) without stealing human pointer or keyboard focus.
  - Per-window ownership states (`OWNER_USER`, `OWNER_AI`, `OWNER_SHARED`) with strict C-level input isolation, human intervention auto-pause on `OWNER_SHARED`, and resize/maximize/tile lock on `OWNER_AI`.
  - Window-local visual capture (including Wayland popup/context menu compositing), pointer/keyboard/UTF-8 text injection, and Japanese IME (`IBus` / `ClutterInputMethod`) focus isolation between `seat0`, `seat1`, and GNOME Shell entries.
- **Layer 2 — GNOME Shell 50 Extension (`shell-extension/`, `muta@muta.local`)**
  - Right-edge overlay/push sidebar with native `Meta.Barrier` + `Layout.PressureBarrier` edge-push reveal, z-order protection above Ubuntu Dock, and top-bar `Muta` toggle.
  - Three-tab UI (`Windows`, `Console`, `Chat`) with live Japanese/English i18n, live font-size and sidebar-width scaling, floating quick menu (`⋮`), multi-line edge-wrapping IME-safe chat composer, persistent chat thread history, Markdown rendering, and separated model + thinking-level pickers.
  - Window titlebar right-click `Muta AI ▸` submenu for direct handover, sharing, read toggling, and safe `OWNER_AI` menu controls.
  - Live AI ownership border overlays, AI virtual cursor indicator, and emergency stop (`Super+Shift+Escape`).
- **Layer 3 — System Daemon & Native Settings (`daemon/`)**
  - `muta-daemon`: Session D-Bus service (`org.muta.AiDesktop.Daemon`) with flexible TOML policy engine (`strict` / `balanced` / `autonomous` profiles, per-directory `rw`/`ro`/`deny`, command regex rules, per-app read/input rules, hard-protected `muta-settings`, and audit logging).
  - Bubblewrap (`bwrap`) isolated PTY console (`console_exec`, `console_interactive`, `muta-attach` external terminal viewer) and sandboxed high-privilege GUI handover for Nautilus and terminal emulators (automatic directory inheritance, RW/RO isolation, sensitive `$HOME` masking, POSIX busy-process detection on reclaim, and live sync into `console_exec`).
  - AT-SPI2 structured accessibility inspection with unconditional password/sensitive field redaction.
  - Standalone GTK4/libadwaita settings application (`muta-settings`) with multi-backend AI driver configuration (`agy`, `gemini-api`, `codex`, `claude`, `mock`).
- **Layer 4 — MCP Server (`mcp-server/`, `muta-mcp`)**
  - Standard stdio MCP server exposing GUI observation (`desktop_list_windows`, `desktop_capture_window`, `desktop_zoom_region`, `desktop_get_a11y_tree`), GUI control (`desktop_pointer_action`, `desktop_key_event`, `desktop_type_text`, `desktop_click_ref`, `desktop_batch_actions`, `desktop_clipboard`), isolated console (`console_exec`, `console_interactive`), user approval (`desktop_request_approval`), and desktop resources.
- **Session & Packaging Tooling (`scripts/`)**
  - Isolated GNOME 50 systemd GDM Wayland session installer (`scripts/install-session.sh`) and nested `--devkit` launcher (`scripts/run-devkit.sh`).
  - Portable, distro/arch/locale-agnostic Mutter build & `libmuta-gir-redirect.so` shim (`scripts/build-mutter.sh`, `scripts/muta-gir-redirect.c`), plus `scripts/bump-version.sh`.
