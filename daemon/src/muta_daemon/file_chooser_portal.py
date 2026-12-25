"""Custom xdg-desktop-portal FileChooser backend enforcing Muta directory policies (§3.3).

Registered exclusively for the dedicated Muta session (`XDG_CURRENT_DESKTOP=Muta:GNOME`)
via `~/.config/xdg-desktop-portal/Muta-portals.conf` so standard Ubuntu sessions are unaffected.

Validates every selected file URI against `PolicyEngine` when the requesting window
belongs to `OWNER_AI` or `OWNER_SHARED`.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import unquote, urlparse

from .policy import PolicyEngine


def uri_to_local_path(uri: str) -> Path | None:
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return None
    return Path(unquote(parsed.path)).resolve(strict=False)


def filter_uris_for_owner(
    uris: list[str],
    owner: str,
    policy: PolicyEngine,
    *,
    write: bool = False,
) -> tuple[list[str], list[str]]:
    """Return (allowed_uris, rejected_uris) enforcing PolicyEngine for AI/SHARED windows."""
    if owner == "OWNER_USER":
        return list(uris), []

    allowed: list[str] = []
    rejected: list[str] = []
    for uri in uris:
        path = uri_to_local_path(uri)
        if path is None:
            rejected.append(uri)
            continue
        ev = policy.evaluate("console.path", {"path": str(path), "write": write})
        if ev.decision == "allow":
            allowed.append(uri)
        else:
            rejected.append(uri)
    return allowed, rejected


def generate_muta_portals_conf() -> str:
    """Return contents for ~/.config/xdg-desktop-portal/Muta-portals.conf."""
    return (
        "[preferred]\n"
        "default=gnome;gtk\n"
        "org.freedesktop.impl.portal.FileChooser=muta;gnome;gtk\n"
    )
