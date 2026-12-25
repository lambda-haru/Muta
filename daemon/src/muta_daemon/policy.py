"""Flexible 3-value (allow / ask / deny) permission policy engine for Muta.

Persists to ~/.config/muta/policy.toml with hot-reload and profile presets
(strict / balanced / autonomous), allowing every rule axis to be customized
independently via config file or Layer 2 Settings UI.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import threading
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

Decision = Literal["allow", "ask", "deny"]
DirMode = Literal["rw", "ro", "deny"]
ProfileName = Literal["strict", "balanced", "autonomous"]
ReadScope = Literal["flagged_only", "all_windows"]

VALID_DECISIONS = {"allow", "ask", "deny"}
VALID_DIR_MODES = {"rw", "ro", "deny"}
VALID_PROFILES = {"strict", "balanced", "autonomous"}
VALID_READ_SCOPES = {"flagged_only", "all_windows"}


def default_policy_path() -> Path:
    cfg_home = os.environ.get("XDG_CONFIG_HOME")
    base = Path(cfg_home) if cfg_home else Path.home() / ".config"
    return base / "muta" / "policy.toml"


@dataclass
class DirectoryRule:
    path: str
    mode: DirMode = "ro"

    def normalized_path(self) -> Path:
        return Path(os.path.expanduser(self.path)).resolve(strict=False)


@dataclass
class PatternRule:
    pattern: str
    decision: Decision = "ask"
    reason: str = ""


@dataclass
class AppRule:
    app_id_pattern: str
    decision: Decision = "deny"
    reason: str = ""


@dataclass
class ConsolePolicy:
    network: Decision = "allow"
    default_command: Decision = "allow"
    default_timeout_ms: int = 30000
    command_rules: list[PatternRule] = field(default_factory=list)


@dataclass
class WindowPolicy:
    ai_read_scope: ReadScope = "flagged_only"
    app_read_rules: list[AppRule] = field(default_factory=list)
    shared_passthrough_apps: list[str] = field(default_factory=list)
    shared_auto_resume_sec: int = 0


@dataclass
class GuiPolicy:
    default_input: Decision = "allow"
    clipboard_read: Decision = "allow"
    clipboard_write: Decision = "allow"
    sensitive_shortcuts: list[str] = field(
        default_factory=lambda: [
            "<Ctrl>q",
            "<Alt>F4",
            "<Ctrl><Alt>Delete",
            "<Super>l",
        ]
    )
    sensitive_shortcut_decision: Decision = "ask"
    app_input_rules: list[AppRule] = field(default_factory=list)


@dataclass
class PolicyEvaluation:
    decision: Decision
    reason: str
    rule_source: str = "default"
    error_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _default_password_manager_rules() -> list[AppRule]:
    return [
        AppRule("*keepass*", "deny", "Password manager blocked from AI reading"),
        AppRule("*1password*", "deny", "Password manager blocked from AI reading"),
        AppRule("*bitwarden*", "deny", "Password manager blocked from AI reading"),
        AppRule("org.gnome.Seahorse*", "deny", "Keyring manager blocked from AI reading"),
    ]


def _default_balanced_command_rules() -> list[PatternRule]:
    return [
        PatternRule(r"(^|[;&|]\s*)sudo\b", "ask", "Privilege escalation requires approval"),
        PatternRule(r"rm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+/(?:\s|$)", "deny", "Refusing recursive delete of root"),
        PatternRule(r"mkfs\b|dd\s+if=.*of=/dev/", "deny", "Destructive disk operation blocked"),
    ]


@dataclass
class PolicyConfig:
    profile: ProfileName = "balanced"
    directories: list[DirectoryRule] = field(default_factory=list)
    console: ConsolePolicy = field(default_factory=ConsolePolicy)
    windows: WindowPolicy = field(default_factory=WindowPolicy)
    gui: GuiPolicy = field(default_factory=GuiPolicy)

    @classmethod
    def for_profile(cls, profile: ProfileName = "balanced") -> PolicyConfig:
        if profile not in VALID_PROFILES:
            raise ValueError(f"Invalid profile: {profile}")

        if profile == "strict":
            return cls(
                profile="strict",
                directories=[],
                console=ConsolePolicy(
                    network="ask",
                    default_command="ask",
                    default_timeout_ms=30000,
                    command_rules=_default_balanced_command_rules(),
                ),
                windows=WindowPolicy(
                    ai_read_scope="flagged_only",
                    app_read_rules=_default_password_manager_rules(),
                    shared_passthrough_apps=[],
                    shared_auto_resume_sec=0,
                ),
                gui=GuiPolicy(
                    default_input="ask",
                    clipboard_read="ask",
                    clipboard_write="ask",
                    sensitive_shortcut_decision="deny",
                    app_input_rules=[],
                ),
            )

        if profile == "autonomous":
            return cls(
                profile="autonomous",
                directories=[],
                console=ConsolePolicy(
                    network="allow",
                    default_command="allow",
                    default_timeout_ms=60000,
                    command_rules=[
                        PatternRule(
                            r"rm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+/(?:\s|$)",
                            "deny",
                            "Refusing recursive delete of root",
                        ),
                    ],
                ),
                windows=WindowPolicy(
                    ai_read_scope="flagged_only",
                    app_read_rules=_default_password_manager_rules(),
                    shared_passthrough_apps=[],
                    shared_auto_resume_sec=0,
                ),
                gui=GuiPolicy(
                    default_input="allow",
                    clipboard_read="allow",
                    clipboard_write="allow",
                    sensitive_shortcut_decision="ask",
                    app_input_rules=[],
                ),
            )

        # balanced (default)
        return cls(
            profile="balanced",
            directories=[],
            console=ConsolePolicy(
                network="allow",
                default_command="allow",
                default_timeout_ms=30000,
                command_rules=_default_balanced_command_rules(),
            ),
            windows=WindowPolicy(
                ai_read_scope="flagged_only",
                app_read_rules=_default_password_manager_rules(),
                shared_passthrough_apps=[],
                shared_auto_resume_sec=0,
            ),
            gui=GuiPolicy(
                default_input="allow",
                clipboard_read="allow",
                clipboard_write="allow",
                sensitive_shortcut_decision="ask",
                app_input_rules=[],
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "directories": [asdict(d) for d in self.directories],
            "console": {
                "network": self.console.network,
                "default_command": self.console.default_command,
                "default_timeout_ms": self.console.default_timeout_ms,
                "command_rules": [asdict(r) for r in self.console.command_rules],
            },
            "windows": {
                "ai_read_scope": self.windows.ai_read_scope,
                "app_read_rules": [asdict(r) for r in self.windows.app_read_rules],
                "shared_passthrough_apps": list(self.windows.shared_passthrough_apps),
                "shared_auto_resume_sec": self.windows.shared_auto_resume_sec,
            },
            "gui": {
                "default_input": self.gui.default_input,
                "clipboard_read": self.gui.clipboard_read,
                "clipboard_write": self.gui.clipboard_write,
                "sensitive_shortcuts": list(self.gui.sensitive_shortcuts),
                "sensitive_shortcut_decision": self.gui.sensitive_shortcut_decision,
                "app_input_rules": [asdict(r) for r in self.gui.app_input_rules],
            },
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PolicyConfig:
        profile_raw = data.get("profile", "balanced")
        profile: ProfileName = profile_raw if profile_raw in VALID_PROFILES else "balanced"
        base = cls.for_profile(profile)

        if "directories" in data:
            dirs: list[DirectoryRule] = []
            for item in data["directories"]:
                mode = item.get("mode", "ro")
                if mode not in VALID_DIR_MODES:
                    raise ValueError(f"Invalid directory mode: {mode}")
                dirs.append(DirectoryRule(path=str(item["path"]), mode=mode))
            base.directories = dirs

        if "console" in data and isinstance(data["console"], dict):
            c = data["console"]
            if "network" in c:
                base.console.network = _check_decision(c["network"], "console.network")
            if "default_command" in c:
                base.console.default_command = _check_decision(c["default_command"], "console.default_command")
            if "default_timeout_ms" in c:
                base.console.default_timeout_ms = max(1000, int(c["default_timeout_ms"]))
            if "command_rules" in c:
                base.console.command_rules = [
                    PatternRule(
                        pattern=str(r["pattern"]),
                        decision=_check_decision(r.get("decision", "ask"), "command_rules.decision"),
                        reason=str(r.get("reason", "")),
                    )
                    for r in c["command_rules"]
                ]

        if "windows" in data and isinstance(data["windows"], dict):
            w = data["windows"]
            if "ai_read_scope" in w:
                scope = w["ai_read_scope"]
                if scope not in VALID_READ_SCOPES:
                    raise ValueError(f"Invalid ai_read_scope: {scope}")
                base.windows.ai_read_scope = scope
            if "app_read_rules" in w:
                base.windows.app_read_rules = [
                    AppRule(
                        app_id_pattern=str(r["app_id_pattern"]),
                        decision=_check_decision(r.get("decision", "deny"), "app_read_rules.decision"),
                        reason=str(r.get("reason", "")),
                    )
                    for r in w["app_read_rules"]
                ]
            if "shared_passthrough_apps" in w:
                base.windows.shared_passthrough_apps = [str(x) for x in w["shared_passthrough_apps"]]
            if "shared_auto_resume_sec" in w:
                base.windows.shared_auto_resume_sec = max(0, int(w["shared_auto_resume_sec"]))

        if "gui" in data and isinstance(data["gui"], dict):
            g = data["gui"]
            if "default_input" in g:
                base.gui.default_input = _check_decision(g["default_input"], "gui.default_input")
            if "clipboard_read" in g:
                base.gui.clipboard_read = _check_decision(g["clipboard_read"], "gui.clipboard_read")
            if "clipboard_write" in g:
                base.gui.clipboard_write = _check_decision(g["clipboard_write"], "gui.clipboard_write")
            if "sensitive_shortcuts" in g:
                base.gui.sensitive_shortcuts = [str(x) for x in g["sensitive_shortcuts"]]
            if "sensitive_shortcut_decision" in g:
                base.gui.sensitive_shortcut_decision = _check_decision(
                    g["sensitive_shortcut_decision"], "gui.sensitive_shortcut_decision"
                )
            if "app_input_rules" in g:
                base.gui.app_input_rules = [
                    AppRule(
                        app_id_pattern=str(r["app_id_pattern"]),
                        decision=_check_decision(r.get("decision", "ask"), "app_input_rules.decision"),
                        reason=str(r.get("reason", "")),
                    )
                    for r in g["app_input_rules"]
                ]

        return base

    def to_toml(self) -> str:
        lines: list[str] = [
            "# Muta AI Desktop Permission Policy",
            "# Decisions: 'allow' | 'ask' | 'deny'",
            "# Profiles:  'strict' | 'balanced' | 'autonomous'",
            f"profile = {_toml_str(self.profile)}",
            "",
            "[console]",
            f"network = {_toml_str(self.console.network)}",
            f"default_command = {_toml_str(self.console.default_command)}",
            f"default_timeout_ms = {self.console.default_timeout_ms}",
            "",
            "[windows]",
            f"ai_read_scope = {_toml_str(self.windows.ai_read_scope)}",
            f"shared_passthrough_apps = {_toml_list(self.windows.shared_passthrough_apps)}",
            f"shared_auto_resume_sec = {self.windows.shared_auto_resume_sec}",
            "",
            "[gui]",
            f"default_input = {_toml_str(self.gui.default_input)}",
            f"clipboard_read = {_toml_str(self.gui.clipboard_read)}",
            f"clipboard_write = {_toml_str(self.gui.clipboard_write)}",
            f"sensitive_shortcuts = {_toml_list(self.gui.sensitive_shortcuts)}",
            f"sensitive_shortcut_decision = {_toml_str(self.gui.sensitive_shortcut_decision)}",
            "",
        ]

        for d in self.directories:
            lines.extend([
                "[[directories]]",
                f"path = {_toml_str(d.path)}",
                f"mode = {_toml_str(d.mode)}",
                "",
            ])

        for r in self.console.command_rules:
            lines.extend([
                "[[console.command_rules]]",
                f"pattern = {_toml_str(r.pattern)}",
                f"decision = {_toml_str(r.decision)}",
                f"reason = {_toml_str(r.reason)}",
                "",
            ])

        for r in self.windows.app_read_rules:
            lines.extend([
                "[[windows.app_read_rules]]",
                f"app_id_pattern = {_toml_str(r.app_id_pattern)}",
                f"decision = {_toml_str(r.decision)}",
                f"reason = {_toml_str(r.reason)}",
                "",
            ])

        for r in self.gui.app_input_rules:
            lines.extend([
                "[[gui.app_input_rules]]",
                f"app_id_pattern = {_toml_str(r.app_id_pattern)}",
                f"decision = {_toml_str(r.decision)}",
                f"reason = {_toml_str(r.reason)}",
                "",
            ])

        return "\n".join(lines).rstrip() + "\n"


def _check_decision(val: Any, field_name: str) -> Decision:
    if val not in VALID_DECISIONS:
        raise ValueError(f"Invalid decision for {field_name}: {val!r}")
    return val


def _toml_str(val: str) -> str:
    return json.dumps(val, ensure_ascii=False)


def _toml_list(vals: list[str]) -> str:
    return "[" + ", ".join(_toml_str(v) for v in vals) + "]"


def _normalize_shortcut(s: str) -> str:
    return re.sub(r"\s+", "", s).lower()


class PolicyEngine:
    """Thread-safe SSOT permission policy engine with hot-reload."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_policy_path()
        self._lock = threading.RLock()
        self._mtime: float | None = None
        self._config: PolicyConfig = PolicyConfig.for_profile("balanced")
        self._listeners: list[Any] = []
        self.load_or_create()

    @property
    def config(self) -> PolicyConfig:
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

    def load_or_create(self) -> PolicyConfig:
        with self._lock:
            if self.path.exists():
                self._load_locked()
            else:
                self._config = PolicyConfig.for_profile("balanced")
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
        raw = self.path.read_bytes()
        data = tomllib.loads(raw.decode("utf-8"))
        self._config = PolicyConfig.from_dict(data)
        self._mtime = self.path.stat().st_mtime

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".toml.tmp")
        tmp.write_text(self._config.to_toml(), encoding="utf-8")
        tmp.replace(self.path)
        self._mtime = self.path.stat().st_mtime

    def update_from_dict(self, data: dict[str, Any]) -> PolicyConfig:
        with self._lock:
            self._config = PolicyConfig.from_dict(data)
            self._save_locked()
            self._notify_listeners()
            return self._config

    def set_profile(self, profile: ProfileName, *, preserve_directories: bool = True) -> PolicyConfig:
        with self._lock:
            old_dirs = list(self._config.directories) if preserve_directories else []
            self._config = PolicyConfig.for_profile(profile)
            self._config.directories = old_dirs
            self._save_locked()
            self._notify_listeners()
            return self._config

    def set_allowed_dirs(self, dirs: list[tuple[str, DirMode]]) -> PolicyConfig:
        with self._lock:
            self.reload_if_changed()
            rules: list[DirectoryRule] = []
            for p, mode in dirs:
                if mode not in VALID_DIR_MODES:
                    raise ValueError(f"Invalid directory mode: {mode}")
                rules.append(DirectoryRule(path=p, mode=mode))
            self._config.directories = rules
            self._save_locked()
            self._notify_listeners()
            return self._config

    def get_allowed_dirs(self) -> list[tuple[str, DirMode]]:
        cfg = self.config
        return [(d.path, d.mode) for d in cfg.directories]

    def evaluate(self, action: str, context: dict[str, Any] | None = None) -> PolicyEvaluation:
        cfg = self.config
        ctx = context or {}

        if action == "console.exec":
            return self._eval_console_exec(cfg, ctx)
        if action == "console.path":
            return self._eval_console_path(cfg, ctx)
        if action == "window.read":
            return self._eval_window_read(cfg, ctx)
        if action == "gui.input":
            return self._eval_gui_input(cfg, ctx)
        if action == "gui.clipboard_read":
            return PolicyEvaluation(cfg.gui.clipboard_read, "Clipboard read policy", "gui.clipboard_read")
        if action == "gui.clipboard_write":
            return PolicyEvaluation(cfg.gui.clipboard_write, "Clipboard write policy", "gui.clipboard_write")

        return PolicyEvaluation("ask", f"Unknown action '{action}' requires approval", "fallback")

    def _eval_console_exec(self, cfg: PolicyConfig, ctx: dict[str, Any]) -> PolicyEvaluation:
        command = str(ctx.get("command", ""))
        for rule in cfg.console.command_rules:
            if re.search(rule.pattern, command):
                return PolicyEvaluation(
                    decision=rule.decision,
                    reason=rule.reason or f"Matched command rule: {rule.pattern}",
                    rule_source=f"console.command_rules:{rule.pattern}",
                    error_code="ERR_PERMISSION_DENIED" if rule.decision == "deny" else None,
                )
        return PolicyEvaluation(
            decision=cfg.console.default_command,
            reason="Default console command policy",
            rule_source="console.default_command",
        )

    def _eval_console_path(self, cfg: PolicyConfig, ctx: dict[str, Any]) -> PolicyEvaluation:
        target = Path(os.path.expanduser(str(ctx.get("path", "")))).resolve(strict=False)
        write = bool(ctx.get("write", False))

        # Most specific matching directory rule wins (longest path parts).
        best_rule: DirectoryRule | None = None
        best_depth = -1
        for rule in cfg.directories:
            rp = rule.normalized_path()
            if target == rp or rp in target.parents:
                depth = len(rp.parts)
                if depth > best_depth:
                    best_depth = depth
                    best_rule = rule

        if best_rule is None:
            return PolicyEvaluation(
                "ask",
                f"Path '{target}' is outside allowed directories",
                "directories:unmatched",
                error_code="ERR_PERMISSION_DENIED",
            )
        if best_rule.mode == "deny":
            return PolicyEvaluation(
                "deny",
                f"Path '{target}' is explicitly denied by rule '{best_rule.path}'",
                f"directories:{best_rule.path}",
                error_code="ERR_PERMISSION_DENIED",
            )
        if write and best_rule.mode == "ro":
            return PolicyEvaluation(
                "ask",
                f"Write requested on read-only path '{best_rule.path}'",
                f"directories:{best_rule.path}",
                error_code="ERR_PERMISSION_DENIED",
            )
        return PolicyEvaluation(
            "allow",
            f"Path permitted ({best_rule.mode}) by rule '{best_rule.path}'",
            f"directories:{best_rule.path}",
        )

    def _eval_window_read(self, cfg: PolicyConfig, ctx: dict[str, Any]) -> PolicyEvaluation:
        owner = str(ctx.get("owner", "OWNER_USER"))
        readable = bool(ctx.get("readable", False))
        app_id = str(ctx.get("app_id", ""))

        # App-level rules take priority (e.g. password managers are always denied even under all_windows)
        if app_id:
            for rule in cfg.windows.app_read_rules:
                if fnmatch.fnmatchcase(app_id.lower(), rule.app_id_pattern.lower()):
                    return PolicyEvaluation(
                        decision=rule.decision,
                        reason=rule.reason or f"Matched app read rule: {rule.app_id_pattern}",
                        rule_source=f"windows.app_read_rules:{rule.app_id_pattern}",
                        error_code="ERR_PERMISSION_DENIED" if rule.decision == "deny" else None,
                    )

        if owner in ("OWNER_AI", "OWNER_SHARED"):
            return PolicyEvaluation("allow", f"Window owned by {owner}", "window.owner")

        if cfg.windows.ai_read_scope == "all_windows" or readable:
            return PolicyEvaluation("allow", "Window readable by policy/flag", "window.read_scope")

        return PolicyEvaluation(
            "deny",
            "OWNER_USER window is not flagged ai_readable",
            "window.read_scope",
            error_code="ERR_PERMISSION_DENIED",
        )

    def _eval_gui_input(self, cfg: PolicyConfig, ctx: dict[str, Any]) -> PolicyEvaluation:
        owner = str(ctx.get("owner", "OWNER_USER"))
        paused = bool(ctx.get("paused", False))
        app_id = str(ctx.get("app_id", ""))
        is_password_field = bool(ctx.get("is_password_field", False))
        keys = str(ctx.get("keys", ""))

        # Unconditional security boundaries enforced regardless of profile
        if is_password_field:
            return PolicyEvaluation(
                "deny",
                "Password / sensitive field access is unconditionally blocked",
                "hard_invariant:password_field",
                error_code="ERR_PERMISSION_DENIED",
            )
        if owner == "OWNER_USER":
            return PolicyEvaluation(
                "deny",
                "Input injection into OWNER_USER window is unconditionally blocked",
                "hard_invariant:owner_user",
                error_code="ERR_PERMISSION_DENIED",
            )
        if owner == "OWNER_SHARED" and paused:
            return PolicyEvaluation(
                "deny",
                "OWNER_SHARED window is paused due to user intervention",
                "hard_invariant:paused_by_user",
                error_code="ERR_PAUSED_BY_USER",
            )

        if keys:
            norm = _normalize_shortcut(keys)
            for sc in cfg.gui.sensitive_shortcuts:
                if _normalize_shortcut(sc) == norm:
                    return PolicyEvaluation(
                        decision=cfg.gui.sensitive_shortcut_decision,
                        reason=f"Sensitive shortcut '{sc}' matched",
                        rule_source=f"gui.sensitive_shortcuts:{sc}",
                        error_code="ERR_PERMISSION_DENIED"
                        if cfg.gui.sensitive_shortcut_decision == "deny"
                        else None,
                    )

        if app_id:
            for rule in cfg.gui.app_input_rules:
                if fnmatch.fnmatchcase(app_id.lower(), rule.app_id_pattern.lower()):
                    return PolicyEvaluation(
                        decision=rule.decision,
                        reason=rule.reason or f"Matched app input rule: {rule.app_id_pattern}",
                        rule_source=f"gui.app_input_rules:{rule.app_id_pattern}",
                        error_code="ERR_PERMISSION_DENIED" if rule.decision == "deny" else None,
                    )

        return PolicyEvaluation(
            decision=cfg.gui.default_input,
            reason="Default GUI input policy",
            rule_source="gui.default_input",
        )
