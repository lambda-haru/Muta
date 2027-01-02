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
    ERR_INVALID_ARGUMENT,
    ERR_NOT_FOUND,
    ERR_PERMISSION_DENIED,
    MutaError,
)
from .policy import (
    DirectoryRule,
    PolicyConfig,
    PolicyEngine,
    append_bwrap_directory_mounts,
    mask_privilege_escalation_binaries,
)

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07]*\x07")
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,48}$")

_NETWORK_CMD_HINTS = {
    "curl",
    "wget",
    "ssh",
    "scp",
    "sftp",
    "rsync",
    "ping",
    "nc",
    "ncat",
    "netcat",
    "dig",
    "nslookup",
    "host",
    "gh",
    "telnet",
    "ftp",
}
_NETWORK_ERR_RE = re.compile(
    r"(?:Could not resolve host|Temporary failure in name resolution|Network is unreachable|"
    r"Name or service not known|Failed to connect|Connection refused|nodename nor servname|"
    r"getaddrinfo|Failed to establish a new connection|ENETUNREACH|EAI_AGAIN)",
    re.IGNORECASE,
)


def _validate_session_id(session_id: str) -> str:
    sid = (session_id or "default").strip() or "default"
    if not _SESSION_ID_RE.match(sid) or sid in (".", ".."):
        raise MutaError(
            ERR_INVALID_ARGUMENT,
            f"Invalid session_id '{session_id}': must match ^[A-Za-z0-9_.-]{{1,48}}$",
        )
    return sid


def runtime_dir() -> Path:
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    base = Path(xdg) if xdg else Path(f"/tmp/muta-runtime-{os.getuid()}")
    d = base / "muta"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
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
    allow_network: bool | None = None,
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

    # Mask privilege-escalation binaries inside the sandbox namespace
    mask_privilege_escalation_binaries(args)

    # Network isolation toggle: only "allow" (or explicit override after "ask" approval) shares net
    net_enabled = allow_network if allow_network is not None else (policy.console.network == "allow")
    if net_enabled:
        args.append("--share-net")
    else:
        args.append("--unshare-net")

    # Merge policy directory rules with active sandboxed GUI app directories.
    combined_rules: list[DirectoryRule] = list(policy.directories)
    for ep, em in extra_dirs or []:
        mode_val = "ro" if em == "ro" else "rw"
        combined_rules.append(DirectoryRule(path=ep, mode=mode_val))

    first_allowed_dir, _home_covered = append_bwrap_directory_mounts(
        args,
        combined_rules,
        home_dir=home_path,
        mask_sensitive=policy.windows.mask_sensitive_home_dirs,
        sensitive_home_dirs=policy.windows.sensitive_home_dirs,
        allow_write=True,
    )

    sorted_rules: list[DirectoryRule] = sorted(
        combined_rules,
        key=lambda r: (len(r.normalized_path().parts), _MODE_SORT_ORDER.get(r.mode, 9)),
    )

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
    # Wipe ALL host environment variables (prevents API keys / DBUS / SSH_AUTH_SOCK leakage)
    # and re-inject only a strict safe allowlist.
    args.append("--clearenv")
    safe_path = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    args.extend([
        "--setenv", "PATH", safe_path,
        "--setenv", "HOME", home_dir,
        "--setenv", "USER", user,
        "--setenv", "LOGNAME", user,
        "--setenv", "TERM", "xterm-256color",
        "--setenv", "MUTA_SANDBOX", "1",
        "--setenv", "MUTA_SESSION_ID", session_id,
        "--setenv", "PS1", r"muta:\w\$ ",
        "--setenv", "PROMPT_COMMAND", r'printf "\033]0;Muta Console (%s): %s\007" "${MUTA_SESSION_ID:-default}" "$PWD"',
    ])
    for locale_var in ("LANG", "LC_ALL", "LC_CTYPE", "TZ"):
        val = os.environ.get(locale_var)
        if val:
            args.extend(["--setenv", locale_var, val])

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
        allow_network: bool | None = None,
    ) -> None:
        self.session_id = _validate_session_id(session_id)
        self.created_at = time.time()
        self.cwd = initial_cwd or str(Path.home())
        self.use_bwrap = use_bwrap
        self.allow_network = allow_network if allow_network is not None else (policy.console.network == "allow")
        self.extra_dirs: tuple[tuple[str, str], ...] = tuple(sorted(extra_dirs or []))
        self._closed = False
        self._pending_reconfigure = False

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
        self._sock_path = runtime_dir() / f"pty-{self.session_id}.sock"
        self._server_sock: socket.socket | None = None

        try:
            self._start_process(
                policy,
                initial_cwd=initial_cwd,
                extra_dirs=list(self.extra_dirs),
                allow_network=self.allow_network,
            )
            self._start_reader_thread()
            self._start_socket_server()
        except Exception:
            self.close()
            raise

    @property
    def socket_path(self) -> Path:
        return self._sock_path

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None and not self._closed

    def is_busy(self) -> bool:
        return self._exec_lock.locked()

    def _start_process(
        self,
        policy: PolicyConfig,
        *,
        initial_cwd: str | None,
        extra_dirs: list[tuple[str, str]] | None = None,
        allow_network: bool | None = None,
    ) -> None:
        if self.use_bwrap:
            argv = build_bwrap_argv(
                policy,
                session_id=self.session_id,
                initial_cwd=initial_cwd,
                extra_dirs=extra_dirs,
                allow_network=allow_network,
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
        # Wait briefly and verify bwrap/shell actually stayed alive; if it failed immediately,
        # drain its exact stderr output from the PTY instead of caching a dead session.
        time.sleep(0.08)
        if self._proc.poll() is not None:
            rc = self._proc.returncode
            err_chunks: list[bytes] = []
            try:
                while True:
                    rlist, _, _ = select.select([self._master_fd], [], [], 0.05)
                    if not rlist:
                        break
                    chunk = os.read(self._master_fd, 4096)
                    if not chunk:
                        break
                    err_chunks.append(chunk)
            except OSError:
                pass
            detail = _clean_pty_text(b"".join(err_chunks).decode("utf-8", errors="replace")).strip()
            msg = f"Console session '{self.session_id}' failed to start (exit={rc})"
            if detail:
                msg = f"{msg}: {detail[:300]}"
            raise MutaError(ERR_BACKEND_UNAVAILABLE, msg)

        # Disable bracketed paste & set clean prompt
        try:
            os.write(
                self._master_fd,
                b"bind 'set enable-bracketed-paste off' 2>/dev/null || true\n",
            )
        except OSError:
            pass
        time.sleep(0.04)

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

    def exec_command(
        self,
        command: str,
        timeout_ms: int = 30000,
        *,
        cancel_event: threading.Event | None = None,
    ) -> ExecResult:
        """Execute a command in this persistent shell and capture structured output."""
        with self._exec_lock:
            if not self.is_alive():
                raise MutaError(ERR_BACKEND_UNAVAILABLE, f"Session {self.session_id} exited")
            if cancel_event is not None and cancel_event.is_set():
                return ExecResult(
                    exit_code=130,
                    stdout="",
                    stderr="Command cancelled by user stop",
                    cwd=self.cwd,
                    timed_out=False,
                )

            # Pre-validate bash syntax without executing so unmatched quotes/braces
            # fail fast instead of hanging in PS2 continuation until timeout_ms.
            try:
                syn = subprocess.run(
                    ["/bin/bash", "-n"],
                    input=f"{{\n{command}\n}}\n",
                    capture_output=True,
                    text=True,
                    timeout=2,
                )
                if syn.returncode != 0:
                    return ExecResult(
                        exit_code=syn.returncode,
                        stdout="",
                        stderr=(syn.stderr or "Bash syntax error").strip(),
                        cwd=self.cwd,
                        timed_out=False,
                    )
            except Exception:
                pass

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
            cancelled = False
            shell_exited = False

            while True:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break
                with self._buf_cond:
                    _, captured = self.read_buffer_locked(start_seq)
                    if end_re.search(captured):
                        break
                    if not self.is_alive():
                        shell_exited = True
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        break
                    self._buf_cond.wait(timeout=min(remaining, 0.15))

            if cancelled:
                try:
                    os.write(self._master_fd, b"\x03")
                except OSError:
                    pass
                cleaned = _clean_pty_text(captured)
                if start_marker in cleaned:
                    cleaned = cleaned.split(start_marker, 1)[1].lstrip("\r\n")
                self.close()
                return ExecResult(
                    exit_code=130,
                    stdout=cleaned,
                    stderr="Command cancelled by user stop",
                    cwd=self.cwd,
                    timed_out=False,
                )

            if shell_exited and not end_re.search(captured):
                cleaned = _clean_pty_text(captured)
                if start_marker in cleaned:
                    cleaned = cleaned.split(start_marker, 1)[1].lstrip("\r\n")
                rc = self._proc.returncode if (self._proc and self._proc.returncode is not None) else 0
                return ExecResult(
                    exit_code=int(rc),
                    stdout=cleaned.strip("\r\n"),
                    stderr="",
                    cwd=self.cwd,
                    timed_out=False,
                )

            if timed_out:
                # Interrupt stuck command and close session so late output/trapped-SIGINT
                # processes cannot pollute subsequent exec_command calls.
                try:
                    os.write(self._master_fd, b"\x03")
                except OSError:
                    pass
                cleaned = _clean_pty_text(captured)
                if start_marker in cleaned:
                    cleaned = cleaned.split(start_marker, 1)[1].lstrip("\r\n")
                self.close()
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


import shlex

_SYSTEM_READONLY_PREFIXES = (
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
    "/etc",
    "/dev",
    "/proc",
    "/sys",
    "/tmp",
    "/run",
)

_WRITE_CMD_HINTS = {
    "rm",
    "mv",
    "cp",
    "mkdir",
    "rmdir",
    "touch",
    "tee",
    "chmod",
    "chown",
    "ln",
    "dd",
    "truncate",
    "install",
    "unzip",
    "tar",
}

_PATH_ERR_RE = re.compile(
    r"(?:No such file or directory|Permission denied|Read-only file system|cannot access|cannot create|Not a directory)",
    re.IGNORECASE,
)
_QUOTED_PATH_RE = re.compile(
    r"['\"`]((?:/|~/|\$HOME/|\$\{HOME\}/)[^'\"`\r\n]+)['\"`]"
    r"|(?:^|[\s:])((?:/|~/|\$HOME/|\$\{HOME\}/)[^\s:'\"`;|&><()]+)"
)


def _command_likely_writes(command: str) -> bool:
    if any(op in command for op in (">", ">>", "sed -i", "git commit", "git checkout")):
        return True
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    return any(Path(t).name in _WRITE_CMD_HINTS for t in tokens[:6] if not t.startswith("-"))


def _mounted_mode_for_path(target: Path, rules: list[DirectoryRule]) -> str | None:
    res = target.resolve(strict=False)
    matched: str | None = None
    for rule in rules:
        rp = rule.normalized_path()
        if res == rp or rp in res.parents:
            matched = rule.mode
    return matched


def _is_system_prefix(path: Path) -> bool:
    s = str(path)
    return any(s == p or s.startswith(p + "/") for p in _SYSTEM_READONLY_PREFIXES)


_HEREDOC_START_RE = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")


def _strip_heredoc_bodies(command: str) -> str:
    """Remove heredoc data bodies while keeping the shell header lines (and their redirect paths)."""
    if "<<" not in command or "\n" not in command:
        return command
    out_lines: list[str] = []
    pending_delims: list[tuple[str, bool]] = []
    for line in command.splitlines():
        if pending_delims:
            delim, strip_tabs = pending_delims[0]
            check = line.lstrip("\t") if strip_tabs else line
            if check.rstrip("\r") == delim:
                pending_delims.pop(0)
            continue
        out_lines.append(line)
        for m in _HEREDOC_START_RE.finditer(line):
            pending_delims.append((m.group(3), bool(m.group(1))))
    return "\n".join(out_lines)


def _host_target_dir_for_token(raw_token: str, cwd: str) -> Path | None:
    tok = raw_token.strip().strip("'\"`,;)")
    if not tok or tok.startswith("-") or "://" in tok:
        return None
    if tok == "$HOME" or tok == "${HOME}":
        tok = "~"
    elif tok.startswith("$HOME/"):
        tok = "~/" + tok[len("$HOME/"):]
    elif tok.startswith("${HOME}/"):
        tok = "~/" + tok[len("${HOME}/"):]
    if not (tok.startswith("/") or tok == "~" or tok.startswith("~/")):
        return None
    expanded = os.path.expanduser(tok)
    cand = Path(expanded).resolve(strict=False)
    if cand == Path("/") or _is_system_prefix(cand):
        return None
    if cand.is_dir():
        return cand
    if cand.is_file():
        return None if cand.parent == Path("/") else cand.parent
    # New file being created inside an existing host directory (never fall back to '/')
    if (
        cand.parent != cand
        and cand.parent != Path("/")
        and cand.parent.is_dir()
        and not _is_system_prefix(cand.parent)
    ):
        return cand.parent
    return None


def detect_disallowed_paths_in_command(
    command: str,
    cwd: str,
    mounted_rules: list[DirectoryRule],
) -> list[tuple[Path, bool]]:
    """Detect host paths referenced in `command` that are outside currently mounted bwrap rules."""
    scan_cmd = _strip_heredoc_bodies(command)
    likely_write = _command_likely_writes(scan_cmd)
    try:
        tokens = shlex.split(scan_cmd)
    except ValueError:
        tokens = scan_cmd.split()

    # Also capture redirect targets like `> /path/to/file` or `cat</path/to/file`
    extra_tokens: list[str] = []
    for m in _QUOTED_PATH_RE.finditer(scan_cmd):
        g = m.group(1) or m.group(2)
        if g:
            extra_tokens.append(g)

    sorted_rules = sorted(
        mounted_rules,
        key=lambda r: (len(r.normalized_path().parts), _MODE_SORT_ORDER.get(r.mode, 9)),
    )

    out: list[tuple[Path, bool]] = []
    seen: set[str] = set()
    for tok in [*tokens, *extra_tokens]:
        # Split KEY=/path assignments
        if "=" in tok and not tok.startswith("/"):
            tok = tok.split("=", 1)[1]
        host_dir = _host_target_dir_for_token(tok, cwd)
        if host_dir is None:
            continue
        mode = _mounted_mode_for_path(host_dir, sorted_rules)
        if mode == "rw" or (mode == "ro" and not likely_write):
            continue
        key = str(host_dir)
        if key not in seen:
            seen.add(key)
            out.append((host_dir, likely_write))
    return out


def detect_disallowed_path_from_error(
    command: str,
    result: ExecResult,
    mounted_rules: list[DirectoryRule],
) -> list[tuple[Path, bool]]:
    """Inspect failed command output for host paths blocked by bwrap isolation."""
    if result.exit_code == 0:
        return []
    combined = f"{result.stderr}\n{result.stdout}"
    if not _PATH_ERR_RE.search(combined):
        return []
    likely_write = _command_likely_writes(command) or ("read-only file system" in combined.lower())
    sorted_rules = sorted(
        mounted_rules,
        key=lambda r: (len(r.normalized_path().parts), _MODE_SORT_ORDER.get(r.mode, 9)),
    )
    out: list[tuple[Path, bool]] = []
    seen: set[str] = set()
    for m in _QUOTED_PATH_RE.finditer(combined):
        raw = m.group(1) or m.group(2)
        if not raw:
            continue
        host_dir = _host_target_dir_for_token(raw, result.cwd)
        if host_dir is None:
            continue
        mode = _mounted_mode_for_path(host_dir, sorted_rules)
        if mode == "rw" or (mode == "ro" and not likely_write):
            continue
        key = str(host_dir)
        if key not in seen:
            seen.add(key)
            out.append((host_dir, likely_write))
    return out


def _command_likely_needs_network(command: str) -> bool:
    low = (command or "").lower()
    if "http://" in low or "https://" in low or "git@" in low or "ssh://" in low:
        return True
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    names = [Path(t).name.lower() for t in tokens if t and not t.startswith("-")]
    if any(n in _NETWORK_CMD_HINTS for n in names):
        return True
    for i, tok in enumerate(names):
        nxt = names[i + 1] if i + 1 < len(names) else ""
        if tok == "git" and nxt in ("clone", "fetch", "pull", "push", "ls-remote"):
            return True
        if tok in ("pip", "pip3", "uv", "npm", "pnpm", "yarn", "cargo", "apt", "apt-get", "dnf", "pacman") and nxt in (
            "install",
            "add",
            "sync",
            "update",
            "upgrade",
            "download",
            "publish",
            "search",
        ):
            return True
    return False


class ConsoleManager:
    """Manages multiple persistent bwrap PTY sessions governed by PolicyEngine."""

    def __init__(
        self,
        policy: PolicyEngine,
        audit: AuditLogger,
        *,
        use_bwrap: bool = True,
        extra_dirs_provider: Callable[[], list[tuple[str, str]]] | None = None,
        use_bwrap_provider: Callable[[], bool] | None = None,
        path_approval_callback: Callable[[str, bool, str], tuple[bool, str, bool]] | None = None,
        command_approval_callback: Callable[[str, str], bool | None] | None = None,
        network_approval_callback: Callable[[str], tuple[bool, bool]] | None = None,
    ) -> None:
        self.policy = policy
        self.audit = audit
        self.use_bwrap = use_bwrap
        self._extra_dirs_provider = extra_dirs_provider
        self._use_bwrap_provider = use_bwrap_provider
        self._path_approval_callback = path_approval_callback
        self._command_approval_callback = command_approval_callback
        self._network_approval_callback = network_approval_callback
        self._temp_extra_dirs: dict[str, str] = {}
        self._temp_network_allowed = False
        self._lock = threading.RLock()
        self._sessions: dict[str, BwrapPtySession] = {}
        self._pending_input_lines: dict[str, str] = {}
        self.policy.add_listener(self._on_policy_changed)

    def set_extra_dirs_provider(self, provider: Callable[[], list[tuple[str, str]]] | None) -> None:
        self._extra_dirs_provider = provider

    def set_use_bwrap_provider(self, provider: Callable[[], bool] | None) -> None:
        self._use_bwrap_provider = provider

    def set_path_approval_callback(
        self, callback: Callable[[str, bool, str], tuple[bool, str, bool]] | None
    ) -> None:
        self._path_approval_callback = callback

    def set_command_approval_callback(
        self, callback: Callable[[str, str], bool | None] | None
    ) -> None:
        self._command_approval_callback = callback

    def set_network_approval_callback(
        self, callback: Callable[[str], tuple[bool, bool]] | None
    ) -> None:
        self._network_approval_callback = callback

    def _effective_allow_network(self) -> bool:
        net = self.policy.config.console.network
        if net == "allow":
            return True
        if net == "ask":
            return self._temp_network_allowed
        return False

    def add_temp_dir(self, path: str, mode: str = "ro") -> None:
        """Add a session-temporary allowed mount and rebuild live bwrap sessions preserving cwd."""
        resolved_path = Path(os.path.expanduser(path)).resolve(strict=False)
        if resolved_path == Path("/"):
            return
        resolved = str(resolved_path)
        norm_mode = "rw" if mode == "rw" else "ro"
        with self._lock:
            if self._temp_extra_dirs.get(resolved) != "rw" or norm_mode == "rw":
                self._temp_extra_dirs[resolved] = norm_mode
        self.refresh_sandbox_mounts()

    def _effective_use_bwrap(self) -> bool:
        if not self.use_bwrap:
            return False
        if self._use_bwrap_provider is not None:
            try:
                return bool(self._use_bwrap_provider())
            except Exception:
                return self.use_bwrap
        return self.use_bwrap

    def _current_extra_dirs(self) -> tuple[tuple[str, str], ...]:
        merged: dict[str, str] = {}
        if self._extra_dirs_provider is not None:
            try:
                for p, m in self._extra_dirs_provider():
                    ps = str(p)
                    ms = "rw" if str(m) == "rw" else "ro"
                    if merged.get(ps) != "rw":
                        merged[ps] = ms
            except Exception:
                pass
        with self._lock:
            for p, m in self._temp_extra_dirs.items():
                if merged.get(p) != "rw":
                    merged[p] = m
        return tuple(sorted(merged.items()))

    def _effective_mounted_rules(self) -> list[DirectoryRule]:
        rules = list(self.policy.config.directories)
        for p, m in self._current_extra_dirs():
            rules.append(DirectoryRule(path=p, mode="rw" if m == "rw" else "ro"))
        return rules

    def _reconfigure_sessions(self) -> None:
        extra = list(self._current_extra_dirs())
        eff_bwrap = self._effective_use_bwrap()
        eff_net = self._effective_allow_network()
        with self._lock:
            for sid, sess in list(self._sessions.items()):
                # Never terminate an actively running command in a parallel thread;
                # defer reconfigure until the session is idle on its next exec.
                if sess.is_busy():
                    sess._pending_reconfigure = True
                    continue
                prev_cwd = sess.cwd
                sess.close()
                try:
                    self._sessions[sid] = BwrapPtySession(
                        sid,
                        self.policy.config,
                        initial_cwd=prev_cwd,
                        use_bwrap=eff_bwrap,
                        extra_dirs=extra,
                        allow_network=eff_net,
                    )
                except Exception as exc:
                    self._sessions.pop(sid, None)
                    print(f"muta-daemon: console session '{sid}' reconfigure failed: {exc}", file=sys.stderr)

    def _on_policy_changed(self, _cfg: PolicyConfig) -> None:
        if _cfg.console.network == "deny":
            self._temp_network_allowed = False
        # Reconfigure live sessions so mount namespace / network changes take effect immediately
        self._reconfigure_sessions()

    def refresh_sandbox_mounts(self) -> None:
        """Rebuild live console sessions when active sandbox mounts or bwrap mode change."""
        extra_tuple = self._current_extra_dirs()
        eff_bwrap = self._effective_use_bwrap()
        eff_net = self._effective_allow_network()
        with self._lock:
            for sid, sess in list(self._sessions.items()):
                if (
                    sess._pending_reconfigure
                    or sess.extra_dirs != extra_tuple
                    or sess.use_bwrap != eff_bwrap
                    or sess.allow_network != eff_net
                ):
                    if sess.is_busy():
                        sess._pending_reconfigure = True
                        continue
                    prev_cwd = sess.cwd
                    sess.close()
                    try:
                        self._sessions[sid] = BwrapPtySession(
                            sid,
                            self.policy.config,
                            initial_cwd=prev_cwd,
                            use_bwrap=eff_bwrap,
                            extra_dirs=list(extra_tuple),
                            allow_network=eff_net,
                        )
                    except Exception as exc:
                        self._sessions.pop(sid, None)
                        print(f"muta-daemon: console session '{sid}' mount refresh failed: {exc}", file=sys.stderr)

    def get_or_create(self, session_id: str = "default") -> BwrapPtySession:
        sid = _validate_session_id(session_id)
        extra_tuple = self._current_extra_dirs()
        eff_bwrap = self._effective_use_bwrap()
        eff_net = self._effective_allow_network()
        with self._lock:
            sess = self._sessions.get(sid)
            needs_rebuild = (
                sess is None
                or not sess.is_alive()
                or sess._pending_reconfigure
                or sess.extra_dirs != extra_tuple
                or sess.use_bwrap != eff_bwrap
                or sess.allow_network != eff_net
            )
            if needs_rebuild and (sess is None or not sess.is_busy()):
                prev_cwd = sess.cwd if sess is not None else None
                if sess is not None:
                    sess.close()
                sess = BwrapPtySession(
                    sid,
                    self.policy.config,
                    initial_cwd=prev_cwd,
                    use_bwrap=eff_bwrap,
                    extra_dirs=list(extra_tuple),
                    allow_network=eff_net,
                )
                self._sessions[sid] = sess
            assert sess is not None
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
        cancel_event: threading.Event | None = None,
    ) -> ExecResult:
        _validate_session_id(session_id)
        cfg = self.policy.config
        effective_timeout = timeout_ms if timeout_ms and timeout_ms > 0 else cfg.console.default_timeout_ms

        ev = self.policy.evaluate("console.exec", {"command": command})
        if ev.decision == "deny":
            self.audit.log("console", "exec", "deny", reason=ev.reason, detail={"session_id": session_id, "command": command})
            raise MutaError(ERR_PERMISSION_DENIED, ev.reason, {"rule": ev.rule_source})
        if ev.decision == "ask" and not approved:
            if self._command_approval_callback is not None:
                user_ok = self._command_approval_callback(command, ev.reason)
                if user_ok is True:
                    self.audit.log("console", "exec", "allow", actor="user", reason="Approved inline", detail={"session_id": session_id, "command": command})
                elif user_ok is False:
                    self.audit.log("console", "exec", "deny", actor="user", reason="Denied by user", detail={"session_id": session_id, "command": command})
                    raise MutaError(ERR_PERMISSION_DENIED, f"Command denied by user: {ev.reason}", {"rule": ev.rule_source, "command": command})
                else:
                    self.audit.log("console", "exec", "ask", reason=ev.reason, detail={"session_id": session_id, "command": command})
                    raise MutaError(ERR_APPROVAL_REQUIRED, ev.reason, {"rule": ev.rule_source, "command": command})
            else:
                self.audit.log("console", "exec", "ask", reason=ev.reason, detail={"session_id": session_id, "command": command})
                raise MutaError(ERR_APPROVAL_REQUIRED, ev.reason, {"rule": ev.rule_source, "command": command})

        sess = self.get_or_create(session_id or "default")
        prompted_paths: set[str] = set()

        def _maybe_approve_paths(candidates: list[tuple[Path, bool]]) -> bool:
            if not candidates or self._path_approval_callback is None:
                return False
            mounted_any = False
            for host_dir, needs_write in candidates:
                hstr = str(host_dir)
                if hstr in prompted_paths:
                    continue
                prompted_paths.add(hstr)
                # Respect explicit `deny` rule in policy.directories without bypassing it silently
                approved_dir, granted_mode, persist = self._path_approval_callback(
                    hstr, needs_write, command
                )
                if not approved_dir:
                    self.audit.log(
                        "console",
                        "path_approval",
                        "deny",
                        detail={"session_id": sess.session_id, "path": hstr, "command": command},
                    )
                    raise MutaError(
                        ERR_PERMISSION_DENIED,
                        f"Access to disallowed path denied by user: {hstr}",
                        {"path": hstr},
                    )
                norm_mode = "rw" if granted_mode == "rw" else "ro"
                if persist:
                    cur = list(self.policy.get_allowed_dirs())
                    updated = [(p, m) for p, m in cur if str(Path(os.path.expanduser(p)).resolve(strict=False)) != hstr]
                    updated.append((hstr, norm_mode))
                    self.policy.set_allowed_dirs(updated)
                else:
                    self.add_temp_dir(hstr, norm_mode)
                mounted_any = True
            return mounted_any

        def _maybe_approve_network() -> bool:
            if (
                self.policy.config.console.network != "ask"
                or self._temp_network_allowed
            ):
                return False
            if self._network_approval_callback is None:
                self.audit.log(
                    "console",
                    "network_approval",
                    "ask",
                    detail={"session_id": sess.session_id, "command": command},
                )
                raise MutaError(
                    ERR_APPROVAL_REQUIRED,
                    "Console network access requires approval (console.network='ask')",
                    {"command": command},
                )
            approved_net, persist_net = self._network_approval_callback(command)
            if not approved_net:
                self.audit.log(
                    "console",
                    "network_approval",
                    "deny",
                    actor="user",
                    detail={"session_id": sess.session_id, "command": command},
                )
                raise MutaError(
                    ERR_PERMISSION_DENIED,
                    "Console network access denied by user",
                    {"command": command},
                )
            self.audit.log(
                "console",
                "network_approval",
                "allow",
                actor="user",
                detail={"session_id": sess.session_id, "command": command, "persist": persist_net},
            )
            if persist_net:
                d = self.policy.config.to_dict()
                d["console"]["network"] = "allow"
                self.policy.update_from_dict(d)
            else:
                self._temp_network_allowed = True
                self.refresh_sandbox_mounts()
            return True

        # 1. Pre-execution static path & network checks (§4.2, SEC-11)
        if self._effective_use_bwrap() and self._path_approval_callback is not None:
            pre_missing = detect_disallowed_paths_in_command(
                command, sess.cwd, self._effective_mounted_rules()
            )
            if pre_missing and _maybe_approve_paths(pre_missing):
                sess = self.get_or_create(session_id or "default")

        if (
            self.policy.config.console.network == "ask"
            and not self._temp_network_allowed
            and _command_likely_needs_network(command)
        ):
            if _maybe_approve_network():
                sess = self.get_or_create(session_id or "default")

        res = sess.exec_command(command, timeout_ms=effective_timeout, cancel_event=cancel_event)

        # 2. Post-failure disallowed-path / network detection + auto-remount & retry (§4.2)
        if (
            res.exit_code != 0
            and not res.timed_out
            and (cancel_event is None or not cancel_event.is_set())
            and self._effective_use_bwrap()
        ):
            retried = False
            if self._path_approval_callback is not None:
                post_missing = detect_disallowed_path_from_error(
                    command, res, self._effective_mounted_rules()
                )
                if post_missing and _maybe_approve_paths(post_missing):
                    sess = self.get_or_create(session_id or "default")
                    res = sess.exec_command(command, timeout_ms=effective_timeout, cancel_event=cancel_event)
                    retried = True
            if (
                not retried
                and self.policy.config.console.network == "ask"
                and not self._temp_network_allowed
                and _NETWORK_ERR_RE.search(f"{res.stderr}\n{res.stdout}")
            ):
                if _maybe_approve_network():
                    sess = self.get_or_create(session_id or "default")
                    res = sess.exec_command(command, timeout_ms=effective_timeout, cancel_event=cancel_event)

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

    def send_input(self, session_id: str, data: str, *, approved: bool = False) -> None:
        sid = _validate_session_id(session_id or "default")
        if not hasattr(self, "_pending_input_lines"):
            self._pending_input_lines: dict[str, str] = {}

        def _apply_line_edits(buf: str, chunk: str) -> tuple[str, list[str]]:
            cur = buf
            completed: list[str] = []
            # Strip ANSI CSI sequences before policy inspection
            cleaned = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", chunk)
            for ch in cleaned:
                if ch in ("\x03", "\x15"):  # Ctrl+C / Ctrl+U resets active input line
                    cur = ""
                elif ch in ("\x08", "\x7f"):  # Backspace
                    cur = cur[:-1]
                elif ch in ("\n", "\r"):
                    if cur.strip():
                        completed.append(cur)
                    cur = ""
                elif ord(ch) >= 0x20 or ch == "\t":
                    cur += ch
            return cur[-8192:], completed

        with self._lock:
            prev_buf = getattr(self, "_pending_input_lines", {}).get(sid, "")
            next_buf, completed_lines = _apply_line_edits(prev_buf, data)

        # SEC-24: Evaluate both raw chunk and reconstructed PTY command line(s) so split
        # send_input calls (e.g. "rm -rf " followed by "/*\n") cannot bypass command_rules.
        candidates: list[str] = [data, *completed_lines]
        if next_buf.strip() and next_buf != data:
            candidates.append(next_buf)

        ev = self.policy.evaluate("console.exec", {"command": data})
        eval_cmd = data
        for cand in candidates:
            cand_ev = self.policy.evaluate("console.exec", {"command": cand})
            if cand_ev.decision == "deny":
                ev = cand_ev
                eval_cmd = cand
                break
            if cand_ev.decision == "ask" and ev.decision == "allow":
                ev = cand_ev
                eval_cmd = cand

        if ev.decision == "deny":
            with self._lock:
                self._pending_input_lines.pop(sid, None)
            self.audit.log(
                "console",
                "send_input",
                "deny",
                reason=ev.reason,
                detail={"session_id": sid, "data": eval_cmd[:240]},
            )
            raise MutaError(ERR_PERMISSION_DENIED, ev.reason, {"rule": ev.rule_source})

        # SEC-24: Also enforce console.network policy on reconstructed interactive lines
        net_mode = self.policy.config.console.network
        if net_mode in ("deny", "ask") and not self._temp_network_allowed:
            net_line = next((c for c in completed_lines if _command_likely_needs_network(c)), None)
            if net_line is not None:
                if net_mode == "deny":
                    with self._lock:
                        self._pending_input_lines.pop(sid, None)
                    self.audit.log(
                        "console",
                        "send_input",
                        "deny",
                        reason="Console network access denied by policy",
                        detail={"session_id": sid, "data": net_line[:240]},
                    )
                    raise MutaError(
                        ERR_PERMISSION_DENIED,
                        "Console network access is disabled (console.network='deny')",
                        {"command": net_line},
                    )
                if not approved:
                    if self._network_approval_callback is not None:
                        approved_net, persist_net = self._network_approval_callback(net_line)
                        if not approved_net:
                            with self._lock:
                                self._pending_input_lines.pop(sid, None)
                            self.audit.log(
                                "console",
                                "send_input",
                                "deny",
                                actor="user",
                                reason="Console network access denied by user",
                                detail={"session_id": sid, "data": net_line[:240]},
                            )
                            raise MutaError(
                                ERR_PERMISSION_DENIED,
                                "Console network access denied by user",
                                {"command": net_line},
                            )
                        if persist_net:
                            d_pol = self.policy.config.to_dict()
                            d_pol["console"]["network"] = "allow"
                            self.policy.update_from_dict(d_pol)
                        else:
                            self._temp_network_allowed = True
                            self.refresh_sandbox_mounts()
                    else:
                        with self._lock:
                            self._pending_input_lines.pop(sid, None)
                        raise MutaError(
                            ERR_APPROVAL_REQUIRED,
                            "Console network access requires approval (console.network='ask')",
                            {"command": net_line},
                        )
        if ev.decision == "ask" and not approved:
            if self._command_approval_callback is not None:
                user_ok = self._command_approval_callback(eval_cmd.strip() or repr(data), ev.reason)
                if user_ok is True:
                    self.audit.log(
                        "console",
                        "send_input",
                        "allow",
                        actor="user",
                        reason="Approved inline",
                        detail={"session_id": sid, "data": eval_cmd[:240]},
                    )
                elif user_ok is False:
                    with self._lock:
                        self._pending_input_lines.pop(sid, None)
                    self.audit.log(
                        "console",
                        "send_input",
                        "deny",
                        actor="user",
                        reason="Denied by user",
                        detail={"session_id": sid, "data": eval_cmd[:240]},
                    )
                    raise MutaError(ERR_PERMISSION_DENIED, f"Interactive input denied by user: {ev.reason}")
                else:
                    self.audit.log(
                        "console",
                        "send_input",
                        "ask",
                        reason=ev.reason,
                        detail={"session_id": sid, "data": eval_cmd[:240]},
                    )
                    raise MutaError(ERR_APPROVAL_REQUIRED, ev.reason, {"rule": ev.rule_source})
            else:
                self.audit.log(
                    "console",
                    "send_input",
                    "ask",
                    reason=ev.reason,
                    detail={"session_id": sid, "data": eval_cmd[:240]},
                )
                raise MutaError(ERR_APPROVAL_REQUIRED, ev.reason, {"rule": ev.rule_source})

        with self._lock:
            self._pending_input_lines[sid] = next_buf
        sess = self.get_or_create(sid)
        sess.send_input(data)
        self.audit.log(
            "console",
            "send_input",
            "allow",
            reason=ev.reason,
            detail={"session_id": sess.session_id, "bytes": len(data.encode("utf-8"))},
        )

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

    def close_session(self, session_id: str, *, ignore_missing: bool = False) -> None:
        with self._lock:
            self._pending_input_lines.pop(session_id, None)
            sess = self._sessions.pop(session_id, None)
            if sess is None:
                if ignore_missing:
                    return
                raise MutaError(ERR_NOT_FOUND, f"Session not found: {session_id}")
            sess.close()

    def close_all(self) -> None:
        with self._lock:
            self._pending_input_lines.clear()
            for sess in self._sessions.values():
                sess.close()
            self._sessions.clear()
