"""Entrypoint for `muta-daemon` (Layer 3 system daemon)."""

from __future__ import annotations

import argparse
import signal
import sys
from pathlib import Path

from gi.repository import GLib

from . import __version__
from .dbus_service import DAEMON_BUS_NAME, MutaDaemonService
from .policy import PolicyEngine


def main() -> int:
    parser = argparse.ArgumentParser(description="Muta Layer 3 System Daemon")
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--no-bwrap",
        action="store_true",
        help="Disable bubblewrap isolation (development/nested-sandbox testing only)",
    )
    parser.add_argument(
        "--policy",
        type=Path,
        default=None,
        help="Explicit path to policy.toml (defaults to ~/.config/muta/policy.toml)",
    )
    args = parser.parse_args()

    loop = GLib.MainLoop()
    policy = PolicyEngine(args.policy) if args.policy else PolicyEngine()
    service = MutaDaemonService(policy=policy, use_bwrap=not args.no_bwrap)

    def _shutdown(*_args: object) -> None:
        service.stop()
        loop.quit()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    service.start()
    print(f"muta-daemon listening on Session D-Bus ({DAEMON_BUS_NAME})", file=sys.stderr, flush=True)
    try:
        loop.run()
    finally:
        service.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
