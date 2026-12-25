"""Pluggable AgentDriver interface for driving external AI agents from sidebar chat."""

from __future__ import annotations

import shutil
import subprocess
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any


EventCallback = Callable[[str, str, dict[str, Any]], None]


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

    def stop(self) -> None:
        """Cancel any in-flight generation."""


class MockAgentDriver(AgentDriver):
    """Deterministic echo/diagnostic driver for Step 1-2 testing without API credentials."""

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
    """Drives Antigravity CLI (`agy`) subprocess configured with Muta's MCP server."""

    name = "agy"

    def __init__(self, binary: str = "agy", extra_args: list[str] | None = None) -> None:
        self.binary = binary
        self.extra_args = extra_args or []
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()

    def submit(
        self,
        text: str,
        attached_window_ids: list[int],
        on_message: EventCallback,
    ) -> None:
        exe = shutil.which(self.binary)
        if not exe:
            on_message(
                "system",
                f"Agent binary '{self.binary}' not found in PATH. Install it or switch AgentDriver.",
                {"driver": self.name, "error": "binary_not_found"},
            )
            return

        prompt = text
        if attached_window_ids:
            prompt = f"[Attached window IDs: {attached_window_ids}]\n{text}"

        def _run() -> None:
            try:
                proc = subprocess.Popen(
                    [exe, *self.extra_args, prompt],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                with self._lock:
                    self._proc = proc
                stdout, stderr = proc.communicate()
                if stdout.strip():
                    on_message("assistant", stdout.strip(), {"driver": self.name, "exit_code": proc.returncode})
                if stderr.strip():
                    on_message("system", stderr.strip(), {"driver": self.name, "stream": "stderr"})
            except Exception as exc:
                on_message("system", f"Agent execution failed: {exc}", {"driver": self.name})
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
        self._drivers: dict[str, AgentDriver] = {
            "mock": MockAgentDriver(),
            "agy": AgyCliDriver(),
        }
        self._active = "mock"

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
