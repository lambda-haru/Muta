"""Layer 4 MCP server (`muta-mcp`) exposing GUI observation/control, console, and policy tools."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import sys
import threading
import time
from contextlib import asynccontextmanager
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.subscriptions import ResourceUpdated
from mcp.types import EmptyResult, ImageContent, SubscribeRequestParams, UnsubscribeRequestParams
from pydantic import AnyUrl

from . import __version__
from .dbus_bridge import MutaBridgeError, MutaDBusBridge


class ResourceUpdateBroadcaster:
    """Bridges Layer 2/3 D-Bus signals into real-time MCP `notifications/resources/updated` (§7.3.A)."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._glib_loop: Any = None
        self._thread: threading.Thread | None = None
        self._sub_ids: list[int] = []
        self._legacy_subscribers: dict[Any, set[str]] = {}
        self._lock = threading.Lock()

    def register_legacy_subscription(self, session: Any, uri: str) -> None:
        with self._lock:
            self._legacy_subscribers.setdefault(session, set()).add(uri)

    def unregister_legacy_subscription(self, session: Any, uri: str) -> None:
        with self._lock:
            uris = self._legacy_subscribers.get(session)
            if uris:
                uris.discard(uri)
                if not uris:
                    self._legacy_subscribers.pop(session, None)

    def start(self, server: MCPServer, bridge: MutaDBusBridge) -> None:
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None

        def _dispatch(uris: list[str]) -> None:
            loop = self._loop
            if loop is None or loop.is_closed():
                return
            for uri in uris:
                asyncio.run_coroutine_threadsafe(self.emit_updated(server, uri), loop)

        def _glib_worker() -> None:
            try:
                from gi.repository import GLib

                self._sub_ids = bridge.subscribe_resource_signals(_dispatch)
                self._glib_loop = GLib.MainLoop()
                self._glib_loop.run()
            except Exception:
                pass

        self._thread = threading.Thread(target=_glib_worker, name="muta-mcp-dbus-signals", daemon=True)
        self._thread.start()

    def stop(self, bridge: MutaDBusBridge) -> None:
        if self._sub_ids:
            bridge.unsubscribe_signals(self._sub_ids)
            self._sub_ids = []
        if self._glib_loop is not None:
            try:
                self._glib_loop.quit()
            except Exception:
                pass
            self._glib_loop = None

    async def emit_updated(self, server: MCPServer, uri: str) -> None:
        # 1. Modern MCP `subscriptions/listen` bus
        try:
            await server._subscriptions.publish(ResourceUpdated(uri=uri))
        except Exception:
            pass
        # 2. Legacy MCP `resources/subscribe` sessions
        with self._lock:
            targets = [
                sess for sess, uris in self._legacy_subscribers.items() if uri in uris
            ]
        for sess in targets:
            try:
                await sess.send_resource_updated(AnyUrl(uri))
            except Exception:
                with self._lock:
                    self._legacy_subscribers.pop(sess, None)


_broadcaster = ResourceUpdateBroadcaster()


@asynccontextmanager
async def _mcp_lifespan(server: MCPServer):
    _broadcaster.start(server, _bridge)
    try:
        yield {}
    finally:
        _broadcaster.stop(_bridge)


mcp = MCPServer(
    "muta-desktop",
    lifespan=_mcp_lifespan,
    instructions=(
        "Muta AI Desktop MCP server. "
        "1. Always check `desktop_list_windows` first. If a sandboxed Nautilus or Terminal window shows "
        "`sandbox_dir` and `console_mounted: true`, that directory is automatically mounted (with the same rw/ro "
        "permissions) inside `console_exec` — prefer `console_exec` for bulk file sorting, renaming, moving, "
        "or searching (milliseconds instead of slow GUI loops; Nautilus refreshes live!). "
        "2. For multi-step GUI sequences (shortcuts + typing + clicks), use `desktop_batch_actions` to execute "
        "all steps in one tool call instead of many roundtrips. "
        "3. Prefer AT-SPI2 structured snapshots (`desktop_get_a11y_tree`) and `desktop_click_ref` (which also "
        "accepts named AT-SPI2 actions via `action='<name>'`, such as 'view.current-directory-xdg-terminal') "
        "before falling back to vision/coordinate actions. "
        "4. When Boost mode is enabled by the user (check `desktop://boost`), full-desktop tools "
        "`desktop_launch_app`, `desktop_capture_screen`, `desktop_window_manage`, and `desktop_global_shortcut` "
        "become available. "
        "All window coordinates are window-relative with (0, 0) at the target window's top-left corner. "
        "Right-click context menus opened by `desktop_pointer_action(..., button=3)` are automatically "
        "composited into `desktop_capture_window(window_id)` and clickable via `desktop_pointer_action(window_id, 'click', x, y)`."
    ),
)


async def _on_subscribe_resource(ctx: Any, params: Any) -> EmptyResult:
    _broadcaster.register_legacy_subscription(ctx.session, str(params.uri))
    return EmptyResult()


async def _on_unsubscribe_resource(ctx: Any, params: Any) -> EmptyResult:
    _broadcaster.unregister_legacy_subscription(ctx.session, str(params.uri))
    return EmptyResult()


mcp._lowlevel_server.add_request_handler(
    "resources/subscribe", SubscribeRequestParams, _on_subscribe_resource
)
mcp._lowlevel_server.add_request_handler(
    "resources/unsubscribe", UnsubscribeRequestParams, _on_unsubscribe_resource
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


_MODIFIER_CANON: dict[str, str] = {
    "ctrl": "<Ctrl>",
    "control": "<Ctrl>",
    "control_l": "<Ctrl>",
    "control_r": "<Ctrl>",
    "alt": "<Alt>",
    "alt_l": "<Alt>",
    "alt_r": "<Alt>",
    "shift": "<Shift>",
    "shift_l": "<Shift>",
    "shift_r": "<Shift>",
    "super": "<Super>",
    "super_l": "<Super>",
    "super_r": "<Super>",
    "meta": "<Super>",
    "meta_l": "<Super>",
}


def _format_shortcut_keys(keys: list[int | str]) -> str:
    """Format a key list like ['Control_L', 'q'] into GTK accelerator form '<Ctrl>q'."""
    mods: list[str] = []
    rest: list[str] = []
    for raw in keys:
        tok = str(raw).strip()
        if not tok:
            continue
        low = tok.lower()
        if low in _MODIFIER_CANON:
            m = _MODIFIER_CANON[low]
            if m not in mods:
                mods.append(m)
        else:
            rest.append(tok)
    if mods and rest:
        return "".join(mods) + "+".join(rest)
    if mods:
        return "".join(mods)
    return "+".join(rest)


def _enforce_window_read(window_id: int, *, action_label: str, app_id: str | None = None) -> None:
    """Evaluate `window.read` policy before window observation tools (SEC-02)."""
    win_meta = _bridge.get_window_by_id(window_id)
    eff_app = app_id if app_id is not None else (str(win_meta.get("app_id") or "") if win_meta else "")
    eff_owner = str(win_meta.get("owner") or "OWNER_AI") if win_meta else "OWNER_AI"
    eff_readable = bool(win_meta.get("readable", True)) if win_meta else True
    if _bridge.compositor_available() and win_meta is None:
        _bridge.log_gui_audit(action_label, window_id, "deny", {"reason": "window_not_readable"})
        raise MutaBridgeError("ERR_PERMISSION_DENIED", f"Window {window_id} is not readable by AI")
    decision, reason = _bridge.evaluate_permission(
        "window.read",
        {"app_id": eff_app, "owner": eff_owner, "readable": eff_readable},
    )
    if decision == "deny":
        _bridge.log_gui_audit(action_label, window_id, "deny", {"app_id": eff_app, "reason": reason})
        raise MutaBridgeError("ERR_PERMISSION_DENIED", reason)
    if decision == "ask":
        if not _bridge.compositor_available():
            _bridge.log_gui_audit(action_label, window_id, "ask", {"app_id": eff_app, "reason": reason})
            raise MutaBridgeError("ERR_APPROVAL_REQUIRED", reason)
        appr = _bridge.request_approval(
            "window.read",
            f"Allow AI to read window '{eff_app or window_id}'? ({reason})",
            {"window_id": window_id, "app_id": eff_app, "reason": reason},
        )
        if not appr.get("approved"):
            _bridge.log_gui_audit(action_label, window_id, "deny", {"app_id": eff_app, "reason": "User denied"})
            raise MutaBridgeError("ERR_PERMISSION_DENIED", "User denied window read")


def _enforce_gui_input(
    window_id: int,
    *,
    action_label: str,
    keys: list[int | str] | None = None,
) -> None:
    """Evaluate `gui.input` policy (including sensitive shortcuts) before GUI input tools (SEC-02)."""
    comp_avail = _bridge.compositor_available()
    win_meta = _bridge.get_window_by_id(window_id) if comp_avail else None
    eff_app = str(win_meta.get("app_id") or "") if win_meta else ""
    eff_owner = (
        str(win_meta.get("owner") or "OWNER_USER")
        if comp_avail and win_meta
        else ("OWNER_USER" if comp_avail else "OWNER_AI")
    )
    eff_paused = bool(win_meta.get("paused", False)) if win_meta else False
    ctx: dict[str, Any] = {"app_id": eff_app, "owner": eff_owner, "paused": eff_paused}
    if keys:
        sc = _format_shortcut_keys(keys)
        ctx["keys"] = sc
        ctx["shortcut"] = sc
    decision, reason = _bridge.evaluate_permission("gui.input", ctx)
    if decision == "deny":
        _bridge.log_gui_audit(action_label, window_id, "deny", {"reason": reason, **ctx})
        err_code = "ERR_PAUSED_BY_USER" if (eff_owner == "OWNER_SHARED" and eff_paused) else "ERR_PERMISSION_DENIED"
        raise MutaBridgeError(err_code, reason)
    if decision == "ask":
        if not comp_avail:
            _bridge.log_gui_audit(action_label, window_id, "ask", {"reason": reason, **ctx})
            raise MutaBridgeError("ERR_APPROVAL_REQUIRED", reason)
        summary = (
            f"Allow shortcut {ctx['shortcut']} on {eff_app or window_id}?"
            if "shortcut" in ctx
            else f"Allow AI GUI input ({action_label}) on {eff_app or window_id}?"
        )
        appr = _bridge.request_approval("gui.input", summary, {"window_id": window_id, "reason": reason, **ctx})
        if not appr.get("approved"):
            _bridge.log_gui_audit(action_label, window_id, "deny", {"reason": "User denied", **ctx})
            raise MutaBridgeError("ERR_PERMISSION_DENIED", "User denied GUI input")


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


@mcp.resource("desktop://sandboxes")
def resource_sandboxes() -> str:
    """Currently active sandboxed GUI app directories (also mounted in console_exec)."""
    return _ok(_bridge.list_sandboxes())


@mcp.resource("desktop://boost")
def resource_boost() -> str:
    """Current Boost mode state (active, paused, sandbox_mode)."""
    return _ok(_bridge.get_boost_state())


# ---------------------------------------------------------------------------
# MCP Tools — 1. GUI Observation (§7.3.B.1)
# ---------------------------------------------------------------------------

@mcp.tool()
def desktop_list_windows() -> str:
    """List all desktop windows currently visible to the AI (id, pid, title, app_id, owner, readable, paused, geometry, plus sandbox_dir/sandbox_mode/console_mounted when running in a Muta sandbox)."""
    try:
        return _ok(_bridge.list_windows())
    except MutaBridgeError as exc:
        return _err(exc)


@mcp.tool()
def desktop_get_a11y_tree(
    window_id: int,
    diff_from: str | None = None,
    max_depth: int = 12,
    max_nodes: int = 250,
    title: str | None = None,
    app_id: str | None = None,
    pid: int | None = None,
) -> str:
    """Get a compact AT-SPI2 accessibility tree with `ref` IDs for the given window."""
    try:
        _enforce_window_read(window_id, action_label="get_a11y_tree", app_id=app_id)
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
def desktop_capture_window(
    window_id: int,
    overlay_som: bool = False,
    format: Literal["jpeg", "png"] = "jpeg",
) -> ImageContent | str:
    """Capture a window screenshot (fast JPEG by default, or lossless PNG), optionally overlaying Set-of-Mark (SoM) `ref` labels."""
    try:
        _enforce_window_read(window_id, action_label="capture_window")
        res = _bridge.capture_window_png(
            window_id,
            overlay_som=overlay_som,
            image_format=format,
        )
        return ImageContent(type="image", data=res["data_base64"], mime_type=res.get("mime_type", "image/jpeg"))
    except MutaBridgeError as exc:
        return _err(exc)


@mcp.tool()
def desktop_zoom_region(
    window_id: int, x: int, y: int, width: int, height: int
) -> ImageContent | str:
    """Capture a high-resolution lossless cropped PNG of a window-relative rectangle."""
    try:
        _enforce_window_read(window_id, action_label="zoom_region")
        res = _bridge.capture_window_png(
            window_id,
            overlay_som=False,
            crop={"x": x, "y": y, "width": width, "height": height},
            image_format="png",
        )
        return ImageContent(type="image", data=res["data_base64"], mime_type=res.get("mime_type", "image/png"))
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
        _enforce_gui_input(window_id, action_label=f"click_ref.{action}")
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
            _bridge.log_gui_audit("click_ref.pointer", window_id, "allow", {"ref": ref, "x": cx, "y": cy, "button": button})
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
        _enforce_gui_input(window_id, action_label=f"pointer.{action}")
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
        _bridge.log_gui_audit(f"pointer.{action}", window_id, "allow", {"x": x, "y": y, "button": button})
        return _ok({"ok": True, "action": action, "window_id": window_id})
    except MutaBridgeError as exc:
        return _err(exc)


@mcp.tool()
def desktop_type_text(window_id: int, text: str, ref: str | None = None) -> str:
    """Inject committed UTF-8 text into a window via seat1 zwp_text_input_v3."""
    try:
        _enforce_gui_input(window_id, action_label="type_text")
        _bridge.commit_text(window_id, text)
        _bridge.log_gui_audit("type_text", window_id, "allow", {"length": len(text), "ref": ref})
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
        _enforce_gui_input(window_id, action_label="key_event", keys=keys)
        keyvals = [_resolve_keyval(k) for k in keys]
        for kv in keyvals:
            _bridge.inject_key_event(window_id, kv, True)
        for kv in reversed(keyvals):
            _bridge.inject_key_event(window_id, kv, False)
        _bridge.log_gui_audit("key_event", window_id, "allow", {"keys": [str(k) for k in keys]})
        return _ok({"ok": True, "window_id": window_id, "keys": keyvals})
    except MutaBridgeError as exc:
        return _err(exc)


@mcp.tool()
def desktop_batch_actions(window_id: int, actions: list[dict[str, Any]]) -> str:
    """Execute up to 30 GUI actions sequentially on `window_id` in a single tool call to avoid LLM roundtrips.

    Each item in `actions` is a dict with `type`:
    - `click`: {type, x, y, button=1}
    - `double_click`: {type, x, y, button=1}
    - `move`: {type, x, y}
    - `drag`: {type, x, y, to_x, to_y, button=1}
    - `scroll`: {type, x, y, dx=0.0, dy=0.0}
    - `type`: {type, text}
    - `key`: {type, keys: list[int|str]}
    - `click_ref`: {type, snapshot_id, ref, button=1, action='click'}
    - `sleep_ms`: {type, ms: int (0..2000)}
    """
    try:
        if not isinstance(actions, list) or len(actions) > 30:
            raise MutaBridgeError("ERR_INVALID_ARGUMENT", "actions must be a list of at most 30 steps")

        _enforce_gui_input(window_id, action_label="batch_actions")

        results: list[dict[str, Any]] = []
        for idx, step in enumerate(actions):
            if not isinstance(step, dict):
                raise MutaBridgeError("ERR_INVALID_ARGUMENT", f"action[{idx}] must be an object")
            kind = str(step.get("type") or "").strip().lower()
            if kind == "sleep_ms":
                ms = max(0, min(int(step.get("ms", 100)), 2000))
                time.sleep(ms / 1000.0)
                results.append({"index": idx, "type": kind, "ms": ms})
            elif kind == "move":
                _bridge.inject_pointer_move(window_id, float(step["x"]), float(step["y"]))
                results.append({"index": idx, "type": kind})
            elif kind == "click":
                btn = int(step.get("button", 1))
                _bridge.inject_pointer_move(window_id, float(step["x"]), float(step["y"]))
                _bridge.inject_pointer_button(window_id, btn, True)
                time.sleep(0.03)
                _bridge.inject_pointer_button(window_id, btn, False)
                results.append({"index": idx, "type": kind, "button": btn})
            elif kind == "double_click":
                btn = int(step.get("button", 1))
                _bridge.inject_pointer_move(window_id, float(step["x"]), float(step["y"]))
                for _ in range(2):
                    _bridge.inject_pointer_button(window_id, btn, True)
                    time.sleep(0.02)
                    _bridge.inject_pointer_button(window_id, btn, False)
                    time.sleep(0.04)
                results.append({"index": idx, "type": kind, "button": btn})
            elif kind == "drag":
                btn = int(step.get("button", 1))
                _bridge.inject_pointer_move(window_id, float(step["x"]), float(step["y"]))
                _bridge.inject_pointer_button(window_id, btn, True)
                _bridge.inject_pointer_move(window_id, float(step["to_x"]), float(step["to_y"]))
                _bridge.inject_pointer_button(window_id, btn, False)
                results.append({"index": idx, "type": kind, "button": btn})
            elif kind == "scroll":
                _bridge.inject_pointer_move(window_id, float(step["x"]), float(step["y"]))
                _bridge.inject_pointer_scroll(window_id, float(step.get("dx", 0.0)), float(step.get("dy", 0.0)))
                results.append({"index": idx, "type": kind})
            elif kind == "type":
                txt = str(step.get("text", ""))
                _bridge.commit_text(window_id, txt)
                results.append({"index": idx, "type": kind, "length": len(txt)})
            elif kind == "key":
                keys = step.get("keys")
                if not isinstance(keys, list) or not keys:
                    raise MutaBridgeError("ERR_INVALID_ARGUMENT", f"action[{idx}] key requires non-empty keys list")
                _enforce_gui_input(window_id, action_label="batch.key", keys=keys)
                keyvals = [_resolve_keyval(k) for k in keys]
                for kv in keyvals:
                    _bridge.inject_key_event(window_id, kv, True)
                for kv in reversed(keyvals):
                    _bridge.inject_key_event(window_id, kv, False)
                results.append({"index": idx, "type": kind, "keys": keyvals})
            elif kind == "click_ref":
                sid = str(step["snapshot_id"])
                ref = str(step["ref"])
                btn = int(step.get("button", 1))
                act = str(step.get("action", "click"))
                handled = False
                method = "atspi"
                if btn == 1 or act != "click":
                    handled = _bridge.invoke_a11y_action(window_id, sid, ref, act)
                if not handled and act == "click":
                    bx, by, bw, bh = _bridge.get_a11y_ref_bounds(window_id, sid, ref)
                    if bw > 0 and bh > 0:
                        _bridge.inject_pointer_move(window_id, bx + bw / 2.0, by + bh / 2.0)
                        _bridge.inject_pointer_button(window_id, btn, True)
                        time.sleep(0.03)
                        _bridge.inject_pointer_button(window_id, btn, False)
                        handled = True
                        method = "seat1_pointer_fallback"
                results.append({"index": idx, "type": kind, "ref": ref, "handled": handled, "method": method})
            else:
                raise MutaBridgeError("ERR_INVALID_ARGUMENT", f"Unknown batch action type: {kind!r}")

        _bridge.log_gui_audit("batch_actions", window_id, "allow", {"executed": len(results)})
        return _ok({"ok": True, "window_id": window_id, "executed": len(results), "results": results})
    except KeyError as exc:
        return _err(MutaBridgeError("ERR_INVALID_ARGUMENT", f"Missing required field in batch action: {exc}"))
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
            _bridge.log_gui_audit(perm_action, 0, "deny", {"mime": mime, "reason": reason})
            raise MutaBridgeError("ERR_PERMISSION_DENIED", reason)
        if decision == "ask":
            if not _bridge.compositor_available():
                _bridge.log_gui_audit(perm_action, 0, "ask", {"mime": mime, "reason": reason})
                raise MutaBridgeError("ERR_APPROVAL_REQUIRED", reason)
            appr = _bridge.request_approval(
                perm_action,
                f"Allow AI clipboard {action} ({mime})?",
                {"action": action, "mime": mime, "reason": reason},
            )
            if not appr.get("approved"):
                _bridge.log_gui_audit(perm_action, 0, "deny", {"mime": mime, "reason": "User denied"})
                raise MutaBridgeError("ERR_PERMISSION_DENIED", "User denied clipboard access")

        if action == "get":
            raw = _bridge.get_clipboard(mime)
            _bridge.log_gui_audit(perm_action, 0, "allow", {"mime": mime, "bytes": len(raw)})
            try:
                return _ok({"mime": mime, "text": raw.decode("utf-8")})
            except UnicodeDecodeError:
                return _ok({"mime": mime, "data_base64": base64.b64encode(raw).decode("ascii")})
        else:
            payload = (text or "").encode("utf-8")
            _bridge.set_clipboard(mime, payload)
            _bridge.log_gui_audit(perm_action, 0, "allow", {"mime": mime, "bytes": len(payload)})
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


# ---------------------------------------------------------------------------
# MCP Tools — 5. Boost Mode Full-Desktop Tools (require Boost ON & not paused)
# ---------------------------------------------------------------------------

def _redact_protected_rects_png(
    png_bytes: bytes,
    protected_rects: list[dict[str, int]],
    output_format: Literal["jpeg", "png"] = "jpeg",
) -> tuple[str, str]:
    """Blackout protected window rectangles (e.g. muta-settings) and encode image as base64."""
    from PIL import Image, ImageDraw

    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    if protected_rects:
        draw = ImageDraw.Draw(img)
        w_img, h_img = img.size
        for r in protected_rects:
            x0 = max(0, int(r.get("x", 0)))
            y0 = max(0, int(r.get("y", 0)))
            x1 = min(w_img, x0 + max(0, int(r.get("width", 0))))
            y1 = min(h_img, y0 + max(0, int(r.get("height", 0))))
            if x1 > x0 and y1 > y0:
                draw.rectangle([x0, y0, x1, y1], fill=(0, 0, 0))
    buf = io.BytesIO()
    if output_format == "png":
        img.save(buf, format="PNG")
        mime = "image/png"
    else:
        img.save(buf, format="JPEG", quality=82, optimize=True)
        mime = "image/jpeg"
    return base64.b64encode(buf.getvalue()).decode("ascii"), mime


@mcp.tool()
def desktop_launch_app(
    app_id: str = "",
    command: str = "",
    working_dir: str = "",
) -> str:
    """[Boost Mode only] Launch a desktop application by .desktop app_id or command, respecting boost.sandbox_mode."""
    try:
        return _ok(_bridge.launch_app(app_id=app_id, command=command, working_dir=working_dir))
    except MutaBridgeError as exc:
        return _err(exc)


@mcp.tool()
def desktop_capture_screen(
    monitor_index: int = -1,
    format: Literal["jpeg", "png"] = "jpeg",
) -> ImageContent | str:
    """[Boost Mode only] Capture the entire desktop (or a single monitor_index >= 0). Protected windows (e.g. Muta Settings) are automatically redacted."""
    try:
        png_bytes, protected_rects = _bridge.capture_screen(monitor_index=monitor_index)
        b64, mime = _redact_protected_rects_png(png_bytes, protected_rects, output_format=format)
        _bridge.log_gui_audit("capture_screen", 0, "allow", {"monitor_index": monitor_index, "redacted_rects": len(protected_rects)})
        return ImageContent(type="image", data=b64, mime_type=mime)
    except MutaBridgeError as exc:
        return _err(exc)


@mcp.tool()
def desktop_window_manage(
    action: Literal[
        "move",
        "resize",
        "minimize",
        "unminimize",
        "maximize",
        "unmaximize",
        "raise",
        "close",
        "move_workspace",
        "switch_workspace",
    ],
    window_id: int = 0,
    x: int | None = None,
    y: int | None = None,
    width: int | None = None,
    height: int | None = None,
    workspace_index: int | None = None,
) -> str:
    """[Boost Mode only] Manage window geometry, visibility, or workspaces (blocks protected windows)."""
    try:
        params = {
            k: v
            for k, v in (
                ("x", x),
                ("y", y),
                ("width", width),
                ("height", height),
                ("workspace_index", workspace_index),
            )
            if v is not None
        }
        ok = _bridge.manage_window(window_id, action, params)
        _bridge.log_gui_audit(f"window_manage.{action}", window_id, "allow", params)
        return _ok({"ok": ok, "window_id": window_id, "action": action})
    except MutaBridgeError as exc:
        return _err(exc)


@mcp.tool()
def desktop_global_shortcut(keys: list[str]) -> str:
    """[Boost Mode only] Trigger a desktop/WM global shortcut (e.g. ['Super'], ['Alt', 'Tab'], ['Super', 'Page_Down']), respecting gui.sensitive_shortcuts."""
    try:
        if not keys:
            raise MutaBridgeError("ERR_INVALID_ARGUMENT", "keys must be a non-empty list")
        shortcut_str = _format_shortcut_keys(keys)
        decision, reason = _bridge.evaluate_permission("gui.shortcut", {"shortcut": shortcut_str})
        if decision == "deny":
            _bridge.log_gui_audit("global_shortcut", 0, "deny", {"shortcut": shortcut_str, "reason": reason})
            raise MutaBridgeError("ERR_PERMISSION_DENIED", reason)
        if decision == "ask":
            if not _bridge.compositor_available():
                _bridge.log_gui_audit("global_shortcut", 0, "ask", {"shortcut": shortcut_str, "reason": reason})
                raise MutaBridgeError("ERR_APPROVAL_REQUIRED", reason)
            appr = _bridge.request_approval(
                "gui.shortcut",
                f"Allow global shortcut {shortcut_str}?",
                {"shortcut": shortcut_str},
            )
            if not appr.get("approved"):
                _bridge.log_gui_audit("global_shortcut", 0, "deny", {"shortcut": shortcut_str, "reason": "User denied"})
                raise MutaBridgeError("ERR_PERMISSION_DENIED", f"User denied shortcut {shortcut_str}")
        ok = _bridge.trigger_global_shortcut(keys)
        _bridge.log_gui_audit("global_shortcut", 0, "allow", {"shortcut": shortcut_str, "keys": keys})
        return _ok({"ok": ok, "keys": keys})
    except MutaBridgeError as exc:
        return _err(exc)


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] in ("-V", "--version"):
        print(f"muta-mcp {__version__}")
        return
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
