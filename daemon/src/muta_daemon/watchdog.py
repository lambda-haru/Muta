"""Agent liveness watchdog (NameOwnerChanged + Heartbeat timeout, §5.3).

On agent disconnect:
1. Immediately resets seat1 via Compositor.EmergencyResetSeat().
2. Does NOT automatically change window ownership.
3. Prompts user via Compositor.ShowDisconnectPrompt(reason, ai_window_ids) to
   choose between reclaiming all AI windows to OWNER_USER or waiting for reconnect.
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any

from gi.repository import Gio, GLib

from .audit import AuditLogger
from .compositor_client import CompositorClient


@dataclass
class AgentLease:
    lease_id: str
    agent_name: str
    sender: str
    last_seen: float


class AgentWatchdog:
    """Monitors registered AI agent leases via D-Bus NameOwnerChanged and heartbeats."""

    def __init__(
        self,
        audit: AuditLogger,
        compositor: CompositorClient,
        *,
        heartbeat_timeout_sec: float = 30.0,
    ) -> None:
        self.audit = audit
        self.compositor = compositor
        self.heartbeat_timeout_sec = heartbeat_timeout_sec
        self._lock = threading.RLock()
        self._leases: dict[str, AgentLease] = {}
        self._conn: Gio.DBusConnection | None = None
        self._name_sub_id: int = 0
        self._timer_id: int = 0

    def start(self, conn: Gio.DBusConnection, compositor: CompositorClient) -> None:
        self._conn = conn
        self.compositor = compositor
        self._name_sub_id = conn.signal_subscribe(
            "org.freedesktop.DBus",
            "org.freedesktop.DBus",
            "NameOwnerChanged",
            "/org/freedesktop/DBus",
            None,
            Gio.DBusSignalFlags.NONE,
            self._on_name_owner_changed,
        )
        self._timer_id = GLib.timeout_add_seconds(5, self._check_heartbeats)

    def stop(self) -> None:
        if self._timer_id:
            GLib.source_remove(self._timer_id)
            self._timer_id = 0
        if self._conn and self._name_sub_id:
            self._conn.signal_unsubscribe(self._name_sub_id)
            self._name_sub_id = 0

    def register(self, agent_name: str, sender: str) -> str:
        lease_id = f"lease_{uuid.uuid4().hex[:10]}"
        with self._lock:
            self._leases[lease_id] = AgentLease(
                lease_id=lease_id,
                agent_name=agent_name,
                sender=sender,
                last_seen=time.monotonic(),
            )
        self.audit.log("watchdog", "register", "allow", detail={"agent_name": agent_name, "lease_id": lease_id, "sender": sender})
        return lease_id

    def heartbeat(self, lease_id: str) -> bool:
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease is None:
                return False
            lease.last_seen = time.monotonic()
            return True

    def _on_name_owner_changed(
        self, _conn: Any, _sender: str, _path: str, _iface: str, _sig: str, params: GLib.Variant
    ) -> None:
        name, old_owner, new_owner = params.unpack()
        if not old_owner or new_owner:
            return
        dropped: list[AgentLease] = []
        with self._lock:
            for lid, lease in list(self._leases.items()):
                if lease.sender in (name, old_owner):
                    dropped.append(self._leases.pop(lid))
        for lease in dropped:
            self._handle_disconnect(f"Agent '{lease.agent_name}' disconnected from D-Bus")

    def _check_heartbeats(self) -> bool:
        now = time.monotonic()
        expired: list[AgentLease] = []
        with self._lock:
            for lid, lease in list(self._leases.items()):
                if now - lease.last_seen > self.heartbeat_timeout_sec:
                    expired.append(self._leases.pop(lid))
        for lease in expired:
            self._handle_disconnect(f"Agent '{lease.agent_name}' heartbeat timed out")
        return True

    def _handle_disconnect(self, reason: str) -> None:
        self.audit.log("watchdog", "agent_disconnect", "deny", reason=reason, actor="system")
        try:
            self.compositor.emergency_reset_seat()
        except Exception:
            pass
        try:
            wins = self.compositor.list_windows()
            ai_ids = [
                int(w["id"])
                for w in wins
                if str(w.get("owner", "")) in ("OWNER_AI", "OWNER_SHARED")
            ]
            if ai_ids and self.compositor.is_available():
                self.compositor._call(
                    "ShowDisconnectPrompt",
                    GLib.Variant("(sat)", (reason, ai_ids)),
                )
        except Exception:
            pass
