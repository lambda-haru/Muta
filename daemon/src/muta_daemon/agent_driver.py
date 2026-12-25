"""Pluggable AgentDriver interface for driving external AI agents from sidebar chat."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable
from pathlib import Path
from typing import Any


EventCallback = Callable[[str, str, dict[str, Any]], None]


def _default_project_root() -> str:
    # daemon/src/muta_daemon/agent_driver.py -> repo root
    return str(Path(__file__).resolve().parents[3])


class AgentDriver(ABC):
    """Abstract driver invoked when the user submits a chat message in the sidebar."""

    name: str = "base"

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

    def submit(
        self,
        text: str,
        attached_window_ids: list[int],
        on_message: EventCallback,
    ) -> None:
        meta = {"driver": self.name, "attached_window_ids": attached_window_ids}
        reply = f"[mock-agent] Received prompt: {text}"
        if attached_window_ids:
            reply += f" (attached windows: {attached_window_ids})"
        on_message("assistant", reply, meta)


class AgyCliDriver(AgentDriver):
    """Drives Google Antigravity CLI (`agy`) in headless mode with Muta MCP server.

    Uses:
      - `-p <prompt>` for headless single-turn execution
      - `-c` (`--continue`) on follow-up turns until `reset_session()` is called
      - `--mode auto` so MCP tool calls execute smoothly (subject to Muta's own PolicyEngine)
      - `--project <repo_root>` so `.agents/mcp_config.json` loads `muta-desktop` MCP automatically
    """

    name = "agy"

    def __init__(
        self,
        binary: str | None = None,
        project_dir: str | None = None,
        mode: str = "auto",
        model: str | None = None,
    ) -> None:
        self.binary = binary or os.environ.get("MUTA_AGY_BIN", "agy")
        self.project_dir = project_dir or _default_project_root()
        self.mode = mode
        self.model = model or os.environ.get("MUTA_AGY_MODEL")
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()
        self._has_turn = False

    def is_installed(self) -> bool:
        return self._resolve_binary() is not None

    def _resolve_binary(self) -> str | None:
        # Prefer native standalone ~/.local/bin/agy over Snap (/snap/bin/agy),
        # since Snap strict confinement cannot run inside dbus-run-session or launch host .venv MCP.
        if self.binary != "agy":
            return shutil.which(self.binary)
        for candidate in (
            str(Path.home() / ".local" / "bin" / "agy"),
            "/usr/local/bin/agy",
            "/usr/bin/agy",
        ):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        exe = shutil.which("agy")
        if exe and not exe.startswith("/snap/"):
            return exe
        return exe

    def reset_session(self) -> None:
        self.stop()
        with self._lock:
            self._has_turn = False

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
                "agy CLI が見つかりません。`sudo snap install antigravity-cli` 等で導入後、`agy` で一度サインインしてください（または Driver を mock に切替）。",
                {"driver": self.name, "error": "binary_not_found"},
            )
            return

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
        prompt = f"{system_hint}\n{ctx_line}\n\nUser request:\n{text}"

        with self._lock:
            continue_flag = self._has_turn

        argv = [
            exe,
            "--no-server",
            "--dangerously-skip-permissions",
            "--mode", self.mode,
            "--print-timeout", "120s",
            "-p", prompt,
        ]
        if continue_flag:
            argv.append("-c")
        if self.model:
            argv.extend(["--model", self.model])

        # Clean devkit-only env vars while preserving DBUS_SESSION_BUS_ADDRESS so muta-mcp talks to devkit!
        env = os.environ.copy()
        for var in ("LD_PRELOAD", "LD_LIBRARY_PATH", "GI_TYPELIB_PATH", "GSETTINGS_BACKEND"):
            env.pop(var, None)
        if env.get("XDG_CONFIG_HOME", "").startswith("/tmp/muta-devkit"):
            env["XDG_CONFIG_HOME"] = str(Path.home() / ".config")

        on_message("system", "agy thinking...", {"driver": self.name, "status": "running"})

        def _run() -> None:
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
                stdout, stderr = proc.communicate(timeout=135)
                if proc.returncode == 0:
                    with self._lock:
                        self._has_turn = True
                if stdout.strip():
                    on_message(
                        "assistant",
                        stdout.strip(),
                        {"driver": self.name, "exit_code": str(proc.returncode)},
                    )
                else:
                    err_msg = stderr.strip() or f"agy exited with code {proc.returncode} (no output)"
                    on_message("system", f"[agy error] {err_msg}", {"driver": self.name, "exit_code": str(proc.returncode)})
            except subprocess.TimeoutExpired:
                self.stop()
                on_message("system", "[agy timeout] Response timed out after 135s", {"driver": self.name})
            except Exception as exc:
                on_message("system", f"agy execution failed: {exc}", {"driver": self.name})
            finally:
                with self._lock:
                    self._proc = None

        threading.Thread(target=_run, name="muta-agent-agy", daemon=True).start()

    def stop(self) -> None:
        with self._lock:
            if self._proc and self._proc.poll() is None:
                self._proc.terminate()


class AgentDriverRegistry:
    """Selects and manages active AgentDriver backend."""

    def __init__(self) -> None:
        agy = AgyCliDriver()
        self._drivers: dict[str, AgentDriver] = {
            "mock": MockAgentDriver(),
            "agy": agy,
        }
        # Auto-select agy when installed, otherwise default safely to mock
        self._active = "agy" if agy.is_installed() else "mock"

    def register(self, name: str, driver: AgentDriver) -> None:
        self._drivers[name] = driver

    def list_drivers(self) -> list[str]:
        return sorted(self._drivers.keys())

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
