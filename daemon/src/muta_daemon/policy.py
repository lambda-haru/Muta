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
SandboxDirMode = Literal["rw", "ro"]
HandoverMode = Literal["ask", "sandbox_clone", "direct"]
InheritMode = Literal["off", "sandboxed_only", "all_ai_spawned"]
ProfileName = Literal["strict", "balanced", "autonomous"]
ReadScope = Literal["flagged_only", "all_windows"]
UiLanguage = Literal["auto", "ja", "en"]
SidebarMode = Literal["overlay", "push"]
BoostSandboxMode = Literal["follow_policy", "home_plus_policy", "unrestricted"]

VALID_DECISIONS = {"allow", "ask", "deny"}
VALID_DIR_MODES = {"rw", "ro", "deny"}
VALID_SANDBOX_DIR_MODES = {"rw", "ro"}
VALID_HANDOVER_MODES = {"ask", "sandbox_clone", "direct"}
VALID_INHERIT_MODES = {"off", "sandboxed_only", "all_ai_spawned"}
VALID_PROFILES = {"strict", "balanced", "autonomous"}
VALID_READ_SCOPES = {"flagged_only", "all_windows"}
VALID_UI_LANGUAGES = {"auto", "ja", "en"}
VALID_SIDEBAR_MODES = {"overlay", "push"}
VALID_BOOST_SANDBOX_MODES = {"follow_policy", "home_plus_policy", "unrestricted"}

# Applications unconditionally excluded from AI read and input (cannot be overridden by profile)
HARD_PROTECTED_APPS: tuple[str, ...] = (
    "org.muta.aidesktop.settings*",
    "*muta-settings*",
    "*gcr-prompter*",
    "*polkit*authentication-agent*",
)

# Sensitive relative paths that are files (vs directories) under $HOME
_SENSITIVE_HOME_FILES: frozenset[str] = frozenset({
    ".bashrc",
    ".bash_profile",
    ".bash_login",
    ".bash_logout",
    ".profile",
    ".zshrc",
    ".zshenv",
    ".zprofile",
    ".zlogin",
    ".xprofile",
    ".inputrc",
    ".gitconfig",
    ".netrc",
    ".git-credentials",
    ".npmrc",
    ".pypirc",
})

# Auto-execution / session persistence subpaths that MUST be masked even when not yet
# created on disk whenever $HOME (or their ancestor) is mounted RW (SEC-03 / SEC-16).
_WRITABLE_HOME_PERSISTENCE_DIRS: frozenset[str] = frozenset({
    ".ssh",
    ".config/systemd",
    ".config/autostart",
    ".config/environment.d",
    ".config/git",
    ".config/xdg-desktop-portal",
    ".local/bin",
    ".local/share/dbus-1",
    ".local/share/gnome-shell",
    ".local/share/applications",
})

_WRITABLE_HOME_PERSISTENCE_FILES: frozenset[str] = frozenset({
    ".bashrc",
    ".bash_profile",
    ".bash_login",
    ".bash_logout",
    ".profile",
    ".zshrc",
    ".zshenv",
    ".zprofile",
    ".zlogin",
    ".xprofile",
    ".inputrc",
    ".gitconfig",
})

# Login bash reads ~/.bash_profile or ~/.bash_login BEFORE ~/.profile and stops at the
# first match; initializing them with a ~/.profile delegation guard preserves Ubuntu login behavior.
_LOGIN_PROFILE_DELEGATION_FILES: frozenset[str] = frozenset({
    ".bash_profile",
    ".bash_login",
})
_LOGIN_PROFILE_DELEGATION_TEXT = (
    "# Muta sandbox protection mountpoint (delegates to ~/.profile)\n"
    'if [ -r "$HOME/.profile" ]; then\n'
    '  . "$HOME/.profile"\n'
    "fi\n"
)

_DIR_MODE_SORT_ORDER: dict[str, int] = {"rw": 0, "ro": 1, "deny": 2}


def write_private_text(path: Path, text: str) -> None:
    """Atomically write text to `path` with parent 0700 and file 0600 permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(text)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.replace(tmp, path)


def append_private_line(path: Path, line: str) -> None:
    """Append a single line to `path`, ensuring parent 0700 and file 0600 permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except OSError:
        pass
    with os.fdopen(fd, "a", encoding="utf-8") as fp:
        fp.write(line)


def mask_privilege_escalation_binaries(args: list[str]) -> None:
    """Mask setuid / privilege-escalation binaries inside bwrap namespaces."""
    import shutil

    seen: set[str] = set()
    for bin_name in ("sudo", "pkexec", "su"):
        found = shutil.which(bin_name)
        if not found:
            continue
        real = str(Path(found).resolve())
        if real not in seen and Path(real).exists():
            seen.add(real)
            args.extend(["--ro-bind", "/dev/null", real])


def append_bwrap_directory_mounts(
    args: list[str],
    rules: list["DirectoryRule"],
    *,
    home_dir: Path,
    mask_sensitive: bool,
    sensitive_home_dirs: list[str],
    allow_write: bool = True,
) -> tuple[str | None, bool]:
    """Append depth/mode-sorted bwrap bind/tmpfs mounts + $HOME sensitive masking.

    Returns (first_allowed_dir, home_covered).
    """
    sorted_rules = sorted(
        rules,
        key=lambda r: (len(r.normalized_path().parts), _DIR_MODE_SORT_ORDER.get(r.mode, 9)),
    )
    first_allowed_dir: str | None = None
    home_covered = False
    home_resolved = home_dir.resolve()

    mounted_roots: list[Path] = []
    writable_roots: list[Path] = []
    for rule in sorted_rules:
        resolved = rule.normalized_path()
        target = str(resolved)
        if rule.mode == "deny":
            if resolved.is_file() or resolved.is_symlink():
                args.extend(["--ro-bind", "/dev/null", target])
            elif resolved.exists():
                args.extend(["--tmpfs", target, "--remount-ro", target])
        elif resolved.exists():
            if first_allowed_dir is None:
                first_allowed_dir = target
            is_rw = rule.mode == "rw" and allow_write
            flag = "--bind" if is_rw else "--ro-bind"
            args.extend([flag, target, target])
            mounted_roots.append(resolved)
            if is_rw:
                writable_roots.append(resolved)
            try:
                home_resolved.relative_to(resolved)
                home_covered = True
            except ValueError:
                pass

    if home_covered and mask_sensitive:
        seen_masked: set[str] = set()
        # Always include mandatory persistence paths even when loading an older policy.toml (SEC-16)
        ordered_rels: list[str] = list(sensitive_home_dirs)
        existing_rel_set = {r.strip().lstrip("/") for r in ordered_rels if r.strip()}
        for mandatory in (*sorted(_WRITABLE_HOME_PERSISTENCE_DIRS), *sorted(_WRITABLE_HOME_PERSISTENCE_FILES)):
            if mandatory not in existing_rel_set:
                ordered_rels.append(mandatory)
                existing_rel_set.add(mandatory)

        def _under_any(p: Path, roots: list[Path]) -> bool:
            return any(p == r or r in p.parents for r in roots)

        def _ensure_persistence_target(target_path: Path, rel_key: str) -> None:
            if rel_key in _WRITABLE_HOME_PERSISTENCE_DIRS:
                try:
                    target_path.mkdir(parents=True, exist_ok=True)
                    os.chmod(target_path, 0o700)
                except OSError:
                    pass
            elif rel_key in _WRITABLE_HOME_PERSISTENCE_FILES:
                try:
                    init_txt = (
                        _LOGIN_PROFILE_DELEGATION_TEXT
                        if rel_key in _LOGIN_PROFILE_DELEGATION_FILES
                        else ""
                    )
                    write_private_text(target_path, init_txt)
                except OSError:
                    pass

        for rel in ordered_rels:
            rel_clean = rel.strip().lstrip("/")
            if not rel_clean:
                continue
            sp_raw = home_resolved / rel_clean
            raw_is_link = sp_raw.is_symlink()
            if not sp_raw.exists() and not raw_is_link:
                # Under RO $HOME, never emit non-existent mountpoints (would crash bwrap with EROFS).
                # Under RW $HOME, ensure & mask only auto-execution persistence dirs/files (SEC-16)
                # while leaving optional tool dirs (.aws, .kube, etc.) untouched to avoid clutter.
                if _under_any(sp_raw, writable_roots) and (
                    rel_clean in _WRITABLE_HOME_PERSISTENCE_DIRS
                    or rel_clean in _WRITABLE_HOME_PERSISTENCE_FILES
                ):
                    _ensure_persistence_target(sp_raw, rel_clean)
                if not sp_raw.exists():
                    continue

            sp = sp_raw.resolve(strict=False)
            if raw_is_link:
                # Only mask a symlink target if the target itself is inside a mounted root;
                # otherwise the target is already unreachable inside the sandbox.
                if not _under_any(sp, mounted_roots):
                    continue
                if not sp.exists() and _under_any(sp, writable_roots):
                    _ensure_persistence_target(sp, rel_clean)
                if not sp.exists():
                    continue

            sp_str = str(sp)
            if sp_str in seen_masked:
                continue
            seen_masked.add(sp_str)
            if sp.is_file():
                args.extend(["--ro-bind", "/dev/null", sp_str])
            elif sp.is_dir():
                args.extend(["--tmpfs", sp_str, "--remount-ro", sp_str])

    return first_allowed_dir, home_covered


_USER_FONT_RO_DIRS: tuple[str, ...] = (
    ".local/share/fonts",
    ".fonts",
    ".config/fontconfig",
    ".cache/fontconfig",
)
_USER_FONT_RO_FILES: tuple[str, ...] = (
    ".fonts.conf",
)


def _bwrap_args_cover_path(args: list[str], target: Path) -> bool:
    """Return True if any `--bind` / `--ro-bind` destination in `args` equals or contains `target`."""
    i = 0
    n = len(args)
    while i < n:
        tok = args[i]
        if tok in ("--bind", "--ro-bind", "--bind-try", "--ro-bind-try") and i + 2 < n:
            dest = Path(args[i + 2]).resolve(strict=False)
            if target == dest or dest in target.parents:
                return True
            i += 3
            continue
        i += 1
    return False


def append_bwrap_gui_font_mounts(
    args: list[str],
    *,
    home_dir: Path,
    home_covered: bool,
) -> None:
    """Expose system & user fonts + fontconfig config/cache RO for sandboxed GUI apps.

    - System fontconfig cache (`/var/cache/fontconfig`) is mounted RO when present.
    - When `$HOME` is NOT bind-mounted (`home_covered=False`), user font directories and
      fontconfig config/cache (`~/.local/share/fonts`, `~/.fonts`, `~/.config/fontconfig`,
      `~/.cache/fontconfig`, `~/.fonts.conf`) are mounted read-only so user-installed fonts
      (e.g. Nerd Fonts, CJK monospace fonts) referenced by dconf/GTK/terminal profiles resolve
      identically to the host instead of falling back to proportional sans-serif in VTE.
    - When `$HOME` IS bind-mounted (`home_covered=True`):
      * If any user font/fontconfig path resolves via symlink outside `$HOME` (e.g.
        `~/.cache -> /mnt/data/.cache`) and its resolved target is not already mounted, bind
        that resolved target RO so the symlink is not dangling inside the sandbox.
      * Overlay `~/.cache/dconf` (using its resolved target path so symlinked `~/.cache`
        works cleanly) with a private writable `--tmpfs` so `dconf` reads settings without
        errors even when `$HOME` is mounted read-only and never writes to the host cache.
    """
    home_resolved = home_dir.resolve()
    if Path("/var/cache/fontconfig").is_dir() and "/var/cache/fontconfig" not in args:
        args.extend(["--ro-bind", "/var/cache/fontconfig", "/var/cache/fontconfig"])

    if not home_covered:
        for rel in _USER_FONT_RO_DIRS:
            dst = home_resolved / rel
            if dst.is_dir():
                src = dst.resolve(strict=False)
                if src.is_dir():
                    args.extend(["--ro-bind", str(src), str(dst)])
        for rel in _USER_FONT_RO_FILES:
            dst = home_resolved / rel
            if dst.is_file():
                src = dst.resolve(strict=False)
                if src.is_file():
                    args.extend(["--ro-bind", str(src), str(dst)])
    else:
        for rel in _USER_FONT_RO_DIRS:
            dst = home_resolved / rel
            if dst.is_dir():
                src = dst.resolve(strict=False)
                if src.is_dir() and not _bwrap_args_cover_path(args, src):
                    args.extend(["--ro-bind", str(src), str(src)])
        for rel in _USER_FONT_RO_FILES:
            dst = home_resolved / rel
            if dst.is_file():
                src = dst.resolve(strict=False)
                if src.is_file() and not _bwrap_args_cover_path(args, src):
                    args.extend(["--ro-bind", str(src), str(src)])
        dconf_cache = home_resolved / ".cache" / "dconf"
        if dconf_cache.is_dir():
            dconf_cache_real = dconf_cache.resolve(strict=False)
            args.extend(["--tmpfs", str(dconf_cache_real)])


def is_hard_protected_app(app_id: str) -> bool:
    low = (app_id or "").strip().lower()
    if not low:
        return False
    return any(fnmatch.fnmatchcase(low, pat) for pat in HARD_PROTECTED_APPS)


def _default_high_privilege_apps() -> list[str]:
    return [
        "org.gnome.Nautilus*",
        "*nautilus*",
        "org.gnome.Ptyxis*",
        "*ptyxis*",
        "org.gnome.Console*",
        "*kgx*",
        "org.gnome.Terminal*",
        "com.mitchellh.ghostty*",
        "org.wezfurlong.wezterm*",
        "*alacritty*",
        "*kitty*",
        "*foot*",
        "*konsole*",
        "xterm*",
    ]


def _default_sensitive_home_dirs() -> list[str]:
    return [
        # Credentials & secret stores
        ".ssh",
        ".gnupg",
        ".aws",
        ".local/share/keyrings",
        ".config/muta",
        ".gemini",
        ".claude",
        ".codex",
        ".config/gcloud",
        ".kube",
        ".docker",
        ".netrc",
        ".git-credentials",
        ".npmrc",
        ".pypirc",
        # Session persistence / host-escape vectors when $HOME is mounted RW
        ".bashrc",
        ".bash_profile",
        ".bash_login",
        ".bash_logout",
        ".profile",
        ".zshrc",
        ".zshenv",
        ".zprofile",
        ".zlogin",
        ".xprofile",
        ".inputrc",
        ".gitconfig",
        ".config/systemd",
        ".config/environment.d",
        ".config/git",
        ".local/share/dbus-1",
        ".config/autostart",
        ".local/share/gnome-shell",
        ".local/share/applications",
        ".local/bin",
        ".config/xdg-desktop-portal",
    ]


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
    ai_overlay_default: bool = True
    app_read_rules: list[AppRule] = field(default_factory=list)
    shared_passthrough_apps: list[str] = field(default_factory=list)
    shared_auto_resume_sec: int = 0
    nautilus_handover_mode: HandoverMode = "ask"
    terminal_handover_mode: HandoverMode = "ask"
    sandbox_default_dir_mode: SandboxDirMode = "rw"
    apply_handover_to_shared: bool = True
    warn_high_privilege_confirm: bool = True
    warn_high_privilege_badge: bool = True
    mask_sensitive_home_dirs: bool = True
    sensitive_home_dirs: list[str] = field(default_factory=_default_sensitive_home_dirs)
    high_privilege_apps: list[str] = field(default_factory=_default_high_privilege_apps)
    inherit_ai_spawned_windows: InheritMode = "sandboxed_only"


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
        PatternRule(
            r"(?:^|[;&|(`\s])(?:(?:/usr)?/bin/)?\\?(?:sudo|pkexec|su)\b",
            "ask",
            "Privilege escalation requires approval",
        ),
        PatternRule(
            r"\brm\b[^\n;|&]*(?:(?:-[a-zA-Z]*r[a-zA-Z]*f|-[a-zA-Z]*f[a-zA-Z]*r|--recursive[^\n;|&]*--force|--force[^\n;|&]*--recursive|-r\s+-f|-f\s+-r)[^\n;|&]*\s+/+(?:\*|\s|$|;|&))",
            "deny",
            "Refusing recursive delete of root",
        ),
        PatternRule(r"\bmkfs\b|\bdd\s+[^\n;|&]*of=/dev/", "deny", "Destructive disk operation blocked"),
    ]


@dataclass
class UiPolicy:
    language: UiLanguage = "auto"
    sidebar_mode: SidebarMode = "overlay"
    overlay_pinned: bool = False
    sidebar_width: int = 380
    font_size: int = 12


@dataclass
class AgentPolicy:
    driver: str = ""
    model: str = ""
    timeout_sec: int = 0
    openai_base_url: str = "http://127.0.0.1:8080/v1"
    claude_base_url: str = "https://api.anthropic.com"
    autonomous_default: bool = False
    autonomous_max_cycles: int = 10
    max_parallel_threads: int = 3
    history_ttl_days: int = 30


@dataclass
class BoostPolicy:
    sandbox_mode: BoostSandboxMode = "follow_policy"


@dataclass
class PolicyConfig:
    profile: ProfileName = "balanced"
    ui: UiPolicy = field(default_factory=UiPolicy)
    agent: AgentPolicy = field(default_factory=AgentPolicy)
    boost: BoostPolicy = field(default_factory=BoostPolicy)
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
                    ai_overlay_default=False,
                    app_read_rules=_default_password_manager_rules(),
                    shared_passthrough_apps=[],
                    shared_auto_resume_sec=0,
                    nautilus_handover_mode="sandbox_clone",
                    terminal_handover_mode="sandbox_clone",
                    sandbox_default_dir_mode="ro",
                    apply_handover_to_shared=True,
                    warn_high_privilege_confirm=True,
                    warn_high_privilege_badge=True,
                    mask_sensitive_home_dirs=True,
                    inherit_ai_spawned_windows="sandboxed_only",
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
                        r
                        for r in _default_balanced_command_rules()
                        if r.decision == "deny"
                    ],
                ),
                windows=WindowPolicy(
                    ai_read_scope="flagged_only",
                    ai_overlay_default=True,
                    app_read_rules=_default_password_manager_rules(),
                    shared_passthrough_apps=[],
                    shared_auto_resume_sec=0,
                    nautilus_handover_mode="ask",
                    terminal_handover_mode="ask",
                    sandbox_default_dir_mode="rw",
                    apply_handover_to_shared=True,
                    warn_high_privilege_confirm=False,
                    warn_high_privilege_badge=True,
                    mask_sensitive_home_dirs=True,
                    inherit_ai_spawned_windows="all_ai_spawned",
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
                ai_overlay_default=True,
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
            "ui": {
                "language": self.ui.language,
                "sidebar_mode": self.ui.sidebar_mode,
                "overlay_pinned": self.ui.overlay_pinned,
                "sidebar_width": self.ui.sidebar_width,
                "font_size": self.ui.font_size,
            },
            "agent": {
                "driver": self.agent.driver,
                "model": self.agent.model,
                "timeout_sec": self.agent.timeout_sec,
                "openai_base_url": self.agent.openai_base_url,
                "claude_base_url": self.agent.claude_base_url,
                "autonomous_default": self.agent.autonomous_default,
                "max_parallel_threads": self.agent.max_parallel_threads,
                "history_ttl_days": self.agent.history_ttl_days,
            },
            "boost": {
                "sandbox_mode": self.boost.sandbox_mode,
            },
            "directories": [asdict(d) for d in self.directories],
            "console": {
                "network": self.console.network,
                "default_command": self.console.default_command,
                "default_timeout_ms": self.console.default_timeout_ms,
                "command_rules": [asdict(r) for r in self.console.command_rules],
            },
            "windows": {
                "ai_read_scope": self.windows.ai_read_scope,
                "ai_overlay_default": self.windows.ai_overlay_default,
                "app_read_rules": [asdict(r) for r in self.windows.app_read_rules],
                "shared_passthrough_apps": list(self.windows.shared_passthrough_apps),
                "shared_auto_resume_sec": self.windows.shared_auto_resume_sec,
                "nautilus_handover_mode": self.windows.nautilus_handover_mode,
                "terminal_handover_mode": self.windows.terminal_handover_mode,
                "sandbox_default_dir_mode": self.windows.sandbox_default_dir_mode,
                "apply_handover_to_shared": self.windows.apply_handover_to_shared,
                "warn_high_privilege_confirm": self.windows.warn_high_privilege_confirm,
                "warn_high_privilege_badge": self.windows.warn_high_privilege_badge,
                "mask_sensitive_home_dirs": self.windows.mask_sensitive_home_dirs,
                "sensitive_home_dirs": list(self.windows.sensitive_home_dirs),
                "high_privilege_apps": list(self.windows.high_privilege_apps),
                "inherit_ai_spawned_windows": self.windows.inherit_ai_spawned_windows,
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

        if "ui" in data and isinstance(data["ui"], dict):
            u = data["ui"]
            if "language" in u:
                lang = str(u["language"])
                if lang not in VALID_UI_LANGUAGES:
                    raise ValueError(f"Invalid ui.language: {lang}")
                base.ui.language = lang  # type: ignore[assignment]
            if "sidebar_mode" in u:
                sm = str(u["sidebar_mode"])
                if sm not in VALID_SIDEBAR_MODES:
                    raise ValueError(f"Invalid ui.sidebar_mode: {sm}")
                base.ui.sidebar_mode = sm  # type: ignore[assignment]
            if "overlay_pinned" in u:
                base.ui.overlay_pinned = bool(u["overlay_pinned"])
            if "sidebar_width" in u:
                base.ui.sidebar_width = max(280, min(720, int(u["sidebar_width"])))
            if "font_size" in u:
                base.ui.font_size = max(10, min(20, int(u["font_size"])))

        if "agent" in data and isinstance(data["agent"], dict):
            a = data["agent"]
            if "driver" in a:
                base.agent.driver = str(a["driver"]).strip()
            if "model" in a:
                base.agent.model = str(a["model"]).strip()
            if "timeout_sec" in a:
                base.agent.timeout_sec = max(0, int(a["timeout_sec"]))
            if "openai_base_url" in a:
                val = str(a["openai_base_url"]).strip()
                if val:
                    base.agent.openai_base_url = val
            if "claude_base_url" in a:
                val = str(a["claude_base_url"]).strip()
                if val:
                    base.agent.claude_base_url = val
            if "autonomous_default" in a:
                base.agent.autonomous_default = bool(a["autonomous_default"])
            if "autonomous_max_cycles" in a:
                base.agent.autonomous_max_cycles = max(0, min(100, int(a["autonomous_max_cycles"])))
            if "max_parallel_threads" in a:
                base.agent.max_parallel_threads = max(1, min(10, int(a["max_parallel_threads"])))
            if "history_ttl_days" in a:
                base.agent.history_ttl_days = max(0, min(3650, int(a["history_ttl_days"])))

        if "boost" in data and isinstance(data["boost"], dict):
            b = data["boost"]
            if "sandbox_mode" in b:
                bm = str(b["sandbox_mode"]).strip()
                if bm not in VALID_BOOST_SANDBOX_MODES:
                    raise ValueError(f"Invalid boost.sandbox_mode: {bm}")
                base.boost.sandbox_mode = bm  # type: ignore[assignment]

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
            if "ai_overlay_default" in w:
                base.windows.ai_overlay_default = bool(w["ai_overlay_default"])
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
            if "nautilus_handover_mode" in w:
                m = str(w["nautilus_handover_mode"])
                if m not in VALID_HANDOVER_MODES:
                    raise ValueError(f"Invalid nautilus_handover_mode: {m}")
                base.windows.nautilus_handover_mode = m  # type: ignore[assignment]
            if "terminal_handover_mode" in w:
                m = str(w["terminal_handover_mode"])
                if m not in VALID_HANDOVER_MODES:
                    raise ValueError(f"Invalid terminal_handover_mode: {m}")
                base.windows.terminal_handover_mode = m  # type: ignore[assignment]
            if "sandbox_default_dir_mode" in w:
                dm = str(w["sandbox_default_dir_mode"])
                if dm not in VALID_SANDBOX_DIR_MODES:
                    raise ValueError(f"Invalid sandbox_default_dir_mode: {dm}")
                base.windows.sandbox_default_dir_mode = dm  # type: ignore[assignment]
            if "apply_handover_to_shared" in w:
                base.windows.apply_handover_to_shared = bool(w["apply_handover_to_shared"])
            if "warn_high_privilege_confirm" in w:
                base.windows.warn_high_privilege_confirm = bool(w["warn_high_privilege_confirm"])
            if "warn_high_privilege_badge" in w:
                base.windows.warn_high_privilege_badge = bool(w["warn_high_privilege_badge"])
            if "mask_sensitive_home_dirs" in w:
                base.windows.mask_sensitive_home_dirs = bool(w["mask_sensitive_home_dirs"])
            if "sensitive_home_dirs" in w:
                base.windows.sensitive_home_dirs = [str(x) for x in w["sensitive_home_dirs"]]
            if "high_privilege_apps" in w:
                base.windows.high_privilege_apps = [str(x) for x in w["high_privilege_apps"]]
            if "inherit_ai_spawned_windows" in w:
                im = str(w["inherit_ai_spawned_windows"])
                if im not in VALID_INHERIT_MODES:
                    raise ValueError(f"Invalid inherit_ai_spawned_windows: {im}")
                base.windows.inherit_ai_spawned_windows = im  # type: ignore[assignment]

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
            "[ui]",
            f"language = {_toml_str(self.ui.language)}",
            f"sidebar_mode = {_toml_str(self.ui.sidebar_mode)}",
            f"overlay_pinned = {'true' if self.ui.overlay_pinned else 'false'}",
            f"sidebar_width = {self.ui.sidebar_width}",
            f"font_size = {self.ui.font_size}",
            "",
            "[agent]",
            f"driver = {_toml_str(self.agent.driver)}",
            f"model = {_toml_str(self.agent.model)}",
            f"timeout_sec = {self.agent.timeout_sec}",
            f"openai_base_url = {_toml_str(self.agent.openai_base_url)}",
            f"claude_base_url = {_toml_str(self.agent.claude_base_url)}",
            f"autonomous_default = {'true' if self.agent.autonomous_default else 'false'}",
            f"autonomous_max_cycles = {self.agent.autonomous_max_cycles}",
            f"max_parallel_threads = {self.agent.max_parallel_threads}",
            f"history_ttl_days = {self.agent.history_ttl_days}",
            "",
            "[boost]",
            f"sandbox_mode = {_toml_str(self.boost.sandbox_mode)}",
            "",
            "[console]",
            f"network = {_toml_str(self.console.network)}",
            f"default_command = {_toml_str(self.console.default_command)}",
            f"default_timeout_ms = {self.console.default_timeout_ms}",
            "",
            "[windows]",
            f"ai_read_scope = {_toml_str(self.windows.ai_read_scope)}",
            f"ai_overlay_default = {'true' if self.windows.ai_overlay_default else 'false'}",
            f"shared_passthrough_apps = {_toml_list(self.windows.shared_passthrough_apps)}",
            f"shared_auto_resume_sec = {self.windows.shared_auto_resume_sec}",
            f"nautilus_handover_mode = {_toml_str(self.windows.nautilus_handover_mode)}",
            f"terminal_handover_mode = {_toml_str(self.windows.terminal_handover_mode)}",
            f"sandbox_default_dir_mode = {_toml_str(self.windows.sandbox_default_dir_mode)}",
            f"apply_handover_to_shared = {'true' if self.windows.apply_handover_to_shared else 'false'}",
            f"warn_high_privilege_confirm = {'true' if self.windows.warn_high_privilege_confirm else 'false'}",
            f"warn_high_privilege_badge = {'true' if self.windows.warn_high_privilege_badge else 'false'}",
            f"mask_sensitive_home_dirs = {'true' if self.windows.mask_sensitive_home_dirs else 'false'}",
            f"sensitive_home_dirs = {_toml_list(self.windows.sensitive_home_dirs)}",
            f"high_privilege_apps = {_toml_list(self.windows.high_privilege_apps)}",
            f"inherit_ai_spawned_windows = {_toml_str(self.windows.inherit_ai_spawned_windows)}",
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
    raw = re.sub(r"\s+", "", s).lower()
    if not raw:
        return ""
    # Normalize both `<Ctrl><Alt>Delete` and `Control_L+Alt_L+Delete` into canonical `<alt><ctrl>delete`
    mod_aliases = {
        "ctrl": "<ctrl>",
        "control": "<ctrl>",
        "control_l": "<ctrl>",
        "control_r": "<ctrl>",
        "alt": "<alt>",
        "alt_l": "<alt>",
        "alt_r": "<alt>",
        "shift": "<shift>",
        "shift_l": "<shift>",
        "shift_r": "<shift>",
        "super": "<super>",
        "super_l": "<super>",
        "super_r": "<super>",
        "meta": "<super>",
    }
    tokens: list[str] = []
    if "<" in raw and ">" in raw:
        parts = [p for p in re.split(r"(<[^>]+>)", raw) if p]
        for p in parts:
            if p.startswith("<") and p.endswith(">"):
                inner = p[1:-1]
                tokens.append(mod_aliases.get(inner, f"<{inner}>"))
            else:
                tokens.append(p)
    else:
        for p in [x for x in raw.split("+") if x]:
            tokens.append(mod_aliases.get(p, p))
    mods = sorted(t for t in tokens if t.startswith("<") and t.endswith(">"))
    keys = [t for t in tokens if not (t.startswith("<") and t.endswith(">"))]
    return "".join(mods) + "+".join(keys)


def format_shortcut_keys(keys: list[Any]) -> str:
    """Format a key sequence (names or XKB keyvals) into a normalized shortcut string."""
    keyval_names = {
        0xFFE3: "Control_L",
        0xFFE4: "Control_R",
        0xFFE9: "Alt_L",
        0xFFEA: "Alt_R",
        0xFFE1: "Shift_L",
        0xFFE2: "Shift_R",
        0xFFEB: "Super_L",
        0xFFEC: "Super_R",
        0xFFE7: "Meta",
        0xFFFF: "Delete",
        0xFF0D: "Return",
        0xFF1B: "Escape",
        0xFF09: "Tab",
        **{0xFFBD + i: f"F{i}" for i in range(1, 13)},
    }
    parts: list[str] = []
    for k in keys:
        if isinstance(k, int):
            if k in keyval_names:
                parts.append(keyval_names[k])
            elif 32 <= k <= 126:
                parts.append(chr(k))
            else:
                parts.append(hex(k))
        else:
            s = str(k).strip()
            if s:
                parts.append(s)
    return "+".join(parts)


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
        write_private_text(self.path, self._config.to_toml())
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
            old_ui = UiPolicy(
                language=self._config.ui.language,
                sidebar_mode=self._config.ui.sidebar_mode,
                overlay_pinned=self._config.ui.overlay_pinned,
                sidebar_width=self._config.ui.sidebar_width,
                font_size=self._config.ui.font_size,
            )
            old_agent = AgentPolicy(
                driver=self._config.agent.driver,
                model=self._config.agent.model,
                timeout_sec=self._config.agent.timeout_sec,
                openai_base_url=self._config.agent.openai_base_url,
                claude_base_url=self._config.agent.claude_base_url,
                autonomous_default=self._config.agent.autonomous_default,
                max_parallel_threads=self._config.agent.max_parallel_threads,
                history_ttl_days=self._config.agent.history_ttl_days,
            )
            old_boost = BoostPolicy(sandbox_mode=self._config.boost.sandbox_mode)
            self._config = PolicyConfig.for_profile(profile)
            self._config.directories = old_dirs
            self._config.ui = old_ui
            self._config.agent = old_agent
            self._config.boost = old_boost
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
        if action == "gui.overlay":
            return self._eval_gui_overlay(cfg, ctx)
        if action == "gui.shortcut":
            return self._eval_gui_shortcut(cfg, ctx)
        if action == "gui.clipboard_read":
            return PolicyEvaluation(cfg.gui.clipboard_read, "Clipboard read policy", "gui.clipboard_read")
        if action == "gui.clipboard_write":
            return PolicyEvaluation(cfg.gui.clipboard_write, "Clipboard write policy", "gui.clipboard_write")

        return PolicyEvaluation("ask", f"Unknown action '{action}' requires approval", "fallback")

    def _eval_gui_shortcut(self, cfg: PolicyConfig, ctx: dict[str, Any]) -> PolicyEvaluation:
        raw_keys = str(ctx.get("keys") or ctx.get("shortcut") or "")
        if raw_keys:
            norm = _normalize_shortcut(raw_keys)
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
        return PolicyEvaluation(
            decision=cfg.gui.default_input,
            reason="Global shortcut policy",
            rule_source="gui.default_input",
        )

    def _eval_console_exec(self, cfg: PolicyConfig, ctx: dict[str, Any]) -> PolicyEvaluation:
        command = str(ctx.get("command", ""))
        for rule in cfg.console.command_rules:
            if re.search(rule.pattern, command, re.MULTILINE):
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

        if is_hard_protected_app(app_id):
            return PolicyEvaluation(
                decision="deny",
                reason=f"Application '{app_id}' is unconditionally protected from AI reading",
                rule_source="hard_invariant:protected_app",
                error_code="ERR_PERMISSION_DENIED",
            )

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

    def _eval_gui_overlay(self, cfg: PolicyConfig, ctx: dict[str, Any]) -> PolicyEvaluation:
        # 1. Protected apps, denied read rules, and window visibility are strictly enforced first
        read_ev = self._eval_window_read(cfg, ctx)
        if read_ev.decision == "deny":
            return read_ev

        # 2. Check per-chat override if supplied, otherwise global windows.ai_overlay_default
        raw_override = ctx.get("overlay_enabled")
        if raw_override is None:
            enabled = bool(cfg.windows.ai_overlay_default)
            source = "windows.ai_overlay_default"
        else:
            enabled = bool(raw_override)
            source = "chat.allow_overlay"

        if not enabled:
            return PolicyEvaluation(
                "deny",
                "AI window overlay drawing is disabled (enable in Settings or the chat Custom Instructions toggle)",
                source,
                error_code="ERR_PERMISSION_DENIED",
            )

        if read_ev.decision == "ask":
            return read_ev

        return PolicyEvaluation(
            "allow",
            "Window overlay permitted",
            source,
        )

    def _eval_gui_input(self, cfg: PolicyConfig, ctx: dict[str, Any]) -> PolicyEvaluation:
        owner = str(ctx.get("owner", "OWNER_USER"))
        paused = bool(ctx.get("paused", False))
        app_id = str(ctx.get("app_id", ""))
        is_password_field = bool(ctx.get("is_password_field", False))
        keys = str(ctx.get("keys") or ctx.get("shortcut") or "")

        # Unconditional security boundaries enforced regardless of profile
        if is_hard_protected_app(app_id):
            return PolicyEvaluation(
                "deny",
                f"Input injection into protected application '{app_id}' is unconditionally blocked",
                "hard_invariant:protected_app",
                error_code="ERR_PERMISSION_DENIED",
            )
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
