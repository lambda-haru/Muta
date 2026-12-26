# Changelog

All notable changes to **Muta** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0/).

## [Unreleased]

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
