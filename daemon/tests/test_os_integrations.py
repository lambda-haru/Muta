"""Tests for Step 4 OS integrations: FileChooser URI filtering and AgentWatchdog."""

from __future__ import annotations

from pathlib import Path

from muta_daemon.audit import AuditLogger
from muta_daemon.file_chooser_portal import filter_uris_for_owner, generate_muta_portals_conf
from muta_daemon.policy import PolicyEngine
from muta_daemon.watchdog import AgentWatchdog


def test_file_chooser_uri_filtering(tmp_path: Path) -> None:
    policy = PolicyEngine(tmp_path / "policy.toml")
    ws = tmp_path / "ws"
    ro = ws / "docs"
    secret = ws / "secret"
    outside = tmp_path / "other"
    for d in (ws, ro, secret, outside):
        d.mkdir(parents=True, exist_ok=True)

    policy.set_allowed_dirs([
        (str(ws), "rw"),
        (str(ro), "ro"),
        (str(secret), "deny"),
    ])

    uris = [
        f"file://{ws}/main.py",
        f"file://{ro}/readme.md",
        f"file://{secret}/token.txt",
        f"file://{outside}/private.txt",
    ]

    # OWNER_USER is unrestricted
    allowed_user, rejected_user = filter_uris_for_owner(uris, "OWNER_USER", policy, write=True)
    assert len(allowed_user) == 4 and rejected_user == []

    # OWNER_AI read allows ws + ro, rejects secret + outside
    allowed_r, rejected_r = filter_uris_for_owner(uris, "OWNER_AI", policy, write=False)
    assert allowed_r == [f"file://{ws}/main.py", f"file://{ro}/readme.md"]
    assert len(rejected_r) == 2

    # OWNER_AI save (write=True) allows only rw ws
    allowed_w, rejected_w = filter_uris_for_owner(uris, "OWNER_AI", policy, write=True)
    assert allowed_w == [f"file://{ws}/main.py"]
    assert len(rejected_w) == 3

    conf = generate_muta_portals_conf()
    assert "org.freedesktop.impl.portal.FileChooser=muta;" in conf


def test_watchdog_lease_and_timeout_triggers_reset(tmp_path: Path) -> None:
    audit = AuditLogger(tmp_path / "audit.jsonl")
    events: list[str] = []

    class FakeCompositor:
        def is_available(self) -> bool:
            return True

        def emergency_reset_seat(self) -> None:
            events.append("reset")

        def list_windows(self) -> list[dict]:
            return [
                {"id": 10, "owner": "OWNER_AI"},
                {"id": 11, "owner": "OWNER_USER"},
            ]

        def _call(self, method: str, _variant: object) -> tuple:
            events.append(method)
            return ()

    wd = AgentWatchdog(audit, FakeCompositor(), heartbeat_timeout_sec=0.05)  # type: ignore[arg-type]
    lid = wd.register("test-agent", ":1.99")
    assert wd.heartbeat(lid) is True

    # Simulate timeout
    wd._leases[lid].last_seen -= 1.0
    wd._check_heartbeats()

    assert "reset" in events
    assert "ShowDisconnectPrompt" in events
