# Muta — AI-Integrated Wayland Desktop Environment

[![Version](https://img.shields.io/badge/version-0.6.0-blue.svg)](CHANGELOG.md)
[![License: GPL v2+](https://img.shields.io/badge/License-GPLv2%2B-green.svg)](LICENSE)
[![GNOME / Mutter](https://img.shields.io/badge/Mutter%20%2F%20GNOME%20Shell-50.1-informational.svg)](patches/mutter/)

**English** | [日本語](README.ja.md)

**Muta** is a 4-layer, Mutter 50.1-based Wayland desktop environment for Linux where a **human (`seat0`)** and an **AI agent (`seat1`)** collaborate on the same desktop in parallel—without fighting over the mouse cursor, keyboard focus, or IME.

> **Status (`v0.6.0`)**: Early public preview targeting **GNOME Shell / Mutter 50.1 (Wayland)**. Muta installs into an isolated prefix (`/opt/muta`) and registers its own GDM Wayland session (`Muta AI Desktop (Wayland)`), leaving your stock Ubuntu/GNOME session completely untouched.

---

## Key Features

- **True Dual-Seat Parallel Operation (`seat0` + `seat1`)**
  - Custom Mutter 50.1 patches introduce a virtual AI seat (`seat1`) that injects pointer, keyboard, clipboard, and UTF-8 text events directly into AI-owned windows while you continue typing and clicking in your own windows (`seat0`)—with full IME isolation across both Wayland (`IBus` / `zwp_text_input_v3`) and X11/XWayland (`fcitx5` / XIM), plus automatic non-ASCII (e.g., Japanese) paste fallback with clipboard snapshot & restore for apps without `zwp_text_input_v3` (VS Code, Electron, XWayland, terminals).
- **Explicit Per-Window Ownership & Safety**
  - Assign any window to **`User`** (AI input blocked at compositor C-level; optional **`Read`** flag with a 3px green border for view-only access), **`AI`** (3px blue border; AI controls window while `seat0` keyboard/IME/hover focus stays off it—clicking only raises, moves, minimizes, or opens the safe WM menu, with resize/maximize/tile locked), or **`Shared`** (3px amber border; collaborative mode with automatic AI pause on human intervention and configurable inactivity auto-resume).
  - Manage ownership from the **sidebar** or directly from any window's **titlebar right-click menu (`Muta AI ▸`)**.
  - Instant emergency stop via **`Super+Shift+Escape`** or the red **`KILL`** button.
- **Boost Mode (Full-Desktop AI Takeover)**
  - Enable from the sidebar quick menu (`⋮`) to snapshot current ownership and temporarily hand all non-protected windows (`muta-settings` and denied password managers remain strictly protected) to `Shared` mode with global human-input pause/auto-resume and instant restoration on stop or `Super+Shift+Escape`.
  - Unlocks full-desktop MCP tools (`desktop_launch_app`, `desktop_capture_screen` with automatic protected-window blackout, `desktop_window_manage`, `desktop_global_shortcut`) with configurable sandbox scope (`follow_policy`, `home_plus_policy`, or `unrestricted`) in `muta-settings`.
- **Bubblewrap (`bwrap`) Isolated Console, FileChooser Portal & Sandboxed App Handover**
  - Built-in isolated PTY console (`console_exec` / `console_interactive` / `muta-attach`) with zero host `$HOME` exposure by default—only explicitly allowed folders are mounted (`rw` / `ro` / `deny`), with on-demand sidebar approval (`RO/RW Temp/Persist`) and automatic `bwrap` remount + retry when a command references an unmounted path.
  - Custom `xdg-desktop-portal` `FileChooser` backend (`muta.portal`, active only in the Muta session) transparently proxies `User` file dialogs to GNOME/GTK while restricting `AI`/`Shared` dialogs to a `bwrap`-jailed GTK4 picker showing only allowed directories.
  - Handing over high-privilege apps (Nautilus or terminal emulators such as Ptyxis) automatically detects the current directory (via `org.freedesktop.FileManager1` D-Bus / `/proc` / AT-SPI2) and seamlessly replaces the window with a **directory-scoped `bwrap` sandbox** (RW or RO): the original window is completely hidden at the compositor level (`inhibit_mapped` + `hide_from_window_list`, keeping Dock at a single window), survives screen lock/suspend, mirrors cleanly into `console_exec`, masks sensitive `$HOME` credential directories (`.ssh`, `.gnupg`, `.aws`, etc.), and checks for running foreground commands on reclaim.
- **Native GNOME Shell Sidebar, Power Controls & Standalone GTK4/libadwaita Settings**
  - Right-edge overlay/push sidebar revealed via **cursor push pressure (`Meta.Barrier` + `PressureBarrier`)** or the top-bar `Muta` indicator, including **Clamshell (keep-awake)** and **Display Off** controls (screen turns off while AI keeps running, waking instantly on human `seat0` input).
  - Three tabs (**Windows** with live previews, **Console**, **Chat** with Markdown, thread history, IME-safe multi-line composer, separated model + thinking-level selectors, and a per-chat custom instructions drawer) with live English/Japanese UI switching, font scaling, and width adjustment.
  - Standalone **`muta-settings`** app (hard-protected from AI read/input/handover) for policies, folder rules, command regex rules, Boost sandbox policy, sandbox masking, AI platform selection (`agy`, `codex`, `claude`, `gemini-api`, `claude-api`, `openai-compat`, `mock`), and **Custom Instructions**.
- **Standard MCP Server (`muta-mcp`)**
  - Exposes structured AT-SPI2 observation (with unconditional password field redaction), window capture (including composited right-click popups), batched GUI actions (`desktop_batch_actions`), isolated console execution, Boost full-desktop tools, approval prompts, and real-time `notifications/resources/updated` pushes over stdio MCP.

---

## Architecture

```mermaid
flowchart TB
  subgraph L4["Layer 4: MCP Server (Python / stdio)"]
    MCP["muta-mcp<br/>GUI observation, control, batch actions, console, approvals"]
  end

  subgraph L3["Layer 3: System Daemon & Settings (Python / Gio.DBus)"]
    DAEMON["muta-daemon<br/>org.muta.AiDesktop.Daemon"]
    POLICY["Policy Engine & Audit Log<br/>~/.config/muta/policy.toml"]
    BWRAP["bwrap PTY Console &<br/>Sandboxed GUI Handover"]
    ATSPI["AT-SPI2 Reader<br/>(password redaction)"]
    SETTINGS["muta-settings<br/>(GTK4 / libadwaita)"]
    DAEMON --- POLICY
    DAEMON --- BWRAP
    DAEMON --- ATSPI
  end

  subgraph L2["Layer 2: GNOME Shell 50 Extension (TypeScript → ESM GJS)"]
    EXT["muta@muta.local<br/>org.muta.AiDesktop.Compositor"]
    SIDEBAR["Right-Edge Sidebar<br/>(Windows / Console / Chat)"]
    WMENU["Titlebar Menu & Overlays<br/>(Muta AI ▸, Borders, AI Cursor)"]
    EXT --- SIDEBAR
    EXT --- WMENU
  end

  subgraph L1["Layer 1: Custom Mutter 50.1 (C / /opt/muta)"]
    SEAT0["Human Seat (seat0)"]
    SEAT1["Virtual AI Seat (seat1)"]
    OWN["Per-Window Ownership<br/>USER / AI / SHARED + IME Isolation"]
    SEAT0 --- OWN
    SEAT1 --- OWN
  end

  MCP -- "Session D-Bus" --> DAEMON
  MCP -- "Session D-Bus" --> EXT
  SETTINGS -- "Session D-Bus" --> DAEMON
  EXT -- "Session D-Bus" --> DAEMON
  EXT -- "GJS / GI" --> L1
```

---

## Repository Structure

```text
Muta/
├── VERSION                # Single source of truth for SemVer (currently 0.6.0)
├── CHANGELOG.md           # Release history
├── LICENSE                # GNU General Public License v2.0 or later
├── docs/
│   ├── AIWindowManager.md # Detailed architecture & design specification (Japanese)
│   └── VERSIONING.md      # SemVer & release policy
├── mutter/                # Layer 1: Upstream GNOME mutter (tag 50.1) git submodule
├── patches/mutter/        # Layer 1: Muta C overlay (src/ai/) + minimal hook patch
├── shell-extension/       # Layer 2: GNOME Shell 50 extension (TypeScript → ESM GJS)
├── daemon/                # Layer 3: muta-daemon, muta-attach, muta-settings (Python / uv)
├── mcp-server/            # Layer 4: muta-mcp stdio MCP server (Python / uv)
└── scripts/               # Setup, Mutter build, --devkit runner, GDM session & version tools
```

---

## Prerequisites

- **OS / Desktop**: Linux with **GNOME Shell 50.x** on Wayland (tested on Ubuntu 26.04 / GNOME 50.1; scripts dynamically detect `lib`/`lib64` multiarch paths and desktop modes for other distros).
- **Build & Runtime Tools**: `git`, `meson`, `ninja`, `gcc`, Mutter 50 build dependencies, `bubblewrap` (`bwrap`), `nodejs` / `npm`, Python 3.11+, `uv`, and PyGObject (`python3-gi`, GTK4, libadwaita, AT-SPI2 typelibs).

<details>
<summary>Non-Ubuntu / Debian package hints (Fedora, Arch Linux)</summary>

- **Fedora**:
  ```bash
  sudo dnf builddep mutter
  sudo dnf install meson ninja-build gcc git nodejs npm bubblewrap python3-gobject gtk4 libadwaita at-spi2-core dbus-x11
  ```
- **Arch Linux**:
  ```bash
  sudo pacman -S --needed base-devel meson ninja git nodejs npm bubblewrap python-gobject gtk4 libadwaita at-spi2-core mutter
  ```

</details>

---

## Installation

### 1. Clone the repository (including the `mutter` submodule)

```bash
git clone --recurse-submodules git@github.com:lambda-haru/Muta.git
cd Muta
```

If you already cloned without `--recurse-submodules`:

```bash
git submodule update --init --recursive
```

### 2. Install build & runtime dependencies

```bash
./scripts/setup-dev.sh
```

This installs Mutter build dependencies, `bubblewrap`, GTK4/Adwaita/AT-SPI2 PyGObject bindings, `nodejs`/`npm`, prepares `/opt/muta`, installs `uv`, creates `.venv` (with system site-packages for `gi`), and runs `uv sync` + `npm install`.

### 3. Apply Muta's Layer 1 patches and build Mutter into `/opt/muta`

```bash
./scripts/apply-mutter-patches.sh apply
./scripts/build-mutter.sh
```

> **Note**: Muta builds Mutter 50.1 and the tiny `libmuta-gir-redirect.so` shim into `/opt/muta` and **never overwrites** your system `/usr/lib` Mutter libraries.

### 4. Build and install the GNOME Shell extension

```bash
./scripts/install-extension.sh
```

---

## Running Muta

### Option A: Safe Nested Test (`--devkit`) — Recommended First

Test the full Muta stack inside a nested window without logging out:

```bash
./scripts/run-devkit.sh full
```

Other devkit modes:
- `./scripts/run-devkit.sh mutter` — standalone Muta Mutter compositor
- `./scripts/run-devkit.sh gnome-shell` — GNOME Shell with Muta `libmutter` (without `muta-daemon`)

### Option B: Install as a Dedicated GDM Wayland Session (Real Desktop)

Muta registers an isolated GNOME 50 systemd user session (`gnome-session@muta.target` + `org.gnome.Shell@muta.service` + `muta-daemon.service`). Your stock Ubuntu/GNOME session remains completely untouched—if you log back into the stock session, `muta@muta.local` automatically stays dormant.

```bash
# 1. Install user-level systemd units, extension enablement, and accessibility setting (NO sudo)
./scripts/install-session.sh

# 2. Install system-level GDM session entry and /opt/muta/bin/muta-gnome-shell wrapper
sudo ./scripts/install-session.sh --system
```

Then:
1. Log out of your current desktop session.
2. On the GDM login screen, select your user, click the **gear icon (⚙)** in the bottom-right corner, and choose **`Muta AI Desktop (Wayland)`**.
3. **Enable the GNOME Shell extension (first login)**:
   > **Important**: On Wayland, GNOME Shell discovers newly installed extensions only after logging in. If the top-bar **`Muta`** indicator and right-edge sidebar do not appear automatically on your first login, open the **GNOME Extensions** app (or Extension Manager) and enable **`Muta AI Desktop`**, or run:
   > ```bash
   > gnome-extensions enable muta@muta.local
   > ```
   > You can safely leave `Muta AI Desktop` enabled—when you log back into your regular Ubuntu/GNOME session, the extension detects the non-Muta session and stays completely dormant.

#### Logs & Rollback / Uninstall

- **Check live session logs**:
  ```bash
  journalctl --user -u org.gnome.Shell@muta.service -u muta-daemon.service -b --no-pager
  ```
- **Switch back temporarily**: Log out and choose your regular `Ubuntu` / `GNOME` session in GDM.
- **Uninstall the GDM session completely**:
  ```bash
  ./scripts/install-session.sh --uninstall
  sudo ./scripts/install-session.sh --uninstall-system
  ```

---

## AI Backend & MCP Configuration

Open **Settings (⚙)** from the Muta sidebar (or run `.venv/bin/muta-settings`) and select your preferred AI platform under **AI Platform**:

| Driver | Category | Notes |
|---|---|---|
| `agy` | CLI (`bwrap`) | Google Antigravity CLI (`agy` in `PATH` / `~/.local/bin/agy`) running in an isolated neutral workspace with a Muta-only `xdg-dbus-proxy` and live model & thinking-level discovery |
| `codex` | CLI (`bwrap`) | OpenAI Codex CLI running in `bwrap` + Muta-only `xdg-dbus-proxy`, with live catalog / `/v1/models` discovery, reasoning effort controls, and thread history injection |
| `claude` | CLI (`bwrap`) | Anthropic Claude Code CLI running in `bwrap` + Muta-only `xdg-dbus-proxy`, restricted to `mcp__muta-desktop__*` (`--tools ""`) with per-thread `--resume`. *Note: for third-party harness usage, authenticating with `ANTHROPIC_API_KEY` (or using `claude-api`) is recommended; consumer Pro/Max OAuth may be restricted under Anthropic ToS.* |
| `gemini-api` | API | Direct Gemini REST API with SSE streaming, native multimodal Muta tool calling, live chat-model discovery (`GET /v1beta/models`), and per-generation thinking controls (API key stored in `~/.config/muta/secrets/gemini_api_key` with `0600` permissions) |
| `claude-api` | API | Direct Anthropic Messages API (`/v1/messages`) with native multimodal Muta tool calling, `/v1/models` discovery, configurable Base URL, and extended thinking budget controls (API key stored in `~/.config/muta/secrets/anthropic_api_key`, `0600`) |
| `openai-compat` | API / Local | OpenAI-compatible & local LLM servers (`llama-server` `http://127.0.0.1:8080/v1`, Ollama `11434`, LM Studio `1234`, OpenAI `https://api.openai.com/v1`, or custom URL) with optional API key, `/v1/models` discovery, manual model override, and multimodal Muta tool calling |
| `mock` | Mock | Local echo driver for offline UI/integration testing |

To connect any external MCP-compatible client directly to Muta's Layer 4 MCP server, point it at `.venv/bin/muta-mcp` (see [.agents/mcp_config.json](.agents/mcp_config.json)):

```json
{
  "mcpServers": {
    "muta-desktop": {
      "command": "/path/to/Muta/.venv/bin/muta-mcp",
      "args": []
    }
  }
}
```

### Custom Instructions (Sidebar Chat)

Manage reusable custom instructions across all Sidebar Chat backends (CLI: `agy`, `codex`, `claude`; API: `gemini-api`, `claude-api`, `openai-compat`) at both global and per-thread scopes:

- **Global Rules (`muta-settings` → Custom Instructions)**:
  - Create multiple named rules with independent ON/OFF toggles and explicit top-to-bottom ordering.
  - Scope each rule to **Always (Global)** or **Boost Mode Only** so Boost-specific guardrails activate automatically while Boost Mode is enabled.
  - Stored separately from `policy.toml` in `~/.config/muta/instructions.toml` (`0600` permissions, mtime hot-reload, 64 KB total limit), unaffected by policy profile switches and excluded from sandboxed agent `GetPolicy` calls so disabled/draft rules stay private.
  - Includes a live **Effective Prompt Preview** (Normal / Boost toggle), an **Advanced** selector for Muta's built-in system prompt (**Append** / **Replace** / **Disable**, always preserving dynamic window/Boost context), and a viewer/copy dialog for the built-in prompt.
- **Per-Chat-Thread Overrides (Sidebar Chat composer → `Rules` pill)**:
  - Opens an inline drawer directly above the composer to mute/reset global rules, toggle individual global rules as live deltas (newly added global rules continue to propagate automatically), and add a **chat-specific multi-line addendum** (Enter inserts newline, auto-saved on blur/close/send).
- **Per-Driver Injection**:
  - Direct API drivers inject into their native system prompt field; `claude` uses `--append-system-prompt`, `codex` uses `-c developer_instructions=...`, and `agy` injects dynamically per turn so mid-conversation changes and Boost toggles take effect immediately.

### Sandboxed GUI Handover Support Scope

| Category | Apps | Sandboxed Handover Behavior |
|---|---|---|
| **Verified on GNOME 50 / Wayland** | **Nautilus**, **Ptyxis** | Full directory detection, directory-scoped `bwrap` replacement, Dock 1-window continuity, busy-process check on reclaim |
| **Native Wayland Terminals (Profile-Supported)** | **GNOME Console (`kgx`)**, **Alacritty**, **Kitty**, **Foot**, **Ghostty**, **WezTerm**, **Konsole** | Launches the same terminal inside `bwrap` with standalone/working-directory flags, Wayland/Qt/EGL pass-through, and read-only terminal config mount |
| **Unsupported for Direct `bwrap` Isolation** | **xterm** (X11-only), **GNOME Terminal** (`gnome-terminal-server` / systemd-coupled) | Explicitly falls back to **Ptyxis** (or the first installed supported Wayland terminal) with an inline sidebar notice, or allows direct handover with warning |
| **General / Custom High-Privilege Apps** | Browsers, editors, non-Nautilus file managers, custom `high_privilege_apps` | Not wrapped in per-app `bwrap`; protected via `muta-filechooser-portal` (FileChooser restriction), pre-handover warning dialog, and `⚠ FULL HOST ACCESS` badge |

---

## Daily Usage & Shortcuts

- **Summon the sidebar**: Push the pointer against the **right edge of the screen** (pressure barrier), click **`Muta`** in the top bar, or press **`Super+Shift+M`**.
- **Hand over or share a window**: Right-click any window's **titlebar → `Muta AI ▸`**, use the **Windows** tab in the sidebar, or press **`Super+Shift+A`** to cycle ownership (`USER → AI → SHARED`).
- **Emergency stop**: Press **`Super+Shift+Escape`** or click **`KILL`** in the sidebar header to immediately release all AI input and reset `seat1`.
- **Chat composer**: Press `Enter` to send (IME conversion commit `Enter` is respected), `Shift+Enter` for a newline, `Esc` to unfocus.

---

## Development, Testing & Versioning

### Run unit & integration tests

```bash
# Python daemon + MCP server test suite
dbus-run-session -- .venv/bin/pytest -v daemon/tests mcp-server/tests

# GNOME Shell extension TypeScript typecheck & build
npm --prefix shell-extension run typecheck
npm --prefix shell-extension run build
```

### Exporting Mutter patches after editing `mutter/`

Never commit inside the `mutter/` submodule. Export changes into `patches/mutter/` instead:

```bash
./scripts/apply-mutter-patches.sh export
```

### Versioning

Muta follows [Semantic Versioning](https://semver.org/). The current version lives in [`VERSION`](VERSION) and is synced across `daemon`, `mcp-server`, and `shell-extension`:

```bash
# Check installed CLI versions
.venv/bin/muta-daemon --version
.venv/bin/muta-mcp --version

# Bump version across all manifests (optionally add --tag to create annotated git tag vX.Y.Z)
./scripts/bump-version.sh 0.2.3 --tag
```

---

## Documentation & License

- Architecture & Design Specification (Japanese): [docs/AIWindowManager.md](docs/AIWindowManager.md)
- Versioning & Release Policy: [docs/VERSIONING.md](docs/VERSIONING.md)
- Changelog: [CHANGELOG.md](CHANGELOG.md)
- License: **GNU General Public License v2.0 or later** ([LICENSE](LICENSE)), matching upstream GNOME Mutter.
