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

from .audit import AuditLogger
from .errors import ERR_BACKEND_UNAVAILABLE, ERR_INVALID_ARGUMENT, MutaError
from .policy import DirectoryRule, PolicyConfig, PolicyEngine, SandboxDirMode

_SHELL_NAMES = {"bash", "zsh", "fish", "sh", "dash", "nu"}
_IGNORED_BUSY_PROCS = {
    "bwrap",
    "dbus-run-session",
    "dbus-daemon",
    "ptyxis",
    "ptyxis-agent",
    "gnome-terminal",
    "gnome-terminal-server",
    "nautilus",
    "bash",
    "zsh",
    "fish",
    "sh",
    "dash",
    "at-spi-bus-launcher",
    "at-spi2-registryd",
    "gvfsd",
    "gvfsd-metadata",
    "gvfsd-trash",
    "gvfsd-localtest",
    "xdg-desktop-portal",
    "xdg-document-portal",
    "xdg-permission-store",
    "fusermount3",
    "dconf-service",
}

_NAUTILUS_PATTERNS = ("*nautilus*", "org.gnome.nautilus*")
_TERMINAL_PATTERNS = (
    "*ptyxis*",
    "org.gnome.terminal*",
    "*ghostty*",
    "*wezterm*",
    "*alacritty*",
    "*kitty*",
    "xterm*",
    "*konsole*",
    "*foot*",
)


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


def _extract_path_from_title(title: str) -> str | None:
    """Extract an existing directory path from a terminal or file-manager window title."""
    t = (title or "").strip()
    if not t:
        return None
    home = str(Path.home())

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

    # Pattern 3: Japanese/English well-known folder titles in Nautilus
    special: dict[str, Path] = {
        "ホーム": Path(home),
        "home": Path(home),
        "デスクトップ": Path(home) / "Desktop",
        "desktop": Path(home) / "Desktop",
        "ダウンロード": Path(home) / "Downloads",
        "downloads": Path(home) / "Downloads",
        "ドキュメント": Path(home) / "Documents",
        "documents": Path(home) / "Documents",
        "ビデオ": Path(home) / "Videos",
        "videos": Path(home) / "Videos",
        "ピクチャ": Path(home) / "Pictures",
        "pictures": Path(home) / "Pictures",
        "ミュージック": Path(home) / "Music",
        "music": Path(home) / "Music",
        "screencasts": Path(home) / "Videos" / "Screencasts",
    }
    low = t.lower()
    if low in special and special[low].is_dir():
        return str(special[low].resolve())

    # Pattern 4: direct child of $HOME or common top-level dirs matching window title
    for base in (
        Path(home),
        Path(home) / "Desktop",
        Path(home) / "Videos",
        Path(home) / "Documents",
        Path(home) / "Downloads",
        Path(home) / "repos",
    ):
        cand_path = base / t
        if cand_path.is_dir():
            return str(cand_path.resolve())

    return None


def _reconstruct_nautilus_path_from_a11y(a11y_service: Any, window_id: int, pid: int, title: str, app_id: str) -> str | None:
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
            max_depth=8,
            max_nodes=180,
        )
        data = json.loads(tree_json)
        tree = data.get("tree")
        if not tree:
            return None

        # Collect path bar button labels in order
        segments: list[str] = []

        def _walk(node: dict[str, Any]) -> None:
            role = (node.get("role") or "").lower()
            name = (node.get("name") or "").strip()
            if role in ("push button", "toggle button", "label") and name:
                segments.append(name)
            for ch in node.get("children") or []:
                _walk(ch)

        _walk(tree)

        home = Path.home()
        # Look for a breadcrumb sequence starting with "ホーム" or "Home" or "/"
        for idx, seg in enumerate(segments):
            if seg in ("ホーム", "Home", home.name):
                cur = home
                matched_any = False
                for nxt in segments[idx + 1 : idx + 10]:
                    if not nxt or "/" in nxt:
                        continue
                    candidate = cur / nxt
                    if candidate.is_dir():
                        cur = candidate
                        matched_any = True
                    elif matched_any:
                        break
                if matched_any or (title in ("ホーム", "Home")):
                    return str(cur.resolve())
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
        # 1. Inspect descendant shells in /proc/<pid>
        if pid > 0:
            pmap = _read_proc_ppid_map()
            descs = _descendants_of(pid, pmap)
            # Prefer deepest shell process
            for cpid, comm in reversed(descs):
                if comm in _SHELL_NAMES:
                    cwd = _read_proc_cwd(cpid)
                    if cwd:
                        return {"path": cwd, "confident": True, "source": "proc_shell_cwd"}
            # Fallback to any descendant or pid itself
            for cpid, _ in reversed(descs):
                cwd = _read_proc_cwd(cpid)
                if cwd and cwd != "/":
                    return {"path": cwd, "confident": True, "source": "proc_child_cwd"}
            cwd = _read_proc_cwd(pid)
            if cwd and cwd != "/":
                return {"path": cwd, "confident": True, "source": "proc_cwd"}

        from_title = _extract_path_from_title(title)
        if from_title:
            return {"path": from_title, "confident": True, "source": "window_title"}
        return {"path": str(Path.home()), "confident": False, "source": "fallback_home"}

    if kind == "nautilus":
        from_a11y = _reconstruct_nautilus_path_from_a11y(a11y_service, window_id, pid, title, app_id)
        if from_a11y:
            return {"path": from_a11y, "confident": True, "source": "atspi_pathbar"}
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
    app_cmd: list[str] | None = None,
) -> list[str]:
    """Construct bwrap command to run a confined Nautilus or Terminal GUI window."""
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise MutaError(ERR_BACKEND_UNAVAILABLE, "bubblewrap (bwrap) binary not found in PATH")

    resolved_target = Path(os.path.expanduser(target_dir)).resolve(strict=False)
    if not resolved_target.is_dir():
        raise MutaError(ERR_INVALID_ARGUMENT, f"Target directory does not exist: {resolved_target}")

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

    # GPU / EGL access for GTK4 rendering
    if Path("/dev/dri").exists():
        args.extend(["--dev-bind", "/dev/dri", "/dev/dri"])
    for sys_sub in ("/sys/dev", "/sys/devices", "/sys/bus/pci"):
        if Path(sys_sub).exists():
            args.extend(["--ro-bind", sys_sub, sys_sub])
    if Path("/var/cache/fontconfig").is_dir():
        args.extend(["--ro-bind", "/var/cache/fontconfig", "/var/cache/fontconfig"])

    # Pass through ONLY the Wayland compositor socket (not host D-Bus / portals / keyring)
    if wl_socket.exists():
        args.extend(["--bind", str(wl_socket), str(wl_socket)])

    # Network follows existing console.network policy
    if policy.console.network == "deny":
        args.append("--unshare-net")
    else:
        args.append("--share-net")

    # Mount ONLY the single inherited target directory (RW or RO)
    target_str = str(resolved_target)
    if dir_mode == "rw":
        args.extend(["--bind", target_str, target_str])
    else:
        args.extend(["--ro-bind", target_str, target_str])

    # Apply any deeper `deny` or `ro` subpath rules from policy.directories under target_dir
    sorted_rules: list[DirectoryRule] = sorted(
        policy.directories, key=lambda r: len(r.normalized_path().parts)
    )
    for rule in sorted_rules:
        rpath = rule.normalized_path()
        if rpath == resolved_target:
            continue
        try:
            rpath.relative_to(resolved_target)
        except ValueError:
            continue
        rstr = str(rpath)
        if rule.mode == "deny":
            if rpath.is_file():
                args.extend(["--ro-bind", "/dev/null", rstr])
            else:
                args.extend(["--tmpfs", rstr])
        elif rule.mode == "ro" and rpath.exists():
            args.extend(["--ro-bind", rstr, rstr])

    # Auto-mask sensitive $HOME credential directories if $HOME (or an ancestor) is mounted
    if policy.windows.mask_sensitive_home_dirs:
        home_covered = False
        try:
            home_dir.relative_to(resolved_target)
            home_covered = True
        except ValueError:
            home_covered = False
        if home_covered:
            for rel in policy.windows.sensitive_home_dirs:
                sp = (home_dir / rel).resolve(strict=False)
                if not sp.exists():
                    continue
                if sp.is_file():
                    args.extend(["--ro-bind", "/dev/null", str(sp)])
                elif sp.is_dir():
                    args.extend(["--tmpfs", str(sp)])

    # Clean environment (no devkit LD_PRELOAD, no host DBUS_SESSION_BUS_ADDRESS)
    for unset_var in (
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "GI_TYPELIB_PATH",
        "DBUS_SESSION_BUS_ADDRESS",
        "GSETTINGS_BACKEND",
    ):
        args.extend(["--unsetenv", unset_var])

    args.extend([
        "--setenv", "HOME", str(home_dir),
        "--setenv", "XDG_RUNTIME_DIR", str(xdg_runtime),
        "--setenv", "WAYLAND_DISPLAY", wl_disp,
        "--setenv", "GDK_BACKEND", "wayland",
        "--setenv", "ACCESSIBILITY_ENABLED", "1",
        "--setenv", "GNOME_ACCESSIBILITY", "1",
        "--setenv", "MUTA_SANDBOX_ID", sandbox_id,
        "--chdir", target_str,
    ])

    if app_cmd is not None:
        inner_cmd = list(app_cmd)
    elif kind == "nautilus":
        nautilus = shutil.which("nautilus") or "/usr/bin/nautilus"
        inner_cmd = ["dbus-run-session", "--", nautilus, "--new-window", target_str]
    else:
        ptyxis = shutil.which("ptyxis")
        if ptyxis:
            title_tag = f"[Muta Sandbox {dir_mode.upper()}] "
            inner_cmd = ["dbus-run-session", "--", ptyxis, "--standalone", "--title-prefix", title_tag]
        else:
            term = shutil.which("gnome-terminal") or shutil.which("xterm") or "/usr/bin/xterm"
            inner_cmd = ["dbus-run-session", "--", term]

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
    ) -> dict[str, Any]:
        cfg = self._policy.config
        sandbox_id = f"sbx_{uuid.uuid4().hex[:10]}"
        argv = build_sandbox_gui_bwrap_argv(
            kind=kind,
            target_dir=target_dir,
            dir_mode=dir_mode,
            policy=cfg,
            wayland_display=wayland_display,
            sandbox_id=sandbox_id,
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
                "target_dir": inst.target_dir,
                "dir_mode": dir_mode,
                "original_window_id": original_window_id,
                "bwrap_pid": proc.pid,
            },
        )
        return inst.to_dict()

    def check_busy(self, sandbox_id: str) -> dict[str, Any]:
        with self._lock:
            inst = self._instances.get(sandbox_id)
        if inst is None or not inst.is_alive():
            return {"busy": False, "processes": []}

        descs = _descendants_of(inst.bwrap_pid)
        active = sorted({comm for _, comm in descs if comm and comm not in _IGNORED_BUSY_PROCS})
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
