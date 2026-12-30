"""Pluggable AgentDriver interface for driving external AI agents from sidebar chat.

Supports:
- CLI Agents (isolated inside bubblewrap + Muta-only xdg-dbus-proxy):
  - `agy`: Google Antigravity CLI (`~/.local/bin/agy`) with dynamic `agy models` & MCP
  - `codex`: OpenAI Codex CLI (`codex exec`) with inline `muta-desktop` MCP config
  - `claude`: Claude Code CLI (`claude -p`) locked to `mcp__muta-desktop__*`
- Direct API / Local LLM drivers (shared native Muta tool calling + vision):
  - `gemini-api`: Google Gemini REST API
  - `claude-api`: Anthropic Messages API
  - `openai-compat`: OpenAI-compatible & local LLM servers (llama-server, Ollama, LM Studio, OpenAI)
- `mock`: Offline deterministic echo driver for testing without credentials
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .policy import mask_privilege_escalation_binaries, write_private_text

EventCallback = Callable[[str, str, dict[str, Any]], None]

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
_EFFORT_SUFFIX_RE = re.compile(r"\s*\((Off|None|Minimal|Low|Medium|High|XHigh|Max)\)\s*$", re.IGNORECASE)
_EFFORT_ORDER = {"off": 0, "none": 0, "minimal": 1, "low": 2, "medium": 3, "high": 4, "xhigh": 5, "max": 6}
_EFFORT_LABELS = {
    "off": "Off",
    "none": "None",
    "minimal": "Minimal",
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "xhigh": "XHigh",
    "max": "Max",
}

OPENAI_COMPAT_PRESETS: tuple[tuple[str, str, str], ...] = (
    ("llama-server", "llama-server (8080)", "http://127.0.0.1:8080/v1"),
    ("ollama", "Ollama (11434)", "http://127.0.0.1:11434/v1"),
    ("lm-studio", "LM Studio (1234)", "http://127.0.0.1:1234/v1"),
    ("openai", "OpenAI API", "https://api.openai.com/v1"),
)

# Explicit method-level allowlists for the CLI agent xdg-dbus-proxy socket (SEC-01).
# Management/privileged APIs (UpdatePolicy, ResolveApproval, SetBoostState, SetWindowOwner,
# SetWindowReadable, SetBoostMode, SetProviderApiKey, etc.) are intentionally excluded.
AGENT_DBUS_PROXY_DAEMON_METHODS: tuple[str, ...] = (
    "GetPolicy",
    "GetAllowedDirs",
    "EvaluatePermission",
    "LogGuiAudit",
    "GetA11ySnapshot",
    "ReadA11yText",
    "InvokeA11yAction",
    "GetA11yRefBounds",
    "ListA11yWindows",
    "CaptureWindowPng",
    "ListSandboxes",
    "MatchWindowPid",
    "ConsoleExec",
    "ConsoleSendInput",
    "ConsoleReadBuffer",
    "ConsoleListSessions",
    "RequestApproval",
    "GetBoostState",
    "LaunchApp",
    "RegisterAgent",
    "Heartbeat",
)

AGENT_DBUS_PROXY_COMPOSITOR_METHODS: tuple[str, ...] = (
    "ListWindows",
    "GetWindowOwner",
    "InjectPointerMove",
    "InjectPointerButton",
    "InjectPointerScroll",
    "InjectPointerClick",
    "InjectPointerDrag",
    "InjectPointerScrollAt",
    "InjectKeyEvent",
    "CommitText",
    "CopyTextFromWindow",
    "GetClipboard",
    "SetClipboard",
    "CaptureScreen",
    "ManageWindow",
    "TriggerGlobalShortcut",
    "GetBoostMode",
)

_PROXY_ENV_VARS: tuple[str, ...] = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
)

_PROVIDER_ALIASES: dict[str, str] = {
    "gemini": "gemini",
    "gemini-api": "gemini",
    "anthropic": "anthropic",
    "claude": "anthropic",
    "claude-api": "anthropic",
    "openai_compat": "openai_compat",
    "openai-compat": "openai_compat",
    "openai": "openai_compat",
}

_LOCAL_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})


# ---------------------------------------------------------------------------
# Provider secret storage (0700 dir / 0600 files, atomic writes)
# ---------------------------------------------------------------------------


def normalize_api_provider(provider: str) -> str:
    key = (provider or "").strip().lower()
    if key not in _PROVIDER_ALIASES:
        raise ValueError(f"Unknown API key provider: {provider}")
    return _PROVIDER_ALIASES[key]


def _muta_config_dir() -> Path:
    cfg_home = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if cfg_home and "muta-devkit-config" not in cfg_home and not cfg_home.startswith("/tmp/muta-devkit"):
        base = Path(cfg_home)
    else:
        base = Path.home() / ".config"
    return base / "muta"


def provider_secret_path(provider: str) -> Path:
    canonical = normalize_api_provider(provider)
    return _muta_config_dir() / "secrets" / f"{canonical}_api_key"


def _legacy_gemini_key_path() -> Path:
    return _muta_config_dir() / "gemini_api_key"


def get_provider_api_key(
    provider: str,
    *,
    include_env: bool = True,
    allow_openai_env: bool = True,
) -> str:
    canonical = normalize_api_provider(provider)
    if include_env:
        if canonical == "gemini":
            val = os.environ.get("GEMINI_API_KEY", "").strip()
            if val:
                return val
        elif canonical == "anthropic":
            val = os.environ.get("ANTHROPIC_API_KEY", "").strip()
            if val:
                return val
        elif canonical == "openai_compat":
            val = os.environ.get("MUTA_OPENAI_API_KEY", "").strip()
            if val:
                return val

    secret_path = provider_secret_path(canonical)
    if secret_path.is_file():
        try:
            val = secret_path.read_text(encoding="utf-8", errors="ignore").strip()
            if val:
                return val
        except OSError:
            pass

    if canonical == "gemini":
        legacy = _legacy_gemini_key_path()
        if legacy.is_file():
            try:
                val = legacy.read_text(encoding="utf-8", errors="ignore").strip()
                if val:
                    return val
            except OSError:
                pass
    elif canonical == "openai_compat" and include_env and allow_openai_env:
        val = os.environ.get("OPENAI_API_KEY", "").strip()
        if val:
            return val
    return ""


def has_provider_api_key(provider: str) -> bool:
    canonical = normalize_api_provider(provider)
    # For openai_compat status badge in Settings, check saved key or MUTA_OPENAI_API_KEY
    # (and OPENAI_API_KEY if configured)
    return bool(get_provider_api_key(canonical, include_env=True, allow_openai_env=True))


def set_provider_api_key(provider: str, api_key: str) -> bool:
    canonical = normalize_api_provider(provider)
    secret_path = provider_secret_path(canonical)
    val = api_key.strip()
    if not val:
        secret_path.unlink(missing_ok=True)
        if canonical == "gemini":
            _legacy_gemini_key_path().unlink(missing_ok=True)
        return True
    write_private_text(secret_path, val + "\n")
    if canonical == "gemini":
        # Clean up legacy path so secrets live only in ~/.config/muta/secrets/ (0600)
        _legacy_gemini_key_path().unlink(missing_ok=True)
    return True


# ---------------------------------------------------------------------------
# Shared HTTP / model helpers
# ---------------------------------------------------------------------------


def _http_get_json(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: int = 12,
) -> Any:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _is_local_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    except Exception:
        return False
    return host in _LOCAL_HOSTS or host.endswith(".local")


def _split_model_effort(label: str) -> tuple[str, str]:
    """Split 'Gemini Helium (Low)' -> ('Gemini Helium', 'Low'); non-effort labels keep ('Orchestrator (Neon)', '')."""
    m = _EFFORT_SUFFIX_RE.search(label)
    if not m:
        return label.strip(), ""
    base = label[: m.start()].strip()
    raw_eff = m.group(1)
    return base, _EFFORT_LABELS.get(raw_eff.lower(), raw_eff)


def _enrich_models(items: list[dict[str, str]]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for item in items:
        label = item["label"]
        base, effort = _split_model_effort(label)
        out.append({
            "id": item["id"],
            "label": label,
            "base": item.get("base", base),
            "effort": item.get("effort", effort),
        })
    return out


def _default_project_root() -> str:
    # daemon/src/muta_daemon/agent_driver.py -> repo root
    return str(Path(__file__).resolve().parents[3])


def _mcp_server_binary() -> str:
    root = Path(_default_project_root())
    venv_bin = root / ".venv" / "bin" / "muta-mcp"
    if venv_bin.is_file():
        return str(venv_bin)
    return shutil.which("muta-mcp") or str(venv_bin)


def _clean_agent_env() -> dict[str, str]:
    """Strip devkit-only LD_PRELOAD/GSettings vars while preserving DBUS_SESSION_BUS_ADDRESS and venv PATH."""
    env = os.environ.copy()
    for var in ("LD_PRELOAD", "LD_LIBRARY_PATH", "GI_TYPELIB_PATH", "GSETTINGS_BACKEND"):
        env.pop(var, None)
    if "muta-devkit-config" in env.get("XDG_CONFIG_HOME", "") or env.get("XDG_CONFIG_HOME", "").startswith("/tmp/muta-devkit"):
        env["XDG_CONFIG_HOME"] = str(Path.home() / ".config")
    mcp_dir = str(Path(_mcp_server_binary()).parent)
    cur_path = env.get("PATH", "")
    if mcp_dir and mcp_dir not in cur_path.split(os.pathsep):
        env["PATH"] = f"{mcp_dir}{os.pathsep}{cur_path}" if cur_path else mcp_dir
    return env


def _build_desktop_prompt(
    text: str,
    attached_window_ids: list[int],
    history_messages: list[dict[str, Any]] | None = None,
) -> str:
    system_hint = (
        "You are controlling the Muta AI Desktop via the `muta-desktop` MCP server. "
        "GUI-FIRST PRINCIPLE: Start with `desktop_list_windows` (and `desktop_get_status` when checking Boost Mode, "
        "policy, or allowed dirs). When the user has shared GUI windows (especially editors like VS Code, document apps, "
        "or browsers), observe and edit DIRECTLY on those GUI windows instead of editing files behind the scenes via "
        "`console_exec` — this keeps your work visible, preserves Ctrl+Z undo history, unsaved buffers, and LSP state, "
        "and respects shared-window boundaries. "
        "READING GUI TEXT WITHOUT OCR: Use `desktop_read_window_text(window_id, line_numbers=True, start_line=..., end_line=...)` "
        "for non-destructive AT-SPI2 full-text reading (works on readable OWNER_USER windows too), or "
        "`desktop_clipboard(action='copy_from_window', window_id=..., select_all=True, line_numbers=True, ...)` to read "
        "virtualized editors like VS Code / Electron verbatim (safely isolates human clipboard). "
        "EDITING GUI TEXT (3 PATTERNS): "
        "(1) Logical location (`old_text`/`new_text`, `start_line`/`end_line`, `insert_at_line`, or `full_text`): use "
        "`desktop_edit_window_text` (100% GUI, strict match validation, single Ctrl+Z undo, automatic paste verification, "
        "`save=False` by default so the user can review). "
        "(2) Current cursor or user selection: call `desktop_clipboard(action='copy_from_window', window_id=..., select_all=False)` "
        "to inspect the selection, then `desktop_type_text` to insert/replace in-place without Ctrl+A. "
        "(3) Visual coordinate click + cursor key movement (Home/End/Ctrl+End/arrows) + typing/paste: combine in one "
        "`desktop_batch_actions` call. "
        "For visual/interactive inspection use `desktop_get_a11y_tree(window_id)`, `desktop_click_ref`, and/or "
        "`desktop_capture_window(window_id, overlay_som=True)`. "
        "WHEN TO USE `console_exec`: Use `console_exec` for builds/compiles, searches, explicit command requests, or "
        "bulk file sorting/renaming/moving when a sandboxed Nautilus/Terminal window reports `sandbox_dir` with "
        "`console_mounted: true`. Only if a task genuinely cannot be completed via the shared GUI and requires direct "
        "file access, referencing an unmounted host directory under `$HOME` (quote paths with spaces) or a network "
        "command in `console_exec` prompts the user for approval."
    )
    ctx_line = (
        f"Currently visible/AI-managed window IDs: {attached_window_ids}"
        if attached_window_ids
        else "No windows are currently handed to AI (call `desktop_list_windows` or `console_exec` as needed)."
    )
    history_block = ""
    if history_messages:
        lines: list[str] = []
        for m in history_messages[-10:]:
            role = str(m.get("role") or "")
            msg = str(m.get("text") or "").strip()
            if role in ("user", "assistant") and msg:
                lines.append(f"{role.capitalize()}: {msg[:800]}")
        if lines:
            history_block = "\n\nRecent conversation context:\n" + "\n".join(lines)
    return f"{system_hint}\n{ctx_line}{history_block}\n\nUser request:\n{text}"


# ---------------------------------------------------------------------------
# CLI Agent OS Isolation: neutral workspace + Muta-only xdg-dbus-proxy + bwrap
# ---------------------------------------------------------------------------


def default_agent_workspace() -> Path:
    state_home = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(state_home) if state_home else (Path.home() / ".local" / "state")
    return base / "muta" / "agent-workspace"


def ensure_agent_workspace(workspace_dir: Path | None = None) -> Path:
    """Create a neutral agent working directory with auto-generated `.agents/mcp_config.json`."""
    ws = (workspace_dir or default_agent_workspace()).expanduser().resolve(strict=False)
    try:
        ws.mkdir(parents=True, exist_ok=True)
        os.chmod(ws, 0o700)
    except OSError:
        if workspace_dir is not None:
            raise
        ws = Path(f"/tmp/muta-agent-workspace-{os.getuid()}")
        ws.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(ws, 0o700)
        except OSError:
            pass

    mcp_bin = _mcp_server_binary()
    cfg_path = ws / ".agents" / "mcp_config.json"
    expected = {
        "mcpServers": {
            "muta-desktop": {
                "command": mcp_bin,
                "args": [],
            }
        }
    }
    expected_text = json.dumps(expected, indent=2) + "\n"
    try:
        current = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
    except OSError:
        current = ""
    if current != expected_text:
        write_private_text(cfg_path, expected_text)
    return ws


def build_xdg_dbus_proxy_argv(bus_address: str, socket_path: Path) -> list[str]:
    """Build xdg-dbus-proxy argv granting ONLY AI-safe Muta Daemon & Compositor methods."""
    argv: list[str] = [
        shutil.which("xdg-dbus-proxy") or "xdg-dbus-proxy",
        bus_address,
        str(socket_path),
        "--filter",
        "--see=org.muta.AiDesktop.Daemon",
        "--see=org.muta.AiDesktop.Compositor",
        "--broadcast=org.muta.AiDesktop.Daemon=org.muta.AiDesktop.Daemon.PolicyChanged@/org/muta/AiDesktop/Daemon",
        "--broadcast=org.muta.AiDesktop.Daemon=org.muta.AiDesktop.Daemon.BoostStateChanged@/org/muta/AiDesktop/Daemon",
        "--broadcast=org.muta.AiDesktop.Compositor=org.muta.AiDesktop.Compositor.WindowStateChanged@/org/muta/AiDesktop/Compositor",
        "--broadcast=org.muta.AiDesktop.Compositor=org.muta.AiDesktop.Compositor.UserIntervened@/org/muta/AiDesktop/Compositor",
    ]
    for m in AGENT_DBUS_PROXY_DAEMON_METHODS:
        argv.append(f"--call=org.muta.AiDesktop.Daemon=org.muta.AiDesktop.Daemon.{m}@/org/muta/AiDesktop/Daemon")
    for m in AGENT_DBUS_PROXY_COMPOSITOR_METHODS:
        argv.append(
            f"--call=org.muta.AiDesktop.Compositor=org.muta.AiDesktop.Compositor.{m}@/org/muta/AiDesktop/Compositor"
        )
    return argv


class AgentDbusProxy:
    """Manages a single filtered `xdg-dbus-proxy` socket shared by sandboxed CLI agents."""

    def __init__(self, socket_path: Path | None = None) -> None:
        self._socket_path = socket_path
        self._proc: subprocess.Popen[bytes] | None = None
        self._lock = threading.Lock()

    def _resolve_socket_path(self) -> Path:
        if self._socket_path is not None:
            return self._socket_path
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
        if runtime_dir and Path(runtime_dir).is_dir():
            base = Path(runtime_dir) / "muta"
        else:
            base = Path(f"/tmp/muta-runtime-{os.getuid()}")
        base.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(base, 0o700)
        except OSError:
            pass
        return base / f"agent-dbus-proxy-{os.getpid()}.sock"

    @staticmethod
    def _host_bus_address() -> str:
        addr = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "").strip()
        if addr:
            return addr
        default_sock = Path(f"/run/user/{os.getuid()}/bus")
        if default_sock.exists():
            return f"unix:path={default_sock}"
        return ""

    def ensure_started(self) -> Path | None:
        with self._lock:
            sock = self._resolve_socket_path()
            if self._proc is not None and self._proc.poll() is None and sock.exists():
                return sock

            if not shutil.which("xdg-dbus-proxy"):
                return None
            bus_addr = self._host_bus_address()
            if not bus_addr:
                return None

            self._stop_locked()
            try:
                sock.unlink(missing_ok=True)
            except OSError:
                pass

            argv = build_xdg_dbus_proxy_argv(bus_addr, sock)
            try:
                self._proc = subprocess.Popen(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError:
                self._proc = None
                return None

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if self._proc.poll() is not None:
                    self._proc = None
                    return None
                if sock.exists():
                    try:
                        os.chmod(sock, 0o600)
                    except OSError:
                        pass
                    return sock
                time.sleep(0.02)
            return sock if sock.exists() else None

    def _stop_locked(self) -> None:
        if self._proc is not None:
            if self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
            self._proc = None
        try:
            sock = self._resolve_socket_path()
            sock.unlink(missing_ok=True)
        except OSError:
            pass

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()


def _collect_ro_tool_paths(exe_path: str, home_dir: Path) -> list[str]:
    """Collect minimal read-only host paths needed for an executable installed outside /usr."""
    out: list[str] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        s = str(p)
        if s in seen or not p.exists():
            return
        # Never expose /usr (already mounted) or full $HOME
        if s == str(home_dir) or s == "/":
            return
        if s.startswith("/usr/") or s == "/usr":
            return
        seen.add(s)
        out.append(s)

    if not exe_path:
        return out
    raw = Path(exe_path)
    real = raw.resolve(strict=False)
    for p in (raw, real):
        if not p.exists():
            continue
        parts = p.parts
        # If installed via nvm / npm-global / fnm / node_modules, mount its install prefix RO
        if "node_modules" in parts:
            idx = parts.index("node_modules")
            prefix = Path(*parts[:idx])
            if prefix.name == "lib" and len(prefix.parts) > 2:
                prefix = prefix.parent
            if prefix != home_dir:
                _add(prefix)
                continue
        if p.is_symlink():
            _add(p)
        else:
            _add(p)
    return out


def build_cli_agent_bwrap_argv(
    inner_argv: list[str],
    *,
    driver_name: str,
    workspace: Path,
    proxy_sock: Path | None,
    rw_paths: list[Path],
    ro_paths: list[str] | None = None,
    extra_env_keys: tuple[str, ...] = (),
    host_env: dict[str, str] | None = None,
    home_dir: Path | None = None,
) -> list[str]:
    """Build bubblewrap argv that isolates a CLI agent from $HOME and host D-Bus (SEC-01)."""
    home = (home_dir or Path.home()).resolve()
    ws = workspace.resolve(strict=False)
    env = host_env if host_env is not None else _clean_agent_env()

    args: list[str] = [
        "bwrap",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--share-net",
        "--die-with-parent",
        "--new-session",
        "--ro-bind", "/usr", "/usr",
        "--ro-bind", "/etc", "/etc",
    ]
    for sys_path in ("/bin", "/sbin", "/lib", "/lib64"):
        p = Path(sys_path)
        if p.is_symlink():
            args.extend(["--symlink", os.readlink(sys_path), sys_path])
        elif p.is_dir():
            args.extend(["--ro-bind", sys_path, sys_path])

    args.extend([
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", "/tmp",
        "--tmpfs", "/var/tmp",
        "--tmpfs", "/run",
    ])

    # DNS resolution when /etc/resolv.conf symlinks into /run/systemd/resolve
    resolve_dir = Path("/run/systemd/resolve")
    if resolve_dir.is_dir():
        args.extend(["--ro-bind", str(resolve_dir), str(resolve_dir)])

    # Isolate $HOME completely with an empty tmpfs first
    args.extend(["--tmpfs", str(home)])

    # Bind neutral agent workspace RW (contains .agents/mcp_config.json)
    ws.mkdir(parents=True, exist_ok=True)
    args.extend(["--bind", str(ws), str(ws)])

    # Bind ONLY this driver's own auth/config paths RW
    bound_rw: set[str] = {str(ws)}
    for rw in rw_paths:
        rp = rw.expanduser().resolve(strict=False)
        rp_str = str(rp)
        if rp_str in bound_rw or rp == home:
            continue
        if rp.exists():
            bound_rw.add(rp_str)
            args.extend(["--bind", rp_str, rp_str])

    # Bind minimal read-only runtime paths (CLI binary, node runtime, repo .venv + mcp-server)
    repo_root = Path(_default_project_root()).resolve()
    mcp_bin = _mcp_server_binary()
    ro_candidates: list[str] = list(ro_paths or [])
    if inner_argv:
        ro_candidates.extend(_collect_ro_tool_paths(inner_argv[0], home))
    for candidate in (repo_root / ".venv", repo_root / "mcp-server"):
        if candidate.exists():
            ro_candidates.append(str(candidate))
    if mcp_bin:
        ro_candidates.extend(_collect_ro_tool_paths(mcp_bin, home))
    py_real = Path(sys.executable).resolve(strict=False)
    if py_real.exists() and not str(py_real).startswith("/usr/"):
        py_prefix = py_real.parents[1] if len(py_real.parents) >= 2 else py_real.parent
        if py_prefix != home and py_prefix != Path("/"):
            ro_candidates.append(str(py_prefix))

    bound_ro: set[str] = set()
    for ro in ro_candidates:
        rp = Path(ro)
        ro_str = str(rp)
        if ro_str in bound_ro or ro_str in bound_rw or not rp.exists():
            continue
        bound_ro.add(ro_str)
        args.extend(["--ro-bind", ro_str, ro_str])

    # Bind filtered Muta-only D-Bus proxy socket
    if proxy_sock is not None and proxy_sock.exists():
        ps = str(proxy_sock)
        args.extend(["--bind", ps, ps])

    # Mask privilege-escalation binaries (sudo / pkexec / su)
    mask_privilege_escalation_binaries(args)

    # Strict environment hygiene: clear host env and re-inject allowlisted vars only
    args.append("--clearenv")
    safe_path_parts = [str(Path(mcp_bin).parent)] if mcp_bin else []
    if inner_argv:
        exe_parent = str(Path(inner_argv[0]).parent)
        if exe_parent and exe_parent not in safe_path_parts:
            safe_path_parts.append(exe_parent)
    for p in ("/usr/local/bin", "/usr/bin", "/bin"):
        if p not in safe_path_parts:
            safe_path_parts.append(p)

    setenv_map: dict[str, str] = {
        "PATH": os.pathsep.join(safe_path_parts),
        "HOME": str(home),
        "USER": env.get("USER", os.environ.get("USER", "user")),
        "LOGNAME": env.get("LOGNAME", env.get("USER", "user")),
        "LANG": env.get("LANG", "C.UTF-8"),
        "TERM": env.get("TERM", "xterm-256color"),
        "TMPDIR": "/tmp",
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "XDG_CACHE_HOME": "/tmp/muta-agent-cache",
        "MUTA_SANDBOXED_AGENT": driver_name,
    }
    if env.get("LC_ALL"):
        setenv_map["LC_ALL"] = env["LC_ALL"]
    if proxy_sock is not None:
        setenv_map["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={proxy_sock}"
    for key in (*_PROXY_ENV_VARS, *extra_env_keys):
        val = env.get(key)
        if val:
            setenv_map[key] = val

    for k, v in setenv_map.items():
        args.extend(["--setenv", k, v])

    args.extend(["--chdir", str(ws), "--", *inner_argv])
    return args


# ---------------------------------------------------------------------------
# Unified Native Muta Tool Schema + Multimodal Result Helpers (API Drivers)
# ---------------------------------------------------------------------------

MUTA_API_TOOL_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": "desktop_get_status",
        "description": (
            "Return current Muta desktop status: Boost Mode state (active/paused/sandbox_mode), "
            "policy profile summary (read_scope, console network), allowed/mounted console directories, "
            "active sandboxes, and console PTY sessions."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "desktop_list_windows",
        "description": "List all desktop windows visible to AI (id, title, app_id, owner, geometry, sandbox_dir).",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "desktop_get_a11y_tree",
        "description": "Get compact AT-SPI2 accessibility tree with ref IDs for window_id.",
        "parameters": {
            "type": "object",
            "properties": {
                "window_id": {"type": "integer"},
                "diff_from": {"type": "string"},
                "max_depth": {"type": "integer"},
                "max_nodes": {"type": "integer"},
            },
            "required": ["window_id"],
        },
    },
    {
        "name": "desktop_read_window_text",
        "description": (
            "Non-destructively read full accessible text from window_id (or a specific snapshot ref) via AT-SPI2 "
            "without OCR or 120-char truncation (password fields excluded; works on readable OWNER_USER windows too). "
            "Optionally pass line_numbers=true and/or 1-indexed start_line/end_line. "
            "For virtualized editors like VS Code where AT-SPI2 returns little text, use "
            "desktop_clipboard(mode='copy_from_window', window_id=..., select_all=True, line_numbers=True)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "window_id": {"type": "integer"},
                "snapshot_id": {"type": "string"},
                "ref": {"type": "string"},
                "max_chars": {"type": "integer"},
                "line_numbers": {"type": "boolean"},
                "start_line": {"type": "integer"},
                "end_line": {"type": "integer"},
            },
            "required": ["window_id"],
        },
    },
    {
        "name": "desktop_capture_window",
        "description": (
            "Capture a screenshot of window_id (optionally with Set-of-Mark ref badges). "
            "format is 'jpeg' (fast default) or 'png' (lossless, sharper for small text/math)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "window_id": {"type": "integer"},
                "overlay_som": {"type": "boolean"},
                "format": {"type": "string"},
            },
            "required": ["window_id"],
        },
    },
    {
        "name": "desktop_zoom_region",
        "description": "Capture a lossless high-resolution cropped PNG region (x, y, width, height) of window_id.",
        "parameters": {
            "type": "object",
            "properties": {
                "window_id": {"type": "integer"},
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "width": {"type": "integer"},
                "height": {"type": "integer"},
            },
            "required": ["window_id", "x", "y", "width", "height"],
        },
    },
    {
        "name": "desktop_capture_screen",
        "description": (
            "[Boost Mode only] Capture the full desktop screen (or monitor_index >= 0) with protected/excluded "
            "windows redacted. format is 'jpeg' (default) or 'png'."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "monitor_index": {"type": "integer"},
                "format": {"type": "string"},
            },
        },
    },
    {
        "name": "desktop_click_ref",
        "description": "Invoke a named AT-SPI2 action on ref (default 'click') or click with button (1=left, 2=middle, 3=right).",
        "parameters": {
            "type": "object",
            "properties": {
                "window_id": {"type": "integer"},
                "snapshot_id": {"type": "string"},
                "ref": {"type": "string"},
                "action": {"type": "string"},
                "button": {"type": "integer"},
            },
            "required": ["window_id", "snapshot_id", "ref"],
        },
    },
    {
        "name": "desktop_pointer_action",
        "description": (
            "Atomically inject a seat1 pointer action at window-relative (x, y): "
            "action is 'click', 'double_click', 'move', 'drag' (requires to_x, to_y), or 'scroll' "
            "(dx/dy are wheel notches: +dy=down, -dy=up, +dx=right, -dx=left; 1 = 1 wheel notch, clamped to ±20)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "window_id": {"type": "integer"},
                "action": {"type": "string"},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "to_x": {"type": "number"},
                "to_y": {"type": "number"},
                "button": {"type": "integer"},
                "dx": {"type": "number"},
                "dy": {"type": "number"},
                "scroll_dx": {"type": "number"},
                "scroll_dy": {"type": "number"},
            },
            "required": ["window_id", "action", "x", "y"],
        },
    },
    {
        "name": "desktop_type_text",
        "description": (
            "Type or atomically paste UTF-8 text into an OWNER_AI or OWNER_SHARED window. "
            "Multi-line text containing `\\n` and long blocks (>=40 chars, e.g. code/LaTeX) are pasted "
            "verbatim in one atomic operation (bypassing editor auto-brackets and newline reordering). "
            "Optionally pass snapshot_id + ref to focus/click the target element first."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "window_id": {"type": "integer"},
                "text": {"type": "string"},
                "snapshot_id": {"type": "string"},
                "ref": {"type": "string"},
            },
            "required": ["window_id", "text"],
        },
    },
    {
        "name": "desktop_key_event",
        "description": "Send key names or XKB keyvals (e.g. ['Return'] or ['Control_L', 's']).",
        "parameters": {
            "type": "object",
            "properties": {
                "window_id": {"type": "integer"},
                "keys": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["window_id", "keys"],
        },
    },
    {
        "name": "desktop_batch_actions",
        "description": (
            "Execute up to 50 GUI actions sequentially on window_id in a single tool call to avoid roundtrips. "
            "Each action object requires 'type': 'click' (x,y,button?), 'double_click' (x,y,button?), 'move' (x,y), "
            "'drag' (x,y,to_x,to_y,button?), 'scroll' (x,y,dx?,dy?), 'type' (text), 'key' (keys: string[]), "
            "'click_ref' (snapshot_id,ref,button?,action?), or 'sleep_ms' (ms)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "window_id": {"type": "integer"},
                "actions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "type": {"type": "string"},
                            "x": {"type": "number"},
                            "y": {"type": "number"},
                            "to_x": {"type": "number"},
                            "to_y": {"type": "number"},
                            "button": {"type": "integer"},
                            "dx": {"type": "number"},
                            "dy": {"type": "number"},
                            "text": {"type": "string"},
                            "keys": {"type": "array", "items": {"type": "string"}},
                            "snapshot_id": {"type": "string"},
                            "ref": {"type": "string"},
                            "action": {"type": "string"},
                            "ms": {"type": "integer"},
                        },
                        "required": ["type"],
                    },
                },
            },
            "required": ["window_id", "actions"],
        },
    },
    {
        "name": "desktop_clipboard",
        "description": (
            "Read/write the AI-isolated seat1 clipboard (mode: 'read' or 'write'), or safely copy "
            "text directly from an OWNER_AI/OWNER_SHARED window without reading the human clipboard "
            "(mode: 'copy_from_window', requires window_id; select_all=true reads the full document, "
            "select_all=false reads only the user's current selection; supports optional line_numbers, start_line, end_line)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "mode": {"type": "string"},
                "text": {"type": "string"},
                "window_id": {"type": "integer"},
                "select_all": {"type": "boolean"},
                "line_numbers": {"type": "boolean"},
                "start_line": {"type": "integer"},
                "end_line": {"type": "integer"},
            },
            "required": ["mode"],
        },
    },
    {
        "name": "desktop_edit_window_text",
        "description": (
            "Atomically patch or replace the active document in an OWNER_AI/OWNER_SHARED GUI editor without touching disk. "
            "Copies current text, strictly validates edits before changing anything, applies in one Ctrl+A + atomic paste "
            "(1 Ctrl+Z undo step, preserves unsaved buffers/LSP), and verifies by re-copying (verify=true default). "
            "Leaves file unsaved (save=false default) so the user can review; set save=true only when Ctrl+S is desired. "
            "Pass EITHER edits (array of {old_text, new_text, replace_all?}, {start_line, end_line?, new_text}, or "
            "{insert_at_line, text}) OR full_text."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "window_id": {"type": "integer"},
                "edits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "old_text": {"type": "string"},
                            "new_text": {"type": "string"},
                            "replace_all": {"type": "boolean"},
                            "start_line": {"type": "integer"},
                            "end_line": {"type": "integer"},
                            "insert_at_line": {"type": "integer"},
                            "text": {"type": "string"},
                        },
                    },
                },
                "full_text": {"type": "string"},
                "allow_empty": {"type": "boolean"},
                "verify": {"type": "boolean"},
                "save": {"type": "boolean"},
            },
            "required": ["window_id"],
        },
    },
    {
        "name": "console_exec",
        "description": (
            "Execute a shell command in a persistent bwrap-isolated bash PTY console (with Python, git, shell tools). "
            "Use for builds/compiles, searches, explicit command requests, or bulk file operations on sandbox-mounted "
            "Nautilus/Terminal folders (console_mounted: true). Prefer GUI tools when editing shared editor windows."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "session_id": {"type": "string"},
                "timeout_ms": {"type": "integer"},
            },
            "required": ["command"],
        },
    },
    {
        "name": "console_interactive",
        "description": (
            "Interact with a persistent console PTY session: mode='send' (sends input_text), "
            "'read' (reads buffered output since since_seq), or 'list' (lists active sessions)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "mode": {"type": "string"},
                "session_id": {"type": "string"},
                "input_text": {"type": "string"},
                "since_seq": {"type": "integer"},
            },
            "required": ["mode"],
        },
    },
    {
        "name": "desktop_request_approval",
        "description": (
            "Show an interactive approval dialog in the Muta sidebar and wait for the user's decision "
            "(returns approved: bool and options). Use before destructive or ambiguous operations."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "category": {"type": "string"},
                "summary": {"type": "string"},
                "detail_json": {"type": "string"},
                "timeout_ms": {"type": "integer"},
            },
            "required": ["category", "summary"],
        },
    },
    {
        "name": "desktop_launch_app",
        "description": "[Boost Mode only] Launch an application by app_id or command.",
        "parameters": {
            "type": "object",
            "properties": {
                "app_id": {"type": "string"},
                "command": {"type": "string"},
                "working_dir": {"type": "string"},
            },
        },
    },
    {
        "name": "desktop_window_manage",
        "description": "[Boost Mode only] Manage window geometry/state/workspaces (move, resize, minimize, unminimize, maximize, unmaximize, raise, close, move_workspace, switch_workspace).",
        "parameters": {
            "type": "object",
            "properties": {
                "window_id": {"type": "integer"},
                "action": {"type": "string"},
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "width": {"type": "integer"},
                "height": {"type": "integer"},
                "workspace_index": {"type": "integer"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "desktop_global_shortcut",
        "description": "[Boost Mode only] Trigger a desktop/WM global shortcut (e.g. ['Super'], ['Alt', 'Tab']).",
        "parameters": {
            "type": "object",
            "properties": {
                "keys": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["keys"],
        },
    },
)


def _build_api_system_prompt(attached_window_ids: list[int]) -> str:
    ctx = (
        f"Currently visible/AI-managed window IDs: {attached_window_ids}."
        if attached_window_ids
        else "No windows are currently handed to AI (call `desktop_list_windows`, `desktop_get_status`, or `console_exec` as needed)."
    )
    return (
        "You are Muta AI Desktop assistant with direct access to desktop GUI and sandboxed console tools. "
        f"{ctx}\n"
        "- Discovery: Call `desktop_list_windows` to inspect visible windows (id, title, app_id, owner, geometry, sandbox_dir) "
        "and `desktop_get_status` when you need Boost Mode status, permission profile, allowed console directories, or active sessions.\n"
        "- GUI-first principle: Whenever the user has shared GUI windows (especially editors like VS Code, document apps, or browsers), "
        "observe and edit DIRECTLY inside those GUI windows rather than modifying files behind the scenes via `console_exec`. "
        "This keeps your edits visible on screen, preserves Ctrl+Z undo history, unsaved buffers, and LSP diagnostics, and stays inside shared window boundaries.\n"
        "- Reading GUI text without OCR: Prefer `desktop_read_window_text(window_id, line_numbers=True, start_line=..., end_line=...)` "
        "for non-destructive AT-SPI2 full-text reading (works on readable OWNER_USER windows too). For virtualized editors like VS Code / Electron "
        "(OWNER_AI / OWNER_SHARED), use `desktop_clipboard(mode='copy_from_window', window_id=..., select_all=True, line_numbers=True, ...)` to read verbatim.\n"
        "- Editing GUI text (3 patterns):\n"
        "  1. Exact logical edits (`old_text`/`new_text`, `start_line`/`end_line`, `insert_at_line`, or `full_text`): use `desktop_edit_window_text` "
        "(100% GUI, strict match validation, 1 Ctrl+Z undo step, automatic paste verification, `save=False` by default so the user can review).\n"
        "  2. Current cursor or user selection: call `desktop_clipboard(mode='copy_from_window', window_id=..., select_all=False)` to inspect the selection, "
        "then `desktop_type_text` to insert/replace in-place without Ctrl+A.\n"
        "  3. Visual coordinate click + cursor key movement (Home/End/Ctrl+End/arrows) + typing/paste: combine in one `desktop_batch_actions` call.\n"
        "- Visual & A11y inspection: Prefer `desktop_get_a11y_tree` + `desktop_click_ref` before coordinate clicks; use "
        "`desktop_capture_window(overlay_som=True)` (`format='png'` for small text/math) and `desktop_zoom_region` when visual verification is needed.\n"
        "- When to use `console_exec`: Use `console_exec` for builds/compiles, searches, explicit command requests, or bulk file sorting/renaming/moving "
        "when a sandboxed Nautilus/Terminal window reports `sandbox_dir` with `console_mounted: true`. Only if a task genuinely cannot be completed via "
        "shared GUI windows and requires direct file access, referencing an unmounted host directory under `$HOME` (quote paths with spaces) or a network "
        "command (when `console.network='ask'`) triggers user approval.\n"
        "- Approval & Boost Mode: Use `desktop_request_approval` before risky/ambiguous actions. When Boost Mode is active, "
        "`desktop_launch_app`, `desktop_capture_screen`, `desktop_window_manage`, and `desktop_global_shortcut` are available.\n"
        "- Efficiency: Avoid redundant tool loops or excessive parallel calls in one turn; conclude with a clear answer once done."
    )


def _uppercase_schema_types(obj: Any) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if k == "type" and isinstance(v, str):
                out[k] = v.upper()
            else:
                out[k] = _uppercase_schema_types(v)
        return out
    if isinstance(obj, list):
        return [_uppercase_schema_types(x) for x in obj]
    return obj


def _to_gemini_tool_declarations(specs: tuple[dict[str, Any], ...] = MUTA_API_TOOL_SPECS) -> list[dict[str, Any]]:
    return [
        {
            "functionDeclarations": [
                {
                    "name": s["name"],
                    "description": s["description"],
                    "parameters": _uppercase_schema_types(s["parameters"]),
                }
                for s in specs
            ]
        }
    ]


def _to_anthropic_tools(specs: tuple[dict[str, Any], ...] = MUTA_API_TOOL_SPECS) -> list[dict[str, Any]]:
    return [
        {
            "name": s["name"],
            "description": s["description"],
            "input_schema": s["parameters"],
        }
        for s in specs
    ]


def _to_openai_tools(specs: tuple[dict[str, Any], ...] = MUTA_API_TOOL_SPECS) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": s["name"],
                "description": s["description"],
                "parameters": s["parameters"],
            },
        }
        for s in specs
    ]


def _split_tool_result_image(res: Any) -> tuple[Any, str | None, str]:
    """If tool result contains `data_base64`, strip it from metadata and return `(meta, b64, mime)`."""
    if isinstance(res, dict) and isinstance(res.get("data_base64"), str) and res["data_base64"]:
        b64 = str(res["data_base64"])
        mime = str(res.get("mime_type") or "image/png")
        meta = {k: v for k, v in res.items() if k != "data_base64"}
        return meta, b64, mime
    return res, None, ""


# ---------------------------------------------------------------------------
# Base Driver & Mock Driver
# ---------------------------------------------------------------------------


class AgentDriver(ABC):
    """Abstract driver invoked when the user submits a chat message in the sidebar."""

    name: str = "base"
    label: str = "Base"
    category: str = "cli"
    setup_hint: str = ""

    def __init__(self) -> None:
        self.model: str = ""
        self._session_id: str = ""
        self._history_messages: list[dict[str, Any]] = []

    def is_available(self) -> bool:
        return True

    def get_model(self) -> str:
        return self.model

    def set_model(self, model_id: str) -> None:
        self.model = model_id.strip()

    def set_session_context(
        self,
        session_id: str = "",
        history_messages: list[dict[str, Any]] | None = None,
    ) -> None:
        """Bind driver to a specific persisted chat thread before submitting a turn."""
        self._session_id = session_id.strip()
        self._history_messages = list(history_messages or [])

    def list_models(self, refresh: bool = False) -> list[dict[str, str]]:
        return [{"id": "", "label": "Default"}]

    def invalidate_model_cache(self) -> None:
        """Clear any cached dynamically fetched model list."""

    def test_connection(self) -> dict[str, Any]:
        return {
            "ok": self.is_available(),
            "models_count": len(self.list_models(refresh=True)),
            "message": "Available" if self.is_available() else (self.setup_hint or "Not configured"),
        }

    @abstractmethod
    def submit(
        self,
        text: str,
        attached_window_ids: list[int],
        on_message: EventCallback,
    ) -> None:
        """Process a user prompt asynchronously and emit replies via on_message(role, text, meta)."""

    def reset_session(self) -> None:
        """Clear conversation continuation state (called when user clears chat)."""

    def stop(self) -> None:
        """Cancel any in-flight generation."""


class MockAgentDriver(AgentDriver):
    """Deterministic echo/diagnostic driver for offline testing without LLM credentials."""

    name = "mock"
    label = "Mock (Offline)"
    category = "mock"

    def list_models(self, refresh: bool = False) -> list[dict[str, str]]:
        return _enrich_models([{"id": "mock-echo", "label": "Mock Echo"}])

    def submit(
        self,
        text: str,
        attached_window_ids: list[int],
        on_message: EventCallback,
    ) -> None:
        meta = {"driver": self.name, "model": "mock-echo", "attached_window_ids": attached_window_ids}
        reply = f"[mock-agent] Received prompt: {text}"
        if attached_window_ids:
            reply += f" (attached windows: {attached_window_ids})"
        on_message("assistant", reply, meta)


# ---------------------------------------------------------------------------
# Subprocess CLI Drivers (isolated inside bwrap + Muta-only xdg-dbus-proxy)
# ---------------------------------------------------------------------------


class _SubprocessCliDriver(AgentDriver):
    """Base helper for subprocess-based agent CLIs isolated inside bwrap."""

    category = "cli"

    def __init__(
        self,
        project_dir: str | None = None,
        *,
        dbus_proxy: AgentDbusProxy | None = None,
        workspace_dir: Path | None = None,
        use_bwrap: bool = True,
    ) -> None:
        super().__init__()
        self.project_dir = project_dir or _default_project_root()
        self._dbus_proxy = dbus_proxy
        self._workspace_dir = workspace_dir
        self._use_bwrap = use_bwrap
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()
        self._has_turn = False
        self._cancelled = False
        self._gen = 0

    def _sandbox_rw_paths(self) -> list[Path]:
        return []

    def _sandbox_ro_paths(self) -> list[str]:
        return []

    def _sandbox_extra_env_keys(self) -> tuple[str, ...]:
        return ()

    def _ensure_workspace(self) -> Path:
        return ensure_agent_workspace(self._workspace_dir)

    def reset_session(self) -> None:
        self.stop()
        with self._lock:
            self._has_turn = False
            self._session_id = ""
            self._history_messages = []

    def stop(self) -> None:
        with self._lock:
            self._cancelled = True
            self._gen += 1
            proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def _wrap_argv_with_sandbox(self, argv: list[str]) -> tuple[list[str], str, dict[str, str]]:
        workspace = self._ensure_workspace()
        env = _clean_agent_env()
        if self._use_bwrap and shutil.which("bwrap"):
            proxy_sock = self._dbus_proxy.ensure_started() if self._dbus_proxy is not None else None
            # Ensure driver-owned state dirs exist so bwrap can bind them cleanly
            rw_paths = self._sandbox_rw_paths()
            wrapped = build_cli_agent_bwrap_argv(
                argv,
                driver_name=self.name,
                workspace=workspace,
                proxy_sock=proxy_sock,
                rw_paths=rw_paths,
                ro_paths=self._sandbox_ro_paths(),
                extra_env_keys=self._sandbox_extra_env_keys(),
                host_env=env,
            )
            return wrapped, str(workspace), env
        return argv, str(workspace), env

    def _run_subprocess(
        self,
        argv: list[str],
        on_message: EventCallback,
        *,
        timeout_sec: int | None = None,
        json_response: bool = False,
    ) -> None:
        # Cancel any previous in-flight generation so concurrent submits never race (FUNC-09)
        with self._lock:
            prev = self._proc
            self._gen += 1
            my_gen = self._gen
            self._cancelled = False
        if prev is not None and prev.poll() is None:
            try:
                prev.terminate()
            except OSError:
                pass

        if timeout_sec is None:
            raw_t = os.environ.get("MUTA_AGENT_TIMEOUT_SEC", "").strip()
            if raw_t.isdigit() and int(raw_t) > 0:
                timeout_sec = int(raw_t)

        on_message(
            "system",
            f"{self.label} thinking...",
            {"driver": self.name, "model": self.model or "auto", "status": "running"},
        )

        def _worker() -> None:
            proc: subprocess.Popen[str] | None = None
            try:
                run_argv, run_cwd, run_env = self._wrap_argv_with_sandbox(argv)
                with self._lock:
                    if my_gen != self._gen:
                        return
                proc = subprocess.Popen(
                    run_argv,
                    cwd=run_cwd,
                    env=run_env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                with self._lock:
                    if my_gen != self._gen:
                        proc.terminate()
                        return
                    self._proc = proc
                stdout, stderr = proc.communicate(timeout=timeout_sec)
                with self._lock:
                    if my_gen != self._gen:
                        return
                    was_cancelled = self._cancelled
                if was_cancelled:
                    on_message(
                        "system",
                        "Generation stopped.",
                        {"driver": self.name, "status": "stopped"},
                    )
                    return
                if proc.returncode == 0:
                    with self._lock:
                        self._has_turn = True
                raw_out = stdout.strip()
                if raw_out:
                    reply_text = raw_out
                    extra_meta: dict[str, Any] = {}
                    if json_response:
                        try:
                            json_line = raw_out
                            if not json_line.startswith("{"):
                                brace = raw_out.find("{")
                                if brace >= 0:
                                    json_line = raw_out[brace:]
                            parsed = json.loads(json_line)
                            if isinstance(parsed, dict):
                                # Supports both `agy` (`response`/`conversation_id`) and `claude` (`result`/`session_id`)
                                if parsed.get("response"):
                                    reply_text = str(parsed["response"]).strip()
                                elif parsed.get("result"):
                                    reply_text = str(parsed["result"]).strip()
                                cid = str(parsed.get("conversation_id") or parsed.get("session_id") or "").strip()
                                if cid:
                                    extra_meta["backend_session_id"] = cid
                                    with self._lock:
                                        self._session_id = cid
                        except Exception:
                            reply_text = raw_out
                    on_message(
                        "assistant",
                        reply_text,
                        {
                            "driver": self.name,
                            "model": self.model or "auto",
                            "exit_code": str(proc.returncode),
                            **extra_meta,
                        },
                    )
                else:
                    err_msg = stderr.strip() or f"{self.name} exited with code {proc.returncode} (no output)"
                    on_message(
                        "system",
                        f"[{self.name} error] {err_msg}",
                        {"driver": self.name, "status": "error", "exit_code": str(proc.returncode)},
                    )
            except subprocess.TimeoutExpired:
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                with self._lock:
                    if my_gen != self._gen:
                        return
                on_message(
                    "system",
                    f"[{self.name} timeout] Response timed out after {timeout_sec}s",
                    {"driver": self.name, "status": "error"},
                )
            except Exception as exc:
                with self._lock:
                    if my_gen != self._gen:
                        return
                on_message(
                    "system",
                    f"{self.name} execution failed: {exc}",
                    {"driver": self.name, "status": "error"},
                )
            finally:
                with self._lock:
                    if self._proc is proc:
                        self._proc = None

        threading.Thread(target=_worker, name=f"muta-agent-{self.name}", daemon=True).start()


class AgyCliDriver(_SubprocessCliDriver):
    """Drives Google Antigravity CLI (`agy`) inside bwrap isolation with Muta MCP server."""

    name = "agy"
    label = "Antigravity (agy)"
    setup_hint = "Install via `curl -fsSL https://antigravity.google/cli/install.sh | bash` and run `agy login`."

    _FALLBACK_MODELS: list[dict[str, str]] = _enrich_models([
        {"id": "", "label": "Auto (Default)"},
        {"id": "gemini-4-neon-low", "label": "Gemini Neon (Low)"},
        {"id": "gemini-4-neon-medium", "label": "Gemini Neon (Medium)"},
        {"id": "gemini-4-neon-high", "label": "Gemini Neon (High)"},
        {"id": "gemini-4-neon-xhigh", "label": "Gemini Neon (XHigh)"},
        {"id": "gemini-4-carbon-low", "label": "Gemini Carbon (Low)"},
        {"id": "gemini-4-carbon-medium", "label": "Gemini Carbon (Medium)"},
        {"id": "gemini-4-carbon-high", "label": "Gemini Carbon (High)"},
        {"id": "gemini-helium-low", "label": "Gemini Helium (Low)"},
        {"id": "gemini-helium-medium", "label": "Gemini Helium (Medium)"},
        {"id": "gemini-helium-high", "label": "Gemini Helium (High)"},
        {"id": "gemini-helium-xhigh", "label": "Gemini Helium (XHigh)"},
        {"id": "gemini-4-hydrogen-low", "label": "Gemini Hydrogen (Low)"},
        {"id": "gemini-4-hydrogen-medium", "label": "Gemini Hydrogen (Medium)"},
        {"id": "gemini-4-hydrogen-high", "label": "Gemini Hydrogen (High)"},
        {"id": "gemini-4-hydrogen-xhigh", "label": "Gemini Hydrogen (XHigh)"},
        {"id": "gemini-pro-orchestrator-neon", "label": "Orchestrator (Neon)"},
        {"id": "gemini-pro-orchestrator", "label": "Orchestrator (Carbon)"},
        {"id": "claude-opus-5-5-low", "label": "Claude Opus 5.5 (Low)"},
        {"id": "claude-opus-5-5-medium", "label": "Claude Opus 5.5 (Medium)"},
        {"id": "claude-opus-5-5-high", "label": "Claude Opus 5.5 (High)"},
        {"id": "claude-sonnet-5-5-low", "label": "Claude Sonnet 5.5 (Low)"},
        {"id": "claude-sonnet-5-5-medium", "label": "Claude Sonnet 5.5 (Medium)"},
        {"id": "claude-sonnet-5-5-high", "label": "Claude Sonnet 5.5 (High)"},
    ])

    def __init__(
        self,
        binary: str | None = None,
        project_dir: str | None = None,
        mode: str = "auto",
        model: str | None = None,
        *,
        dbus_proxy: AgentDbusProxy | None = None,
        workspace_dir: Path | None = None,
        use_bwrap: bool = True,
    ) -> None:
        super().__init__(
            project_dir=project_dir,
            dbus_proxy=dbus_proxy,
            workspace_dir=workspace_dir,
            use_bwrap=use_bwrap,
        )
        self.binary = binary or os.environ.get("MUTA_AGY_BIN", "agy")
        self.mode = mode
        self.model = model or os.environ.get("MUTA_AGY_MODEL", "")
        self._cached_models: list[dict[str, str]] | None = None

    def _sandbox_rw_paths(self) -> list[Path]:
        gem_dir = Path.home() / ".gemini"
        gem_dir.mkdir(parents=True, exist_ok=True)
        return [gem_dir]

    def is_available(self) -> bool:
        return self._resolve_binary() is not None

    def is_installed(self) -> bool:
        return self.is_available()

    def _resolve_binary(self) -> str | None:
        if self.binary != "agy":
            return shutil.which(self.binary)
        for candidate in (
            str(Path.home() / ".local" / "bin" / "agy"),
            "/usr/local/bin/agy",
            "/usr/bin/agy",
        ):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        return shutil.which("agy")

    @staticmethod
    def parse_models_output(raw: str) -> list[dict[str, str]]:
        """Parse `agy models` stdout (tab-delimited when piped, space-padded on TTY)."""
        models: list[dict[str, str]] = [
            {"id": "", "label": "Auto (Default)", "base": "Auto (Default)", "effort": ""}
        ]
        seen = {""}
        for line in raw.splitlines():
            clean = _ANSI_RE.sub("", line.split("\r")[-1]).strip()
            if not clean or clean.startswith("Fetching "):
                continue
            m = re.match(r"^([a-zA-Z0-9._-]+)\s+(.+)$", clean)
            if m:
                mid, label = m.group(1).strip(), m.group(2).strip()
                if mid not in seen:
                    seen.add(mid)
                    base, effort = _split_model_effort(label)
                    models.append({"id": mid, "label": label, "base": base, "effort": effort})
        base_order: list[str] = []
        grouped: dict[str, list[dict[str, str]]] = {}
        for item in models:
            b = item["base"]
            if b not in grouped:
                base_order.append(b)
                grouped[b] = []
            grouped[b].append(item)
        ordered: list[dict[str, str]] = []
        for b in base_order:
            ordered.extend(
                sorted(grouped[b], key=lambda x: _EFFORT_ORDER.get(x["effort"].lower(), 99))
            )
        return ordered

    def invalidate_model_cache(self) -> None:
        self._cached_models = None

    def list_models(self, refresh: bool = False) -> list[dict[str, str]]:
        if self._cached_models is not None and not refresh:
            return list(self._cached_models)
        exe = self._resolve_binary()
        if not exe:
            return list(self._FALLBACK_MODELS)
        try:
            proc = subprocess.run(
                [exe, "models"],
                cwd=str(self._ensure_workspace()),
                env=_clean_agent_env(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                parsed = self.parse_models_output(proc.stdout)
                if len(parsed) > 1:
                    self._cached_models = parsed
                    return list(parsed)
        except Exception:
            pass
        return list(self._cached_models or self._FALLBACK_MODELS)

    def submit(
        self,
        text: str,
        attached_window_ids: list[int],
        on_message: EventCallback,
    ) -> None:
        exe = self._resolve_binary()
        if not exe:
            on_message(
                "system",
                f"agy CLI が見つかりません。{self.setup_hint}",
                {"driver": self.name, "status": "error", "error": "binary_not_found"},
            )
            return

        prompt = _build_desktop_prompt(text, attached_window_ids)
        with self._lock:
            conv_id = self._session_id

        # Do NOT pass agy's internal `--sandbox` inside outer bwrap (avoids nested userns failures).
        argv = [
            exe,
            "--no-server",
            "--dangerously-skip-permissions",
            "--mode",
            self.mode,
            "--output-format",
            "json",
            "--print-timeout",
            "0s",
            "-p",
            prompt,
        ]
        if conv_id:
            argv.extend(["--conversation", conv_id])
        if self.model:
            argv.extend(["--model", self.model])

        self._run_subprocess(argv, on_message, timeout_sec=None, json_response=True)


class CodexCliDriver(_SubprocessCliDriver):
    """Drives OpenAI Codex CLI (`codex exec`) inside bwrap with inline Muta MCP server config."""

    name = "codex"
    label = "Codex CLI"
    setup_hint = "Install via `npm i -g @openai/codex` and sign in (`codex login`)."

    _FALLBACK_MODELS: list[dict[str, str]] = [
        {"id": "", "label": "Default (Codex)"},
        {"id": "gpt-5.3-codex", "label": "GPT-5.3 Codex"},
        {"id": "gpt-5-codex", "label": "GPT-5 Codex"},
        {"id": "o3", "label": "o3"},
        {"id": "o4-mini", "label": "o4-mini"},
    ]

    _OPENAI_EXCLUDE_TOKENS = (
        "embedding",
        "whisper",
        "tts",
        "dall-e",
        "moderation",
        "audio",
        "realtime",
        "transcribe",
        "image",
        "search",
        "sora",
        "babbage",
        "davinci",
        "instruct",
        "deep-research",
        "computer-use",
    )

    def __init__(
        self,
        project_dir: str | None = None,
        codex_home: Path | None = None,
        *,
        dbus_proxy: AgentDbusProxy | None = None,
        workspace_dir: Path | None = None,
        use_bwrap: bool = True,
    ) -> None:
        super().__init__(
            project_dir=project_dir,
            dbus_proxy=dbus_proxy,
            workspace_dir=workspace_dir,
            use_bwrap=use_bwrap,
        )
        self._codex_home = codex_home or Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
        self._cached_models: list[dict[str, str]] | None = None

    def _sandbox_rw_paths(self) -> list[Path]:
        self._codex_home.mkdir(parents=True, exist_ok=True)
        return [self._codex_home]

    def _sandbox_ro_paths(self) -> list[str]:
        node = shutil.which("node")
        return _collect_ro_tool_paths(node, Path.home()) if node else []

    def _sandbox_extra_env_keys(self) -> tuple[str, ...]:
        return ("OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_HOME")

    def is_available(self) -> bool:
        return shutil.which("codex") is not None

    def invalidate_model_cache(self) -> None:
        self._cached_models = None

    @staticmethod
    def _supports_reasoning(model_id: str) -> bool:
        low = model_id.strip().lower()
        if not low:
            return False
        return (
            low.startswith("gpt-5")
            or low.startswith("codex")
            or bool(re.match(r"^o[1-9](?:$|-)", low))
        )

    @classmethod
    def _expand_reasoning_variants(cls, slug: str, display: str) -> list[dict[str, str]]:
        if not cls._supports_reasoning(slug):
            return [{"id": slug, "label": display, "base": display, "effort": ""}]
        return [
            {
                "id": f"{slug}@{key}",
                "label": f"{display} ({eff_label})",
                "base": display,
                "effort": eff_label,
            }
            for key, eff_label in (("low", "Low"), ("medium", "Medium"), ("high", "High"))
        ]

    def get_model(self) -> str:
        raw = self.model.strip()
        if not raw or "@" in raw:
            return raw
        if self._supports_reasoning(raw):
            return f"{raw}@medium"
        return raw

    def set_model(self, model_id: str) -> None:
        raw = model_id.strip()
        if raw and "@" not in raw and self._supports_reasoning(raw):
            raw = f"{raw}@medium"
        self.model = raw

    def _read_codex_config(self) -> dict[str, Any]:
        cfg_path = self._codex_home / "config.toml"
        if not cfg_path.is_file():
            return {}
        try:
            return tomllib.loads(cfg_path.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            return {}

    def _resolve_openai_api_key(self) -> str:
        key = os.environ.get("OPENAI_API_KEY", "").strip()
        if key:
            return key
        auth_path = self._codex_home / "auth.json"
        if auth_path.is_file():
            try:
                data = json.loads(auth_path.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(data, dict):
                    val = str(data.get("OPENAI_API_KEY") or "").strip()
                    if val:
                        return val
            except Exception:
                pass
        return ""

    @staticmethod
    def _parse_codex_catalog(data: Any) -> list[dict[str, str]]:
        """Parse Codex CLI `models_cache.json` / `model_catalog_json` schema."""
        entries = data.get("models") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            return []
        out: list[dict[str, str]] = []
        seen: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            slug = str(entry.get("slug") or entry.get("id") or "").strip()
            if not slug:
                continue
            if str(entry.get("visibility") or "").lower() == "hide":
                continue
            display = str(entry.get("display_name") or slug).strip()
            raw_levels = entry.get("supported_reasoning_levels")
            efforts: list[str] = []
            if isinstance(raw_levels, list):
                for lv in raw_levels:
                    eff = str(lv.get("effort") if isinstance(lv, dict) else lv).strip().lower()
                    if eff in _EFFORT_LABELS and eff not in efforts:
                        efforts.append(eff)
            if len(efforts) > 1:
                efforts.sort(key=lambda e: _EFFORT_ORDER.get(e, 99))
                for eff in efforts:
                    norm = _EFFORT_LABELS[eff]
                    mid = f"{slug}@{eff}"
                    if mid not in seen:
                        seen.add(mid)
                        out.append({
                            "id": mid,
                            "label": f"{display} ({norm})",
                            "base": display,
                            "effort": norm,
                        })
            else:
                if slug not in seen:
                    seen.add(slug)
                    out.append({"id": slug, "label": display, "base": display, "effort": ""})
        return out

    def _fetch_openai_api_models(self) -> list[dict[str, str]]:
        api_key = self._resolve_openai_api_key()
        if not api_key:
            return []
        base_url = (os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        url = f"{base_url}/models"
        try:
            payload = _http_get_json(url, headers={"Authorization": f"Bearer {api_key}"}, timeout=12)
        except Exception:
            return []
        raw_items = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(raw_items, list):
            return []
        filtered: list[tuple[int, str]] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            mid = str(item.get("id") or "").strip()
            low = mid.lower()
            if not mid:
                continue
            if not (
                low.startswith("gpt-")
                or low.startswith("codex")
                or re.match(r"^o[1-9](?:$|-)", low)
            ):
                continue
            if any(tok in low for tok in self._OPENAI_EXCLUDE_TOKENS):
                continue
            created = int(item.get("created") or 0)
            filtered.append((created, mid))
        filtered.sort(key=lambda x: (-x[0], x[1]))
        out: list[dict[str, str]] = []
        for _, mid in filtered:
            out.extend(self._expand_reasoning_variants(mid, mid))
        return out

    def _fallback_expanded(self) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for m in self._FALLBACK_MODELS:
            if not m["id"]:
                out.append(dict(m))
            else:
                out.extend(self._expand_reasoning_variants(m["id"], m["label"]))
        return _enrich_models(out)

    def list_models(self, refresh: bool = False) -> list[dict[str, str]]:
        if self._cached_models is not None and not refresh:
            return list(self._cached_models)

        cfg = self._read_codex_config()
        dynamic: list[dict[str, str]] = []

        catalog_paths: list[Path] = []
        custom_cat = cfg.get("model_catalog_json")
        if isinstance(custom_cat, str) and custom_cat.strip():
            catalog_paths.append(Path(os.path.expanduser(custom_cat.strip())))
        catalog_paths.append(self._codex_home / "models_cache.json")
        for cp in catalog_paths:
            if not cp.is_file():
                continue
            try:
                parsed = self._parse_codex_catalog(json.loads(cp.read_text(encoding="utf-8", errors="ignore")))
                if parsed:
                    dynamic.extend(parsed)
                    break
            except Exception:
                continue

        api_models = self._fetch_openai_api_models()
        if api_models:
            existing_slugs = {m["id"].split("@", 1)[0] for m in dynamic}
            for m in api_models:
                if m["id"].split("@", 1)[0] not in existing_slugs:
                    dynamic.append(m)

        cfg_model = str(cfg.get("model") or "").strip()
        if cfg_model and not any(m["id"].split("@", 1)[0] == cfg_model for m in dynamic):
            dynamic = self._expand_reasoning_variants(cfg_model, cfg_model) + dynamic

        if dynamic:
            result = _enrich_models([{"id": "", "label": "Default (Codex)"}, *dynamic])
            self._cached_models = result
            return list(result)

        return list(self._cached_models) if self._cached_models else self._fallback_expanded()

    def submit(
        self,
        text: str,
        attached_window_ids: list[int],
        on_message: EventCallback,
    ) -> None:
        exe = shutil.which("codex")
        if not exe:
            on_message(
                "system",
                f"codex CLI が見つかりません。{self.setup_hint}",
                {"driver": self.name, "status": "error"},
            )
            return

        # Inject thread history so multi-turn chats remain coherent in codex exec (FUNC-09)
        prompt = _build_desktop_prompt(text, attached_window_ids, history_messages=self._history_messages)
        mcp_bin = _mcp_server_binary()
        # JSON-escape TOML string values to prevent TOML injection (SEC-01 / FUNC-09)
        argv = [
            exe,
            "exec",
            "--full-auto",
            "-c",
            f"mcp_servers.muta-desktop.command={json.dumps(mcp_bin)}",
        ]
        selected = self.get_model()
        if selected:
            if "@" in selected:
                slug, effort = selected.split("@", 1)
                if slug:
                    argv.extend(["-m", slug])
                if effort:
                    argv.extend(["-c", f"model_reasoning_effort={json.dumps(effort)}"])
            else:
                argv.extend(["-m", selected])
        argv.append(prompt)
        self._run_subprocess(argv, on_message, timeout_sec=None)


class ClaudeCliDriver(_SubprocessCliDriver):
    """Drives Claude Code CLI (`claude -p`) inside bwrap, restricted strictly to Muta MCP tools."""

    name = "claude"
    label = "Claude Code"
    setup_hint = (
        "Install Claude Code CLI (`claude`). For third-party harness usage, authenticating with "
        "`ANTHROPIC_API_KEY` (or using the `claude-api` driver) is recommended; consumer Pro/Max "
        "OAuth may be restricted under Anthropic ToS."
    )

    _FALLBACK_MODELS: list[dict[str, str]] = [
        {"id": "", "label": "Default (Claude)"},
        {"id": "sonnet", "label": "Claude Sonnet"},
        {"id": "opus", "label": "Claude Opus"},
        {"id": "haiku", "label": "Claude Haiku"},
    ]

    def __init__(
        self,
        project_dir: str | None = None,
        claude_home: Path | None = None,
        *,
        dbus_proxy: AgentDbusProxy | None = None,
        workspace_dir: Path | None = None,
        use_bwrap: bool = True,
    ) -> None:
        super().__init__(
            project_dir=project_dir,
            dbus_proxy=dbus_proxy,
            workspace_dir=workspace_dir,
            use_bwrap=use_bwrap,
        )
        self._claude_home = claude_home or (Path.home() / ".claude")
        self._cached_models: list[dict[str, str]] | None = None

    def _sandbox_rw_paths(self) -> list[Path]:
        self._claude_home.mkdir(parents=True, exist_ok=True)
        paths = [self._claude_home]
        claude_json = Path.home() / ".claude.json"
        if claude_json.exists():
            paths.append(claude_json)
        return paths

    def _sandbox_ro_paths(self) -> list[str]:
        node = shutil.which("node")
        return _collect_ro_tool_paths(node, Path.home()) if node else []

    def _sandbox_extra_env_keys(self) -> tuple[str, ...]:
        return ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")

    def is_available(self) -> bool:
        return shutil.which("claude") is not None

    def invalidate_model_cache(self) -> None:
        self._cached_models = None

    @staticmethod
    def _supports_effort(model_id: str) -> bool:
        low = model_id.strip().lower()
        if not low:
            return False
        if low in ("sonnet", "opus", "haiku"):
            return True
        if (
            low.startswith("claude-2")
            or low.startswith("claude-3-5")
            or low.startswith("claude-3-opus")
            or low.startswith("claude-3-sonnet")
            or low.startswith("claude-3-haiku")
        ):
            return False
        if low.startswith("claude-3-7"):
            return True
        m = re.search(r"claude-(?:opus|sonnet|haiku)-(\d+)", low)
        if m and int(m.group(1)) >= 4:
            return True
        m2 = re.search(r"claude-(\d+)", low)
        if m2 and int(m2.group(1)) >= 4:
            return True
        return False

    @classmethod
    def _effort_specs(cls, model_id: str) -> list[tuple[str, str]]:
        low = model_id.strip().lower()
        if "haiku" in low:
            return [("low", "Low"), ("medium", "Medium"), ("high", "High")]
        return [("low", "Low"), ("medium", "Medium"), ("high", "High"), ("max", "Max")]

    @classmethod
    def _expand_effort_variants(cls, model_id: str, label: str) -> list[dict[str, str]]:
        if not cls._supports_effort(model_id):
            return [{"id": model_id, "label": label, "base": label, "effort": ""}]
        return [
            {
                "id": f"{model_id}@{key}",
                "label": f"{label} ({eff_label})",
                "base": label,
                "effort": eff_label,
            }
            for key, eff_label in cls._effort_specs(model_id)
        ]

    def get_model(self) -> str:
        raw = self.model.strip()
        if not raw or "@" in raw:
            return raw
        if self._supports_effort(raw):
            return f"{raw}@high"
        return raw

    def set_model(self, model_id: str) -> None:
        raw = model_id.strip()
        if raw and "@" not in raw and self._supports_effort(raw):
            raw = f"{raw}@high"
        self.model = raw

    def _read_claude_settings(self) -> dict[str, Any]:
        for path in (self._claude_home / "settings.json", self._claude_home / "settings.local.json"):
            if path.is_file():
                try:
                    data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
                    if isinstance(data, dict):
                        return data
                except Exception:
                    pass
        return {}

    def _resolve_anthropic_auth(self, settings: dict[str, Any]) -> tuple[str, str, str]:
        env_map = settings.get("env") if isinstance(settings.get("env"), dict) else {}
        api_key = (
            os.environ.get("ANTHROPIC_API_KEY")
            or str(env_map.get("ANTHROPIC_API_KEY") or "")
            or get_provider_api_key("anthropic", include_env=False)
        ).strip()
        auth_token = (os.environ.get("ANTHROPIC_AUTH_TOKEN") or str(env_map.get("ANTHROPIC_AUTH_TOKEN") or "")).strip()
        base_url = (
            os.environ.get("ANTHROPIC_BASE_URL")
            or str(env_map.get("ANTHROPIC_BASE_URL") or "")
            or "https://api.anthropic.com"
        ).strip().rstrip("/")
        return api_key, auth_token, base_url

    def _fetch_anthropic_api_models(self, settings: dict[str, Any]) -> list[dict[str, str]]:
        api_key, auth_token, base_url = self._resolve_anthropic_auth(settings)
        if not api_key and not auth_token:
            return []
        headers = {"anthropic-version": "2023-06-01"}
        if api_key:
            headers["x-api-key"] = api_key
        else:
            headers["Authorization"] = f"Bearer {auth_token}"

        out: list[dict[str, str]] = []
        seen: set[str] = set()
        after_id = ""
        for _page in range(3):
            qs = "limit=100" + (f"&after_id={urllib.parse.quote(after_id)}" if after_id else "")
            url = f"{base_url}/v1/models?{qs}"
            try:
                payload = _http_get_json(url, headers=headers, timeout=12)
            except Exception:
                break
            items = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(items, list):
                break
            for item in items:
                if not isinstance(item, dict):
                    continue
                if str(item.get("lifecycle") or "").lower() == "retired":
                    continue
                mid = str(item.get("id") or "").strip()
                if not mid or mid in seen:
                    continue
                seen.add(mid)
                label = str(item.get("display_name") or mid).strip()
                out.extend(self._expand_effort_variants(mid, label))
            if not payload.get("has_more"):
                break
            after_id = str(payload.get("last_id") or "").strip()
            if not after_id:
                break
        return out

    def _fallback_expanded(self) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for m in self._FALLBACK_MODELS:
            if not m["id"]:
                out.append(dict(m))
            else:
                out.extend(self._expand_effort_variants(m["id"], m["label"]))
        return _enrich_models(out)

    def list_models(self, refresh: bool = False) -> list[dict[str, str]]:
        if self._cached_models is not None and not refresh:
            return list(self._cached_models)

        settings = self._read_claude_settings()
        dynamic = self._fetch_anthropic_api_models(settings)

        cfg_model = str(settings.get("model") or "").strip()
        if cfg_model and not any(m["id"].split("@", 1)[0] == cfg_model for m in dynamic):
            dynamic = self._expand_effort_variants(cfg_model, cfg_model) + dynamic

        if dynamic:
            result = _enrich_models([{"id": "", "label": "Default (Claude)"}, *dynamic])
            self._cached_models = result
            return list(result)

        return list(self._cached_models) if self._cached_models else self._fallback_expanded()

    def submit(
        self,
        text: str,
        attached_window_ids: list[int],
        on_message: EventCallback,
    ) -> None:
        exe = shutil.which("claude")
        if not exe:
            on_message(
                "system",
                f"claude CLI が見つかりません。{self.setup_hint}",
                {"driver": self.name, "status": "error"},
            )
            return

        workspace = self._ensure_workspace()
        prompt = _build_desktop_prompt(text, attached_window_ids)
        mcp_cfg = str(workspace / ".agents" / "mcp_config.json")
        with self._lock:
            resume_sid = self._session_id

        # Disable all built-in host tools (`--tools ""`) and allow ONLY Muta MCP tools (SEC-01).
        # Use `--output-format json` + `--resume <session_id>` instead of blind `-c` (FUNC-09).
        argv = [
            exe,
            "--dangerously-skip-permissions",
            "--tools",
            "",
            "--allowedTools",
            "mcp__muta-desktop__*",
            "--mcp-config",
            mcp_cfg,
            "--output-format",
            "json",
            "-p",
            prompt,
        ]
        if resume_sid:
            argv.extend(["--resume", resume_sid])
        selected = self.get_model()
        if selected:
            if "@" in selected:
                base_model, effort = selected.split("@", 1)
                if base_model:
                    argv.extend(["--model", base_model])
                if effort:
                    argv.extend(["--effort", effort])
            else:
                argv.extend(["--model", selected])
        self._run_subprocess(argv, on_message, timeout_sec=None, json_response=True)


# ---------------------------------------------------------------------------
# Direct API Drivers (shared Muta native tool layer + multimodal vision)
# ---------------------------------------------------------------------------


class _BaseApiDriver(AgentDriver):
    """Shared cancellation, history, and tool-executor plumbing for direct HTTP API drivers."""

    category = "api"

    def __init__(self, tool_executor: Callable[[str, dict[str, Any]], Any] | None = None) -> None:
        super().__init__()
        self._tool_executor = tool_executor
        self._cached_models: list[dict[str, str]] | None = None
        self._active_resp: Any = None
        self._lock = threading.Lock()
        self._cancelled = False
        self._gen = 0

    def set_tool_executor(self, fn: Callable[[str, dict[str, Any]], Any]) -> None:
        self._tool_executor = fn

    def invalidate_model_cache(self) -> None:
        self._cached_models = None

    def _read_timeout_sec(self, default_sec: int = 90) -> int:
        raw_t = os.environ.get("MUTA_AGENT_TIMEOUT_SEC", "").strip()
        val = int(raw_t) if raw_t.isdigit() and int(raw_t) > 0 else default_sec
        return max(val, 30)

    def _max_tool_steps(self, default_steps: int = 50) -> int:
        raw_s = os.environ.get("MUTA_API_MAX_TOOL_STEPS", "").strip()
        if raw_s.isdigit() and int(raw_s) > 0:
            return min(int(raw_s), 200)
        return default_steps

    @staticmethod
    def _step_limit_wrapup_prompt(max_steps: int) -> str:
        return (
            f"You have reached the {max_steps}-step tool-call limit for this turn. "
            "Without calling any tools, concisely summarize what you completed, any important findings, "
            "and what remains (if anything) so the user can ask you to continue."
        )

    @staticmethod
    def _prune_gemini_inline_images(contents: list[dict[str, Any]], keep_recent: int = 4) -> None:
        """Replace older inlineData screenshots in-place so long multi-step loops stay within payload limits."""
        seen = 0
        for msg in reversed(contents):
            parts = msg.get("parts")
            if not isinstance(parts, list):
                continue
            for idx in range(len(parts) - 1, -1, -1):
                p = parts[idx]
                if isinstance(p, dict) and "inlineData" in p:
                    seen += 1
                    if seen > keep_recent:
                        parts[idx] = {"text": "[earlier screenshot omitted to save context]"}

    @staticmethod
    def _prune_anthropic_images(messages: list[dict[str, Any]], keep_recent: int = 4) -> None:
        seen = 0
        for msg in reversed(messages):
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for block in reversed(content):
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                inner = block.get("content")
                if not isinstance(inner, list):
                    continue
                for idx in range(len(inner) - 1, -1, -1):
                    item = inner[idx]
                    if isinstance(item, dict) and item.get("type") == "image":
                        seen += 1
                        if seen > keep_recent:
                            inner[idx] = {"type": "text", "text": "[earlier screenshot omitted to save context]"}

    @staticmethod
    def _prune_openai_images(messages: list[dict[str, Any]], keep_recent: int = 4) -> None:
        seen = 0
        for msg in reversed(messages):
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for idx in range(len(content) - 1, -1, -1):
                item = content[idx]
                if isinstance(item, dict) and item.get("type") == "image_url":
                    seen += 1
                    if seen > keep_recent:
                        content[idx] = {"type": "text", "text": "[earlier screenshot omitted to save context]"}

    def _begin_request(self) -> int:
        with self._lock:
            prev_resp = self._active_resp
            self._gen += 1
            my_gen = self._gen
            self._cancelled = False
        if prev_resp is not None:
            try:
                prev_resp.close()
            except Exception:
                pass
        return my_gen

    def _is_stale_or_cancelled(self, my_gen: int) -> bool:
        with self._lock:
            return self._cancelled or my_gen != self._gen

    def stop(self) -> None:
        with self._lock:
            self._cancelled = True
            self._gen += 1
            resp = self._active_resp
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass


class GeminiApiDriver(_BaseApiDriver):
    """Direct Gemini REST API driver using GEMINI_API_KEY or ~/.config/muta/secrets/gemini_api_key."""

    name = "gemini-api"
    label = "Gemini API"
    setup_hint = "Save your Gemini API key in Settings or set `GEMINI_API_KEY`."

    _FALLBACK_MODELS: list[dict[str, str]] = [
        {"id": "gemini-2.5-flash", "label": "Gemini 2.5 Flash"},
        {"id": "gemini-2.5-pro", "label": "Gemini 2.5 Pro"},
        {"id": "gemini-2.5-flash-lite", "label": "Gemini 2.5 Flash-Lite"},
    ]

    _BUDGET_BY_EFFORT: dict[str, int] = {
        "off": 0,
        "none": 0,
        "minimal": 0,
        "low": 1024,
        "medium": 8192,
        "high": 24576,
    }

    _EXCLUDE_TOKENS = (
        "embedding",
        "aqa",
        "imagen",
        "veo",
        "tts",
        "transcribe",
        "image",
        "banana",
        "audio",
        "live",
        "dialog",
        "robotics",
        "computer-use",
        "deep-research",
        "vision",
        "lyria",
        "chirp",
        "learnlm",
        "gemma",
    )

    def __init__(self, tool_executor: Callable[[str, dict[str, Any]], Any] | None = None) -> None:
        super().__init__(tool_executor=tool_executor)
        self.model = "gemini-2.5-flash@medium"
        self._history: list[dict[str, Any]] = []

    @staticmethod
    def _parse_version(model_id: str) -> tuple[int, int]:
        m = re.search(r"(\d+)(?:\.(\d+))?", model_id.lower())
        return (int(m.group(1)), int(m.group(2) or 0)) if m else (0, 0)

    @classmethod
    def _supports_thinking(cls, model_id: str, item: dict[str, Any] | None = None) -> bool:
        if item is not None and "thinking" in item:
            return bool(item.get("thinking"))
        low = model_id.lower()
        ver = cls._parse_version(low)
        return (
            ver >= (2, 5)
            or "thinking" in low
            or low in ("gemini-flash-latest", "gemini-pro-latest", "gemini-flash-lite-latest")
        )

    @classmethod
    def _thinking_effort_specs(cls, model_id: str) -> list[tuple[str, str]]:
        low = model_id.lower()
        ver = cls._parse_version(low)
        is_pro = "pro" in low
        if ver >= (3, 0):
            if is_pro and ver < (3, 1):
                return [("low", "Low"), ("high", "High")]
            if is_pro:
                return [("low", "Low"), ("medium", "Medium"), ("high", "High")]
            return [("minimal", "Minimal"), ("low", "Low"), ("medium", "Medium"), ("high", "High")]
        if is_pro:
            return [("low", "Low"), ("medium", "Medium"), ("high", "High")]
        return [("off", "Off"), ("low", "Low"), ("medium", "Medium"), ("high", "High")]

    @classmethod
    def _expand_model_variants(
        cls, model_id: str, label: str, *, supports_thinking: bool
    ) -> list[dict[str, str]]:
        if not supports_thinking:
            return [{"id": model_id, "label": label, "base": label, "effort": ""}]
        specs = cls._thinking_effort_specs(model_id)
        return [
            {
                "id": f"{model_id}@{key}",
                "label": f"{label} ({eff_label})",
                "base": label,
                "effort": eff_label,
            }
            for key, eff_label in specs
        ]

    @classmethod
    def _build_thinking_config(cls, base_model_id: str, effort_key: str) -> dict[str, Any] | None:
        eff = effort_key.strip().lower()
        if not eff:
            return None
        low = base_model_id.lower()
        ver = cls._parse_version(low)
        is_pro = "pro" in low
        if ver >= (3, 0):
            if is_pro and ver < (3, 1):
                level = "low" if eff in ("off", "none", "minimal", "low") else "high"
            elif is_pro:
                level = "low" if eff in ("off", "none", "minimal", "low") else ("medium" if eff == "medium" else "high")
            else:
                level = "minimal" if eff in ("off", "none", "minimal") else (eff if eff in ("low", "medium", "high") else "high")
            return {"thinkingLevel": level}
        budget = cls._BUDGET_BY_EFFORT.get(eff, 8192)
        if is_pro and budget == 0:
            budget = 1024
        return {"thinkingBudget": budget}

    def get_model(self) -> str:
        raw = self.model.strip()
        if not raw or "@" in raw:
            return raw
        if self._supports_thinking(raw):
            specs = self._thinking_effort_specs(raw)
            keys = [k for k, _ in specs]
            default_eff = "medium" if "medium" in keys else ("high" if "high" in keys else keys[0])
            return f"{raw}@{default_eff}"
        return raw

    def set_model(self, model_id: str) -> None:
        raw = model_id.strip()
        if raw and "@" not in raw and self._supports_thinking(raw):
            specs = self._thinking_effort_specs(raw)
            keys = [k for k, _ in specs]
            default_eff = "medium" if "medium" in keys else ("high" if "high" in keys else keys[0])
            raw = f"{raw}@{default_eff}"
        self.model = raw

    def _get_api_key(self) -> str:
        return get_provider_api_key("gemini")

    def is_available(self) -> bool:
        return bool(self._get_api_key())

    @classmethod
    def _sort_key_gemini(cls, model_id: str) -> tuple[int, tuple[int, ...], int, str]:
        low = model_id.lower()
        is_gemini = 0 if low.startswith("gemini-") else 1
        ver = cls._parse_version(low)
        is_preview = 1 if ("preview" in low or "exp" in low) else 0
        return (is_gemini, (-ver[0], -ver[1]), is_preview, low)

    def _fetch_gemini_api_models(self, api_key: str) -> list[dict[str, str]]:
        raw_models: list[tuple[str, str, bool]] = []
        seen: set[str] = set()
        page_token = ""
        for _page in range(5):
            qs = "pageSize=200" + (f"&pageToken={urllib.parse.quote(page_token)}" if page_token else "")
            url = f"https://generativelanguage.googleapis.com/v1beta/models?{qs}"
            try:
                payload = _http_get_json(url, headers={"x-goog-api-key": api_key}, timeout=12)
            except Exception:
                break
            items = payload.get("models") if isinstance(payload, dict) else None
            if not isinstance(items, list):
                break
            for item in items:
                if not isinstance(item, dict):
                    continue
                methods = item.get("supportedGenerationMethods") or []
                if "generateContent" not in methods:
                    continue
                raw_name = str(item.get("name") or "").strip()
                mid = raw_name[7:] if raw_name.startswith("models/") else raw_name
                low = mid.lower()
                label = str(item.get("displayName") or mid).strip()
                label_low = label.lower()
                if not mid or mid in seen:
                    continue
                if not low.startswith("gemini-"):
                    continue
                if any(tok in low or tok in label_low for tok in self._EXCLUDE_TOKENS):
                    continue
                seen.add(mid)
                raw_models.append((mid, label, self._supports_thinking(mid, item)))
            page_token = str(payload.get("nextPageToken") or "").strip()
            if not page_token:
                break
        raw_models.sort(key=lambda m: self._sort_key_gemini(m[0]))
        out: list[dict[str, str]] = []
        for mid, label, supports_thinking in raw_models:
            out.extend(self._expand_model_variants(mid, label, supports_thinking=supports_thinking))
        return out

    def _fallback_expanded(self) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for m in self._FALLBACK_MODELS:
            out.extend(
                self._expand_model_variants(
                    m["id"], m["label"], supports_thinking=self._supports_thinking(m["id"])
                )
            )
        return _enrich_models(out)

    def list_models(self, refresh: bool = False) -> list[dict[str, str]]:
        if self._cached_models is not None and not refresh:
            return list(self._cached_models)
        api_key = self._get_api_key()
        if not api_key:
            return self._fallback_expanded()
        fetched = self._fetch_gemini_api_models(api_key)
        if fetched:
            enriched = _enrich_models(fetched)
            self._cached_models = enriched
            return list(enriched)
        return list(self._cached_models) if self._cached_models else self._fallback_expanded()

    def test_connection(self) -> dict[str, Any]:
        api_key = self._get_api_key()
        if not api_key:
            return {"ok": False, "models_count": 0, "message": "API key is not configured."}
        try:
            payload = _http_get_json(
                "https://generativelanguage.googleapis.com/v1beta/models?pageSize=10",
                headers={"x-goog-api-key": api_key},
                timeout=10,
            )
            models = payload.get("models") if isinstance(payload, dict) else []
            fetched = self.list_models(refresh=True)
            return {
                "ok": True,
                "models_count": len(fetched),
                "message": f"Connected ({len(fetched)} models available, page sample={len(models or [])}).",
            }
        except urllib.error.HTTPError as exc:
            return {"ok": False, "models_count": 0, "message": f"HTTP {exc.code}: {exc.reason}"}
        except Exception as exc:
            return {"ok": False, "models_count": 0, "message": str(exc)}

    def reset_session(self) -> None:
        self.stop()
        with self._lock:
            self._history.clear()
            self._session_id = ""
            self._history_messages = []

    def set_session_context(
        self,
        session_id: str = "",
        history_messages: list[dict[str, Any]] | None = None,
    ) -> None:
        super().set_session_context(session_id, history_messages)
        rebuilt: list[dict[str, Any]] = []
        for m in history_messages or []:
            role = m.get("role")
            txt = str(m.get("text") or "").strip()
            if not txt:
                continue
            if role == "user":
                rebuilt.append({"role": "user", "parts": [{"text": txt}]})
            elif role == "assistant":
                rebuilt.append({"role": "model", "parts": [{"text": txt}]})
        with self._lock:
            self._history = rebuilt[-24:]

    @staticmethod
    def _collect_sse_parts(resp: Any, is_cancelled: Callable[[], bool]) -> tuple[list[dict[str, Any]], bool]:
        """Read Gemini `streamGenerateContent?alt=sse` chunks into a merged parts list."""
        parts: list[dict[str, Any]] = []
        for raw_line in resp:
            if is_cancelled():
                return parts, True
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line or not line.startswith("data:"):
                continue
            payload_str = line[5:].strip()
            if not payload_str or payload_str == "[DONE]":
                continue
            try:
                chunk = json.loads(payload_str)
            except Exception:
                continue
            cand = (chunk.get("candidates") or [{}])[0]
            content = cand.get("content") or {}
            for p in content.get("parts") or []:
                if not isinstance(p, dict):
                    continue
                if parts and set(p.keys()) == {"text"} and set(parts[-1].keys()) == {"text"}:
                    parts[-1]["text"] += p["text"]
                else:
                    parts.append(p)
        return parts, False

    @staticmethod
    def _tool_declarations() -> list[dict[str, Any]]:
        return _to_gemini_tool_declarations(MUTA_API_TOOL_SPECS)

    def submit(
        self,
        text: str,
        attached_window_ids: list[int],
        on_message: EventCallback,
    ) -> None:
        api_key = self._get_api_key()
        if not api_key:
            on_message(
                "system",
                f"Gemini API キーが未設定です。{self.setup_hint}",
                {"driver": self.name, "status": "error"},
            )
            return

        selected_id = self.get_model() or "gemini-2.5-flash@medium"
        if "@" in selected_id:
            model_id, effort_key = selected_id.split("@", 1)
        else:
            model_id, effort_key = selected_id, ""
        thinking_cfg = self._build_thinking_config(model_id, effort_key)

        my_gen = self._begin_request()
        on_message(
            "system",
            f"Gemini API ({selected_id}) thinking...",
            {"driver": self.name, "model": selected_id, "status": "running"},
        )

        def _worker() -> None:
            safe_model = urllib.parse.quote(model_id, safe="")
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{safe_model}:streamGenerateContent?alt=sse"
            )
            read_timeout = self._read_timeout_sec(90)
            max_steps = self._max_tool_steps(50)

            with self._lock:
                contents = [*self._history, {"role": "user", "parts": [{"text": text}]}]

            sys_text = _build_api_system_prompt(attached_window_ids)

            def _post_gemini(req_contents: list[dict[str, Any]], *, include_tools: bool) -> tuple[list[dict[str, Any]], bool]:
                self._prune_gemini_inline_images(req_contents)
                payload_body: dict[str, Any] = {
                    "systemInstruction": {"parts": [{"text": sys_text}]},
                    "contents": req_contents,
                }
                if include_tools:
                    payload_body["tools"] = self._tool_declarations()
                if thinking_cfg is not None:
                    payload_body["generationConfig"] = {"thinkingConfig": thinking_cfg}
                body = json.dumps(payload_body).encode("utf-8")
                req = urllib.request.Request(
                    url,
                    data=body,
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "text/event-stream",
                        "x-goog-api-key": api_key,
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=read_timeout) as resp:
                    with self._lock:
                        self._active_resp = resp
                    try:
                        return self._collect_sse_parts(resp, lambda: self._is_stale_or_cancelled(my_gen))
                    finally:
                        with self._lock:
                            if self._active_resp is resp:
                                self._active_resp = None

            def _save_clean_history(reply_text: str) -> None:
                with self._lock:
                    if my_gen == self._gen:
                        self._history = [
                            *self._history,
                            {"role": "user", "parts": [{"text": text}]},
                            {"role": "model", "parts": [{"text": reply_text or "(empty response)"}]},
                        ][-24:]

            try:
                for _step in range(max_steps):
                    if self._is_stale_or_cancelled(my_gen):
                        on_message("system", "Generation stopped.", {"driver": self.name, "status": "stopped"})
                        return
                    parts, was_cancelled = _post_gemini(contents, include_tools=True)

                    if was_cancelled or self._is_stale_or_cancelled(my_gen):
                        on_message("system", "Generation stopped.", {"driver": self.name, "status": "stopped"})
                        return

                    contents.append({"role": "model", "parts": parts})

                    fn_calls = [p["functionCall"] for p in parts if "functionCall" in p]
                    if not fn_calls:
                        reply = "\n".join(
                            p.get("text", "") for p in parts if "text" in p and not p.get("thought")
                        ).strip()
                        _save_clean_history(reply)
                        on_message(
                            "assistant",
                            reply or "(empty response)",
                            {"driver": self.name, "model": selected_id},
                        )
                        return

                    fn_parts: list[dict[str, Any]] = []
                    for call in fn_calls:
                        fname = call.get("name", "")
                        fargs = call.get("args") or {}
                        on_message(
                            "system",
                            f"Gemini API: running {fname}...",
                            {"driver": self.name, "model": selected_id, "status": "running"},
                        )
                        try:
                            res = (
                                self._tool_executor(fname, fargs)
                                if self._tool_executor
                                else {"error": "Tool executor unavailable"}
                            )
                        except Exception as exc:
                            res = {"error": str(exc)}
                        meta_res, img_b64, img_mime = _split_tool_result_image(res)
                        fn_parts.append({
                            "functionResponse": {
                                "name": fname,
                                "response": {"result": meta_res},
                            }
                        })
                        if img_b64:
                            fn_parts.append({
                                "inlineData": {
                                    "mimeType": img_mime,
                                    "data": img_b64,
                                }
                            })
                    contents.append({"role": "user", "parts": fn_parts})
                    on_message(
                        "system",
                        f"Gemini API ({selected_id}) thinking...",
                        {"driver": self.name, "model": selected_id, "status": "running"},
                    )

                # Step limit reached: ask model for one final text-only wrap-up instead of dropping progress
                if not self._is_stale_or_cancelled(my_gen):
                    try:
                        wrap_contents = list(contents)
                        wrap_part = {"text": self._step_limit_wrapup_prompt(max_steps)}
                        if wrap_contents and wrap_contents[-1].get("role") == "user" and isinstance(wrap_contents[-1].get("parts"), list):
                            wrap_contents[-1] = {
                                "role": "user",
                                "parts": [*wrap_contents[-1]["parts"], wrap_part],
                            }
                        else:
                            wrap_contents.append({"role": "user", "parts": [wrap_part]})
                        wrap_parts, was_cancelled = _post_gemini(wrap_contents, include_tools=False)
                        if was_cancelled or self._is_stale_or_cancelled(my_gen):
                            on_message("system", "Generation stopped.", {"driver": self.name, "status": "stopped"})
                            return
                        wrap_reply = "\n".join(
                            p.get("text", "") for p in wrap_parts if "text" in p and not p.get("thought")
                        ).strip()
                        if wrap_reply:
                            _save_clean_history(wrap_reply)
                            on_message(
                                "assistant",
                                f"{wrap_reply}\n\n*(Reached {max_steps}-step tool limit; reply to continue if needed.)*",
                                {"driver": self.name, "model": selected_id, "step_limit_reached": "true"},
                            )
                            return
                    except Exception:
                        pass

                on_message(
                    "system",
                    f"[gemini-api] Reached maximum tool-call steps ({max_steps}).",
                    {"driver": self.name, "status": "error"},
                )
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
                on_message(
                    "system",
                    f"[gemini-api HTTP {exc.code}] {err_body}",
                    {"driver": self.name, "status": "error"},
                )
            except TimeoutError:
                if self._is_stale_or_cancelled(my_gen):
                    on_message("system", "Generation stopped.", {"driver": self.name, "status": "stopped"})
                else:
                    on_message(
                        "system",
                        f"[gemini-api timeout] `{model_id}` did not respond within {read_timeout}s "
                        "(API server may be overloaded; try another model or retry).",
                        {"driver": self.name, "status": "error"},
                    )
            except Exception as exc:
                if self._is_stale_or_cancelled(my_gen):
                    on_message("system", "Generation stopped.", {"driver": self.name, "status": "stopped"})
                else:
                    on_message(
                        "system",
                        f"[gemini-api error] {exc}",
                        {"driver": self.name, "status": "error"},
                    )

        threading.Thread(target=_worker, name="muta-agent-gemini-api", daemon=True).start()


class ClaudeApiDriver(_BaseApiDriver):
    """Direct Anthropic Messages API driver with native Muta tool calling & vision."""

    name = "claude-api"
    label = "Claude API (Anthropic)"
    setup_hint = "Save your Anthropic API key in Settings or set `ANTHROPIC_API_KEY`."

    _FALLBACK_MODELS: list[dict[str, str]] = [
        {"id": "claude-sonnet-4-6", "label": "Claude Sonnet 4.6"},
        {"id": "claude-opus-4-6", "label": "Claude Opus 4.6"},
        {"id": "claude-haiku-4-5", "label": "Claude Haiku 4.5"},
    ]

    _THINKING_BUDGETS: dict[str, int] = {
        "low": 2048,
        "medium": 6144,
        "high": 12288,
        "max": 24576,
    }

    def __init__(
        self,
        tool_executor: Callable[[str, dict[str, Any]], Any] | None = None,
        base_url: str | None = None,
    ) -> None:
        super().__init__(tool_executor=tool_executor)
        self.base_url = (
            base_url or os.environ.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com"
        ).strip().rstrip("/")
        self.model = "claude-sonnet-4-6@high"
        self._history: list[dict[str, Any]] = []

    def get_base_url(self) -> str:
        return self.base_url

    def set_base_url(self, url: str) -> None:
        norm = (url or "https://api.anthropic.com").strip().rstrip("/")
        if norm != self.base_url:
            self.base_url = norm
            self.invalidate_model_cache()

    def _get_api_key(self) -> str:
        return get_provider_api_key("anthropic")

    def is_available(self) -> bool:
        return bool(self._get_api_key())

    def get_model(self) -> str:
        raw = self.model.strip()
        if not raw or "@" in raw:
            return raw
        if ClaudeCliDriver._supports_effort(raw):
            return f"{raw}@high"
        return raw

    def set_model(self, model_id: str) -> None:
        raw = model_id.strip()
        if raw and "@" not in raw and ClaudeCliDriver._supports_effort(raw):
            raw = f"{raw}@high"
        self.model = raw

    def _fallback_expanded(self) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for m in self._FALLBACK_MODELS:
            out.extend(ClaudeCliDriver._expand_effort_variants(m["id"], m["label"]))
        return _enrich_models(out)

    def _fetch_models(self, api_key: str) -> list[dict[str, str]]:
        headers = {
            "anthropic-version": "2023-06-01",
            "x-api-key": api_key,
        }
        out: list[dict[str, str]] = []
        seen: set[str] = set()
        after_id = ""
        for _page in range(3):
            qs = "limit=100" + (f"&after_id={urllib.parse.quote(after_id)}" if after_id else "")
            url = f"{self.base_url}/v1/models?{qs}"
            try:
                payload = _http_get_json(url, headers=headers, timeout=12)
            except Exception:
                break
            items = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(items, list):
                break
            for item in items:
                if not isinstance(item, dict):
                    continue
                if str(item.get("lifecycle") or "").lower() == "retired":
                    continue
                mid = str(item.get("id") or "").strip()
                if not mid or mid in seen:
                    continue
                seen.add(mid)
                label = str(item.get("display_name") or mid).strip()
                out.extend(ClaudeCliDriver._expand_effort_variants(mid, label))
            if not payload.get("has_more"):
                break
            after_id = str(payload.get("last_id") or "").strip()
            if not after_id:
                break
        return out

    def list_models(self, refresh: bool = False) -> list[dict[str, str]]:
        if self._cached_models is not None and not refresh:
            return list(self._cached_models)
        api_key = self._get_api_key()
        if not api_key:
            return self._fallback_expanded()
        fetched = self._fetch_models(api_key)
        if fetched:
            enriched = _enrich_models(fetched)
            self._cached_models = enriched
            return list(enriched)
        return list(self._cached_models) if self._cached_models else self._fallback_expanded()

    def test_connection(self) -> dict[str, Any]:
        api_key = self._get_api_key()
        if not api_key:
            return {"ok": False, "models_count": 0, "message": "Anthropic API key is not configured."}
        try:
            _http_get_json(
                f"{self.base_url}/v1/models?limit=10",
                headers={"anthropic-version": "2023-06-01", "x-api-key": api_key},
                timeout=10,
            )
            models = self.list_models(refresh=True)
            return {
                "ok": True,
                "models_count": len(models),
                "message": f"Connected to {self.base_url} ({len(models)} models).",
            }
        except urllib.error.HTTPError as exc:
            return {"ok": False, "models_count": 0, "message": f"HTTP {exc.code}: {exc.reason}"}
        except Exception as exc:
            return {"ok": False, "models_count": 0, "message": str(exc)}

    def reset_session(self) -> None:
        self.stop()
        with self._lock:
            self._history.clear()
            self._session_id = ""
            self._history_messages = []

    def set_session_context(
        self,
        session_id: str = "",
        history_messages: list[dict[str, Any]] | None = None,
    ) -> None:
        super().set_session_context(session_id, history_messages)
        rebuilt: list[dict[str, Any]] = []
        for m in history_messages or []:
            role = m.get("role")
            txt = str(m.get("text") or "").strip()
            if role in ("user", "assistant") and txt:
                rebuilt.append({"role": role, "content": txt})
        with self._lock:
            self._history = rebuilt[-24:]

    def submit(
        self,
        text: str,
        attached_window_ids: list[int],
        on_message: EventCallback,
    ) -> None:
        api_key = self._get_api_key()
        if not api_key:
            on_message(
                "system",
                f"Anthropic API キーが未設定です。{self.setup_hint}",
                {"driver": self.name, "status": "error"},
            )
            return

        selected_id = self.get_model() or "claude-sonnet-4-6@high"
        if "@" in selected_id:
            model_id, effort_key = selected_id.split("@", 1)
        else:
            model_id, effort_key = selected_id, ""

        my_gen = self._begin_request()
        on_message(
            "system",
            f"Claude API ({selected_id}) thinking...",
            {"driver": self.name, "model": selected_id, "status": "running"},
        )

        def _worker() -> None:
            url = f"{self.base_url}/v1/messages"
            read_timeout = self._read_timeout_sec(90)
            max_steps = self._max_tool_steps(50)
            with self._lock:
                messages: list[dict[str, Any]] = [*self._history, {"role": "user", "content": text}]

            sys_text = _build_api_system_prompt(attached_window_ids)
            tools = _to_anthropic_tools(MUTA_API_TOOL_SPECS)

            def _post_claude(req_messages: list[dict[str, Any]], *, include_tools: bool) -> list[dict[str, Any]]:
                self._prune_anthropic_images(req_messages)
                budget = self._THINKING_BUDGETS.get(effort_key.lower(), 0) if effort_key else 0
                max_tokens = max(8192, budget + 4096) if budget > 0 else 8192
                payload_body: dict[str, Any] = {
                    "model": model_id,
                    "max_tokens": max_tokens,
                    "system": sys_text,
                    "messages": req_messages,
                }
                if include_tools:
                    payload_body["tools"] = tools
                if budget > 0 and ClaudeCliDriver._supports_effort(model_id):
                    payload_body["thinking"] = {"type": "enabled", "budget_tokens": budget}
                req = urllib.request.Request(
                    url,
                    data=json.dumps(payload_body).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "anthropic-version": "2023-06-01",
                        "x-api-key": api_key,
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=read_timeout) as resp:
                    with self._lock:
                        self._active_resp = resp
                    try:
                        raw_body = resp.read().decode("utf-8", errors="replace")
                    finally:
                        with self._lock:
                            if self._active_resp is resp:
                                self._active_resp = None
                data = json.loads(raw_body)
                blocks = data.get("content") or []
                return blocks if isinstance(blocks, list) else []

            try:
                for _step in range(max_steps):
                    if self._is_stale_or_cancelled(my_gen):
                        on_message("system", "Generation stopped.", {"driver": self.name, "status": "stopped"})
                        return

                    content_blocks = _post_claude(messages, include_tools=True)

                    if self._is_stale_or_cancelled(my_gen):
                        on_message("system", "Generation stopped.", {"driver": self.name, "status": "stopped"})
                        return

                    messages.append({"role": "assistant", "content": content_blocks})

                    tool_uses = [b for b in content_blocks if isinstance(b, dict) and b.get("type") == "tool_use"]
                    if not tool_uses:
                        reply = "\n".join(
                            str(b.get("text") or "")
                            for b in content_blocks
                            if isinstance(b, dict) and b.get("type") == "text"
                        ).strip()
                        with self._lock:
                            if my_gen == self._gen:
                                self._history = [
                                    *self._history,
                                    {"role": "user", "content": text},
                                    {"role": "assistant", "content": reply or "(empty response)"},
                                ][-24:]
                        on_message(
                            "assistant",
                            reply or "(empty response)",
                            {"driver": self.name, "model": selected_id},
                        )
                        return

                    tool_results: list[dict[str, Any]] = []
                    for tu in tool_uses:
                        tu_id = str(tu.get("id") or "")
                        fname = str(tu.get("name") or "")
                        fargs = tu.get("input") if isinstance(tu.get("input"), dict) else {}
                        on_message(
                            "system",
                            f"Claude API: running {fname}...",
                            {"driver": self.name, "model": selected_id, "status": "running"},
                        )
                        try:
                            res = (
                                self._tool_executor(fname, fargs)
                                if self._tool_executor
                                else {"error": "Tool executor unavailable"}
                            )
                        except Exception as exc:
                            res = {"error": str(exc)}
                        meta_res, img_b64, img_mime = _split_tool_result_image(res)
                        if img_b64:
                            result_content: Any = [
                                {"type": "text", "text": json.dumps(meta_res, ensure_ascii=False)},
                                {
                                    "type": "image",
                                    "source": {
                                        "type": "base64",
                                        "media_type": img_mime,
                                        "data": img_b64,
                                    },
                                },
                            ]
                        else:
                            result_content = json.dumps(meta_res, ensure_ascii=False)
                        tool_results.append({
                            "type": "tool_result",
                            "tool_use_id": tu_id,
                            "content": result_content,
                        })

                    messages.append({"role": "user", "content": tool_results})
                    on_message(
                        "system",
                        f"Claude API ({selected_id}) thinking...",
                        {"driver": self.name, "model": selected_id, "status": "running"},
                    )

                if not self._is_stale_or_cancelled(my_gen):
                    try:
                        # Append wrap-up instruction to the final user tool_result turn (Anthropic disallows two consecutive user messages)
                        wrap_messages = list(messages)
                        if wrap_messages and wrap_messages[-1].get("role") == "user" and isinstance(wrap_messages[-1].get("content"), list):
                            wrap_messages[-1] = {
                                "role": "user",
                                "content": [
                                    *wrap_messages[-1]["content"],
                                    {"type": "text", "text": self._step_limit_wrapup_prompt(max_steps)},
                                ],
                            }
                        else:
                            wrap_messages.append({"role": "user", "content": self._step_limit_wrapup_prompt(max_steps)})
                        wrap_blocks = _post_claude(wrap_messages, include_tools=False)
                        if self._is_stale_or_cancelled(my_gen):
                            on_message("system", "Generation stopped.", {"driver": self.name, "status": "stopped"})
                            return
                        wrap_reply = "\n".join(
                            str(b.get("text") or "")
                            for b in wrap_blocks
                            if isinstance(b, dict) and b.get("type") == "text"
                        ).strip()
                        if wrap_reply:
                            with self._lock:
                                if my_gen == self._gen:
                                    self._history = [
                                        *self._history,
                                        {"role": "user", "content": text},
                                        {"role": "assistant", "content": wrap_reply},
                                    ][-24:]
                            on_message(
                                "assistant",
                                f"{wrap_reply}\n\n*(Reached {max_steps}-step tool limit; reply to continue if needed.)*",
                                {"driver": self.name, "model": selected_id, "step_limit_reached": "true"},
                            )
                            return
                    except Exception:
                        pass

                on_message(
                    "system",
                    f"[claude-api] Reached maximum tool-call steps ({max_steps}).",
                    {"driver": self.name, "status": "error"},
                )
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
                on_message(
                    "system",
                    f"[claude-api HTTP {exc.code}] {err_body}",
                    {"driver": self.name, "status": "error"},
                )
            except TimeoutError:
                if self._is_stale_or_cancelled(my_gen):
                    on_message("system", "Generation stopped.", {"driver": self.name, "status": "stopped"})
                else:
                    on_message(
                        "system",
                        f"[claude-api timeout] `{model_id}` did not respond within {read_timeout}s.",
                        {"driver": self.name, "status": "error"},
                    )
            except Exception as exc:
                if self._is_stale_or_cancelled(my_gen):
                    on_message("system", "Generation stopped.", {"driver": self.name, "status": "stopped"})
                else:
                    on_message(
                        "system",
                        f"[claude-api error] {exc}",
                        {"driver": self.name, "status": "error"},
                    )

        threading.Thread(target=_worker, name="muta-agent-claude-api", daemon=True).start()


class OpenAiCompatApiDriver(_BaseApiDriver):
    """OpenAI-compatible / Local LLM driver (llama-server, Ollama, LM Studio, OpenAI, Custom)."""

    name = "openai-compat"
    label = "OpenAI-Compatible / Local LLM"
    setup_hint = (
        "Configure Base URL (e.g. `http://127.0.0.1:8080/v1` for llama-server, "
        "`http://127.0.0.1:11434/v1` for Ollama, or `https://api.openai.com/v1`) in Settings. "
        "API key is optional for local servers."
    )

    def __init__(
        self,
        tool_executor: Callable[[str, dict[str, Any]], Any] | None = None,
        base_url: str | None = None,
    ) -> None:
        super().__init__(tool_executor=tool_executor)
        self.base_url = (
            base_url or os.environ.get("MUTA_OPENAI_BASE_URL") or "http://127.0.0.1:8080/v1"
        ).strip().rstrip("/")
        self.model = ""
        self._history: list[dict[str, Any]] = []

    def get_base_url(self) -> str:
        return self.base_url

    def set_base_url(self, url: str) -> None:
        norm = (url or "http://127.0.0.1:8080/v1").strip().rstrip("/")
        if norm != self.base_url:
            self.base_url = norm
            self.invalidate_model_cache()

    def _get_api_key(self) -> str:
        # Never leak an unrelated shell OPENAI_API_KEY to localhost servers; only use
        # OPENAI_API_KEY fallback for non-local hosts (e.g. https://api.openai.com/v1).
        return get_provider_api_key(
            "openai_compat",
            include_env=True,
            allow_openai_env=not _is_local_url(self.base_url),
        )

    def _auth_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        key = self._get_api_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def is_available(self) -> bool:
        return bool(self.base_url.strip())

    def _fetch_models(self) -> list[dict[str, str]]:
        if not self.base_url:
            return []
        url = f"{self.base_url}/models"
        payload = _http_get_json(url, headers=self._auth_headers(), timeout=8)
        items = None
        if isinstance(payload, dict):
            if isinstance(payload.get("data"), list):
                items = payload["data"]
            elif isinstance(payload.get("models"), list):
                items = payload["models"]
        elif isinstance(payload, list):
            items = payload
        if not isinstance(items, list):
            return []

        out: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in items:
            if isinstance(item, str):
                mid = item.strip()
                label = mid
            elif isinstance(item, dict):
                mid = str(item.get("id") or item.get("model") or item.get("name") or "").strip()
                label = str(item.get("display_name") or item.get("name") or mid).strip()
            else:
                continue
            if not mid or mid in seen:
                continue
            seen.add(mid)
            out.append({"id": mid, "label": label})
        return _enrich_models(out)

    def list_models(self, refresh: bool = False) -> list[dict[str, str]]:
        fetched: list[dict[str, str]] = []
        if self._cached_models is not None and not refresh:
            fetched = list(self._cached_models)
        else:
            try:
                fetched = self._fetch_models()
                if fetched:
                    self._cached_models = fetched
            except Exception:
                fetched = list(self._cached_models or [])

        result: list[dict[str, str]] = []
        seen: set[str] = set()
        # Preserve manually entered model name at the top when not returned by /models
        if self.model and not any(m["id"] == self.model for m in fetched):
            result.append({"id": self.model, "label": self.model, "base": self.model, "effort": ""})
            seen.add(self.model)
        for m in fetched:
            if m["id"] not in seen:
                seen.add(m["id"])
                result.append(dict(m))
        if not result:
            result.append({"id": "", "label": "Server Default", "base": "Server Default", "effort": ""})
        return result

    def test_connection(self) -> dict[str, Any]:
        if not self.base_url:
            return {"ok": False, "models_count": 0, "message": "Base URL is empty."}
        try:
            models = self._fetch_models()
            self._cached_models = models
            return {
                "ok": True,
                "models_count": len(models),
                "models": [m["id"] for m in models[:20]],
                "message": f"Connected to {self.base_url} ({len(models)} models).",
            }
        except urllib.error.HTTPError as exc:
            return {"ok": False, "models_count": 0, "message": f"HTTP {exc.code}: {exc.reason}"}
        except Exception as exc:
            return {"ok": False, "models_count": 0, "message": str(exc)}

    def reset_session(self) -> None:
        self.stop()
        with self._lock:
            self._history.clear()
            self._session_id = ""
            self._history_messages = []

    def set_session_context(
        self,
        session_id: str = "",
        history_messages: list[dict[str, Any]] | None = None,
    ) -> None:
        super().set_session_context(session_id, history_messages)
        rebuilt: list[dict[str, Any]] = []
        for m in history_messages or []:
            role = m.get("role")
            txt = str(m.get("text") or "").strip()
            if role in ("user", "assistant") and txt:
                rebuilt.append({"role": role, "content": txt})
        with self._lock:
            self._history = rebuilt[-24:]

    def submit(
        self,
        text: str,
        attached_window_ids: list[int],
        on_message: EventCallback,
    ) -> None:
        if not self.base_url:
            on_message(
                "system",
                f"Base URL が未設定です。{self.setup_hint}",
                {"driver": self.name, "status": "error"},
            )
            return

        model_id = self.get_model()
        if not model_id:
            avail = self.list_models(refresh=False)
            model_id = next((m["id"] for m in avail if m.get("id")), "default")

        my_gen = self._begin_request()
        on_message(
            "system",
            f"OpenAI-Compat ({model_id}) thinking...",
            {"driver": self.name, "model": model_id, "status": "running"},
        )

        def _worker() -> None:
            url = f"{self.base_url}/chat/completions"
            read_timeout = self._read_timeout_sec(120)
            max_steps = self._max_tool_steps(50)
            sys_text = _build_api_system_prompt(attached_window_ids)
            with self._lock:
                messages: list[dict[str, Any]] = [
                    {"role": "system", "content": sys_text},
                    *self._history,
                    {"role": "user", "content": text},
                ]
            tools = _to_openai_tools(MUTA_API_TOOL_SPECS)

            def _post_openai(req_messages: list[dict[str, Any]], *, include_tools: bool) -> dict[str, Any]:
                self._prune_openai_images(req_messages)
                payload_body: dict[str, Any] = {
                    "model": model_id,
                    "messages": req_messages,
                }
                if include_tools:
                    payload_body["tools"] = tools
                    payload_body["tool_choice"] = "auto"
                headers = {"Content-Type": "application/json", **self._auth_headers()}
                req = urllib.request.Request(
                    url,
                    data=json.dumps(payload_body).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=read_timeout) as resp:
                    with self._lock:
                        self._active_resp = resp
                    try:
                        raw_body = resp.read().decode("utf-8", errors="replace")
                    finally:
                        with self._lock:
                            if self._active_resp is resp:
                                self._active_resp = None
                data = json.loads(raw_body)
                choices = data.get("choices") or []
                msg = choices[0].get("message") if choices and isinstance(choices[0], dict) else {}
                return msg if isinstance(msg, dict) else {}

            def _extract_oai_text(msg_obj: dict[str, Any]) -> str:
                raw_content = msg_obj.get("content")
                if isinstance(raw_content, list):
                    return "\n".join(
                        str(c.get("text") or "")
                        for c in raw_content
                        if isinstance(c, dict) and c.get("type") == "text"
                    ).strip()
                return str(raw_content or "").strip()

            try:
                for _step in range(max_steps):
                    if self._is_stale_or_cancelled(my_gen):
                        on_message("system", "Generation stopped.", {"driver": self.name, "status": "stopped"})
                        return

                    msg = _post_openai(messages, include_tools=True)

                    if self._is_stale_or_cancelled(my_gen):
                        on_message("system", "Generation stopped.", {"driver": self.name, "status": "stopped"})
                        return

                    messages.append(msg)

                    tool_calls = msg.get("tool_calls") or []
                    if not tool_calls:
                        reply = _extract_oai_text(msg)
                        with self._lock:
                            if my_gen == self._gen:
                                self._history = [
                                    *self._history,
                                    {"role": "user", "content": text},
                                    {"role": "assistant", "content": reply or "(empty response)"},
                                ][-24:]
                        on_message(
                            "assistant",
                            reply or "(empty response)",
                            {"driver": self.name, "model": model_id},
                        )
                        return

                    vision_parts: list[dict[str, Any]] = []
                    for tc in tool_calls:
                        tc_id = str(tc.get("id") or "")
                        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                        fname = str(fn.get("name") or "")
                        raw_args = fn.get("arguments")
                        if isinstance(raw_args, dict):
                            fargs = raw_args
                        elif isinstance(raw_args, str) and raw_args.strip():
                            try:
                                fargs = json.loads(raw_args)
                            except Exception:
                                fargs = {}
                        else:
                            fargs = {}
                        on_message(
                            "system",
                            f"OpenAI-Compat: running {fname}...",
                            {"driver": self.name, "model": model_id, "status": "running"},
                        )
                        try:
                            res = (
                                self._tool_executor(fname, fargs)
                                if self._tool_executor
                                else {"error": "Tool executor unavailable"}
                            )
                        except Exception as exc:
                            res = {"error": str(exc)}
                        meta_res, img_b64, img_mime = _split_tool_result_image(res)
                        messages.append({
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "content": json.dumps(meta_res, ensure_ascii=False),
                        })
                        if img_b64:
                            vision_parts.append({
                                "type": "image_url",
                                "image_url": {"url": f"data:{img_mime};base64,{img_b64}"},
                            })

                    if vision_parts:
                        messages.append({
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "Attached screenshot(s) from the previous tool call:"},
                                *vision_parts,
                            ],
                        })

                    on_message(
                        "system",
                        f"OpenAI-Compat ({model_id}) thinking...",
                        {"driver": self.name, "model": model_id, "status": "running"},
                    )

                if not self._is_stale_or_cancelled(my_gen):
                    try:
                        wrap_messages = [
                            *messages,
                            {"role": "user", "content": self._step_limit_wrapup_prompt(max_steps)},
                        ]
                        wrap_msg = _post_openai(wrap_messages, include_tools=False)
                        if self._is_stale_or_cancelled(my_gen):
                            on_message("system", "Generation stopped.", {"driver": self.name, "status": "stopped"})
                            return
                        wrap_reply = _extract_oai_text(wrap_msg)
                        if wrap_reply:
                            with self._lock:
                                if my_gen == self._gen:
                                    self._history = [
                                        *self._history,
                                        {"role": "user", "content": text},
                                        {"role": "assistant", "content": wrap_reply},
                                    ][-24:]
                            on_message(
                                "assistant",
                                f"{wrap_reply}\n\n*(Reached {max_steps}-step tool limit; reply to continue if needed.)*",
                                {"driver": self.name, "model": model_id, "step_limit_reached": "true"},
                            )
                            return
                    except Exception:
                        pass

                on_message(
                    "system",
                    f"[openai-compat] Reached maximum tool-call steps ({max_steps}).",
                    {"driver": self.name, "status": "error"},
                )
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
                on_message(
                    "system",
                    f"[openai-compat HTTP {exc.code}] {err_body}",
                    {"driver": self.name, "status": "error"},
                )
            except TimeoutError:
                if self._is_stale_or_cancelled(my_gen):
                    on_message("system", "Generation stopped.", {"driver": self.name, "status": "stopped"})
                else:
                    on_message(
                        "system",
                        f"[openai-compat timeout] `{model_id}` did not respond within {read_timeout}s.",
                        {"driver": self.name, "status": "error"},
                    )
            except Exception as exc:
                if self._is_stale_or_cancelled(my_gen):
                    on_message("system", "Generation stopped.", {"driver": self.name, "status": "stopped"})
                else:
                    on_message(
                        "system",
                        f"[openai-compat error] {exc}",
                        {"driver": self.name, "status": "error"},
                    )

        threading.Thread(target=_worker, name="muta-agent-openai-compat", daemon=True).start()


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


class AgentDriverRegistry:
    """Selects and manages active AgentDriver backend."""

    _DRIVER_ORDER: tuple[str, ...] = (
        "agy",
        "codex",
        "claude",
        "gemini-api",
        "claude-api",
        "openai-compat",
        "mock",
    )

    def __init__(self, *, use_bwrap: bool = True) -> None:
        self._dbus_proxy = AgentDbusProxy()
        agy = AgyCliDriver(dbus_proxy=self._dbus_proxy, use_bwrap=use_bwrap)
        self._drivers: dict[str, AgentDriver] = {
            "agy": agy,
            "codex": CodexCliDriver(dbus_proxy=self._dbus_proxy, use_bwrap=use_bwrap),
            "claude": ClaudeCliDriver(dbus_proxy=self._dbus_proxy, use_bwrap=use_bwrap),
            "gemini-api": GeminiApiDriver(),
            "claude-api": ClaudeApiDriver(),
            "openai-compat": OpenAiCompatApiDriver(),
            "mock": MockAgentDriver(),
        }
        # Auto-select agy when installed, else first available configured CLI/API, else mock
        if agy.is_available():
            self._active = "agy"
        else:
            self._active = next(
                (k for k in ("codex", "claude", "gemini-api", "claude-api") if self._drivers[k].is_available()),
                "mock",
            )

    def register(self, name: str, driver: AgentDriver) -> None:
        self._drivers[name] = driver

    def list_drivers(self) -> list[str]:
        ordered = [k for k in self._DRIVER_ORDER if k in self._drivers]
        for k in self._drivers:
            if k not in ordered:
                ordered.append(k)
        return ordered

    def driver_metadata(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for k in self.list_drivers():
            d = self._drivers.get(k)
            if d is None:
                continue
            entry: dict[str, Any] = {
                "name": d.name,
                "label": d.label,
                "category": getattr(d, "category", "cli"),
                "available": d.is_available(),
                "hint": d.setup_hint,
                "model": d.get_model(),
            }
            if hasattr(d, "get_base_url"):
                entry["base_url"] = d.get_base_url()
            out.append(entry)
        return out

    @property
    def active_name(self) -> str:
        return self._active

    def set_active(self, name: str) -> None:
        if name not in self._drivers:
            raise ValueError(f"Unknown agent driver: {name}")
        self._drivers[self._active].stop()
        self._active = name

    def active(self) -> AgentDriver:
        return self._drivers[self._active]

    def get(self, name: str) -> AgentDriver | None:
        return self._drivers.get(name)

    def invalidate_model_cache(self, driver_name: str | None = None) -> None:
        if driver_name is not None:
            drv = self._drivers.get(driver_name)
            if drv is not None:
                drv.invalidate_model_cache()
            return
        for drv in self._drivers.values():
            drv.invalidate_model_cache()

    def shutdown(self) -> None:
        for drv in self._drivers.values():
            try:
                drv.stop()
            except Exception:
                pass
        self._dbus_proxy.stop()
