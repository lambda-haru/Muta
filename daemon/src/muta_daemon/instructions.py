"""Custom instructions configuration, persistence, and prompt composition for Muta.

Persists global custom instruction rules and built-in system prompt mode to
`~/.config/muta/instructions.toml` (0600, atomic write, mtime hot-reload),
kept intentionally separate from `policy.toml` so permission profiles never
overwrite instructions and disabled/draft rules are never exposed via `GetPolicy`.
"""

from __future__ import annotations

import json
import os
import threading
import tomllib
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .policy import write_private_text

SystemPromptMode = Literal["append", "replace", "disable"]
RuleScope = Literal["always", "boost"]
DriverKind = Literal["cli", "api"]

VALID_SYSTEM_PROMPT_MODES: frozenset[str] = frozenset({"append", "replace", "disable"})
VALID_RULE_SCOPES: frozenset[str] = frozenset({"always", "boost"})

MAX_TOTAL_INSTRUCTIONS_BYTES: int = 64 * 1024
WARN_TOTAL_INSTRUCTIONS_BYTES: int = 16 * 1024
MAX_RULE_NAME_CHARS: int = 120
# Keep CLI argv single-argument length safely below Linux MAX_ARG_STRLEN (128 KiB).
MAX_CLI_SYSTEM_ARG_BYTES: int = 96 * 1024

BUILTIN_CLI_SYSTEM_PROMPT: str = (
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
    "WINDOW OVERLAY COMMUNICATION: When window overlays are enabled, use `desktop_window_overlay` to draw transparent "
    "click-through text callouts, images (PNG/JPEG/WebP or inline SVG), highlight boxes (`rect`), circles, arrows, or "
    "lines directly onto any readable/AI/Shared window to visually guide or inform the user without modifying the app. "
    "WHEN TO USE `console_exec`: Use `console_exec` for builds/compiles, searches, explicit command requests, or "
    "bulk file sorting/renaming/moving when a sandboxed Nautilus/Terminal window reports `sandbox_dir` with "
    "`console_mounted: true`. Only if a task genuinely cannot be completed via the shared GUI and requires direct "
    "file access, referencing an unmounted host directory under `$HOME` (quote paths with spaces) or a network "
    "command in `console_exec` prompts the user for approval. "
    "ASKING THE USER & PROGRESS: Use `desktop_ask_user` whenever you need clarification, a choice, or a manual user "
    "action (e.g. login, 2FA, CAPTCHA, manual UI selection) so you can continue cleanly after their response. "
    "Use `chat_report_progress` during multi-step tasks to narrate brief, clear progress updates in the user's language."
)

BUILTIN_API_SYSTEM_PROMPT: str = (
    "You are Muta AI Desktop assistant with direct access to desktop GUI and sandboxed console tools.\n"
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
    "- Window overlays: When window overlays are enabled, use `desktop_window_overlay` to draw transparent click-through "
    "text callouts, images (PNG/JPEG/WebP or inline SVG), highlight boxes (`rect`), circles, arrows, or lines onto readable/AI/Shared "
    "windows to guide or communicate visually with the user.\n"
    "- When to use `console_exec`: Use `console_exec` for builds/compiles, searches, explicit command requests, or bulk file sorting/renaming/moving "
    "when a sandboxed Nautilus/Terminal window reports `sandbox_dir` with `console_mounted: true`. Only if a task genuinely cannot be completed via "
    "shared GUI windows and requires direct file access, referencing an unmounted host directory under `$HOME` (quote paths with spaces) or a network "
    "command (when `console.network='ask'`) triggers user approval.\n"
    "- Approval & Boost Mode: Use `desktop_request_approval` before risky/ambiguous actions, and use `desktop_ask_user` "
    "whenever you need user clarification, a choice, or a manual user action (such as login, 2FA, CAPTCHA, or manual UI selection) "
    "so you can continue cleanly after their response. When Boost Mode is active, "
    "`desktop_launch_app`, `desktop_capture_screen`, `desktop_window_manage`, and `desktop_global_shortcut` are available.\n"
    "- Progress narration: Use `chat_report_progress` (or brief narration alongside tool calls) to explain what you are doing during multi-step tasks.\n"
    "- Efficiency: Avoid redundant tool loops; conclude with a clear, well-structured answer once the goal is completed."
)

_API_DRIVER_NAMES: frozenset[str] = frozenset({"gemini-api", "claude-api", "openai-compat"})


def driver_kind_for(driver_name: str) -> DriverKind:
    return "api" if (driver_name or "").strip().lower() in _API_DRIVER_NAMES else "cli"


def get_builtin_system_prompt(driver_kind: DriverKind = "cli") -> str:
    return BUILTIN_API_SYSTEM_PROMPT if driver_kind == "api" else BUILTIN_CLI_SYSTEM_PROMPT


def default_instructions_path() -> Path:
    cfg_home = os.environ.get("XDG_CONFIG_HOME")
    base = Path(cfg_home) if cfg_home else Path.home() / ".config"
    return base / "muta" / "instructions.toml"


def _utf8_bytes(text: str) -> int:
    return len(text.encode("utf-8"))


def _truncate_utf8(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def _toml_str(val: str) -> str:
    return json.dumps(val, ensure_ascii=False)


def _new_rule_id() -> str:
    return f"rule_{uuid.uuid4().hex[:10]}"


@dataclass
class InstructionRule:
    id: str
    name: str
    content: str = ""
    enabled: bool = True
    scope: RuleScope = "always"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "content": self.content,
            "enabled": bool(self.enabled),
            "scope": self.scope,
        }

    def byte_size(self) -> int:
        return _utf8_bytes(self.name) + _utf8_bytes(self.content)


@dataclass
class ChatThreadInstructions:
    """Per-chat-thread instruction overrides persisted alongside ChatThread."""

    disable_global: bool = False
    rule_overrides: dict[str, bool] = field(default_factory=dict)
    custom_text: str = ""
    allow_overlay: bool | None = None
    autonomous_mode: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "disable_global": bool(self.disable_global),
            "rule_overrides": {str(k): bool(v) for k, v in self.rule_overrides.items()},
            "custom_text": self.custom_text,
            "allow_overlay": None if self.allow_overlay is None else bool(self.allow_overlay),
            "autonomous_mode": None if self.autonomous_mode is None else bool(self.autonomous_mode),
        }

    def has_customizations(self) -> bool:
        return bool(
            self.disable_global
            or self.rule_overrides
            or self.custom_text.strip()
            or self.allow_overlay is not None
            or self.autonomous_mode is not None
        )

    def byte_size(self) -> int:
        return _utf8_bytes(self.custom_text)

    @classmethod
    def from_dict(cls, data: Any, *, strict: bool = False) -> ChatThreadInstructions:
        if not isinstance(data, dict):
            if strict and data is not None:
                raise ValueError("Thread instructions must be a JSON object")
            return cls()
        disable_global = bool(data.get("disable_global", False))
        raw_overrides = data.get("rule_overrides")
        overrides: dict[str, bool] = {}
        if isinstance(raw_overrides, dict):
            for k, v in raw_overrides.items():
                key = str(k or "").strip()
                if key:
                    overrides[key] = bool(v)
        elif strict and raw_overrides is not None:
            raise ValueError("rule_overrides must be an object")

        custom_text = str(data.get("custom_text") or "")
        if _utf8_bytes(custom_text) > MAX_TOTAL_INSTRUCTIONS_BYTES:
            if strict:
                raise ValueError(
                    f"Thread custom instructions exceed {MAX_TOTAL_INSTRUCTIONS_BYTES} bytes limit"
                )
            custom_text = _truncate_utf8(custom_text, MAX_TOTAL_INSTRUCTIONS_BYTES)

        raw_overlay = data.get("allow_overlay")
        allow_overlay: bool | None = None
        if raw_overlay is not None:
            if isinstance(raw_overlay, bool):
                allow_overlay = raw_overlay
            elif strict:
                raise ValueError("allow_overlay must be a boolean or null")
            else:
                allow_overlay = bool(raw_overlay)

        raw_auto = data.get("autonomous_mode")
        autonomous_mode: bool | None = None
        if raw_auto is not None:
            if isinstance(raw_auto, bool):
                autonomous_mode = raw_auto
            elif strict:
                raise ValueError("autonomous_mode must be a boolean or null")
            else:
                autonomous_mode = bool(raw_auto)

        return cls(
            disable_global=disable_global,
            rule_overrides=overrides,
            custom_text=custom_text,
            allow_overlay=allow_overlay,
            autonomous_mode=autonomous_mode,
        )


def resolve_overlay_allowed(
    default_allowed: bool,
    thread_instructions: ChatThreadInstructions | None = None,
) -> bool:
    """Resolve effective window-overlay permission from global policy default + per-chat toggle."""
    if thread_instructions is not None and thread_instructions.allow_overlay is not None:
        return bool(thread_instructions.allow_overlay)
    return bool(default_allowed)


def resolve_autonomous_mode(
    default_autonomous: bool,
    thread_instructions: ChatThreadInstructions | None = None,
) -> bool:
    """Resolve effective autonomous task-completion mode from global policy default + per-chat toggle."""
    if thread_instructions is not None and thread_instructions.autonomous_mode is not None:
        return bool(thread_instructions.autonomous_mode)
    return bool(default_autonomous)


@dataclass
class InstructionsConfig:
    """Global custom instructions configuration persisted to instructions.toml."""

    system_prompt_mode: SystemPromptMode = "append"
    system_prompt_override: str = ""
    rules: list[InstructionRule] = field(default_factory=list)

    def total_bytes(self) -> int:
        total = _utf8_bytes(self.system_prompt_override)
        for r in self.rules:
            total += r.byte_size()
        return total

    def to_dict(self) -> dict[str, Any]:
        return {
            "system_prompt_mode": self.system_prompt_mode,
            "system_prompt_override": self.system_prompt_override,
            "rules": [r.to_dict() for r in self.rules],
            "total_bytes": self.total_bytes(),
            "max_bytes": MAX_TOTAL_INSTRUCTIONS_BYTES,
            "warn_bytes": WARN_TOTAL_INSTRUCTIONS_BYTES,
        }

    def to_toml(self) -> str:
        lines: list[str] = [
            "# Muta AI Desktop Custom Instructions",
            "# Managed by muta-settings or edited manually (hot-reloaded by muta-daemon).",
            "",
            f"system_prompt_mode = {_toml_str(self.system_prompt_mode)}",
            f"system_prompt_override = {_toml_str(self.system_prompt_override)}",
            "",
        ]
        for r in self.rules:
            lines.extend([
                "[[rules]]",
                f"id = {_toml_str(r.id)}",
                f"name = {_toml_str(r.name)}",
                f"enabled = {'true' if r.enabled else 'false'}",
                f"scope = {_toml_str(r.scope)}",
                f"content = {_toml_str(r.content)}",
                "",
            ])
        return "\n".join(lines).rstrip() + "\n"

    @classmethod
    def from_dict(cls, data: Any, *, strict: bool = True) -> InstructionsConfig:
        if not isinstance(data, dict):
            if strict:
                raise ValueError("Instructions config must be an object")
            return cls()

        mode_raw = str(data.get("system_prompt_mode", "append") or "append").strip().lower()
        if mode_raw not in VALID_SYSTEM_PROMPT_MODES:
            if strict:
                raise ValueError(f"Invalid system_prompt_mode: {mode_raw}")
            mode_raw = "append"
        mode: SystemPromptMode = mode_raw  # type: ignore[assignment]

        override_text = str(data.get("system_prompt_override") or "")

        rules: list[InstructionRule] = []
        seen_ids: set[str] = set()
        raw_rules = data.get("rules")
        if raw_rules is not None:
            if not isinstance(raw_rules, list):
                if strict:
                    raise ValueError("rules must be a list")
                raw_rules = []
            for item in raw_rules:
                if not isinstance(item, dict):
                    if strict:
                        raise ValueError("Each rule must be an object")
                    continue
                rid = str(item.get("id") or "").strip() or _new_rule_id()
                while rid in seen_ids:
                    rid = _new_rule_id()
                seen_ids.add(rid)

                name = " ".join(str(item.get("name") or "").split())[:MAX_RULE_NAME_CHARS]
                if not name:
                    if strict:
                        raise ValueError("Rule name must not be empty")
                    name = "Untitled"

                scope_raw = str(item.get("scope", "always") or "always").strip().lower()
                if scope_raw not in VALID_RULE_SCOPES:
                    if strict:
                        raise ValueError(f"Invalid rule scope: {scope_raw}")
                    scope_raw = "always"
                scope: RuleScope = scope_raw  # type: ignore[assignment]

                enabled = bool(item.get("enabled", True))
                content = str(item.get("content") or "")
                rules.append(
                    InstructionRule(
                        id=rid,
                        name=name,
                        content=content,
                        enabled=enabled,
                        scope=scope,
                    )
                )

        cfg = cls(
            system_prompt_mode=mode,
            system_prompt_override=override_text,
            rules=rules,
        )
        if cfg.total_bytes() > MAX_TOTAL_INSTRUCTIONS_BYTES:
            if strict:
                raise ValueError(
                    f"Total custom instructions size ({cfg.total_bytes()} bytes) exceeds "
                    f"limit ({MAX_TOTAL_INSTRUCTIONS_BYTES} bytes)"
                )
            # Non-strict load from manually edited file: safely cap without crashing daemon
            budget = MAX_TOTAL_INSTRUCTIONS_BYTES
            if _utf8_bytes(cfg.system_prompt_override) > budget:
                cfg.system_prompt_override = _truncate_utf8(cfg.system_prompt_override, budget)
            budget = max(0, budget - _utf8_bytes(cfg.system_prompt_override))
            for r in cfg.rules:
                name_b = _utf8_bytes(r.name)
                avail = max(0, budget - name_b)
                if _utf8_bytes(r.content) > avail:
                    r.content = _truncate_utf8(r.content, avail)
                budget = max(0, budget - r.byte_size())
        return cfg


class InstructionsEngine:
    """Thread-safe SSOT custom instructions manager with mtime hot-reload."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_instructions_path()
        self._lock = threading.RLock()
        self._mtime: float | None = None
        self._config: InstructionsConfig = InstructionsConfig()
        self._listeners: list[Any] = []
        self.load_or_create()

    @property
    def config(self) -> InstructionsConfig:
        with self._lock:
            self.reload_if_changed()
            return self._config

    def add_listener(self, callback: Any) -> None:
        self._listeners.append(callback)

    def _notify_listeners(self) -> None:
        cfg = self._config
        for cb in list(self._listeners):
            try:
                cb(cfg)
            except Exception:
                pass

    def load_or_create(self) -> InstructionsConfig:
        with self._lock:
            if self.path.exists():
                self._load_locked()
            else:
                self._config = InstructionsConfig()
                self._save_locked()
            return self._config

    def reload_if_changed(self) -> bool:
        with self._lock:
            if not self.path.exists():
                return False
            mtime = self.path.stat().st_mtime
            if self._mtime is None or mtime != self._mtime:
                self._load_locked()
                self._notify_listeners()
                return True
            return False

    def _load_locked(self) -> None:
        try:
            raw = self.path.read_bytes()
            data = tomllib.loads(raw.decode("utf-8"))
            self._config = InstructionsConfig.from_dict(data, strict=False)
        except Exception:
            self._config = InstructionsConfig()
        self._mtime = self.path.stat().st_mtime

    def _save_locked(self) -> None:
        write_private_text(self.path, self._config.to_toml())
        self._mtime = self.path.stat().st_mtime

    def update_from_dict(self, data: dict[str, Any]) -> InstructionsConfig:
        with self._lock:
            self._config = InstructionsConfig.from_dict(data, strict=True)
            self._save_locked()
            self._notify_listeners()
            return self._config


# ---------------------------------------------------------------------------
# Prompt Resolution & Composition
# ---------------------------------------------------------------------------


@dataclass
class ComposedPrompt:
    """Resolved prompt pieces for all sidebar AI drivers and UI preview."""

    system_prompt: str
    base_prompt: str
    dynamic_context: str
    custom_section: str
    active_rule_ids: list[str]
    active_rule_names: list[str]
    has_thread_custom_text: bool
    system_prompt_mode: SystemPromptMode
    driver_kind: DriverKind
    boost_active: bool
    overlay_allowed: bool | None = None
    autonomous_mode: bool = False

    def total_bytes(self) -> int:
        return _utf8_bytes(self.system_prompt)

    def custom_bytes(self) -> int:
        return _utf8_bytes(self.custom_section)

    def to_preview_dict(self) -> dict[str, Any]:
        return {
            "effective_prompt": self.system_prompt,
            "base_prompt": self.base_prompt,
            "dynamic_context": self.dynamic_context,
            "custom_section": self.custom_section,
            "active_rule_ids": list(self.active_rule_ids),
            "active_rule_names": list(self.active_rule_names),
            "has_thread_custom_text": self.has_thread_custom_text,
            "system_prompt_mode": self.system_prompt_mode,
            "driver_kind": self.driver_kind,
            "boost_active": self.boost_active,
            "overlay_allowed": self.overlay_allowed,
            "autonomous_mode": self.autonomous_mode,
            "total_chars": len(self.system_prompt),
            "total_bytes": self.total_bytes(),
            "custom_chars": len(self.custom_section),
            "custom_bytes": self.custom_bytes(),
            "max_bytes": MAX_TOTAL_INSTRUCTIONS_BYTES,
            "warn_bytes": WARN_TOTAL_INSTRUCTIONS_BYTES,
        }


def resolve_active_rules(
    config: InstructionsConfig,
    thread_instructions: ChatThreadInstructions | None = None,
    *,
    boost_active: bool = False,
) -> list[InstructionRule]:
    """Return enabled rules in user list order, applying live per-thread deltas and Boost gating."""
    if thread_instructions is not None and thread_instructions.disable_global:
        return []
    overrides = thread_instructions.rule_overrides if thread_instructions is not None else {}
    active: list[InstructionRule] = []
    for rule in config.rules:
        eff_enabled = overrides.get(rule.id, rule.enabled)
        if not eff_enabled:
            continue
        if rule.scope == "boost" and not boost_active:
            continue
        if not rule.content.strip():
            continue
        active.append(rule)
    return active


def build_base_system_prompt(
    config: InstructionsConfig,
    *,
    driver_kind: DriverKind = "cli",
) -> str:
    if config.system_prompt_mode == "disable":
        return ""
    if config.system_prompt_mode == "replace":
        return config.system_prompt_override.strip()
    return get_builtin_system_prompt(driver_kind)


def build_dynamic_context(
    attached_window_ids: list[int],
    *,
    driver_kind: DriverKind = "cli",
    boost_active: bool = False,
    overlay_allowed: bool | None = None,
    autonomous_mode: bool = False,
) -> str:
    if attached_window_ids:
        ctx = f"Currently visible/AI-managed window IDs: {attached_window_ids}"
        if driver_kind == "api":
            ctx += "."
    else:
        if driver_kind == "api":
            ctx = (
                "No windows are currently handed to AI (call `desktop_list_windows`, "
                "`desktop_get_status`, or `console_exec` as needed)."
            )
        else:
            ctx = "No windows are currently handed to AI (call `desktop_list_windows` or `console_exec` as needed)."
    if boost_active:
        ctx += "\nBoost Mode is currently ACTIVE."
    if overlay_allowed is True:
        ctx += "\nWindow overlay annotations (`desktop_window_overlay`) are ENABLED for this chat."
    elif overlay_allowed is False:
        ctx += "\nWindow overlay annotations (`desktop_window_overlay`) are DISABLED for this chat."
    if autonomous_mode:
        ctx += (
            "\nAUTONOMOUS TASK MODE IS ACTIVE:\n"
            "- Complete the user's request thoroughly end-to-end (plan -> investigate/execute -> verify -> synthesize final result) "
            "without stopping prematurely.\n"
            "- Narrate concise progress updates in the user's language (using `chat_report_progress` or brief text alongside tool calls) "
            "so the user can follow what you are doing, what you found, and what comes next.\n"
            "- If you need user input, a decision, credentials/login, CAPTCHA, or a manual step on a window, call `desktop_ask_user` "
            "(`kind='question'` for questions/choices, or `kind='action'` with `window_id` for manual handoff — keep `keep_readable=false` "
            "for private logins/auth, or set `keep_readable=true` only when visual guidance is needed) and continue using their response. "
            "If the user declines/cancels a request, adapt with an alternative approach instead of failing immediately.\n"
            "- When multiple independent read/research/console steps can run together, issue parallel tool calls where appropriate."
        )
    return ctx


def format_custom_instructions_section(
    active_rules: list[InstructionRule],
    thread_custom_text: str = "",
) -> str:
    blocks: list[str] = []
    for rule in active_rules:
        body = rule.content.strip()
        if not body:
            continue
        title = f"{rule.name} (Boost)" if rule.scope == "boost" else rule.name
        blocks.append(f"### {title}\n{body}")
    thread_body = thread_custom_text.strip()
    if thread_body:
        blocks.append(f"### Chat-Specific Instructions\n{thread_body}")
    if not blocks:
        return ""
    return "## Custom Instructions\n\n" + "\n\n".join(blocks)


def compose_prompt(
    config: InstructionsConfig | None,
    *,
    attached_window_ids: list[int],
    driver_kind: DriverKind = "cli",
    thread_instructions: ChatThreadInstructions | None = None,
    boost_active: bool = False,
    overlay_allowed: bool | None = None,
    autonomous_mode: bool = False,
) -> ComposedPrompt:
    """Compose the unified system prompt in exact agreed order:

    1. Base system prompt (built-in / override / disabled)
    2. Dynamic runtime context (always preserved)
    3. Active custom instruction rules (list order; Boost rules merged when Boost active)
    4. Thread-specific addendum (last = highest priority)
    """
    cfg = config if config is not None else InstructionsConfig()
    base = build_base_system_prompt(cfg, driver_kind=driver_kind)
    dynamic_ctx = build_dynamic_context(
        attached_window_ids,
        driver_kind=driver_kind,
        boost_active=boost_active,
        overlay_allowed=overlay_allowed,
        autonomous_mode=autonomous_mode,
    )
    active_rules = resolve_active_rules(cfg, thread_instructions, boost_active=boost_active)
    thread_text = thread_instructions.custom_text if thread_instructions is not None else ""
    custom_section = format_custom_instructions_section(active_rules, thread_text)

    parts = [p for p in (base, dynamic_ctx, custom_section) if p]
    system_prompt = "\n\n".join(parts)
    if _utf8_bytes(system_prompt) > MAX_CLI_SYSTEM_ARG_BYTES:
        system_prompt = _truncate_utf8(system_prompt, MAX_CLI_SYSTEM_ARG_BYTES)

    return ComposedPrompt(
        system_prompt=system_prompt,
        base_prompt=base,
        dynamic_context=dynamic_ctx,
        custom_section=custom_section,
        active_rule_ids=[r.id for r in active_rules],
        active_rule_names=[r.name for r in active_rules],
        has_thread_custom_text=bool(thread_text.strip()),
        system_prompt_mode=cfg.system_prompt_mode,
        driver_kind=driver_kind,
        boost_active=boost_active,
        overlay_allowed=overlay_allowed,
        autonomous_mode=autonomous_mode,
    )
