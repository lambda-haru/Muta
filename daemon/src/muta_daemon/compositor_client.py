"""Gio.DBus client proxy for Layer 2 (`org.muta.AiDesktop.Compositor`)."""

from __future__ import annotations

from typing import Any

from gi.repository import Gio, GLib

from .capture import RawFrame, decode_memfd_rgba
from .errors import (
    ERR_BACKEND_UNAVAILABLE,
    ERR_NOT_FOUND,
    ERR_PAUSED_BY_USER,
    ERR_PERMISSION_DENIED,
    MutaError,
)


def _muta_error_from_glib(exc: GLib.Error, context: str) -> MutaError:
    msg = exc.message or str(exc)
    if "ERR_PERMISSION_DENIED" in msg:
        return MutaError(ERR_PERMISSION_DENIED, msg)
    if "ERR_PAUSED_BY_USER" in msg:
        return MutaError(ERR_PAUSED_BY_USER, msg)
    if "ERR_NOT_FOUND" in msg:
        return MutaError(ERR_NOT_FOUND, msg)
    return MutaError(ERR_BACKEND_UNAVAILABLE, f"{context}: {msg}")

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
            raise _muta_error_from_glib(exc, f"Compositor D-Bus call {method} failed") from exc

    def list_windows(self) -> list[dict[str, Any]]:
        if not self.is_available():
            return []
        (windows,) = self._call("ListWindows")
        return list(windows)

    def get_window_by_id(self, window_id: int) -> dict[str, Any] | None:
        for w in self.list_windows():
            if int(w.get("id", -1)) == window_id:
                return w
        return None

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
            raise _muta_error_from_glib(exc, "Compositor CaptureWindow failed") from exc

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

    def capture_screen(self, monitor_index: int = -1) -> tuple[bytes, list[dict[str, Any]]]:
        import json

        png_bytes, rects_json = self._call(
            "CaptureScreen",
            GLib.Variant("(i)", (int(monitor_index),)),
            timeout_ms=15000,
        )
        rects = json.loads(str(rects_json) or "[]")
        return bytes(png_bytes), rects if isinstance(rects, list) else []

    def get_clipboard(self, mime: str = "text/plain;charset=utf-8") -> bytes:
        (data,) = self._call("GetClipboard", GLib.Variant("(s)", (mime,)))
        return bytes(data)

    def set_clipboard(self, mime: str, data: bytes) -> None:
        self._call("SetClipboard", GLib.Variant("(say)", (mime, list(data))))

    def copy_text_from_window(self, window_id: int, select_all: bool = False) -> str:
        (text,) = self._call(
            "CopyTextFromWindow",
            GLib.Variant("(tb)", (int(window_id), bool(select_all))),
            timeout_ms=5000,
        )
        return str(text)

    def inject_pointer_move(self, window_id: int, rel_x: float, rel_y: float) -> None:
        self._call("InjectPointerMove", GLib.Variant("(tdd)", (int(window_id), float(rel_x), float(rel_y))))

    def inject_pointer_click(
        self, window_id: int, rel_x: float, rel_y: float, button: int = 1, count: int = 1
    ) -> None:
        wid, fx, fy, btn, cnt = int(window_id), float(rel_x), float(rel_y), int(button), max(1, min(3, int(count)))
        try:
            self._call(
                "InjectPointerClick",
                GLib.Variant("(tdduu)", (wid, fx, fy, btn, cnt)),
                timeout_ms=5000,
            )
            return
        except MutaError as exc:
            if "UnknownMethod" not in str(exc):
                raise
        import time

        self.inject_pointer_move(wid, fx, fy)
        for i in range(cnt):
            self._call("InjectPointerButton", GLib.Variant("(tub)", (wid, btn, True)))
            time.sleep(0.02)
            self._call("InjectPointerButton", GLib.Variant("(tub)", (wid, btn, False)))
            if i + 1 < cnt:
                time.sleep(0.04)

    def inject_pointer_drag(
        self,
        window_id: int,
        from_x: float,
        from_y: float,
        to_x: float,
        to_y: float,
        button: int = 1,
        steps: int = 10,
        duration_ms: int = 120,
    ) -> None:
        wid = int(window_id)
        fx, fy, tx, ty = float(from_x), float(from_y), float(to_x), float(to_y)
        btn = int(button)
        n_steps = max(2, min(40, int(steps)))
        dur = max(20, min(2000, int(duration_ms)))
        try:
            self._call(
                "InjectPointerDrag",
                GLib.Variant("(tdddduuu)", (wid, fx, fy, tx, ty, btn, n_steps, dur)),
                timeout_ms=max(5000, dur + 3000),
            )
            return
        except MutaError as exc:
            if "UnknownMethod" not in str(exc):
                raise
        import time

        delay = max(0.004, (dur / 1000.0) / n_steps)
        self.inject_pointer_move(wid, fx, fy)
        self._call("InjectPointerButton", GLib.Variant("(tub)", (wid, btn, True)))
        time.sleep(delay)
        for i in range(1, n_steps + 1):
            t = i / n_steps
            self.inject_pointer_move(wid, fx + (tx - fx) * t, fy + (ty - fy) * t)
            time.sleep(delay)
        self._call("InjectPointerButton", GLib.Variant("(tub)", (wid, btn, False)))

    def inject_pointer_scroll_at(
        self, window_id: int, rel_x: float, rel_y: float, dx: float = 0.0, dy: float = 0.0
    ) -> None:
        wid, fx, fy, fdx, fdy = int(window_id), float(rel_x), float(rel_y), float(dx), float(dy)
        try:
            self._call("InjectPointerScrollAt", GLib.Variant("(tdddd)", (wid, fx, fy, fdx, fdy)))
            return
        except MutaError as exc:
            if "UnknownMethod" not in str(exc):
                raise
        self.inject_pointer_move(wid, fx, fy)
        self._call("InjectPointerScroll", GLib.Variant("(tdd)", (wid, fdx, fdy)))
