"""Gio.DBus client proxy for Layer 2 (`org.muta.AiDesktop.Compositor`)."""

from __future__ import annotations

from typing import Any

from gi.repository import Gio, GLib

from .capture import RawFrame, decode_memfd_rgba
from .errors import ERR_BACKEND_UNAVAILABLE, MutaError

COMPOSITOR_BUS_NAME = "org.muta.AiDesktop.Compositor"
COMPOSITOR_OBJ_PATH = "/org/muta/AiDesktop/Compositor"
COMPOSITOR_IFACE = "org.muta.AiDesktop.Compositor"


class CompositorClient:
    """Thin Gio.DBus client for Layer 2 Compositor service."""

    def __init__(self, connection: Gio.DBusConnection | None = None) -> None:
        self._conn = connection

    def _get_conn(self) -> Gio.DBusConnection:
        if self._conn is None:
            self._conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        return self._conn

    def is_available(self) -> bool:
        try:
            conn = self._get_conn()
            res = conn.call_sync(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus",
                "NameHasOwner",
                GLib.Variant("(s)", (COMPOSITOR_BUS_NAME,)),
                GLib.VariantType("(b)"),
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
            return bool(res.unpack()[0])
        except Exception:
            return False

    def _call(
        self,
        method: str,
        params: GLib.Variant | None = None,
        timeout_ms: int = 5000,
    ) -> Any:
        try:
            conn = self._get_conn()
            result = conn.call_sync(
                COMPOSITOR_BUS_NAME,
                COMPOSITOR_OBJ_PATH,
                COMPOSITOR_IFACE,
                method,
                params,
                None,
                Gio.DBusCallFlags.NONE,
                timeout_ms,
                None,
            )
            return result.unpack() if result is not None else ()
        except GLib.Error as exc:
            raise MutaError(ERR_BACKEND_UNAVAILABLE, f"Compositor D-Bus call {method} failed: {exc.message}") from exc

    def list_windows(self) -> list[dict[str, Any]]:
        if not self.is_available():
            return []
        (windows,) = self._call("ListWindows")
        return list(windows)

    def get_window_owner(self, window_id: int) -> tuple[str, bool]:
        owner, readable = self._call("GetWindowOwner", GLib.Variant("(t)", (window_id,)))
        return str(owner), bool(readable)

    def capture_window_memfd(self, window_id: int, crop: dict[str, Any] | None = None) -> RawFrame:
        crop_dict = {k: GLib.Variant("i", int(v)) for k, v in (crop or {}).items()}
        conn = self._get_conn()
        try:
            result, fd_list = conn.call_with_unix_fd_list_sync(
                COMPOSITOR_BUS_NAME,
                COMPOSITOR_OBJ_PATH,
                COMPOSITOR_IFACE,
                "CaptureWindow",
                GLib.Variant("(ta{sv})", (window_id, crop_dict)),
                GLib.VariantType("(huuus)"),
                Gio.DBusCallFlags.NONE,
                5000,
                None,
                None,
            )
        except GLib.Error as exc:
            raise MutaError(ERR_BACKEND_UNAVAILABLE, f"Compositor CaptureWindow failed: {exc.message}") from exc

        fd_idx, width, height, stride, _fmt = result.unpack()
        if fd_list is None:
            raise MutaError(ERR_BACKEND_UNAVAILABLE, "CaptureWindow returned no UNIX FD list")
        fd = fd_list.get(fd_idx)
        img = decode_memfd_rgba(fd, int(width), int(height), int(stride))
        return RawFrame(image=img, width=img.width, height=img.height, source="mutter_memfd")

    def show_approval_request(
        self, req_id: str, category: str, summary: str, detail: dict[str, Any] | None = None
    ) -> None:
        if not self.is_available():
            return
        d = {k: GLib.Variant("s", str(v)) for k, v in (detail or {}).items()}
        self._call(
            "ShowApprovalRequest",
            GLib.Variant("(sssa{sv})", (req_id, category, summary, d)),
        )

    def post_chat_message(
        self, role: str, text: str, meta: dict[str, Any] | None = None
    ) -> None:
        if not self.is_available():
            return
        m = {k: GLib.Variant("s", str(v)) for k, v in (meta or {}).items()}
        self._call("PostChatMessage", GLib.Variant("(ssa{sv})", (role, text, m)))

    def emergency_reset_seat(self) -> None:
        if not self.is_available():
            return
        self._call("EmergencyResetSeat")
