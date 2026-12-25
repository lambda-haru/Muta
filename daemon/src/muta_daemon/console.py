"""Bubblewrap (bwrap) + Linux PTY dedicated AI console & multiplexer.

Provides:
- Mount-namespace-isolated persistent bash sessions via `bwrap`
  (host /home hidden; only policy-allowed dirs mounted rw/ro; denied subdirs masked with tmpfs)
- Structured `exec()` returning (exit_code, stdout, stderr, cwd, timed_out)
- Ring buffer with sequence numbers for lightweight GNOME Shell sidebar view
- Local Unix domain socket per session so external `ptyxis -- muta-attach <id>`
  attaches live to the exact same PTY
"""

from __future__ import annotations

import errno
import fcntl
import os
import pty
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import termios
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .audit import AuditLogger
from .errors import (
    ERR_APPROVAL_REQUIRED,
    ERR_BACKEND_UNAVAILABLE,
    ERR_NOT_FOUND,
    ERR_PERMISSION_DENIED,
    MutaError,
)
from .policy import DirectoryRule, PolicyConfig, PolicyEngine

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07]*\x07")


def runtime_dir() -> Path:
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    base = Path(xdg) if xdg else Path(f"/tmp/muta-runtime-{os.getuid()}")
    d = base / "muta"
    d.mkdir(parents=True, exist_ok=True)
    return d


@dataclass
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    cwd: str
    timed_out: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "cwd": self.cwd,
            "timed_out": self.timed_out,
        }


_MODE_SORT_ORDER = {"rw": 0, "ro": 1, "deny": 2}


def build_bwrap_argv(
    policy: PolicyConfig,
    *,
    session_id: str = "default",
    initial_cwd: str | None = None,
    shell_cmd: list[str] | None = None,
    extra_dirs: list[tuple[str, str]] | None = None,
) -> list[str]:
    """Construct deterministic bwrap arguments enforcing PolicyConfig + active sandbox mounts."""
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise MutaError(ERR_BACKEND_UNAVAILABLE, "bubblewrap (bwrap) binary not found in PATH")

    user = os.environ.get("USER", "user")
    home_path = Path.home().resolve()
    home_dir = str(home_path)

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
        home_dir,
        "--ro-bind",
        "/usr",
        "/usr",
    ]

    # Handle merged-/usr symlinks or real directories cleanly
    for top in ("/bin", "/sbin", "/lib", "/lib64"):
        p = Path(top)
        if p.is_symlink():
            args.extend(["--symlink", os.readlink(top), top])
        elif p.is_dir():
            args.extend(["--ro-bind", top, top])

    # Read-only /etc essentials (DNS, TLS certs, passwd/group, etc.)
    if Path("/etc").is_dir():
        args.extend(["--ro-bind", "/etc", "/etc"])

    # Network isolation toggle from flexible policy
    if policy.console.network == "deny":
        args.append("--unshare-net")
    else:
        args.append("--share-net")

    # Merge policy directory rules with active sandboxed GUI app directories.
    # Sort shallowest-first, then rw -> ro -> deny so stricter rules override on equal paths.
    combined_rules: list[DirectoryRule] = list(policy.directories)
    for ep, em in extra_dirs or []:
        mode_val = "ro" if em == "ro" else "rw"
        combined_rules.append(DirectoryRule(path=ep, mode=mode_val))

    sorted_rules: list[DirectoryRule] = sorted(
        combined_rules,
        key=lambda r: (len(r.normalized_path().parts), _MODE_SORT_ORDER.get(r.mode, 9)),
    )
    first_allowed_dir: str | None = None
    home_covered = False
    for rule in sorted_rules:
        resolved = rule.normalized_path()
        target = str(resolved)
        if rule.mode == "deny":
            # Mask excluded subdirectory with an empty read-only/tmpfs mount
            if resolved.is_file():
                args.extend(["--ro-bind", "/dev/null", target])
            else:
                args.extend(["--tmpfs", target])
        elif resolved.exists():
            if first_allowed_dir is None:
                first_allowed_dir = target
            flag = "--bind" if rule.mode == "rw" else "--ro-bind"
            args.extend([flag, target, target])
            try:
                home_path.relative_to(resolved)
                home_covered = True
            except ValueError:
                pass

    # Auto-mask sensitive $HOME credential directories whenever $HOME (or an ancestor) is mounted
    if home_covered and policy.windows.mask_sensitive_home_dirs:
        for rel in policy.windows.sensitive_home_dirs:
            sp = (home_path / rel).resolve(strict=False)
            if not sp.exists():
                continue
            if sp.is_file():
                args.extend(["--ro-bind", "/dev/null", str(sp)])
            elif sp.is_dir():
                args.extend(["--tmpfs", str(sp)])

    # Choose working directory inside the container
    cwd = initial_cwd
    if cwd:
        # Only chdir to initial_cwd if it's inside an allowed directory
        eval_cwd = _is_path_mounted(Path(cwd), sorted_rules)
        if not eval_cwd:
            cwd = first_allowed_dir or home_dir
    else:
        cwd = first_allowed_dir or home_dir

    args.extend(["--chdir", cwd])
    args.extend([
        "--unsetenv", "LD_PRELOAD",
        "--unsetenv", "LD_LIBRARY_PATH",
        "--unsetenv", "GI_TYPELIB_PATH",
        "--setenv", "HOME", home_dir,
        "--setenv", "USER", user,
        "--setenv", "TERM", "xterm-256color",
        "--setenv", "MUTA_SANDBOX", "1",
        "--setenv", "MUTA_SESSION_ID", session_id,
        "--setenv", "PS1", r"muta:\w\$ ",
        "--setenv", "PROMPT_COMMAND", r'printf "\033]0;Muta Console (%s): %s\007" "${MUTA_SESSION_ID:-default}" "$PWD"',
    ])

    args.extend(shell_cmd or ["/bin/bash", "--norc", "--noprofile", "-i"])
    return args


def _is_path_mounted(target: Path, rules: list[DirectoryRule]) -> bool:
    res = target.resolve(strict=False)
    matched_mode: str | None = None
    for rule in rules:
        rp = rule.normalized_path()
        if res == rp or rp in res.parents:
            matched_mode = rule.mode
    return matched_mode in ("rw", "ro")


class BwrapPtySession:
    """Single persistent bwrap bash shell attached to a Linux PTY + Unix socket."""

    def __init__(
        self,
        session_id: str,
        policy: PolicyConfig,
        *,
        initial_cwd: str | None = None,
        use_bwrap: bool = True,
        extra_dirs: list[tuple[str, str]] | None = None,
    ) -> None:
        self.session_id = session_id
        self.created_at = time.time()
        self.cwd = initial_cwd or str(Path.home())
        self.use_bwrap = use_bwrap
        self.extra_dirs: tuple[tuple[str, str], ...] = tuple(sorted(extra_dirs or []))
        self._closed = False

        self._master_fd: int = -1
        self._proc: subprocess.Popen[bytes] | None = None
        self._exec_lock = threading.Lock()
        self._buf_lock = threading.Lock()
        self._buf_cond = threading.Condition(self._buf_lock)
        self._chunks: deque[tuple[int, str]] = deque(maxlen=4000)
        self._seq = 0

        # Attached external terminal sockets (muta-attach / ptyxis)
        self._clients_lock = threading.Lock()
        self._clients: list[socket.socket] = []
        self._sock_path = runtime_dir() / f"pty-{session_id}.sock"
        self._server_sock: socket.socket | None = None

        self._start_process(policy, initial_cwd=initial_cwd, extra_dirs=list(self.extra_dirs))
        self._start_reader_thread()
        self._start_socket_server()

    @property
    def socket_path(self) -> Path:
        return self._sock_path

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None and not self._closed

    def _start_process(
        self,
        policy: PolicyConfig,
        *,
        initial_cwd: str | None,
        extra_dirs: list[tuple[str, str]] | None = None,
    ) -> None:
        if self.use_bwrap:
            argv = build_bwrap_argv(
                policy,
                session_id=self.session_id,
                initial_cwd=initial_cwd,
                extra_dirs=extra_dirs,
            )
        else:
            argv = ["/bin/bash", "--norc", "--noprofile", "-i"]

        master_fd, slave_fd = pty.openpty()
        # Set reasonable initial window size
        winsize = struct.pack("HHHH", 32, 120, 0, 0)
        fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, winsize)

        def _preexec() -> None:
            os.setsid()
            fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)

        env = os.environ.copy()
        for var in ("LD_PRELOAD", "LD_LIBRARY_PATH", "GI_TYPELIB_PATH"):
            env.pop(var, None)
        env["TERM"] = "xterm-256color"
        env["PS1"] = r"muta:\w\$ "

        try:
            self._proc = subprocess.Popen(
                argv,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                preexec_fn=_preexec,
                close_fds=True,
                env=env,
            )
        finally:
            os.close(slave_fd)

        self._master_fd = master_fd
        # Disable bracketed paste & set clean prompt
        os.write(
            self._master_fd,
            b"bind 'set enable-bracketed-paste off' 2>/dev/null || true\n",
        )
        time.sleep(0.08)

    def _start_reader_thread(self) -> None:
        t = threading.Thread(
            target=self._reader_loop, name=f"muta-pty-read-{self.session_id}", daemon=True
        )
        t.start()

    def _reader_loop(self) -> None:
        while not self._closed:
            try:
                rlist, _, _ = select.select([self._master_fd], [], [], 0.2)
            except (ValueError, OSError):
                break
            if not rlist:
                if self._proc and self._proc.poll() is not None:
                    break
                continue
            try:
                data = os.read(self._master_fd, 4096)
            except OSError as exc:
                if exc.errno == errno.EIO:
                    break
                break
            if not data:
                break

            text = data.decode("utf-8", errors="replace")
            with self._buf_cond:
                self._seq += 1
                self._chunks.append((self._seq, text))
                self._buf_cond.notify_all()

            self._broadcast_to_clients(data)

    def _broadcast_to_clients(self, data: bytes) -> None:
        dead: list[socket.socket] = []
        with self._clients_lock:
            for sock in self._clients:
                try:
                    sock.sendall(data)
                except OSError:
                    dead.append(sock)
            for sock in dead:
                self._clients.remove(sock)
                try:
                    sock.close()
                except OSError:
                    pass

    def _start_socket_server(self) -> None:
        if self._sock_path.exists():
            try:
                self._sock_path.unlink()
            except OSError:
                pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self._sock_path))
        os.chmod(self._sock_path, 0o600)
        srv.listen(4)
        srv.settimeout(0.5)
        self._server_sock = srv

        t = threading.Thread(
            target=self._accept_loop, name=f"muta-pty-sock-{self.session_id}", daemon=True
        )
        t.start()

    def _accept_loop(self) -> None:
        assert self._server_sock is not None
        while not self._closed:
            try:
                conn, _ = self._server_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            # Replay recent buffer cleanly (strip internal __MUTA_ sentinel lines)
            _, recent = self.read_buffer(0)
            if recent:
                visible_lines = [
                    ln for ln in recent[-8192:].splitlines(keepends=True)
                    if "__MUTA_" not in ln and "__muta_err=" not in ln and "enable-bracketed-paste" not in ln
                ]
                if visible_lines:
                    try:
                        conn.sendall("".join(visible_lines).encode("utf-8", errors="replace"))
                    except OSError:
                        conn.close()
                        continue
            with self._clients_lock:
                self._clients.append(conn)
            threading.Thread(
                target=self._client_input_loop, args=(conn,), daemon=True
            ).start()

    def _client_input_loop(self, conn: socket.socket) -> None:
        try:
            while not self._closed:
                data = conn.recv(4096)
                if not data:
                    break
                self.send_input_bytes(data)
        except OSError:
            pass
        finally:
            with self._clients_lock:
                if conn in self._clients:
                    self._clients.remove(conn)
            try:
                conn.close()
            except OSError:
                pass

    def send_input(self, text: str) -> None:
        self.send_input_bytes(text.encode("utf-8"))

    def send_input_bytes(self, data: bytes) -> None:
        if not self.is_alive():
            raise MutaError(ERR_BACKEND_UNAVAILABLE, f"Session {self.session_id} is not running")
        os.write(self._master_fd, data)

    def read_buffer(self, since_seq: int = 0) -> tuple[int, str]:
        with self._buf_lock:
            out = "".join(chunk for seq, chunk in self._chunks if seq > since_seq)
            return self._seq, out

    def exec_command(self, command: str, timeout_ms: int = 30000) -> ExecResult:
        """Execute a command in this persistent shell and capture structured output."""
        with self._exec_lock:
            if not self.is_alive():
                raise MutaError(ERR_BACKEND_UNAVAILABLE, f"Session {self.session_id} exited")

            tok = uuid.uuid4().hex[:12]
            start_marker = f"__MUTA_START_{tok}__"
            stderr_marker = f"__MUTA_STDERR_{tok}__"
            end_prefix = f"__MUTA_END_{tok}__"
            err_file = f"/tmp/.muta_err_{tok}"

            # Split marker strings in bash printf so echoed input never matches sentinels
            script = (
                f"__muta_err={err_file}; "
                f"printf '__MUTA_''START_{tok}__\\n'; "
                f"{{ {command}\n}} 2>\"$__muta_err\"; "
                f"__muta_rc=$?; "
                f"printf '\\n__MUTA_''STDERR_{tok}__\\n'; "
                f"cat \"$__muta_err\" 2>/dev/null; "
                f"rm -f \"$__muta_err\"; "
                f"printf '\\n__MUTA_''END_{tok}__%d__%s__\\n' \"$__muta_rc\" \"$PWD\"\n"
            )

            with self._buf_lock:
                start_seq = self._seq

            os.write(self._master_fd, script.encode("utf-8"))

            deadline = time.monotonic() + (timeout_ms / 1000.0)
            captured = ""
            end_re = re.compile(re.escape(end_prefix) + r"(\d+)__(.*?)__")
            timed_out = False

            while True:
                with self._buf_cond:
                    _, captured = self.read_buffer_locked(start_seq)
                    if end_re.search(captured):
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        break
                    self._buf_cond.wait(timeout=min(remaining, 0.2))

            if timed_out:
                # Interrupt stuck command cleanly with Ctrl+C
                try:
                    os.write(self._master_fd, b"\x03")
                except OSError:
                    pass
                cleaned = _clean_pty_text(captured)
                if start_marker in cleaned:
                    cleaned = cleaned.split(start_marker, 1)[1].lstrip("\r\n")
                return ExecResult(
                    exit_code=124,
                    stdout=cleaned,
                    stderr=f"Command timed out after {timeout_ms} ms",
                    cwd=self.cwd,
                    timed_out=True,
                )

            cleaned = _clean_pty_text(captured)
            stdout_text = ""
            stderr_text = ""
            exit_code = 0

            if start_marker in cleaned:
                body = cleaned.split(start_marker, 1)[1]
            else:
                body = cleaned

            m = end_re.search(body)
            if m:
                exit_code = int(m.group(1))
                self.cwd = m.group(2).strip()
                body = body[: m.start()]

            if stderr_marker in body:
                stdout_part, stderr_part = body.split(stderr_marker, 1)
                stdout_text = stdout_part.strip("\r\n")
                stderr_text = stderr_part.strip("\r\n")
            else:
                stdout_text = body.strip("\r\n")

            return ExecResult(
                exit_code=exit_code,
                stdout=stdout_text,
                stderr=stderr_text,
                cwd=self.cwd,
                timed_out=False,
            )

    def read_buffer_locked(self, since_seq: int) -> tuple[int, str]:
        out = "".join(chunk for seq, chunk in self._chunks if seq > since_seq)
        return self._seq, out

    def close(self) -> None:
        self._closed = True
        if self._server_sock:
            try:
                self._server_sock.close()
            except OSError:
                pass
        if self._sock_path.exists():
            try:
                self._sock_path.unlink()
            except OSError:
                pass
        with self._clients_lock:
            for sock in self._clients:
                try:
                    sock.close()
                except OSError:
                    pass
            self._clients.clear()
        if self._proc and self._proc.poll() is None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=1.5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
        if self._master_fd >= 0:
            try:
                os.close(self._master_fd)
            except OSError:
                pass
            self._master_fd = -1


def _clean_pty_text(raw: str) -> str:
    return ANSI_RE.sub("", raw).replace("\r\n", "\n").replace("\r", "")


class ConsoleManager:
    """Manages multiple persistent bwrap PTY sessions governed by PolicyEngine."""

    def __init__(
        self,
        policy: PolicyEngine,
        audit: AuditLogger,
        *,
        use_bwrap: bool = True,
        extra_dirs_provider: Callable[[], list[tuple[str, str]]] | None = None,
    ) -> None:
        self.policy = policy
        self.audit = audit
        self.use_bwrap = use_bwrap
        self._extra_dirs_provider = extra_dirs_provider
        self._lock = threading.RLock()
        self._sessions: dict[str, BwrapPtySession] = {}
        self.policy.add_listener(self._on_policy_changed)

    def set_extra_dirs_provider(self, provider: Callable[[], list[tuple[str, str]]] | None) -> None:
        self._extra_dirs_provider = provider

    def _current_extra_dirs(self) -> tuple[tuple[str, str], ...]:
        if self._extra_dirs_provider is None:
            return ()
        try:
            return tuple(sorted((str(p), str(m)) for p, m in self._extra_dirs_provider()))
        except Exception:
            return ()

    def _reconfigure_sessions(self) -> None:
        extra = list(self._current_extra_dirs())
        with self._lock:
            for sid, sess in list(self._sessions.items()):
                prev_cwd = sess.cwd
                sess.close()
                self._sessions[sid] = BwrapPtySession(
                    sid,
                    self.policy.config,
                    initial_cwd=prev_cwd,
                    use_bwrap=self.use_bwrap,
                    extra_dirs=extra,
                )

    def _on_policy_changed(self, _cfg: PolicyConfig) -> None:
        # Reconfigure live sessions so mount namespace / network changes take effect immediately
        self._reconfigure_sessions()

    def refresh_sandbox_mounts(self) -> None:
        """Rebuild live console sessions when active sandboxed GUI app directories change."""
        extra_tuple = self._current_extra_dirs()
        with self._lock:
            for sid, sess in list(self._sessions.items()):
                if sess.extra_dirs != extra_tuple:
                    prev_cwd = sess.cwd
                    sess.close()
                    self._sessions[sid] = BwrapPtySession(
                        sid,
                        self.policy.config,
                        initial_cwd=prev_cwd,
                        use_bwrap=self.use_bwrap,
                        extra_dirs=list(extra_tuple),
                    )

    def get_or_create(self, session_id: str = "default") -> BwrapPtySession:
        extra_tuple = self._current_extra_dirs()
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None or not sess.is_alive() or sess.extra_dirs != extra_tuple:
                prev_cwd = sess.cwd if sess is not None else None
                if sess is not None:
                    sess.close()
                sess = BwrapPtySession(
                    session_id,
                    self.policy.config,
                    initial_cwd=prev_cwd,
                    use_bwrap=self.use_bwrap,
                    extra_dirs=list(extra_tuple),
                )
                self._sessions[session_id] = sess
            return sess

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    "session_id": sid,
                    "cwd": s.cwd,
                    "alive": s.is_alive(),
                    "socket_path": str(s.socket_path),
                    "use_bwrap": s.use_bwrap,
                }
                for sid, s in self._sessions.items()
            ]

    def exec(
        self,
        session_id: str,
        command: str,
        timeout_ms: int | None = None,
        *,
        approved: bool = False,
    ) -> ExecResult:
        cfg = self.policy.config
        effective_timeout = timeout_ms if timeout_ms and timeout_ms > 0 else cfg.console.default_timeout_ms

        ev = self.policy.evaluate("console.exec", {"command": command})
        if ev.decision == "deny":
            self.audit.log("console", "exec", "deny", reason=ev.reason, detail={"session_id": session_id, "command": command})
            raise MutaError(ERR_PERMISSION_DENIED, ev.reason, {"rule": ev.rule_source})
        if ev.decision == "ask" and not approved:
            self.audit.log("console", "exec", "ask", reason=ev.reason, detail={"session_id": session_id, "command": command})
            raise MutaError(ERR_APPROVAL_REQUIRED, ev.reason, {"rule": ev.rule_source, "command": command})

        sess = self.get_or_create(session_id or "default")
        res = sess.exec_command(command, timeout_ms=effective_timeout)
        self.audit.log(
            "console",
            "exec",
            "allow",
            reason=ev.reason,
            detail={
                "session_id": sess.session_id,
                "command": command,
                "exit_code": res.exit_code,
                "cwd": res.cwd,
                "timed_out": res.timed_out,
            },
        )
        return res

    def send_input(self, session_id: str, data: str) -> None:
        sess = self.get_or_create(session_id or "default")
        sess.send_input(data)

    def read_buffer(self, session_id: str, since_seq: int = 0) -> tuple[int, str]:
        with self._lock:
            sess = self._sessions.get(session_id or "default")
            if sess is None:
                return 0, ""
            return sess.read_buffer(since_seq)

    def open_external_terminal(self, session_id: str = "default", wayland_display: str = "") -> bool:
        """Spawn an installed terminal emulator attached to the live PTY."""
        sess = self.get_or_create(session_id or "default")
        term = (
            shutil.which("ptyxis")
            or shutil.which("kgx")
            or shutil.which("gnome-terminal")
            or shutil.which("alacritty")
            or shutil.which("kitty")
            or shutil.which("foot")
            or shutil.which("konsole")
            or shutil.which("xterm")
        )
        if not term:
            raise MutaError(ERR_BACKEND_UNAVAILABLE, "No supported terminal emulator found in PATH")

        venv_attach = Path(sys.executable).parent / "muta-attach"
        if venv_attach.exists():
            cmd = [str(venv_attach), sess.session_id]
        else:
            attach_bin = shutil.which("muta-attach")
            cmd = [attach_bin, sess.session_id] if attach_bin else [sys.executable, "-m", "muta_daemon.attach", sess.session_id]

        env = os.environ.copy()
        for var in ("LD_PRELOAD", "LD_LIBRARY_PATH", "GI_TYPELIB_PATH"):
            env.pop(var, None)
        if wayland_display:
            env["WAYLAND_DISPLAY"] = wayland_display
            # Ensure GTK4/ptyxis targets the nested Wayland display instead of host X11
            env["GDK_BACKEND"] = "wayland"

        term_name = Path(term).name
        if term_name == "ptyxis":
            launch = [term, "--standalone", "--", *cmd]
        else:
            launch = [term, "--", *cmd]

        subprocess.Popen(launch, env=env, start_new_session=True)
        self.audit.log(
            "console",
            "open_external_terminal",
            "allow",
            actor="user",
            detail={"session_id": sess.session_id, "terminal": term, "wayland_display": wayland_display},
        )
        return True

    def close_session(self, session_id: str) -> None:
        with self._lock:
            sess = self._sessions.pop(session_id, None)
            if sess is None:
                raise MutaError(ERR_NOT_FOUND, f"Session not found: {session_id}")
            sess.close()

    def close_all(self) -> None:
        with self._lock:
            for sess in self._sessions.values():
                sess.close()
            self._sessions.clear()
