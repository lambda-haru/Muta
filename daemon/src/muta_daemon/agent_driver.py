"""Pluggable AgentDriver interface for driving external AI agents from sidebar chat.

Supports:
- `agy`: Google Antigravity CLI (`~/.local/bin/agy`) with dynamic `agy models` & MCP
- `codex`: OpenAI Codex CLI (`codex exec`) with inline `muta-desktop` MCP config
- `claude`: Claude Code CLI (`claude -p`) with `.agents/mcp_config.json`
- `gemini-cli`: Google Gemini CLI (`gemini -p`)
- `gemini-api`: Direct Gemini REST API (`GEMINI_API_KEY`) with native Muta tool calling
- `mock`: Offline deterministic echo driver for testing without credentials
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from collections.abc import Callable
from pathlib import Path
from typing import Any


EventCallback = Callable[[str, str, dict[str, Any]], None]

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")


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
    """Strip devkit-only LD_PRELOAD/GSettings vars while preserving DBUS_SESSION_BUS_ADDRESS."""
    env = os.environ.copy()
    for var in ("LD_PRELOAD", "LD_LIBRARY_PATH", "GI_TYPELIB_PATH", "GSETTINGS_BACKEND"):
        env.pop(var, None)
    if env.get("XDG_CONFIG_HOME", "").startswith("/tmp/muta-devkit"):
        env["XDG_CONFIG_HOME"] = str(Path.home() / ".config")
    return env


def _build_desktop_prompt(text: str, attached_window_ids: list[int]) -> str:
    system_hint = (
        "You are controlling the Muta AI Desktop via the `muta-desktop` MCP server. "
        "Start with `desktop_list_windows` to inspect AI-visible windows (id, title, owner, geometry). "
        "For GUI observation use `desktop_get_a11y_tree(window_id)` and/or `desktop_capture_window(window_id, overlay_som=True)`. "
        "For GUI input on OWNER_AI or OWNER_SHARED windows use `desktop_click_ref`, `desktop_pointer_action`, "
        "`desktop_type_text`, and `desktop_key_event`. Use `console_exec` for sandboxed shell commands."
    )
    ctx_line = (
        f"Currently visible/AI-managed window IDs: {attached_window_ids}"
        if attached_window_ids
        else "No windows are currently handed to AI (call `desktop_list_windows` or `console_exec` as needed)."
    )
    return f"{system_hint}\n{ctx_line}\n\nUser request:\n{text}"


class AgentDriver(ABC):
    """Abstract driver invoked when the user submits a chat message in the sidebar."""

    name: str = "base"
    label: str = "Base"
    setup_hint: str = ""

    def __init__(self) -> None:
        self.model: str = ""

    def is_available(self) -> bool:
        return True

    def get_model(self) -> str:
        return self.model

    def set_model(self, model_id: str) -> None:
        self.model = model_id.strip()

    def list_models(self, refresh: bool = False) -> list[dict[str, str]]:
        return [{"id": "", "label": "Default"}]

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

    def list_models(self, refresh: bool = False) -> list[dict[str, str]]:
        return [{"id": "mock-echo", "label": "Mock Echo"}]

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


class _SubprocessCliDriver(AgentDriver):
    """Base helper for subprocess-based agent CLIs."""

    def __init__(self, project_dir: str | None = None) -> None:
        super().__init__()
        self.project_dir = project_dir or _default_project_root()
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()
        self._has_turn = False
        self._cancelled = False

    def reset_session(self) -> None:
        self.stop()
        with self._lock:
            self._has_turn = False

    def stop(self) -> None:
        with self._lock:
            self._cancelled = True
            if self._proc and self._proc.poll() is None:
                self._proc.terminate()

    def _run_subprocess(
        self,
        argv: list[str],
        on_message: EventCallback,
        *,
        timeout_sec: int = 135,
    ) -> None:
        with self._lock:
            self._cancelled = False

        env = _clean_agent_env()
        on_message(
            "system",
            f"{self.label} thinking...",
            {"driver": self.name, "model": self.model or "auto", "status": "running"},
        )

        def _worker() -> None:
            try:
                proc = subprocess.Popen(
                    argv,
                    cwd=self.project_dir,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                with self._lock:
                    self._proc = proc
                stdout, stderr = proc.communicate(timeout=timeout_sec)
                with self._lock:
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
                if stdout.strip():
                    on_message(
                        "assistant",
                        stdout.strip(),
                        {
                            "driver": self.name,
                            "model": self.model or "auto",
                            "exit_code": str(proc.returncode),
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
                self.stop()
                on_message(
                    "system",
                    f"[{self.name} timeout] Response timed out after {timeout_sec}s",
                    {"driver": self.name, "status": "error"},
                )
            except Exception as exc:
                on_message(
                    "system",
                    f"{self.name} execution failed: {exc}",
                    {"driver": self.name, "status": "error"},
                )
            finally:
                with self._lock:
                    self._proc = None

        threading.Thread(target=_worker, name=f"muta-agent-{self.name}", daemon=True).start()


class AgyCliDriver(_SubprocessCliDriver):
    """Drives Google Antigravity CLI (`agy`) in headless mode with Muta MCP server."""

    name = "agy"
    label = "Antigravity (agy)"
    setup_hint = "Install via `curl -fsSL https://antigravity.google/cli/install.sh | bash` and run `agy login`."

    _FALLBACK_MODELS: list[dict[str, str]] = [
        {"id": "", "label": "Auto (Default)"},
        {"id": "gemini-4-neon-high", "label": "Gemini Neon (High)"},
        {"id": "gemini-4-neon-medium", "label": "Gemini Neon (Medium)"},
        {"id": "gemini-helium-high", "label": "Gemini Helium (High)"},
        {"id": "gemini-helium-medium", "label": "Gemini Helium (Medium)"},
        {"id": "gemini-4-carbon-high", "label": "Gemini Carbon (High)"},
        {"id": "claude-sonnet-5-5-medium", "label": "Claude Sonnet 5.5 (Medium)"},
        {"id": "claude-opus-5-5-high", "label": "Claude Opus 5.5 (High)"},
    ]

    def __init__(
        self,
        binary: str | None = None,
        project_dir: str | None = None,
        mode: str = "auto",
        model: str | None = None,
    ) -> None:
        super().__init__(project_dir=project_dir)
        self.binary = binary or os.environ.get("MUTA_AGY_BIN", "agy")
        self.mode = mode
        self.model = model or os.environ.get("MUTA_AGY_MODEL", "")
        self._cached_models: list[dict[str, str]] | None = None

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
        """Parse `agy models` stdout into [{id, label}, ...] with Auto prepended."""
        models: list[dict[str, str]] = [{"id": "", "label": "Auto (Default)"}]
        seen = {""}
        for line in raw.splitlines():
            # Strip spinner carriage returns and ANSI sequences
            clean = _ANSI_RE.sub("", line.split("\r")[-1]).strip()
            if not clean or clean.startswith("Fetching "):
                continue
            m = re.match(r"^([a-zA-Z0-9._-]+)\s{2,}(.+)$", clean)
            if m:
                mid, label = m.group(1).strip(), m.group(2).strip()
                if mid not in seen:
                    seen.add(mid)
                    models.append({"id": mid, "label": label})
        return models

    def list_models(self, refresh: bool = False) -> list[dict[str, str]]:
        if self._cached_models is not None and not refresh:
            return list(self._cached_models)
        exe = self._resolve_binary()
        if not exe:
            return list(self._FALLBACK_MODELS)
        try:
            proc = subprocess.run(
                [exe, "models"],
                cwd=self.project_dir,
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
            continue_flag = self._has_turn

        argv = [
            exe,
            "--no-server",
            "--dangerously-skip-permissions",
            "--mode",
            self.mode,
            "--print-timeout",
            "120s",
            "-p",
            prompt,
        ]
        if continue_flag:
            argv.append("-c")
        if self.model:
            argv.extend(["--model", self.model])

        self._run_subprocess(argv, on_message, timeout_sec=135)


class CodexCliDriver(_SubprocessCliDriver):
    """Drives OpenAI Codex CLI (`codex exec`) with inline Muta MCP server config."""

    name = "codex"
    label = "Codex CLI"
    setup_hint = "Install via `npm i -g @openai/codex` and sign in (`codex login`)."

    _MODELS: list[dict[str, str]] = [
        {"id": "", "label": "Default (Codex)"},
        {"id": "gpt-5.3-codex", "label": "GPT-5.3 Codex"},
        {"id": "gpt-5-codex", "label": "GPT-5 Codex"},
        {"id": "o3", "label": "o3"},
        {"id": "o4-mini", "label": "o4-mini"},
    ]

    def is_available(self) -> bool:
        return shutil.which("codex") is not None

    def list_models(self, refresh: bool = False) -> list[dict[str, str]]:
        return list(self._MODELS)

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

        prompt = _build_desktop_prompt(text, attached_window_ids)
        mcp_bin = _mcp_server_binary()
        argv = [
            exe,
            "exec",
            "--full-auto",
            "-c",
            f'mcp_servers.muta-desktop.command="{mcp_bin}"',
        ]
        if self.model:
            argv.extend(["-m", self.model])
        argv.append(prompt)
        self._run_subprocess(argv, on_message, timeout_sec=180)


class ClaudeCliDriver(_SubprocessCliDriver):
    """Drives Claude Code CLI (`claude -p`) with Muta MCP config."""

    name = "claude"
    label = "Claude Code"
    setup_hint = "Install Claude Code CLI (`claude`) and sign in."

    _MODELS: list[dict[str, str]] = [
        {"id": "", "label": "Default (Claude)"},
        {"id": "sonnet", "label": "Claude Sonnet"},
        {"id": "opus", "label": "Claude Opus"},
        {"id": "haiku", "label": "Claude Haiku"},
    ]

    def is_available(self) -> bool:
        return shutil.which("claude") is not None

    def list_models(self, refresh: bool = False) -> list[dict[str, str]]:
        return list(self._MODELS)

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

        prompt = _build_desktop_prompt(text, attached_window_ids)
        mcp_cfg = str(Path(self.project_dir) / ".agents" / "mcp_config.json")
        with self._lock:
            continue_flag = self._has_turn

        argv = [
            exe,
            "--dangerously-skip-permissions",
            "--mcp-config",
            mcp_cfg,
            "-p",
            prompt,
        ]
        if continue_flag:
            argv.append("-c")
        if self.model:
            argv.extend(["--model", self.model])
        self._run_subprocess(argv, on_message, timeout_sec=180)


class GeminiCliDriver(_SubprocessCliDriver):
    """Drives Google Gemini CLI (`gemini -p`)."""

    name = "gemini-cli"
    label = "Gemini CLI"
    setup_hint = "Install via `npm i -g @google/gemini-cli` and register `muta-mcp` in ~/.gemini/settings.json."

    _MODELS: list[dict[str, str]] = [
        {"id": "", "label": "Default (Gemini CLI)"},
        {"id": "gemini-2.5-pro", "label": "Gemini 2.5 Pro"},
        {"id": "gemini-2.5-flash", "label": "Gemini 2.5 Flash"},
    ]

    def is_available(self) -> bool:
        return shutil.which("gemini") is not None

    def list_models(self, refresh: bool = False) -> list[dict[str, str]]:
        return list(self._MODELS)

    def submit(
        self,
        text: str,
        attached_window_ids: list[int],
        on_message: EventCallback,
    ) -> None:
        exe = shutil.which("gemini")
        if not exe:
            on_message(
                "system",
                f"gemini CLI が見つかりません。{self.setup_hint}",
                {"driver": self.name, "status": "error"},
            )
            return

        prompt = _build_desktop_prompt(text, attached_window_ids)
        argv = [exe, "--yolo", "-p", prompt]
        if self.model:
            argv.extend(["-m", self.model])
        self._run_subprocess(argv, on_message, timeout_sec=180)


class GeminiApiDriver(AgentDriver):
    """Direct Gemini REST API driver using GEMINI_API_KEY (or ~/.config/muta/gemini_api_key).

    Executes native multi-turn function calling directly against Muta's Session D-Bus
    (Compositor + Daemon), so it works with zero external CLI dependencies.
    """

    name = "gemini-api"
    label = "Gemini API"
    setup_hint = "Set `GEMINI_API_KEY` env var or save your key in `~/.config/muta/gemini_api_key`."

    _MODELS: list[dict[str, str]] = [
        {"id": "gemini-2.5-flash", "label": "Gemini 2.5 Flash"},
        {"id": "gemini-2.5-pro", "label": "Gemini 2.5 Pro"},
        {"id": "gemini-2.5-flash-lite", "label": "Gemini 2.5 Flash-Lite"},
    ]

    def __init__(self, tool_executor: Callable[[str, dict[str, Any]], Any] | None = None) -> None:
        super().__init__()
        self.model = "gemini-2.5-flash"
        self._tool_executor = tool_executor
        self._history: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._cancelled = False

    def set_tool_executor(self, fn: Callable[[str, dict[str, Any]], Any]) -> None:
        self._tool_executor = fn

    def _get_api_key(self) -> str:
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        if key:
            return key
        key_file = Path.home() / ".config" / "muta" / "gemini_api_key"
        if key_file.is_file():
            return key_file.read_text(encoding="utf-8").strip()
        return ""

    def is_available(self) -> bool:
        return bool(self._get_api_key())

    def list_models(self, refresh: bool = False) -> list[dict[str, str]]:
        return list(self._MODELS)

    def reset_session(self) -> None:
        with self._lock:
            self._history.clear()

    def stop(self) -> None:
        with self._lock:
            self._cancelled = True

    @staticmethod
    def _tool_declarations() -> list[dict[str, Any]]:
        return [
            {
                "functionDeclarations": [
                    {
                        "name": "desktop_list_windows",
                        "description": "List all desktop windows visible to AI (id, title, app_id, owner, geometry).",
                        "parameters": {"type": "OBJECT", "properties": {}},
                    },
                    {
                        "name": "desktop_get_a11y_tree",
                        "description": "Get compact AT-SPI2 accessibility tree with ref IDs for window_id.",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {"window_id": {"type": "INTEGER"}},
                            "required": ["window_id"],
                        },
                    },
                    {
                        "name": "desktop_click_ref",
                        "description": "Click an A11y element by ref ID from snapshot_id.",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "window_id": {"type": "INTEGER"},
                                "snapshot_id": {"type": "STRING"},
                                "ref": {"type": "STRING"},
                            },
                            "required": ["window_id", "snapshot_id", "ref"],
                        },
                    },
                    {
                        "name": "desktop_pointer_action",
                        "description": "Inject seat1 pointer action (click, move, double_click, scroll) at window-relative (x, y).",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "window_id": {"type": "INTEGER"},
                                "action": {"type": "STRING"},
                                "x": {"type": "NUMBER"},
                                "y": {"type": "NUMBER"},
                            },
                            "required": ["window_id", "action", "x", "y"],
                        },
                    },
                    {
                        "name": "desktop_type_text",
                        "description": "Type UTF-8 text into an OWNER_AI or OWNER_SHARED window.",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "window_id": {"type": "INTEGER"},
                                "text": {"type": "STRING"},
                            },
                            "required": ["window_id", "text"],
                        },
                    },
                    {
                        "name": "desktop_key_event",
                        "description": "Send key names or XKB keyvals (e.g. ['Return'] or ['Control_L', 's']).",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "window_id": {"type": "INTEGER"},
                                "keys": {"type": "ARRAY", "items": {"type": "STRING"}},
                            },
                            "required": ["window_id", "keys"],
                        },
                    },
                    {
                        "name": "console_exec",
                        "description": "Execute a shell command in the sandboxed bwrap console.",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {"command": {"type": "STRING"}},
                            "required": ["command"],
                        },
                    },
                ]
            }
        ]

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

        model_id = self.model or "gemini-2.5-flash"
        with self._lock:
            self._cancelled = False
        on_message(
            "system",
            f"Gemini API ({model_id}) thinking...",
            {"driver": self.name, "model": model_id, "status": "running"},
        )

        def _worker() -> None:
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model_id}:generateContent?key={api_key}"
            )
            with self._lock:
                self._history.append({"role": "user", "parts": [{"text": text}]})
                contents = list(self._history)

            sys_text = (
                "You are Muta AI Desktop assistant. Use tools to inspect/operate AI-owned windows "
                f"or run sandboxed console commands. Currently visible window IDs: {attached_window_ids}"
            )
            try:
                for _step in range(12):
                    with self._lock:
                        if self._cancelled:
                            on_message("system", "Generation stopped.", {"driver": self.name, "status": "stopped"})
                            return
                    body = json.dumps({
                        "systemInstruction": {"parts": [{"text": sys_text}]},
                        "contents": contents,
                        "tools": self._tool_declarations(),
                    }).encode("utf-8")
                    req = urllib.request.Request(
                        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
                    )
                    with urllib.request.urlopen(req, timeout=60) as resp:
                        data = json.loads(resp.read().decode("utf-8"))

                    cand = (data.get("candidates") or [{}])[0]
                    content = cand.get("content") or {}
                    parts = content.get("parts") or []
                    contents.append({"role": "model", "parts": parts})

                    fn_calls = [p["functionCall"] for p in parts if "functionCall" in p]
                    if not fn_calls:
                        reply = "\n".join(p.get("text", "") for p in parts if "text" in p).strip()
                        with self._lock:
                            self._history = contents[-24:]
                        on_message(
                            "assistant",
                            reply or "(empty response)",
                            {"driver": self.name, "model": model_id},
                        )
                        return

                    fn_responses = []
                    for call in fn_calls:
                        fname = call.get("name", "")
                        fargs = call.get("args") or {}
                        try:
                            res = (
                                self._tool_executor(fname, fargs)
                                if self._tool_executor
                                else {"error": "Tool executor unavailable"}
                            )
                        except Exception as exc:
                            res = {"error": str(exc)}
                        fn_responses.append({
                            "functionResponse": {
                                "name": fname,
                                "response": {"result": res},
                            }
                        })
                    contents.append({"role": "user", "parts": fn_responses})

                on_message(
                    "system",
                    "[gemini-api] Reached maximum tool-call steps (12).",
                    {"driver": self.name, "status": "error"},
                )
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
                on_message(
                    "system",
                    f"[gemini-api HTTP {exc.code}] {err_body}",
                    {"driver": self.name, "status": "error"},
                )
            except Exception as exc:
                on_message(
                    "system",
                    f"[gemini-api error] {exc}",
                    {"driver": self.name, "status": "error"},
                )

        threading.Thread(target=_worker, name="muta-agent-gemini-api", daemon=True).start()


class AgentDriverRegistry:
    """Selects and manages active AgentDriver backend."""

    def __init__(self) -> None:
        agy = AgyCliDriver()
        self._drivers: dict[str, AgentDriver] = {
            "agy": agy,
            "codex": CodexCliDriver(),
            "claude": ClaudeCliDriver(),
            "gemini-cli": GeminiCliDriver(),
            "gemini-api": GeminiApiDriver(),
            "mock": MockAgentDriver(),
        }
        # Auto-select agy when installed, else first available CLI/API, else mock
        if agy.is_available():
            self._active = "agy"
        else:
            self._active = next(
                (k for k in ("codex", "claude", "gemini-cli", "gemini-api") if self._drivers[k].is_available()),
                "mock",
            )

    def register(self, name: str, driver: AgentDriver) -> None:
        self._drivers[name] = driver

    def list_drivers(self) -> list[str]:
        return [k for k in ("agy", "codex", "claude", "gemini-cli", "gemini-api", "mock") if k in self._drivers]

    def driver_metadata(self) -> list[dict[str, Any]]:
        return [
            {
                "name": d.name,
                "label": d.label,
                "available": d.is_available(),
                "hint": d.setup_hint,
                "model": d.get_model(),
            }
            for k in self.list_drivers()
            if (d := self._drivers.get(k)) is not None
        ]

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
