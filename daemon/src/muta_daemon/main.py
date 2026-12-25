"""Entrypoint for `muta-daemon` (Layer 3 system daemon)."""

from __future__ import annotations

import argparse
import signal
import sys

from gi.repository import GLib

from .dbus_service import DAEMON_BUS_NAME, MutaDaemonService


def main() -> int:
    parser = argparse.ArgumentParser(description="Muta Layer 3 System Daemon")
    parser.add_argument(
        "--no-bwrap",
        action="store_true",
        help="Disable bubblewrap isolation (development/nested-sandbox testing only)",
    )
    args = parser.parse_args()

    loop = GLib.MainLoop()
    service = MutaDaemonService(use_bwrap=not args.no_bwrap)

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
