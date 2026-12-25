"""CLI helper (`muta-attach <session_id>`) to attach ptyxis/terminal to a live Muta PTY."""

from __future__ import annotations

import os
import select
import socket
import sys
import termios
import tty

from .console import runtime_dir


def main() -> int:
    session_id = sys.argv[1] if len(sys.argv) > 1 else "default"
    sock_path = runtime_dir() / f"pty-{session_id}.sock"
    if not sock_path.exists():
        print(f"Muta PTY session '{session_id}' socket not found: {sock_path}", file=sys.stderr)
        return 1

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(str(sock_path))

    # Set a clean terminal/window title via OSC 0 (works in ptyxis/VTE and all terminals)
    os.write(sys.stdout.fileno(), f"\x1b]0;Muta Console ({session_id})\x07".encode("utf-8"))

    stdin_fd = sys.stdin.fileno()
    is_tty = os.isatty(stdin_fd)
    old_settings = termios.tcgetattr(stdin_fd) if is_tty else None
    try:
        if is_tty:
            tty.setraw(stdin_fd)
        while True:
            rlist, _, _ = select.select([sock, stdin_fd], [], [])
            if sock in rlist:
                data = sock.recv(4096)
                if not data:
                    break
                os.write(sys.stdout.fileno(), data)
            if stdin_fd in rlist:
                data = os.read(stdin_fd, 4096)
                if not data:
                    break
                # Detach cleanly on Ctrl+] (0x1d)
                if b"\x1d" in data:
                    break
                sock.sendall(data)
    finally:
        if old_settings is not None:
            termios.tcsetattr(stdin_fd, termios.TCSADRAIN, old_settings)
        sock.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
