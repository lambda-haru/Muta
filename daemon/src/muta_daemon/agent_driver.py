"""Pluggable AgentDriver interface for driving external AI agents from sidebar chat.

Supports:
- `agy`: Google Antigravity CLI (`~/.local/bin/agy`) with dynamic `agy models` & MCP
- `codex`: OpenAI Codex CLI (`codex exec`) with inline `muta-desktop` MCP config
- `claude`: Claude Code CLI (`claude -p`) with `.agents/mcp_config.json`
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
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from collections.abc import Callable
from pathlib import Path
from typing import Any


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


def _http_get_json(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: int = 12,
) -> Any:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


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
    if env.get("XDG_CONFIG_HOME", "").startswith("/tmp/muta-devkit"):
        env["XDG_CONFIG_HOME"] = str(Path.home() / ".config")
    # Ensure `muta-mcp` from the active virtualenv is resolvable via PATH without hardcoding repo paths
    mcp_dir = str(Path(_mcp_server_binary()).parent)
    cur_path = env.get("PATH", "")
    if mcp_dir and mcp_dir not in cur_path.split(os.pathsep):
        env["PATH"] = f"{mcp_dir}{os.pathsep}{cur_path}" if cur_path else mcp_dir
    return env


def _build_desktop_prompt(text: str, attached_window_ids: list[int]) -> str:
    system_hint = (
        "You are controlling the Muta AI Desktop via the `muta-desktop` MCP server. "
        "Start with `desktop_list_windows` to inspect AI-visible windows (id, title, owner, geometry, sandbox_dir). "
        "FAST PATH: If a sandboxed Nautilus/Terminal window reports `sandbox_dir` with `console_mounted: true`, "
        "that exact folder is already mounted in `console_exec` — use `console_exec` for bulk file sorting, renaming, "
        "moving, or searching (milliseconds; Nautilus updates live) instead of slow GUI loops. "
        "For multi-step GUI sequences (shortcuts, typing, clicks), prefer `desktop_batch_actions` in a single call. "
        "For GUI observation use `desktop_get_a11y_tree(window_id)` and/or `desktop_capture_window(window_id, overlay_som=True)`. "
        "For GUI input on OWNER_AI or OWNER_SHARED windows use `desktop_click_ref`, `desktop_pointer_action`, "
        "`desktop_type_text`, `desktop_key_event`, and `desktop_batch_actions`."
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
            self._session_id = ""
            self._history_messages = []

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
        timeout_sec: int | None = None,
        json_response: bool = False,
    ) -> None:
        with self._lock:
            self._cancelled = False

        if timeout_sec is None:
            raw_t = os.environ.get("MUTA_AGENT_TIMEOUT_SEC", "").strip()
            if raw_t.isdigit() and int(raw_t) > 0:
                timeout_sec = int(raw_t)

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
                raw_out = stdout.strip()
                if raw_out:
                    reply_text = raw_out
                    extra_meta: dict[str, Any] = {}
                    if json_response:
                        try:
                            # Handle any leading non-JSON lines cleanly
                            json_line = raw_out
                            if not json_line.startswith("{"):
                                brace = raw_out.find("{")
                                if brace >= 0:
                                    json_line = raw_out[brace:]
                            parsed = json.loads(json_line)
                            if isinstance(parsed, dict):
                                if parsed.get("response"):
                                    reply_text = str(parsed["response"]).strip()
                                if parsed.get("conversation_id"):
                                    cid = str(parsed["conversation_id"]).strip()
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
        """Parse `agy models` stdout (tab-delimited when piped, space-padded on TTY)."""
        models: list[dict[str, str]] = [
            {"id": "", "label": "Auto (Default)", "base": "Auto (Default)", "effort": ""}
        ]
        seen = {""}
        for line in raw.splitlines():
            clean = _ANSI_RE.sub("", line.split("\r")[-1]).strip()
            if not clean or clean.startswith("Fetching "):
                continue
            # Match both `id\tDisplay Name` (piped) and `id   Display Name` (TTY)
            m = re.match(r"^([a-zA-Z0-9._-]+)\s+(.+)$", clean)
            if m:
                mid, label = m.group(1).strip(), m.group(2).strip()
                if mid not in seen:
                    seen.add(mid)
                    base, effort = _split_model_effort(label)
                    models.append({"id": mid, "label": label, "base": base, "effort": effort})
        # Preserve base model order while sorting thinking levels Low -> Medium -> High -> XHigh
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
            conv_id = self._session_id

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
    """Drives OpenAI Codex CLI (`codex exec`) with inline Muta MCP server config."""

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

    def __init__(self, project_dir: str | None = None, codex_home: Path | None = None) -> None:
        super().__init__(project_dir=project_dir)
        self._codex_home = codex_home or Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
        self._cached_models: list[dict[str, str]] | None = None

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

        # 1. Codex CLI's live local model catalog (includes account-specific slugs + reasoning levels)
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

        # 2. Live OpenAI /v1/models endpoint (when OPENAI_API_KEY is available)
        api_models = self._fetch_openai_api_models()
        if api_models:
            existing_slugs = {m["id"].split("@", 1)[0] for m in dynamic}
            for m in api_models:
                if m["id"].split("@", 1)[0] not in existing_slugs:
                    dynamic.append(m)

        # 3. User's configured default model in ~/.codex/config.toml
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

        prompt = _build_desktop_prompt(text, attached_window_ids)
        mcp_bin = _mcp_server_binary()
        argv = [
            exe,
            "exec",
            "--full-auto",
            "-c",
            f'mcp_servers.muta-desktop.command="{mcp_bin}"',
        ]
        selected = self.get_model()
        if selected:
            if "@" in selected:
                slug, effort = selected.split("@", 1)
                if slug:
                    argv.extend(["-m", slug])
                if effort:
                    argv.extend(["-c", f'model_reasoning_effort="{effort}"'])
            else:
                argv.extend(["-m", selected])
        argv.append(prompt)
        self._run_subprocess(argv, on_message, timeout_sec=None)


class ClaudeCliDriver(_SubprocessCliDriver):
    """Drives Claude Code CLI (`claude -p`) with Muta MCP config."""

    name = "claude"
    label = "Claude Code"
    setup_hint = "Install Claude Code CLI (`claude`) and sign in."

    _FALLBACK_MODELS: list[dict[str, str]] = [
        {"id": "", "label": "Default (Claude)"},
        {"id": "sonnet", "label": "Claude Sonnet"},
        {"id": "opus", "label": "Claude Opus"},
        {"id": "haiku", "label": "Claude Haiku"},
    ]

    def __init__(self, project_dir: str | None = None, claude_home: Path | None = None) -> None:
        super().__init__(project_dir=project_dir)
        self._claude_home = claude_home or (Path.home() / ".claude")
        self._cached_models: list[dict[str, str]] | None = None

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
        if low.startswith("claude-2") or low.startswith("claude-3-5") or low.startswith("claude-3-opus") or low.startswith("claude-3-sonnet") or low.startswith("claude-3-haiku"):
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
        api_key = (os.environ.get("ANTHROPIC_API_KEY") or str(env_map.get("ANTHROPIC_API_KEY") or "")).strip()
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
        self._run_subprocess(argv, on_message, timeout_sec=None)


class GeminiApiDriver(AgentDriver):
    """Direct Gemini REST API driver using GEMINI_API_KEY (or ~/.config/muta/gemini_api_key).

    Executes native multi-turn function calling directly against Muta's Session D-Bus
    (Compositor + Daemon), so it works with zero external CLI dependencies.
    """

    name = "gemini-api"
    label = "Gemini API"
    setup_hint = "Set `GEMINI_API_KEY` env var or save your key in `~/.config/muta/gemini_api_key`."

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
        super().__init__()
        self.model = "gemini-2.5-flash@medium"
        self._tool_executor = tool_executor
        self._history: list[dict[str, Any]] = []
        self._cached_models: list[dict[str, str]] | None = None
        self._active_resp: Any = None
        self._lock = threading.Lock()
        self._cancelled = False

    def set_tool_executor(self, fn: Callable[[str, dict[str, Any]], Any]) -> None:
        self._tool_executor = fn

    def invalidate_model_cache(self) -> None:
        self._cached_models = None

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
        # Gemini 2.5 / *-latest (thinkingBudget)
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
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        if key:
            return key
        key_file = Path.home() / ".config" / "muta" / "gemini_api_key"
        if key_file.is_file():
            return key_file.read_text(encoding="utf-8").strip()
        return ""

    def is_available(self) -> bool:
        return bool(self._get_api_key())

    @classmethod
    def _sort_key_gemini(cls, model_id: str) -> tuple[int, tuple[int, ...], int, str]:
        low = model_id.lower()
        is_gemini = 0 if low.startswith("gemini-") else 1
        ver = cls._parse_version(low)
        is_preview = 1 if ("preview" in low or "exp" in low) else 0
        # Higher version first, stable before preview/exp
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
                # Keep only general Gemini chat/tool-calling models (excludes Nano Banana, Gemma, Imagen, Veo, etc.)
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

    def reset_session(self) -> None:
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

    def stop(self) -> None:
        with self._lock:
            self._cancelled = True
            resp = self._active_resp
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass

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
                # Merge consecutive plain text chunks while preserving thought / thoughtSignature / functionCall parts intact
                if (
                    parts
                    and set(p.keys()) == {"text"}
                    and set(parts[-1].keys()) == {"text"}
                ):
                    parts[-1]["text"] += p["text"]
                else:
                    parts.append(p)
        return parts, False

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
                        "description": "Invoke a named AT-SPI2 action on ref (default 'click') or click with button (1=left, 2=middle, 3=right).",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "window_id": {"type": "INTEGER"},
                                "snapshot_id": {"type": "STRING"},
                                "ref": {"type": "STRING"},
                                "action": {"type": "STRING"},
                                "button": {"type": "INTEGER"},
                            },
                            "required": ["window_id", "snapshot_id", "ref"],
                        },
                    },
                    {
                        "name": "desktop_pointer_action",
                        "description": "Inject seat1 pointer action (click, move, double_click, scroll) at window-relative (x, y). button: 1=left, 2=middle, 3=right.",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "window_id": {"type": "INTEGER"},
                                "action": {"type": "STRING"},
                                "x": {"type": "NUMBER"},
                                "y": {"type": "NUMBER"},
                                "button": {"type": "INTEGER"},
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

        selected_id = self.get_model() or "gemini-2.5-flash@medium"
        if "@" in selected_id:
            model_id, effort_key = selected_id.split("@", 1)
        else:
            model_id, effort_key = selected_id, ""
        thinking_cfg = self._build_thinking_config(model_id, effort_key)

        with self._lock:
            self._cancelled = False
        on_message(
            "system",
            f"Gemini API ({selected_id}) thinking...",
            {"driver": self.name, "model": selected_id, "status": "running"},
        )

        def _worker() -> None:
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model_id}:streamGenerateContent?alt=sse"
            )
            raw_t = os.environ.get("MUTA_AGENT_TIMEOUT_SEC", "").strip()
            read_timeout = int(raw_t) if raw_t.isdigit() and int(raw_t) > 0 else 90
            read_timeout = max(read_timeout, 30)

            with self._lock:
                contents = [*self._history, {"role": "user", "parts": [{"text": text}]}]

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
                    payload_body: dict[str, Any] = {
                        "systemInstruction": {"parts": [{"text": sys_text}]},
                        "contents": contents,
                        "tools": self._tool_declarations(),
                    }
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

                    def _check_cancelled() -> bool:
                        with self._lock:
                            return self._cancelled

                    with urllib.request.urlopen(req, timeout=read_timeout) as resp:
                        with self._lock:
                            self._active_resp = resp
                        try:
                            parts, was_cancelled = self._collect_sse_parts(resp, _check_cancelled)
                        finally:
                            with self._lock:
                                self._active_resp = None

                    if was_cancelled or _check_cancelled():
                        on_message("system", "Generation stopped.", {"driver": self.name, "status": "stopped"})
                        return

                    contents.append({"role": "model", "parts": parts})

                    fn_calls = [p["functionCall"] for p in parts if "functionCall" in p]
                    if not fn_calls:
                        reply = "\n".join(
                            p.get("text", "") for p in parts if "text" in p and not p.get("thought")
                        ).strip()
                        with self._lock:
                            self._history = contents[-24:]
                        on_message(
                            "assistant",
                            reply or "(empty response)",
                            {"driver": self.name, "model": selected_id},
                        )
                        return

                    fn_responses = []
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
                        fn_responses.append({
                            "functionResponse": {
                                "name": fname,
                                "response": {"result": res},
                            }
                        })
                    contents.append({"role": "user", "parts": fn_responses})
                    on_message(
                        "system",
                        f"Gemini API ({selected_id}) thinking...",
                        {"driver": self.name, "model": selected_id, "status": "running"},
                    )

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
            except TimeoutError:
                with self._lock:
                    was_cancelled = self._cancelled
                if was_cancelled:
                    on_message("system", "Generation stopped.", {"driver": self.name, "status": "stopped"})
                else:
                    on_message(
                        "system",
                        f"[gemini-api timeout] `{model_id}` did not respond within {read_timeout}s "
                        "(API server may be overloaded; try another model or retry).",
                        {"driver": self.name, "status": "error"},
                    )
            except Exception as exc:
                with self._lock:
                    was_cancelled = self._cancelled
                if was_cancelled:
                    on_message("system", "Generation stopped.", {"driver": self.name, "status": "stopped"})
                else:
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
            "gemini-api": GeminiApiDriver(),
            "mock": MockAgentDriver(),
        }
        # Auto-select agy when installed, else first available CLI/API, else mock
        if agy.is_available():
            self._active = "agy"
        else:
            self._active = next(
                (k for k in ("codex", "claude", "gemini-api") if self._drivers[k].is_available()),
                "mock",
            )

    def register(self, name: str, driver: AgentDriver) -> None:
        self._drivers[name] = driver

    def list_drivers(self) -> list[str]:
        return [k for k in ("agy", "codex", "claude", "gemini-api", "mock") if k in self._drivers]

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

    def invalidate_model_cache(self, driver_name: str | None = None) -> None:
        if driver_name is not None:
            drv = self._drivers.get(driver_name)
            if drv is not None:
                drv.invalidate_model_cache()
            return
        for drv in self._drivers.values():
            drv.invalidate_model_cache()
