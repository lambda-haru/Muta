"""Sandboxed GUI app launcher (bwrap) & working-directory detector for high-privilege handover.

Supports:
- Detecting the current working directory of host Terminal or Nautilus windows
- Launching a Bubblewrap (`bwrap`) isolated Nautilus or Terminal GUI window
  mounting ONLY the target directory (RW or RO), with:
    * Automatic subpath `deny`/`ro` masking from `policy.directories`
    * Automatic sensitive `$HOME` directory masking (`~/.ssh`, `~/.gnupg`, etc.)
      whenever `$HOME` (or an ancestor) is mounted and `mask_sensitive_home_dirs` is enabled
    * Private `dbus-run-session` inside `bwrap` so Nautilus/Ptyxis run as isolated instances
    * Wayland display socket pass-through and GPU `/dev/dri` access
- Process-tree tracking so Layer 2 can match newly mapped sandbox windows (and their
  child windows, e.g. terminal launched from sandboxed Nautilus) and detect busy commands
  before closing a sandboxed terminal on reclaim.
"""

from __future__ import annotations

import fnmatch
import gettext
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

try:
    from gi.repository import Gio, GLib
except Exception:  # pragma: no cover
    Gio = None
    GLib = None

from .audit import AuditLogger
from .errors import ERR_BACKEND_UNAVAILABLE, ERR_INVALID_ARGUMENT, MutaError
from .policy import (
    DirectoryRule,
    PolicyConfig,
    PolicyEngine,
    SandboxDirMode,
    append_bwrap_directory_mounts,
    append_bwrap_gui_font_mounts,
    mask_privilege_escalation_binaries,
)

_SHELL_NAMES = {"bash", "zsh", "fish", "sh", "dash", "nu", "tcsh", "csh", "ksh", "ash"}

_NAUTILUS_PATTERNS = ("*nautilus*", "org.gnome.nautilus*")
_TERMINAL_PATTERNS = (
    "*ptyxis*",
    "org.gnome.console*",
    "*kgx*",
    "org.gnome.terminal*",
    "*ghostty*",
    "*wezterm*",
    "*alacritty*",
    "*kitty*",
    "xterm*",
    "*konsole*",
    "*foot*",
)


@dataclass(frozen=True)
class TerminalSandboxProfile:
    """Native Wayland terminal profile supported inside Muta's bwrap GUI sandbox."""

    id: str
    display_name: str
    binary: str
    patterns: tuple[str, ...]
    ro_config_paths: tuple[str, ...] = ()
    needs_dbus_session: bool = True

    def build_inner_cmd(self, exe: str, target_dir: str, title_tag: str) -> list[str]:
        if self.id == "ptyxis":
            cmd = [exe, "--standalone", "--new-window", "-d", target_dir, "-T", title_tag]
        elif self.id == "kgx":
            cmd = [exe, "--working-directory", target_dir, "--title", title_tag]
        elif self.id == "alacritty":
            cmd = [exe, "--working-directory", target_dir, "--title", title_tag]
        elif self.id == "kitty":
            cmd = [exe, "--single-instance=no", "--directory", target_dir, "--title", title_tag]
        elif self.id == "foot":
            cmd = [exe, "--working-directory", target_dir, "--title", title_tag]
        elif self.id == "ghostty":
            cmd = [
                exe,
                "--gtk-single-instance=false",
                f"--working-directory={target_dir}",
                f"--title={title_tag}",
            ]
        elif self.id == "wezterm":
            cmd = [exe, "start", "--always-new-process", "--cwd", target_dir]
        elif self.id == "konsole":
            cmd = [exe, "--separate", "--workdir", target_dir]
        else:
            cmd = [exe]
        if self.needs_dbus_session:
            return ["dbus-run-session", "--", *cmd]
        return cmd


# Preference order for native Wayland standalone terminals supported inside bwrap.
# Real-desktop verified: ptyxis (+ nautilus). Profile-configured standalone Wayland support:
# kgx, alacritty, kitty, foot, ghostty, wezterm, konsole.
TERMINAL_SANDBOX_PROFILES: tuple[TerminalSandboxProfile, ...] = (
    TerminalSandboxProfile(
        id="ptyxis",
        display_name="Ptyxis",
        binary="ptyxis",
        patterns=("org.gnome.ptyxis*", "*ptyxis*"),
        ro_config_paths=(),
        needs_dbus_session=True,
    ),
    TerminalSandboxProfile(
        id="kgx",
        display_name="GNOME Console (kgx)",
        binary="kgx",
        patterns=("org.gnome.console*", "*kgx*"),
        ro_config_paths=(),
        needs_dbus_session=True,
    ),
    TerminalSandboxProfile(
        id="alacritty",
        display_name="Alacritty",
        binary="alacritty",
        patterns=("*alacritty*",),
        ro_config_paths=(".config/alacritty",),
        needs_dbus_session=True,
    ),
    TerminalSandboxProfile(
        id="kitty",
        display_name="Kitty",
        binary="kitty",
        patterns=("*kitty*",),
        ro_config_paths=(".config/kitty",),
        needs_dbus_session=True,
    ),
    TerminalSandboxProfile(
        id="foot",
        display_name="Foot",
        binary="foot",
        patterns=("*foot*",),
        ro_config_paths=(".config/foot",),
        needs_dbus_session=True,
    ),
    TerminalSandboxProfile(
        id="ghostty",
        display_name="Ghostty",
        binary="ghostty",
        patterns=("com.mitchellh.ghostty*", "*ghostty*"),
        ro_config_paths=(".config/ghostty",),
        needs_dbus_session=True,
    ),
    TerminalSandboxProfile(
        id="wezterm",
        display_name="WezTerm",
        binary="wezterm",
        patterns=("org.wezfurlong.wezterm*", "*wezterm*"),
        ro_config_paths=(".config/wezterm", ".wezterm.lua"),
        needs_dbus_session=True,
    ),
    TerminalSandboxProfile(
        id="konsole",
        display_name="Konsole",
        binary="konsole",
        patterns=("org.kde.konsole*", "*konsole*"),
        ro_config_paths=(".config/konsolerc", ".local/share/konsole"),
        needs_dbus_session=True,
    ),
)

# Terminals that CANNOT run cleanly inside Muta's Wayland-only bwrap sandbox and must
# explicitly fall back to a supported Wayland terminal (or direct handover with warning).
_UNSUPPORTED_SANDBOX_TERMINALS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("xterm*",), "x11_only"),
    (("org.gnome.terminal*", "*gnome-terminal*"), "dbus_server_coupled"),
)


def resolve_terminal_sandbox_target(
    source_app_id: str = "",
) -> tuple[TerminalSandboxProfile | None, str | None, bool, str]:
    """Resolve `(profile, binary_path, native_match, fallback_reason)` for terminal sandboxing.

    - If `source_app_id` matches a supported native Wayland terminal AND its binary is installed,
      returns that exact terminal (`native_match=True`).
    - If `source_app_id` is explicitly unsupported (e.g. X11-only `xterm`, server-coupled
      `gnome-terminal`) or its binary is missing, falls back to the first installed supported
      Wayland terminal (preferring Ptyxis) with `native_match=False` and an explicit reason.
    """
    low = (source_app_id or "").strip().lower()
    fallback_reason = ""

    if low:
        for pats, reason in _UNSUPPORTED_SANDBOX_TERMINALS:
            if any(fnmatch.fnmatch(low, p) for p in pats):
                fallback_reason = reason
                break

        if not fallback_reason:
            for prof in TERMINAL_SANDBOX_PROFILES:
                if any(fnmatch.fnmatch(low, p) for p in prof.patterns):
                    exe = shutil.which(prof.binary)
                    if exe:
                        return prof, exe, True, ""
                    fallback_reason = "binary_not_found"
                    break

    for prof in TERMINAL_SANDBOX_PROFILES:
        exe = shutil.which(prof.binary)
        if exe:
            native = not low and not fallback_reason
            reason = fallback_reason if not native else ""
            if not native and not reason:
                reason = "unsupported_terminal"
            return prof, exe, native, reason

    return None, None, False, fallback_reason or "no_supported_terminal"


def classify_high_privilege_app(app_id: str, policy: PolicyConfig) -> tuple[bool, str]:
    """Return (is_high_privilege, kind) where kind is 'nautilus' | 'terminal' | 'other' | ''."""
    low = (app_id or "").strip().lower()
    if not low:
        return False, ""
    matched = any(fnmatch.fnmatch(low, pat.lower()) for pat in policy.windows.high_privilege_apps)
    if not matched:
        return False, ""
    if any(fnmatch.fnmatch(low, p) for p in _NAUTILUS_PATTERNS):
        return True, "nautilus"
    if any(fnmatch.fnmatch(low, p) for p in _TERMINAL_PATTERNS):
        return True, "terminal"
    return True, "other"


def _read_proc_stat_map() -> dict[int, tuple[int, str, str, int, str]]:
    """Return {pid: (ppid, state, comm, tty_nr, exe_name)} from /proc/<pid>/{stat,cmdline}."""
    out: dict[int, tuple[int, str, str, int, str]] = {}
    proc = Path("/proc")
    try:
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            try:
                stat_raw = (entry / "stat").read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            rparen = stat_raw.rfind(")")
            lparen = stat_raw.find("(")
            if lparen < 0 or rparen <= lparen:
                continue
            comm = stat_raw[lparen + 1 : rparen]
            rest = stat_raw[rparen + 2 :].split()
            if len(rest) < 5:
                continue
            state = rest[0]
            try:
                ppid = int(rest[1])
                tty_nr = int(rest[4])
            except ValueError:
                continue

            exe_name = comm
            try:
                cmd_raw = (entry / "cmdline").read_bytes()
                if cmd_raw:
                    argv0 = cmd_raw.split(b"\x00", 1)[0].decode("utf-8", errors="ignore")
                    if argv0:
                        base = Path(argv0).name.lstrip("-")
                        if base:
                            exe_name = base
            except OSError:
                pass

            out[pid] = (ppid, state, comm, tty_nr, exe_name)
    except OSError:
        pass
    return out


def _find_busy_commands(
    root_pid: int,
    stat_map: dict[int, tuple[int, str, str, int, str]] | None = None,
) -> list[str]:
    """Return active user/AI command names running in PTYs or spawned by interactive shells under root_pid.

    Uses POSIX controlling-TTY (tty_nr != 0) and interactive-shell ancestry so background
    session daemons (D-Bus, GVFS, AT-SPI, portals, thumbnailers, indexers) are never falsely flagged.
    """
    if root_pid <= 0:
        return []
    smap = stat_map if stat_map is not None else _read_proc_stat_map()
    children_by_parent: dict[int, list[int]] = {}
    for pid, (ppid, *_rest) in smap.items():
        children_by_parent.setdefault(ppid, []).append(pid)

    desc_pids: list[int] = []
    stack = [root_pid]
    seen = {root_pid}
    while stack:
        cur = stack.pop()
        for cpid in children_by_parent.get(cur, []):
            if cpid not in seen:
                seen.add(cpid)
                desc_pids.append(cpid)
                stack.append(cpid)

    interactive_shell_pids: set[int] = set()
    for pid in desc_pids:
        ppid, state, _comm, tty_nr, exe_name = smap[pid]
        if state != "Z" and tty_nr != 0 and exe_name in _SHELL_NAMES:
            interactive_shell_pids.add(pid)

    active: set[str] = set()
    for pid in desc_pids:
        ppid, state, _comm, tty_nr, exe_name = smap[pid]
        if state == "Z" or not exe_name or exe_name in _SHELL_NAMES:
            continue
        if tty_nr != 0 or ppid in interactive_shell_pids:
            active.add(exe_name)

    return sorted(active)


def _read_proc_ppid_map() -> dict[int, tuple[int, str]]:
    """Return {pid: (ppid, comm)} from /proc."""
    out: dict[int, tuple[int, str]] = {}
    proc = Path("/proc")
    try:
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            try:
                status = (entry / "status").read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            ppid = 0
            comm = ""
            for line in status.splitlines():
                if line.startswith("Name:"):
                    comm = line.split(":", 1)[1].strip()
                elif line.startswith("PPid:"):
                    try:
                        ppid = int(line.split(":", 1)[1].strip())
                    except ValueError:
                        ppid = 0
            out[pid] = (ppid, comm)
    except OSError:
        pass
    return out


def _descendants_of(root_pid: int, proc_map: dict[int, tuple[int, str]] | None = None) -> list[tuple[int, str]]:
    if root_pid <= 0:
        return []
    pmap = proc_map if proc_map is not None else _read_proc_ppid_map()
    children_by_parent: dict[int, list[tuple[int, str]]] = {}
    for pid, (ppid, comm) in pmap.items():
        children_by_parent.setdefault(ppid, []).append((pid, comm))

    result: list[tuple[int, str]] = []
    stack = [root_pid]
    seen = {root_pid}
    while stack:
        cur = stack.pop()
        for cpid, comm in children_by_parent.get(cur, []):
            if cpid not in seen:
                seen.add(cpid)
                result.append((cpid, comm))
                stack.append(cpid)
    return result


def is_pid_descendant_of(pid: int, ancestor_pids: set[int]) -> int | None:
    """Walk PPid chain for `pid`; return matching ancestor PID (or pid itself) if found."""
    if pid <= 0 or not ancestor_pids:
        return None
    if pid in ancestor_pids:
        return pid
    pmap = _read_proc_ppid_map()
    cur = pid
    seen: set[int] = set()
    while cur > 1 and cur not in seen:
        seen.add(cur)
        if cur in ancestor_pids:
            return cur
        info = pmap.get(cur)
        if info is None:
            break
        cur = info[0]
    return None


def _read_proc_cwd(pid: int) -> str | None:
    try:
        target = os.readlink(f"/proc/{pid}/cwd")
        if target and Path(target).is_dir():
            return target
    except OSError:
        pass
    return None


# Official Freedesktop xdg-user-dirs specification keys and fallback English basenames
_XDG_DIR_SPECS: tuple[tuple[str, str, str], ...] = (
    ("DESKTOP", "DIRECTORY_DESKTOP", "Desktop"),
    ("DOWNLOAD", "DIRECTORY_DOWNLOAD", "Downloads"),
    ("DOCUMENTS", "DIRECTORY_DOCUMENTS", "Documents"),
    ("MUSIC", "DIRECTORY_MUSIC", "Music"),
    ("PICTURES", "DIRECTORY_PICTURES", "Pictures"),
    ("VIDEOS", "DIRECTORY_VIDEOS", "Videos"),
    ("PUBLICSHARE", "DIRECTORY_PUBLIC_SHARE", "Public"),
    ("TEMPLATES", "DIRECTORY_TEMPLATES", "Templates"),
)


def _dgettext_variants(word: str) -> set[str]:
    """Query system gettext catalogs for the active locale's translations of a Freedesktop/GNOME label."""
    out = {word}
    for domain in ("nautilus", "xdg-user-dirs", "gtk40", "gnome-shell"):
        try:
            tr = gettext.dgettext(domain, word)
            if tr:
                out.add(tr)
        except Exception:
            pass
    return out


def _load_xdg_user_dirs(home: Path) -> dict[str, Path]:
    """Discover XDG user directories dynamically via GLib, user-dirs.dirs, and Freedesktop defaults."""
    dirs: dict[str, Path] = {}

    # 1. Query GLib's live XDG user-dir table (works only if it points inside the active home)
    if GLib is not None:
        for key, glib_attr, _ in _XDG_DIR_SPECS:
            enum_val = getattr(GLib.UserDirectory, glib_attr, None)
            if enum_val is None:
                continue
            try:
                raw = GLib.get_user_special_dir(enum_val)
            except Exception:
                raw = None
            if raw:
                p = Path(raw)
                if p.is_dir():
                    try:
                        p.resolve().relative_to(home.resolve())
                        dirs[key] = p
                    except ValueError:
                        pass

    # 2. Parse $HOME/.config/user-dirs.dirs directly (handles redirected XDG_CONFIG_HOME)
    cfg = home / ".config" / "user-dirs.dirs"
    try:
        if cfg.is_file():
            for line in cfg.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if not (k.startswith("XDG_") and k.endswith("_DIR")):
                    continue
                key = k[4:-4]
                val = v.strip().strip('"').strip("'").replace("$HOME", str(home))
                p = Path(os.path.expanduser(val))
                if p.is_dir():
                    dirs[key] = p
    except OSError:
        pass

    # 3. Freedesktop default directory names under $HOME when present on disk
    for key, _, default_name in _XDG_DIR_SPECS:
        if key not in dirs:
            cand = home / default_name
            if cand.is_dir():
                dirs[key] = cand

    return dirs


def _load_gtk_bookmarks(home: Path) -> list[tuple[str, Path]]:
    """Read user bookmarks from standard GTK/Nautilus bookmarks file."""
    out: list[tuple[str, Path]] = []
    for rel in (".config/gtk-3.0/bookmarks", ".gtk-bookmarks"):
        bf = home / rel
        if not bf.is_file():
            continue
        try:
            for line in bf.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line or not line.startswith("file://"):
                    continue
                parts = line.split(None, 1)
                parsed = urlparse(parts[0])
                p = Path(unquote(parsed.path))
                if p.is_dir():
                    label = parts[1].strip() if len(parts) > 1 else p.name
                    out.append((label, p))
        except OSError:
            pass
    return out


def _load_active_mounts() -> list[tuple[str, Path]]:
    """Query Gio.VolumeMonitor for active mounted filesystems and their display labels."""
    if Gio is None:
        return []
    out: list[tuple[str, Path]] = []
    try:
        vm = Gio.VolumeMonitor.get()
        for mount in vm.get_mounts():
            root = mount.get_root()
            if root is None:
                continue
            mpath = root.get_path()
            if not mpath:
                continue
            p = Path(mpath)
            if p.is_dir():
                name = (mount.get_name() or p.name or "").strip()
                if name:
                    out.append((name, p))
    except Exception:
        pass
    return out


def _gio_display_name(path: Path) -> str | None:
    if Gio is None:
        return None
    try:
        info = Gio.File.new_for_path(str(path)).query_info(
            "standard::display-name", Gio.FileQueryInfoFlags.NONE, None
        )
        return info.get_display_name() if info else None
    except Exception:
        return None


def _dynamic_root_aliases(home: Path) -> dict[str, Path]:
    """Build a locale- and environment-agnostic map of Nautilus display labels -> local paths."""
    mapping: dict[str, Path] = {}

    # 1. Home directory & root filesystem (localized dynamically via system gettext)
    for label in _dgettext_variants("Home") | {home.name}:
        mapping[label.lower()] = home
    for label in _dgettext_variants("Computer") | _dgettext_variants("File System") | {"/"}:
        mapping[label.lower()] = Path("/")

    # 2. XDG user directories (localized dynamically via Gio & gettext)
    xdg = _load_xdg_user_dirs(home)
    spec_en = {key: en for key, _, en in _XDG_DIR_SPECS}
    for key, path in xdg.items():
        if not path.is_dir():
            continue
        labels = {path.name}
        en_name = spec_en.get(key)
        if en_name:
            labels |= _dgettext_variants(en_name)
        disp = _gio_display_name(path)
        if disp:
            labels.add(disp)
        for lbl in labels:
            mapping.setdefault(lbl.lower(), path)

    # 3. GTK/Nautilus bookmarks
    for label, path in _load_gtk_bookmarks(home):
        if label:
            mapping.setdefault(label.lower(), path)
        mapping.setdefault(path.name.lower(), path)

    # 4. Active mounted volumes (USB drives, secondary disks, etc.)
    for label, path in _load_active_mounts():
        mapping.setdefault(label.lower(), path)

    return mapping


def _resolve_child_segment(cur: Path, seg: str, aliases: dict[str, Path]) -> Path | None:
    """Resolve one Nautilus path-bar segment under `cur` (exact, locale-translated, or ellipsized)."""
    if not seg or seg in ("/", "…", "...", "›", ">"):
        return None

    # 1. Exact child directory on disk
    direct = cur / seg
    if direct.is_dir():
        return direct

    # 2. Dynamic alias that is a direct child of `cur`
    alias_path = aliases.get(seg.lower())
    if alias_path is not None and alias_path.is_dir():
        try:
            if alias_path.resolve().parent == cur.resolve():
                return alias_path
        except OSError:
            pass

    # 3. Inspect real subdirectories of `cur` (case-insensitive, gettext display name, or ellipsized)
    try:
        entries = [e for e in cur.iterdir() if e.is_dir()]
    except OSError:
        return None

    low = seg.lower()
    for e in entries:
        if e.name.lower() == low:
            return e
        if any(tr.lower() == low for tr in _dgettext_variants(e.name)):
            return e

    if "…" in seg or "..." in seg:
        parts = re.split(r"…|\.\.\.", seg)
        prefix = parts[0].strip()
        suffix = parts[-1].strip(" —–-") if len(parts) > 1 else ""
        matches = [
            e
            for e in entries
            if (not prefix or e.name.startswith(prefix))
            and (not suffix or e.name.endswith(suffix))
        ]
        if len(matches) == 1:
            return matches[0]
        if prefix:
            p_matches = [e for e in entries if e.name.startswith(prefix)]
            if len(p_matches) == 1:
                return p_matches[0]

    return None


def _extract_path_from_title(title: str) -> str | None:
    """Extract an existing directory path from a terminal or file-manager window title."""
    t = (title or "").strip()
    if not t:
        return None
    home = Path.home()

    # Pattern 1: user@host:~/path or user@host:/abs/path
    m = re.search(r"[:\s](~(?:/[^\s—–|]+)*|/(?:[^\s—–|]+(?:/[^\s—–|]+)*))", t)
    if m:
        cand = os.path.expanduser(m.group(1).strip())
        if Path(cand).is_dir():
            return str(Path(cand).resolve())

    # Pattern 2: standalone ~ or /path
    if t.startswith("~") or t.startswith("/"):
        cand = os.path.expanduser(t.split()[0])
        if Path(cand).is_dir():
            return str(Path(cand).resolve())

    # Pattern 3: dynamic root / XDG / bookmark / mount label match (any locale)
    aliases = _dynamic_root_aliases(home)
    low = t.lower()
    if low in aliases and aliases[low].is_dir():
        return str(aliases[low].resolve())

    # Pattern 4: direct child of $HOME, any XDG user dir, or any GTK bookmark
    xdg = _load_xdg_user_dirs(home)
    search_bases: list[Path] = [home]
    for base in (*xdg.values(), *(p for _, p in _load_gtk_bookmarks(home))):
        if base not in search_bases and base.is_dir():
            search_bases.append(base)

    for base in search_bases:
        resolved = _resolve_child_segment(base, t, aliases)
        if resolved is not None and resolved.is_dir():
            return str(resolved.resolve())

    return None


def _uri_to_local_dir(uri: str) -> Path | None:
    """Convert a file:// URI to an existing local directory Path, or None."""
    u = (uri or "").strip()
    if not u.startswith("file://"):
        return None
    if Gio is not None:
        try:
            raw = Gio.File.new_for_uri(u).get_path()
            if raw:
                p = Path(raw)
                if p.is_dir():
                    return p
        except Exception:
            pass
    try:
        parsed = urlparse(u)
        if parsed.scheme == "file" and parsed.path:
            p = Path(unquote(parsed.path))
            if p.is_dir():
                return p
    except Exception:
        pass
    return None


def _query_nautilus_filemanager1_locations() -> tuple[dict[str, list[str]], list[str]]:
    """Query org.freedesktop.FileManager1 for Nautilus's live open window/tab URIs."""
    if Gio is None or GLib is None:
        return {}, []
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        res = bus.call_sync(
            "org.freedesktop.FileManager1",
            "/org/freedesktop/FileManager1",
            "org.freedesktop.DBus.Properties",
            "GetAll",
            GLib.Variant("(s)", ("org.freedesktop.FileManager1",)),
            GLib.VariantType("(a{sv})"),
            Gio.DBusCallFlags.NO_AUTO_START,
            800,
            None,
        )
        props = res.unpack()[0]
        raw_win = props.get("OpenWindowsWithLocations") or {}
        raw_loc = props.get("OpenLocations") or []
        win_map: dict[str, list[str]] = {
            str(k): [str(u) for u in (v or [])] for k, v in raw_win.items()
        }
        locs: list[str] = [str(u) for u in raw_loc]
        return win_map, locs
    except Exception:
        return {}, []


def _score_path_against_title(path: Path, title: str, aliases: dict[str, Path]) -> int:
    """Score how well a local directory matches a Nautilus window title (higher is better)."""
    t = (title or "").strip()
    if not t:
        return 0
    t_low = t.lower()
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path

    if path.name == t or resolved.name == t or str(path) == t or str(resolved) == t:
        return 4
    if path.name.lower() == t_low or resolved.name.lower() == t_low:
        return 3

    alias = aliases.get(t_low)
    if alias is not None:
        try:
            if alias.resolve() == resolved or alias == path:
                return 3
        except OSError:
            pass

    disp = _gio_display_name(path)
    if disp and disp.strip().lower() == t_low:
        return 3

    if any(tr.lower() == t_low for tr in _dgettext_variants(path.name)):
        return 3
    if resolved.name != path.name and any(tr.lower() == t_low for tr in _dgettext_variants(resolved.name)):
        return 3

    if "…" in t or "..." in t:
        parts = re.split(r"…|\.\.\.", t)
        prefix = parts[0].strip().lower()
        suffix = parts[-1].strip(" —–-").lower() if len(parts) > 1 else ""
        for cand_name in (path.name.lower(), resolved.name.lower()):
            if (not prefix or cand_name.startswith(prefix)) and (not suffix or cand_name.endswith(suffix)):
                return 2

    return 0


def _match_nautilus_locations_by_title(
    win_map: dict[str, list[str]],
    locs: list[str],
    title: str,
) -> tuple[str | None, list[Path]]:
    """Select the open Nautilus directory matching `title` from FileManager1 D-Bus data.

    Returns (resolved_path_or_none, ambiguous_candidates).
    """
    all_uris: list[str] = []
    for uris in win_map.values():
        all_uris.extend(uris)
    for u in locs:
        if u not in all_uris:
            all_uris.append(u)

    if not all_uris:
        return None, []

    has_virtual_uri = any(not (u or "").startswith("file://") for u in all_uris)
    unique_paths: list[Path] = []
    seen_resolved: set[str] = set()
    for u in all_uris:
        p = _uri_to_local_dir(u)
        if p is None:
            continue
        rstr = str(p.resolve())
        if rstr not in seen_resolved:
            seen_resolved.add(rstr)
            unique_paths.append(p)

    if not unique_paths:
        return None, []

    home = Path.home()
    aliases = _dynamic_root_aliases(home)

    scored = [(_score_path_against_title(p, title, aliases), p) for p in unique_paths]
    best_score = max(s for s, _ in scored)
    if best_score > 0:
        winners = [p for s, p in scored if s == best_score]
        if len(winners) == 1:
            return str(winners[0].resolve()), []
        return None, winners

    # Only one local directory is open and no virtual location (recent/trash/search) is open
    if len(unique_paths) == 1 and not has_virtual_uri:
        return str(unique_paths[0].resolve()), []

    return None, unique_paths


def _reconstruct_nautilus_path_from_tree(
    tree: dict[str, Any],
    title: str,
    candidate_paths: list[Path] | None = None,
) -> str | None:
    """Reconstruct Nautilus's open directory path from a serialized AT-SPI2 tree."""
    # Collect button/label texts in document order, collapsing consecutive duplicates
    # (GTK4 pathbar buttons contain a child label with identical text).
    segments: list[str] = []

    def _walk(node: dict[str, Any]) -> None:
        role = (node.get("role") or "").lower()
        name = (node.get("name") or "").strip()
        if role in ("push button", "toggle button", "label", "menu button") and name:
            if not segments or segments[-1] != name:
                segments.append(name)
        for ch in node.get("children") or []:
            _walk(ch)

    _walk(tree)
    if not segments:
        return None

    # If FileManager1 narrowed down ambiguous candidates (e.g. two windows with identical folder name),
    # pick the candidate whose path components match the most pathbar segments.
    if candidate_paths:
        seg_lows = {s.lower() for s in segments}
        best_cand: Path | None = None
        best_hits = 0
        for cand in candidate_paths:
            parts = [pt.lower() for pt in cand.resolve().parts if pt and pt != "/"]
            hits = sum(1 for pt in parts if pt in seg_lows)
            if hits > best_hits:
                best_hits = hits
                best_cand = cand
        if best_cand is not None and best_hits > 0:
            return str(best_cand.resolve())

    home = Path.home()
    aliases = _dynamic_root_aliases(home)

    title_clean = (title or "").strip()
    title_low = title_clean.lower()
    title_alias = aliases.get(title_low)

    def _matches_title(p: Path) -> bool:
        if not title_clean:
            return False
        if p.name == title_clean or p.name.lower() == title_low:
            return True
        if any(tr.lower() == title_low for tr in _dgettext_variants(p.name)):
            return True
        if title_alias is not None:
            try:
                if p.resolve() == title_alias.resolve():
                    return True
            except OSError:
                pass
        return False

    best_path: Path | None = None
    best_score = (-1, -1, -1)  # (matches_title, steps_matched, depth)

    for idx, seg in enumerate(segments):
        start_dir = aliases.get(seg.lower())
        from_root_child = False
        if start_dir is None or not start_dir.is_dir():
            # Also allow starting from any real top-level directory under `/`
            # (e.g. `mnt / data / ...` when the root disk label itself isn't in aliases).
            if "/" not in seg and seg not in (".", ".."):
                root_cand = Path("/") / seg
                if root_cand.is_dir():
                    start_dir = root_cand
                    from_root_child = True
        if start_dir is None or not start_dir.is_dir():
            continue

        cur = start_dir
        steps = 0
        for nxt in segments[idx + 1 : idx + 18]:
            if nxt in ("/", "›", ">"):
                continue
            if nxt == cur.name or nxt.lower() == cur.name.lower():
                continue
            resolved = _resolve_child_segment(cur, nxt, aliases)
            if resolved is not None:
                cur = resolved
                steps += 1
            else:
                break

        if (steps > 0) or (not from_root_child and _matches_title(cur)):
            score = (1 if _matches_title(cur) else 0, steps, len(cur.resolve().parts))
            if score > best_score:
                best_score = score
                best_path = cur

    if best_path is not None:
        return str(best_path.resolve())
    return None


def _reconstruct_nautilus_path_from_a11y(
    a11y_service: Any,
    window_id: int,
    pid: int,
    title: str,
    app_id: str,
    candidate_paths: list[Path] | None = None,
) -> str | None:
    """Inspect Nautilus AT-SPI2 breadcrumb buttons to recover the exact open directory."""
    if a11y_service is None:
        return None
    try:
        import json

        _, tree_json, _ = a11y_service.get_snapshot(
            window_id,
            pid=pid or None,
            title=title or None,
            app_id=app_id or None,
            max_depth=24,
            max_nodes=500,
        )
        data = json.loads(tree_json)
        tree = data.get("tree")
        if not tree:
            return None
        return _reconstruct_nautilus_path_from_tree(tree, title, candidate_paths=candidate_paths)
    except Exception:
        pass
    return None


def detect_window_directory(
    *,
    window_id: int,
    pid: int,
    app_id: str,
    title: str,
    kind: str,
    a11y_service: Any = None,
) -> dict[str, Any]:
    """Best-effort current directory detection for Terminal or Nautilus."""
    if kind == "terminal":
        from_title = _extract_path_from_title(title)
        # 1. Inspect descendant shells in /proc/<pid>
        if pid > 0:
            pmap = _read_proc_ppid_map()
            descs = _descendants_of(pid, pmap)
            shell_cwds: list[str] = []
            for cpid, comm in reversed(descs):
                if comm in _SHELL_NAMES:
                    cwd = _read_proc_cwd(cpid)
                    if cwd:
                        shell_cwds.append(cwd)

            unique_shell_cwds = list(dict.fromkeys(shell_cwds))
            if len(unique_shell_cwds) == 1:
                return {"path": unique_shell_cwds[0], "confident": True, "source": "proc_shell_cwd"}
            if len(unique_shell_cwds) > 1:
                # Multi-tab / single-instance terminal sharing one PID: disambiguate via window title
                if from_title:
                    if from_title in unique_shell_cwds:
                        return {"path": from_title, "confident": True, "source": "proc_shell_cwd_title_match"}
                    return {"path": from_title, "confident": True, "source": "window_title"}
                return {"path": unique_shell_cwds[0], "confident": False, "source": "proc_shell_cwd_ambiguous"}

            # Fallback to any descendant or pid itself
            for cpid, _ in reversed(descs):
                cwd = _read_proc_cwd(cpid)
                if cwd and cwd != "/":
                    return {"path": cwd, "confident": True, "source": "proc_child_cwd"}
            cwd = _read_proc_cwd(pid)
            if cwd and cwd != "/":
                return {"path": cwd, "confident": True, "source": "proc_cwd"}

        if from_title:
            return {"path": from_title, "confident": True, "source": "window_title"}
        return {"path": str(Path.home()), "confident": False, "source": "fallback_home"}

    if kind == "nautilus":
        # 1. Primary: query org.freedesktop.FileManager1 (exact file:// URIs, locale- and
        #    ellipsization-independent, zero AT-SPI2 depth/truncation issues).
        fm_win_map, fm_locs = _query_nautilus_filemanager1_locations()
        from_fm1, fm_candidates = _match_nautilus_locations_by_title(fm_win_map, fm_locs, title)
        if from_fm1:
            return {"path": from_fm1, "confident": True, "source": "filemanager1_dbus"}

        # 2. Secondary: AT-SPI2 pathbar reconstruction (also disambiguates FileManager1 ties).
        from_a11y = _reconstruct_nautilus_path_from_a11y(
            a11y_service,
            window_id,
            pid,
            title,
            app_id,
            candidate_paths=fm_candidates or None,
        )
        if from_a11y:
            return {"path": from_a11y, "confident": True, "source": "atspi_pathbar"}

        # 3. Tertiary: window title resolution.
        from_title = _extract_path_from_title(title)
        if from_title:
            return {"path": from_title, "confident": True, "source": "window_title"}
        return {"path": "", "confident": False, "source": "undetected"}

    from_title = _extract_path_from_title(title)
    if from_title:
        return {"path": from_title, "confident": True, "source": "window_title"}
    return {"path": "", "confident": False, "source": "undetected"}


def build_sandbox_gui_bwrap_argv(
    *,
    kind: str,
    target_dir: str,
    dir_mode: SandboxDirMode,
    policy: PolicyConfig,
    wayland_display: str,
    sandbox_id: str,
    source_app_id: str = "",
    app_cmd: list[str] | None = None,
    include_policy_dirs: bool = False,
    include_home_rw: bool = False,
    ime_proxy_sock: str | None = None,
    im_module: str = "wayland",
) -> list[str]:
    """Construct bwrap command to run a confined Nautilus or Terminal GUI window."""
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise MutaError(ERR_BACKEND_UNAVAILABLE, "bubblewrap (bwrap) binary not found in PATH")

    resolved_target = Path(os.path.expanduser(target_dir)).resolve(strict=False)
    if not resolved_target.is_dir():
        raise MutaError(ERR_INVALID_ARGUMENT, f"Target directory does not exist: {resolved_target}")

    term_profile: TerminalSandboxProfile | None = None
    term_exe: str | None = None
    if app_cmd is None and kind == "terminal":
        term_profile, term_exe, _native, _reason = resolve_terminal_sandbox_target(source_app_id)
        if term_profile is None or not term_exe:
            raise MutaError(
                ERR_BACKEND_UNAVAILABLE,
                "No supported Wayland terminal emulator found in PATH (supported: ptyxis, kgx, alacritty, kitty, foot, ghostty, wezterm, konsole)",
            )
    elif app_cmd is None and kind != "nautilus":
        raise MutaError(
            ERR_INVALID_ARGUMENT,
            f"Sandbox launch is only supported for 'nautilus' and 'terminal' (got {kind!r})",
        )

    home_dir = Path.home().resolve()
    xdg_runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    wl_disp = wayland_display or os.environ.get("WAYLAND_DISPLAY") or "wayland-0"
    wl_socket = xdg_runtime / wl_disp

    args: list[str] = [
        bwrap,
        "--die-with-parent",
        "--unshare-pid",
        "--unshare-uts",
        "--unshare-ipc",
        "--tmpfs",
        "/",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--tmpfs",
        "/run",
        "--dir",
        str(xdg_runtime),
        "--tmpfs",
        str(home_dir),
        "--dir",
        str(home_dir / ".config"),
        "--dir",
        str(home_dir / ".cache"),
        "--dir",
        str(home_dir / ".local" / "share"),
        "--ro-bind",
        "/usr",
        "/usr",
    ]

    for top in ("/bin", "/sbin", "/lib", "/lib64"):
        p = Path(top)
        if p.is_symlink():
            args.extend(["--symlink", os.readlink(top), top])
        elif p.is_dir():
            args.extend(["--ro-bind", top, top])

    if Path("/etc").is_dir():
        args.extend(["--ro-bind", "/etc", "/etc"])

    # Mask `systemd-run` and privilege-escalation binaries (`sudo`/`pkexec`/`su`) inside sandbox
    sd_run = shutil.which("systemd-run")
    if sd_run:
        sd_real = str(Path(sd_run).resolve())
        args.extend(["--ro-bind", "/dev/null", sd_real])
    mask_privilege_escalation_binaries(args)

    # GPU / EGL / Wayland DRM access for GTK4 / wgpu / OpenGL / Qt terminals
    if Path("/dev/dri").exists():
        args.extend(["--dev-bind", "/dev/dri", "/dev/dri"])
    for sys_sub in ("/sys/dev", "/sys/devices", "/sys/bus/pci", "/sys/class/drm"):
        if Path(sys_sub).exists():
            args.extend(["--ro-bind", sys_sub, sys_sub])
    if Path("/var/cache/fontconfig").is_dir():
        args.extend(["--ro-bind", "/var/cache/fontconfig", "/var/cache/fontconfig"])

    # Pass through ONLY the Wayland compositor socket (not host D-Bus / portals / keyring)
    if wl_socket.exists():
        args.extend(["--bind", str(wl_socket), str(wl_socket)])

    # Pass through Muta's strictly filtered xdg-dbus-proxy socket (IME + appearance only)
    if ime_proxy_sock and Path(ime_proxy_sock).exists():
        sock_p = Path(ime_proxy_sock)
        args.extend(["--dir", str(sock_p.parent)])
        args.extend(["--bind", str(sock_p), str(sock_p)])

    # Network follows existing console.network policy ("allow" only; "ask"/"deny" start isolated)
    if policy.console.network == "allow":
        args.append("--share-net")
    else:
        args.append("--unshare-net")

    # Mount target_dir and (optionally) all policy.directories using shared hardened helper
    target_str = str(resolved_target)
    by_path: dict[str, DirectoryRule] = {target_str: DirectoryRule(path=target_str, mode=dir_mode)}
    if include_home_rw:
        home_str = str(home_dir)
        if home_str not in by_path:
            by_path[home_str] = DirectoryRule(path=home_str, mode="rw")
    for rule in policy.directories:
        rpath = rule.normalized_path()
        rkey = str(rpath)
        if rkey == target_str:
            continue
        if include_policy_dirs:
            by_path[rkey] = rule
        else:
            try:
                rpath.relative_to(resolved_target)
                by_path[rkey] = rule
            except ValueError:
                continue

    _first_dir, home_covered = append_bwrap_directory_mounts(
        args,
        list(by_path.values()),
        home_dir=home_dir,
        mask_sensitive=policy.windows.mask_sensitive_home_dirs,
        sensitive_home_dirs=policy.windows.sensitive_home_dirs,
        allow_write=True,
    )

    # Expose user fonts & fontconfig config/cache read-only (and private writable dconf cache when
    # $HOME is bind-mounted RO) so user-installed Nerd Fonts / CJK monospace fonts render properly.
    append_bwrap_gui_font_mounts(args, home_dir=home_dir, home_covered=home_covered)

    # When $HOME is not mounted, expose ~/.config/dconf and ONLY the selected terminal's own
    # non-secret config path read-only so user themes/fonts/keybindings carry over safely.
    if not home_covered:
        dconf_dir = home_dir / ".config" / "dconf"
        if dconf_dir.is_dir():
            args.extend(["--ro-bind", str(dconf_dir), str(dconf_dir)])
        if term_profile is not None:
            for rel_cfg in term_profile.ro_config_paths:
                cfg_dst = home_dir / rel_cfg
                cfg_src = cfg_dst.resolve(strict=False)
                if cfg_src.exists():
                    args.extend(["--ro-bind", str(cfg_src), str(cfg_dst)])

    # Strict environment hygiene (SEC-10/SEC-24): clear all host env vars (preventing leak of
    # *_API_KEY / *_TOKEN / *_SECRET) and re-inject a strict allowlist; setuid binaries are masked above.
    args.append("--clearenv")

    safe_path_parts = [
        p
        for p in os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin").split(os.pathsep)
        if p and not p.startswith("/opt/muta")
    ]
    if not safe_path_parts:
        safe_path_parts = ["/usr/local/bin", "/usr/bin", "/bin"]

    eff_im = im_module if im_module in ("ibus", "wayland") else "wayland"
    args.extend([
        "--setenv", "PATH", os.pathsep.join(safe_path_parts),
        "--setenv", "HOME", str(home_dir),
        "--setenv", "USER", os.environ.get("USER", "user"),
        "--setenv", "LOGNAME", os.environ.get("LOGNAME", os.environ.get("USER", "user")),
        "--setenv", "SHELL", os.environ.get("SHELL", "/bin/bash"),
        "--setenv", "LANG", os.environ.get("LANG", "C.UTF-8"),
        "--setenv", "TERM", os.environ.get("TERM", "xterm-256color"),
        "--setenv", "XDG_RUNTIME_DIR", str(xdg_runtime),
        "--setenv", "WAYLAND_DISPLAY", wl_disp,
        "--setenv", "GDK_BACKEND", "wayland",
        "--setenv", "QT_QPA_PLATFORM", "wayland",
        "--setenv", "GTK_IM_MODULE", eff_im,
        "--setenv", "QT_IM_MODULE", eff_im,
        "--setenv", "ACCESSIBILITY_ENABLED", "1",
        "--setenv", "GNOME_ACCESSIBILITY", "1",
        "--setenv", "MUTA_SANDBOX_ID", sandbox_id,
    ])
    for safe_var in (
        "LC_ALL",
        "LC_CTYPE",
        "LC_MESSAGES",
        "COLORTERM",
        "XDG_CURRENT_DESKTOP",
        "XDG_SESSION_TYPE",
        "XDG_SESSION_DESKTOP",
        "XDG_DATA_DIRS",
        "XDG_MENU_PREFIX",
        "GTK_THEME",
        "GSK_RENDERER",
        "EDITOR",
        "VISUAL",
    ):
        val = os.environ.get(safe_var)
        if val:
            args.extend(["--setenv", safe_var, val])
    args.extend(["--chdir", target_str])
    if ime_proxy_sock and Path(ime_proxy_sock).exists():
        args.extend(["--setenv", "IBUS_ADDRESS", f"unix:path={ime_proxy_sock}"])
        if eff_im == "wayland":
            args.extend(["--setenv", "IBUS_USE_PORTAL", "1"])

    if app_cmd is not None:
        inner_cmd = list(app_cmd)
    elif kind == "nautilus":
        nautilus = shutil.which("nautilus") or "/usr/bin/nautilus"
        inner_cmd = ["dbus-run-session", "--", nautilus, "--new-window", target_str]
    else:
        assert term_profile is not None and term_exe is not None
        dir_name = resolved_target.name or target_str
        title_tag = f"[Muta Sandbox {dir_mode.upper()}] {dir_name}"
        inner_cmd = term_profile.build_inner_cmd(term_exe, target_str, title_tag)

    args.extend(["--", *inner_cmd])
    return args


@dataclass
class SandboxInstance:
    sandbox_id: str
    kind: str
    target_dir: str
    dir_mode: SandboxDirMode
    target_owner: str
    original_window_id: int
    bwrap_pid: int
    proc: subprocess.Popen[Any] | None = None
    created_at: float = field(default_factory=time.time)

    def is_alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def to_dict(self) -> dict[str, Any]:
        return {
            "sandbox_id": self.sandbox_id,
            "kind": self.kind,
            "target_dir": self.target_dir,
            "dir_mode": self.dir_mode,
            "target_owner": self.target_owner,
            "original_window_id": self.original_window_id,
            "bwrap_pid": self.bwrap_pid,
            "alive": self.is_alive(),
            "created_at": self.created_at,
        }


def _host_dbus_has_owner(bus_name: str) -> bool:
    if Gio is None or GLib is None:
        return False
    try:
        conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        res = conn.call_sync(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "NameHasOwner",
            GLib.Variant("(s)", (bus_name,)),
            GLib.VariantType("(b)"),
            Gio.DBusCallFlags.NONE,
            1000,
            None,
        )
        return bool(res.unpack()[0])
    except Exception:
        return False


class SandboxAppManager:
    """Tracks and manages bwrap-sandboxed GUI app instances."""

    def __init__(
        self,
        policy: PolicyEngine,
        audit: AuditLogger,
        a11y: Any = None,
        on_mounts_changed: Any = None,
    ) -> None:
        self._policy = policy
        self._audit = audit
        self._a11y = a11y
        self._on_mounts_changed = on_mounts_changed
        self._lock = threading.RLock()
        self._instances: dict[str, SandboxInstance] = {}
        self._ime_proxy_proc: subprocess.Popen[Any] | None = None
        self._ime_proxy_sock: Path | None = None

    def ensure_ime_proxy(self) -> tuple[str | None, str]:
        """Start/reuse a filtered xdg-dbus-proxy exposing ONLY host IME & appearance services.

        Always returns `im_module = 'wayland'` so GTK4/GTK3/Qt apps inside `bwrap` use native
        Wayland `zwp_text_input_v3` over the bind-mounted Wayland socket (matching normal host
        Wayland windows on both fcitx5 and IBus GNOME sessions), while keeping the filtered proxy
        mounted for `IBUS_ADDRESS` / `IBUS_USE_PORTAL=1` fallback.
        """
        im_module = "wayland"
        proxy_bin = shutil.which("xdg-dbus-proxy")
        host_bus = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "").strip()
        if not host_bus:
            uid_bus = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "bus"
            if uid_bus.exists():
                host_bus = f"unix:path={uid_bus}"
        if not proxy_bin or not host_bus:
            return None, "wayland"

        with self._lock:
            if (
                self._ime_proxy_proc is not None
                and self._ime_proxy_proc.poll() is None
                and self._ime_proxy_sock is not None
                and self._ime_proxy_sock.exists()
            ):
                return str(self._ime_proxy_sock), im_module

            if self._ime_proxy_proc is not None and self._ime_proxy_proc.poll() is None:
                try:
                    self._ime_proxy_proc.terminate()
                except OSError:
                    pass
                self._ime_proxy_proc = None

            runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "muta"
            try:
                runtime.mkdir(parents=True, exist_ok=True)
            except OSError:
                return None, "wayland"

            sock = runtime / "ime-dbus-proxy.sock"
            try:
                if sock.exists():
                    sock.unlink()
            except OSError:
                pass

            try:
                proc = subprocess.Popen(
                    [
                        proxy_bin,
                        host_bus,
                        str(sock),
                        "--filter",
                        "--talk=org.freedesktop.portal.IBus",
                        "--talk=org.freedesktop.IBus",
                        "--talk=org.freedesktop.IBus.Panel",
                        "--talk=org.freedesktop.portal.Fcitx",
                        "--talk=org.fcitx.Fcitx5",
                        "--call=org.freedesktop.portal.Desktop=org.freedesktop.portal.Settings.*@/org/freedesktop/portal/desktop",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError:
                return None, "wayland"

            self._ime_proxy_proc = proc
            self._ime_proxy_sock = sock

        for _ in range(30):
            if sock.exists():
                return str(sock), im_module
            if proc.poll() is not None:
                break
            time.sleep(0.05)

        return (str(sock) if sock.exists() else None), im_module

    def _stop_ime_proxy(self) -> None:
        with self._lock:
            proc = self._ime_proxy_proc
            sock = self._ime_proxy_sock
            self._ime_proxy_proc = None
            self._ime_proxy_sock = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if sock is not None:
            try:
                if sock.exists():
                    sock.unlink()
            except OSError:
                pass

    def _notify_mounts_changed(self) -> None:
        if self._on_mounts_changed is not None:
            try:
                self._on_mounts_changed()
            except Exception:
                pass

    def active_mounts(self) -> list[tuple[str, str]]:
        """Return (target_dir, dir_mode) for all currently alive sandboxed GUI instances."""
        with self._lock:
            dead = [k for k, v in self._instances.items() if not v.is_alive()]
            for k in dead:
                self._instances.pop(k, None)
            # If the same path is mounted both rw and ro, prefer rw (already authorized)
            by_dir: dict[str, str] = {}
            for inst in self._instances.values():
                cur = by_dir.get(inst.target_dir)
                if cur != "rw":
                    by_dir[inst.target_dir] = inst.dir_mode
            return list(by_dir.items())

    def detect_directory(
        self,
        *,
        window_id: int,
        pid: int,
        app_id: str,
        title: str,
    ) -> dict[str, Any]:
        cfg = self._policy.config
        is_hp, kind = classify_high_privilege_app(app_id, cfg)
        res = detect_window_directory(
            window_id=window_id,
            pid=pid,
            app_id=app_id,
            title=title,
            kind=kind or "other",
            a11y_service=self._a11y,
        )
        res["is_high_privilege"] = is_hp
        res["kind"] = kind or "other"
        if kind == "nautilus":
            res["sandbox_app"] = "nautilus"
            res["sandbox_app_label"] = "Nautilus"
            res["sandbox_supported_native"] = True
            res["sandbox_fallback_reason"] = ""
        elif kind == "terminal":
            prof, _exe, native, reason = resolve_terminal_sandbox_target(app_id)
            res["sandbox_app"] = prof.id if prof else ""
            res["sandbox_app_label"] = prof.display_name if prof else ""
            res["sandbox_supported_native"] = bool(native)
            res["sandbox_fallback_reason"] = reason
        else:
            res["sandbox_app"] = ""
            res["sandbox_app_label"] = ""
            res["sandbox_supported_native"] = False
            res["sandbox_fallback_reason"] = "unsupported_app"
        return res

    def launch_sandboxed_app(
        self,
        *,
        kind: str,
        target_dir: str,
        dir_mode: SandboxDirMode,
        target_owner: str,
        original_window_id: int,
        wayland_display: str = "",
        source_app_id: str = "",
        include_policy_dirs: bool = False,
        include_home_rw: bool = False,
    ) -> dict[str, Any]:
        cfg = self._policy.config
        sandbox_id = f"sbx_{uuid.uuid4().hex[:10]}"
        ime_proxy_sock, im_module = self.ensure_ime_proxy()
        resolved_app = "nautilus"
        native_match = True
        fallback_reason = ""
        if kind == "terminal":
            prof, _exe, native_match, fallback_reason = resolve_terminal_sandbox_target(source_app_id)
            resolved_app = prof.id if prof else ""
        argv = build_sandbox_gui_bwrap_argv(
            kind=kind,
            target_dir=target_dir,
            dir_mode=dir_mode,
            policy=cfg,
            wayland_display=wayland_display,
            sandbox_id=sandbox_id,
            source_app_id=source_app_id,
            include_policy_dirs=include_policy_dirs,
            include_home_rw=include_home_rw,
            ime_proxy_sock=ime_proxy_sock,
            im_module=im_module,
        )

        env = os.environ.copy()
        for var in ("LD_PRELOAD", "LD_LIBRARY_PATH", "GI_TYPELIB_PATH", "GSETTINGS_BACKEND"):
            env.pop(var, None)

        proc = subprocess.Popen(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        inst = SandboxInstance(
            sandbox_id=sandbox_id,
            kind=kind,
            target_dir=str(Path(os.path.expanduser(target_dir)).resolve(strict=False)),
            dir_mode=dir_mode,
            target_owner=target_owner,
            original_window_id=original_window_id,
            bwrap_pid=proc.pid,
            proc=proc,
        )
        with self._lock:
            self._instances[sandbox_id] = inst

        self._notify_mounts_changed()
        self._audit.log(
            "sandbox_app",
            "launch",
            "allow",
            detail={
                "sandbox_id": sandbox_id,
                "kind": kind,
                "source_app_id": source_app_id,
                "sandbox_app": resolved_app,
                "native_match": native_match,
                "fallback_reason": fallback_reason,
                "target_dir": inst.target_dir,
                "dir_mode": dir_mode,
                "original_window_id": original_window_id,
                "bwrap_pid": proc.pid,
            },
        )
        out = inst.to_dict()
        out["sandbox_app"] = resolved_app
        out["sandbox_supported_native"] = native_match
        out["sandbox_fallback_reason"] = fallback_reason
        return out

    def check_busy(self, sandbox_id: str) -> dict[str, Any]:
        with self._lock:
            inst = self._instances.get(sandbox_id)
        if inst is None or not inst.is_alive():
            return {"busy": False, "processes": []}

        active = _find_busy_commands(inst.bwrap_pid)
        return {"busy": bool(active), "processes": active}

    def close_sandbox(self, sandbox_id: str) -> bool:
        with self._lock:
            inst = self._instances.pop(sandbox_id, None)
        if inst is None:
            return False
        if inst.proc is not None and inst.proc.poll() is None:
            try:
                os.killpg(inst.proc.pid, signal.SIGTERM)
            except OSError:
                try:
                    inst.proc.terminate()
                except OSError:
                    pass
        self._notify_mounts_changed()
        self._audit.log(
            "sandbox_app",
            "close",
            "allow",
            detail={"sandbox_id": sandbox_id, "target_dir": inst.target_dir},
        )
        return True

    def match_pid(self, pid: int, ai_window_pids: list[int] | None = None) -> dict[str, Any]:
        """Determine whether `pid` belongs to an active Muta sandbox or an AI-owned process tree."""
        with self._lock:
            # Prune dead sandboxes lazily
            dead = [k for k, v in self._instances.items() if not v.is_alive()]
            for k in dead:
                self._instances.pop(k, None)
            pid_to_inst = {inst.bwrap_pid: inst for inst in self._instances.values()}

        matched_bwrap = is_pid_descendant_of(pid, set(pid_to_inst.keys()))
        if matched_bwrap is not None:
            inst = pid_to_inst[matched_bwrap]
            return {
                "matched": True,
                "source": "sandbox",
                "sandbox": inst.to_dict(),
            }

        cfg = self._policy.config
        if cfg.windows.inherit_ai_spawned_windows == "all_ai_spawned" and ai_window_pids:
            anc = is_pid_descendant_of(pid, {p for p in ai_window_pids if p > 0})
            if anc is not None:
                return {
                    "matched": True,
                    "source": "ai_process_tree",
                    "ancestor_pid": anc,
                }

        return {"matched": False, "source": "none"}

    def list_instances(self) -> list[dict[str, Any]]:
        with self._lock:
            dead = [k for k, v in self._instances.items() if not v.is_alive()]
            for k in dead:
                self._instances.pop(k, None)
            return [inst.to_dict() for inst in self._instances.values()]

    def close_all(self) -> None:
        with self._lock:
            ids = list(self._instances.keys())
        for sid in ids:
            self.close_sandbox(sid)
        self._stop_ime_proxy()
