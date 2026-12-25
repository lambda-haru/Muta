"""Layer 4 MCP server (`muta-mcp`) exposing GUI observation/control, console, and policy tools."""

from __future__ import annotations

import base64
import json
import time
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import ImageContent

from .dbus_bridge import MutaBridgeError, MutaDBusBridge

mcp = MCPServer(
    "muta-desktop",
    instructions=(
        "Muta AI Desktop MCP server. Prefer AT-SPI2 structured snapshots (`desktop_get_a11y_tree`) "
        "and `desktop_click_ref` (which also accepts named AT-SPI2 actions via `action='<name>'`, "
        "such as 'view.current-directory-xdg-terminal') before falling back to vision/coordinate actions. "
        "All coordinates are window-relative with (0, 0) at the target window's top-left corner. "
        "Right-click context menus opened by `desktop_pointer_action(..., button=3)` are automatically "
        "composited into `desktop_capture_window(window_id)` and clickable via `desktop_pointer_action(window_id, 'click', x, y)`."
    ),
)

_bridge = MutaDBusBridge()


def set_bridge(bridge: MutaDBusBridge) -> None:
    """Allow dependency injection for tests."""
    global _bridge
    _bridge = bridge


def _ok(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False)


def _err(exc: MutaBridgeError) -> str:
    return json.dumps({"error_code": exc.code, "message": exc.message}, ensure_ascii=False)


# ---------------------------------------------------------------------------
# MCP Resources (AIWindowManager.md §7.3.A)
# ---------------------------------------------------------------------------

@mcp.resource("desktop://windows")
def resource_windows() -> str:
    """Metadata list of all windows currently visible to the AI."""
    return _ok(_bridge.list_windows())


@mcp.resource("desktop://window/{window_id}/state")
def resource_window_state(window_id: str) -> str:
    """Detailed state of a specific window (owner, readable, paused, latest snapshot)."""
    wid = int(window_id)
    windows = _bridge.list_windows()
    match = next((w for w in windows if int(w.get("id", -1)) == wid), None)
    return _ok({"window_id": wid, "window": match})


@mcp.resource("desktop://policy/dirs")
def resource_policy_dirs() -> str:
    """Allowed directory rules (rw / ro / deny) enforced in the bwrap console."""
    return _ok(_bridge.get_allowed_dirs())


@mcp.resource("desktop://policy/current")
def resource_policy_current() -> str:
    """Full current flexible permission policy configuration."""
    return _ok(_bridge.get_policy())


@mcp.resource("desktop://console/sessions")
def resource_console_sessions() -> str:
    """Active bwrap PTY console sessions."""
    return _ok(_bridge.console_list_sessions())


# ---------------------------------------------------------------------------
# MCP Tools — 1. GUI Observation (§7.3.B.1)
# ---------------------------------------------------------------------------

@mcp.tool()
def desktop_list_windows() -> str:
    """List all desktop windows currently visible to the AI (id, pid, title, app_id, owner, readable, paused, geometry)."""
    try:
        return _ok(_bridge.list_windows())
    except MutaBridgeError as exc:
        return _err(exc)


@mcp.tool()
def desktop_get_a11y_tree(
    window_id: int,
    diff_from: str | None = None,
    max_depth: int = 12,
    max_nodes: int = 400,
    title: str | None = None,
    app_id: str | None = None,
    pid: int | None = None,
) -> str:
    """Get a compact AT-SPI2 accessibility tree with `ref` IDs for the given window."""
    try:
        hint = {k: v for k, v in (("title", title), ("app_id", app_id), ("pid", pid)) if v is not None}
        data = _bridge.get_a11y_snapshot(
            window_id,
            diff_from=diff_from,
            max_depth=max_depth,
            max_nodes=max_nodes,
            meta_hint=hint or None,
        )
        return _ok(data)
    except MutaBridgeError as exc:
        return _err(exc)


@mcp.tool()
def desktop_capture_window(window_id: int, overlay_som: bool = False) -> ImageContent | str:
    """Capture a window screenshot as PNG, optionally overlaying Set-of-Mark (SoM) `ref` labels."""
    try:
        res = _bridge.capture_window_png(window_id, overlay_som=overlay_som)
        return ImageContent(type="image", data=res["data_base64"], mime_type="image/png")
    except MutaBridgeError as exc:
        return _err(exc)


@mcp.tool()
def desktop_zoom_region(
    window_id: int, x: int, y: int, width: int, height: int
) -> ImageContent | str:
    """Capture a high-resolution cropped PNG of a window-relative rectangle."""
    try:
        res = _bridge.capture_window_png(
            window_id,
            overlay_som=False,
            crop={"x": x, "y": y, "width": width, "height": height},
        )
        return ImageContent(type="image", data=res["data_base64"], mime_type="image/png")
    except MutaBridgeError as exc:
        return _err(exc)


# ---------------------------------------------------------------------------
# MCP Tools — 2. GUI Control (§7.3.B.2)
# ---------------------------------------------------------------------------

@mcp.tool()
def desktop_click_ref(
    window_id: int,
    snapshot_id: str,
    ref: str,
    button: int = 1,
    action: str = "click",
) -> str:
    """Invoke a named AT-SPI2 action on `ref` (default 'click'; also supports any action listed in the A11y tree such as 'view.current-directory-xdg-terminal'), or click via seat1 pointer (button: 1=left, 2=middle, 3=right)."""
    try:
        if button == 1 or action != "click":
            handled = _bridge.invoke_a11y_action(window_id, snapshot_id, ref, action)
            if handled:
                return _ok({"handled": True, "method": "atspi", "ref": ref, "action": action, "button": button})
            if action != "click":
                return _ok({
                    "handled": False,
                    "method": "atspi_action_failed",
                    "ref": ref,
                    "action": action,
                    "note": f"AT-SPI2 action '{action}' did not execute on {ref}.",
                })
        # Use seat1 pointer click at the center of ref's bounds (for button != 1 or AT-SPI2 fallback)
        x, y, w, h = _bridge.get_a11y_ref_bounds(window_id, snapshot_id, ref)
        if w > 0 and h > 0:
            cx = x + w / 2.0
            cy = y + h / 2.0
            _bridge.inject_pointer_move(window_id, cx, cy)
            _bridge.inject_pointer_button(window_id, button, True)
            _bridge.inject_pointer_button(window_id, button, False)
            return _ok({
                "handled": True,
                "method": "seat1_pointer" if button != 1 else "seat1_pointer_fallback",
                "ref": ref,
                "x": cx,
                "y": cy,
                "button": button,
            })
        return _ok({
            "handled": False,
            "method": "no_bounds",
            "ref": ref,
            "note": "AT-SPI2 direct action unsupported and node has zero bounds; use desktop_capture_window + desktop_pointer_action.",
        })
    except MutaBridgeError as exc:
        return _err(exc)


@mcp.tool()
def desktop_pointer_action(
    window_id: int,
    action: Literal["move", "click", "double_click", "drag", "scroll"],
    x: float,
    y: float,
    to_x: float | None = None,
    to_y: float | None = None,
    dx: float = 0.0,
    dy: float = 0.0,
    button: int = 1,
) -> str:
    """Inject a seat1 pointer action using window-relative coordinates (button: 1=left, 2=middle, 3=right)."""
    try:
        _bridge.inject_pointer_move(window_id, x, y)
        if action == "click":
            _bridge.inject_pointer_button(window_id, button, True)
            time.sleep(0.03)
            _bridge.inject_pointer_button(window_id, button, False)
        elif action == "double_click":
            for _ in range(2):
                _bridge.inject_pointer_button(window_id, button, True)
                time.sleep(0.02)
                _bridge.inject_pointer_button(window_id, button, False)
                time.sleep(0.04)
        elif action == "drag":
            if to_x is None or to_y is None:
                raise MutaBridgeError("ERR_INVALID_ARGUMENT", "drag requires to_x and to_y")
            _bridge.inject_pointer_button(window_id, button, True)
            _bridge.inject_pointer_move(window_id, to_x, to_y)
            _bridge.inject_pointer_button(window_id, button, False)
        elif action == "scroll":
            _bridge.inject_pointer_scroll(window_id, dx, dy)
        return _ok({"ok": True, "action": action, "window_id": window_id})
    except MutaBridgeError as exc:
        return _err(exc)


@mcp.tool()
def desktop_type_text(window_id: int, text: str, ref: str | None = None) -> str:
    """Inject committed UTF-8 text into a window via seat1 zwp_text_input_v3."""
    try:
        _bridge.commit_text(window_id, text)
        return _ok({"ok": True, "window_id": window_id, "length": len(text), "ref": ref})
    except MutaBridgeError as exc:
        return _err(exc)


_KEY_NAME_TO_KEYVAL: dict[str, int] = {
    "return": 0xFF0D,
    "enter": 0xFF0D,
    "tab": 0xFF09,
    "escape": 0xFF1B,
    "esc": 0xFF1B,
    "backspace": 0xFF08,
    "delete": 0xFFFF,
    "del": 0xFFFF,
    "space": 0x0020,
    "home": 0xFF50,
    "left": 0xFF51,
    "up": 0xFF52,
    "right": 0xFF53,
    "down": 0xFF54,
    "page_up": 0xFF55,
    "pageup": 0xFF55,
    "page_down": 0xFF56,
    "pagedown": 0xFF56,
    "end": 0xFF57,
    "shift": 0xFFE1,
    "shift_l": 0xFFE1,
    "shift_r": 0xFFE2,
    "ctrl": 0xFFE3,
    "control": 0xFFE3,
    "control_l": 0xFFE3,
    "control_r": 0xFFE4,
    "alt": 0xFFE9,
    "alt_l": 0xFFE9,
    "alt_r": 0xFFEA,
    "super": 0xFFEB,
    "super_l": 0xFFEB,
    "meta": 0xFFE7,
    **{f"f{i}": 0xFFBD + i for i in range(1, 13)},
}


def _resolve_keyval(k: int | str) -> int:
    if isinstance(k, int):
        return k
    s = str(k).strip()
    if s.startswith("0x") or s.startswith("0X"):
        return int(s, 16)
    if s.isdigit():
        return int(s)
    low = s.lower()
    if low in _KEY_NAME_TO_KEYVAL:
        return _KEY_NAME_TO_KEYVAL[low]
    if len(s) == 1:
        return ord(s)
    raise MutaBridgeError("ERR_INVALID_ARGUMENT", f"Unknown key name or keyval: {k!r}")


@mcp.tool()
def desktop_key_event(window_id: int, keys: list[int | str]) -> str:
    """Inject a sequence of XKB keyvals or key names (e.g. ['Control_L', 's'] or ['Return']) on seat1."""
    try:
        keyvals = [_resolve_keyval(k) for k in keys]
        for kv in keyvals:
            _bridge.inject_key_event(window_id, kv, True)
        for kv in reversed(keyvals):
            _bridge.inject_key_event(window_id, kv, False)
        return _ok({"ok": True, "window_id": window_id, "keys": keyvals})
    except MutaBridgeError as exc:
        return _err(exc)


@mcp.tool()
def desktop_clipboard(
    action: Literal["get", "set"],
    text: str | None = None,
    mime: str = "text/plain;charset=utf-8",
) -> str:
    """Read or write the AI-isolated seat1 clipboard."""
    try:
        perm_action = "gui.clipboard_read" if action == "get" else "gui.clipboard_write"
        decision, reason = _bridge.evaluate_permission(perm_action, {"mime": mime})
        if decision == "deny":
            raise MutaBridgeError("ERR_PERMISSION_DENIED", reason)
        if decision == "ask":
            raise MutaBridgeError("ERR_APPROVAL_REQUIRED", reason)

        if action == "get":
            raw = _bridge.get_clipboard(mime)
            try:
                return _ok({"mime": mime, "text": raw.decode("utf-8")})
            except UnicodeDecodeError:
                return _ok({"mime": mime, "data_base64": base64.b64encode(raw).decode("ascii")})
        else:
            payload = (text or "").encode("utf-8")
            _bridge.set_clipboard(mime, payload)
            return _ok({"ok": True, "mime": mime, "bytes": len(payload)})
    except MutaBridgeError as exc:
        return _err(exc)


# ---------------------------------------------------------------------------
# MCP Tools — 3. Dedicated bwrap + PTY Console (§7.3.B.3)
# ---------------------------------------------------------------------------

@mcp.tool()
def console_exec(
    command: str,
    session_id: str = "default",
    timeout_ms: int = 30000,
) -> str:
    """Execute a command in a persistent bwrap-isolated PTY console session."""
    try:
        return _ok(_bridge.console_exec(session_id, command, timeout_ms))
    except MutaBridgeError as exc:
        return _err(exc)


@mcp.tool()
def console_interactive(
    session_id: str = "default",
    input: str | None = None,
    since_seq: int = 0,
    read_only: bool = False,
) -> str:
    """Send raw interactive input to a PTY console and/or read buffered output since `since_seq`."""
    try:
        if input and not read_only:
            _bridge.console_send_input(session_id, input)
        return _ok(_bridge.console_read_buffer(session_id, since_seq))
    except MutaBridgeError as exc:
        return _err(exc)


# ---------------------------------------------------------------------------
# MCP Tools — 4. User Coordination & Approval (§7.3.B.4)
# ---------------------------------------------------------------------------

@mcp.tool()
def desktop_request_approval(
    category: str,
    summary: str,
    detail: dict[str, Any] | None = None,
    timeout_ms: int = 60000,
) -> str:
    """Display an approval dialog in the Muta sidebar and block until the user responds."""
    try:
        return _ok(_bridge.request_approval(category, summary, detail, timeout_ms))
    except MutaBridgeError as exc:
        return _err(exc)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
