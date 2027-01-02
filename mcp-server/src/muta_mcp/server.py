"""Layer 4 MCP server (`muta-mcp`) exposing GUI observation/control, console, and policy tools."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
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
from .text_edit import apply_window_text_edits, slice_and_number_text, verify_pasted_text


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
        "1. GUI-FIRST PRINCIPLE: Start with `desktop_list_windows` (and `desktop_get_status` when checking Boost Mode, "
        "policy, or allowed dirs). When the user has shared GUI windows (especially editors like VS Code, document apps, "
        "or browsers), perform observation and editing DIRECTLY on those GUI windows rather than modifying files behind "
        "the scenes via `console_exec` — this keeps actions visible, preserves Ctrl+Z undo history, unsaved buffers, and "
        "LSP state, and respects shared-window boundaries. "
        "2. READING GUI TEXT WITHOUT OCR: Use `desktop_read_window_text(window_id, line_numbers=True, start_line=..., end_line=...)` "
        "for non-destructive AT-SPI2 full-text reading (works on readable OWNER_USER windows too). For virtualized editors "
        "like VS Code / Electron on OWNER_AI/OWNER_SHARED windows, use "
        "`desktop_clipboard(action='copy_from_window', window_id=..., select_all=True, line_numbers=True, ...)` to read "
        "the document verbatim without OCR. "
        "3. EDITING GUI TEXT (3 PATTERNS): "
        "(a) Exact logical edits (`old_text`/`new_text`, `start_line`/`end_line`, `insert_at_line`, or `full_text`): use "
        "`desktop_edit_window_text` (100% GUI, strict match validation, single Ctrl+Z undo, automatic paste verification, "
        "`save=False` by default so the user can review before saving). "
        "(b) Current cursor / user selection: call `desktop_clipboard(action='copy_from_window', window_id=..., select_all=False)` "
        "to read only the selection, then `desktop_type_text` to insert/replace in-place without Ctrl+A. "
        "(c) Visual coordinate click + cursor keys (Home/End/Ctrl+End/arrows) + typing/paste: combine in one `desktop_batch_actions` call (up to 50 steps). "
        "Prefer AT-SPI2 (`desktop_get_a11y_tree`, `desktop_click_ref`) before coordinate clicks; use `desktop_capture_window(overlay_som=True)` when needed. "
        "4. WHEN TO USE `console_exec`: Use `console_exec` for builds/compiles, searches, explicit command requests, or "
        "bulk file sorting/renaming/moving when a sandboxed Nautilus/Terminal window reports `sandbox_dir` with `console_mounted: true`. "
        "Only if a task genuinely cannot be completed via the shared GUI and requires direct file access, referencing an unmounted "
        "directory under `$HOME` (always quote paths with spaces) or a network command (when `console.network='ask'`) triggers user approval. "
        "5. WINDOW OVERLAYS: When window overlays are enabled (check `desktop_get_status` or `desktop_window_overlay(window_id=0, action='list')`), "
        "use `desktop_window_overlay` to draw transparent click-through text callouts, images (PNG/JPEG/WebP or inline SVG), "
        "highlight boxes (`rect`), circles, arrows, or lines directly onto readable/AI/Shared windows to visually guide or communicate with the user. "
        "6. USER COORDINATION & PROGRESS: Use `desktop_ask_user` whenever you need clarification, a choice, or a manual user action "
        "(such as login, 2FA, CAPTCHA, or manual UI selection) and continue cleanly using their response. Use `chat_report_progress` "
        "during multi-step tasks to narrate concise progress updates in the user's language. "
        "7. When Boost mode is enabled by the user (check `desktop_get_status` or `desktop://boost`), full-desktop tools "
        "`desktop_launch_app`, `desktop_capture_screen`, `desktop_window_manage`, and `desktop_global_shortcut` become available. "
        "All window coordinates are window-relative with (0, 0) at the target window's top-left corner."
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


def _report_mcp_tool(summary: str) -> None:
    """Best-effort live progress telemetry to muta-daemon so the chat activity log shows concrete MCP actions."""
    text = str(summary or "").strip()
    if not text:
        return
    try:
        tid = (os.environ.get("MUTA_THREAD_ID") or "").strip()
        _bridge.report_progress(tid, text, "tool")
    except Exception:
        pass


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


def _enforce_window_read(window_id: int, *, action_label: str, app_id: str | None = None) -> bool:
    """Evaluate `window.read` policy before window observation tools (SEC-02/SEC-13/SEC-14).

    Returns True when live Compositor is active, False in explicit headless test mode.
    """
    comp_avail = _bridge.require_compositor_or_headless()
    win_meta = _bridge.get_window_by_id(window_id) if comp_avail else None
    if comp_avail and win_meta is None:
        _bridge.log_gui_audit(action_label, window_id, "deny", {"reason": "window_not_readable"})
        raise MutaBridgeError("ERR_PERMISSION_DENIED", f"Window {window_id} is not readable by AI")
    # SEC-13: Never allow caller-supplied app_id to override live compositor metadata
    eff_app = (
        str(win_meta.get("app_id") or "")
        if comp_avail and win_meta is not None
        else (app_id or "")
    )
    eff_owner = str(win_meta.get("owner") or "OWNER_USER") if (comp_avail and win_meta) else "OWNER_AI"
    eff_readable = bool(win_meta.get("readable", False)) if (comp_avail and win_meta) else True
    decision, reason = _bridge.evaluate_permission(
        "window.read",
        {"window_id": int(window_id), "app_id": eff_app, "owner": eff_owner, "readable": eff_readable},
    )
    if decision == "deny":
        _bridge.log_gui_audit(action_label, window_id, "deny", {"app_id": eff_app, "reason": reason})
        raise MutaBridgeError("ERR_PERMISSION_DENIED", reason)
    if decision == "ask":
        if not comp_avail:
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
    return comp_avail


def _enforce_gui_input(
    window_id: int,
    *,
    action_label: str,
    keys: list[int | str] | None = None,
) -> None:
    """Evaluate `gui.input` policy (including sensitive shortcuts) before GUI input tools (SEC-02/SEC-14)."""
    comp_avail = _bridge.require_compositor_or_headless()
    win_meta = _bridge.get_window_by_id(window_id) if comp_avail else None
    eff_app = str(win_meta.get("app_id") or "") if win_meta else ""
    eff_owner = (
        str(win_meta.get("owner") or "OWNER_USER")
        if comp_avail and win_meta
        else ("OWNER_USER" if comp_avail else "OWNER_AI")
    )
    eff_paused = bool(win_meta.get("paused", False)) if win_meta else False
    ctx: dict[str, Any] = {
        "window_id": int(window_id),
        "app_id": eff_app,
        "owner": eff_owner,
        "paused": eff_paused,
    }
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
def desktop_get_status() -> str:
    """Return current Muta desktop status: Boost Mode state, policy profile summary, allowed/mounted console directories, active sandboxes, and console PTY sessions."""
    try:
        _report_mcp_tool("デスクトップ状態・権限を確認")
        boost = _bridge.get_boost_state()
        pol = _bridge.get_policy()
        dirs = _bridge.get_allowed_dirs()
        sandboxes = _bridge.list_sandboxes()
        sessions = _bridge.console_list_sessions()
        overlay_decision, _ = _bridge.evaluate_permission(
            "gui.overlay", {"app_id": "", "owner": "OWNER_AI", "readable": True}
        )
        return _ok({
            "boost": boost,
            "policy": {
                "profile": pol.get("profile"),
                "ai_read_scope": (pol.get("windows") or {}).get("ai_read_scope"),
                "ai_overlay_default": bool((pol.get("windows") or {}).get("ai_overlay_default", True)),
                "window_overlay_allowed": overlay_decision == "allow",
                "console_network": (pol.get("console") or {}).get("network"),
                "console_default_command": (pol.get("console") or {}).get("default_command"),
                "gui_default_input": (pol.get("gui") or {}).get("default_input"),
            },
            "allowed_dirs": dirs,
            "active_sandboxes": sandboxes,
            "console_sessions": sessions,
        })
    except MutaBridgeError as exc:
        return _err(exc)


@mcp.tool()
def desktop_list_windows() -> str:
    """List all desktop windows currently visible to the AI (id, pid, title, app_id, owner, readable, paused, geometry, plus sandbox_dir/sandbox_mode/console_mounted when running in a Muta sandbox)."""
    try:
        _report_mcp_tool("ウィンドウ一覧を確認")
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
        comp_avail = _enforce_window_read(window_id, action_label="get_a11y_tree", app_id=app_id)
        _report_mcp_tool(f"UI要素ツリー{'の差分' if diff_from else ''}を取得 (win #{window_id})")
        hint = (
            None
            if comp_avail
            else {k: v for k, v in (("title", title), ("app_id", app_id), ("pid", pid)) if v is not None}
        )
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
def desktop_read_window_text(
    window_id: int,
    snapshot_id: str | None = None,
    ref: str | None = None,
    max_chars: int = 32000,
    line_numbers: bool = False,
    start_line: int | None = None,
    end_line: int | None = None,
    title: str | None = None,
    app_id: str | None = None,
    pid: int | None = None,
) -> str:
    """Non-destructively read full accessible text from `window_id` (or a specific snapshot `ref`) via AT-SPI2 without OCR or 120-char truncation.

    Password fields are strictly excluded. Works on OWNER_AI, OWNER_SHARED, and readable OWNER_USER windows.
    Optionally pass `line_numbers=True` and/or 1-indexed `start_line` / `end_line` to inspect specific line ranges.
    For virtualized editors like VS Code / Electron where AT-SPI2 returns little text, use
    `desktop_clipboard(action="copy_from_window", window_id=..., select_all=True)` on an OWNER_AI/OWNER_SHARED window.
    """
    try:
        comp_avail = _enforce_window_read(window_id, action_label="read_a11y_text", app_id=app_id)
        extra_rd = (
            f" 要素 {ref}"
            if ref
            else (f" 行 {start_line}〜{end_line or ''}" if start_line is not None else "")
        )
        _report_mcp_tool(f"ウィンドウのテキストを読み取り{extra_rd} (win #{window_id})")
        hint = (
            None
            if comp_avail
            else {k: v for k, v in (("title", title), ("app_id", app_id), ("pid", pid)) if v is not None}
        )
        data = _bridge.read_a11y_text(
            window_id,
            snapshot_id=snapshot_id,
            ref_id=ref,
            max_chars=max_chars,
            meta_hint=hint or None,
        )
        if line_numbers or start_line is not None or end_line is not None:
            sliced = slice_and_number_text(
                str(data.get("text") or ""),
                line_numbers=bool(line_numbers),
                start_line=start_line,
                end_line=end_line,
            )
            data = {
                **data,
                "text": sliced["text"],
                "char_count": len(sliced["text"]),
                "total_lines": sliced["total_lines"],
                "start_line": sliced["start_line"],
                "end_line": sliced["end_line"],
                "line_numbers": sliced["line_numbers"],
            }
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
        _report_mcp_tool(f"画面を撮影して確認{' (SoM付)' if overlay_som else ''} (win #{window_id})")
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
        _report_mcp_tool(f"画面の一部を拡大確認 {width}×{height} (win #{window_id})")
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
        act_lbl = "クリック" if action == "click" else f"操作 '{action}'"
        _report_mcp_tool(f"UI要素 {ref} を{act_lbl} (win #{window_id})")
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
        # Use atomic seat1 pointer click at the center of ref's bounds (for button != 1 or AT-SPI2 fallback)
        x, y, w, h = _bridge.get_a11y_ref_bounds(window_id, snapshot_id, ref)
        if w > 0 and h > 0:
            cx = x + w / 2.0
            cy = y + h / 2.0
            _bridge.inject_pointer_click(window_id, cx, cy, button=button, count=1)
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
    """Atomically inject a seat1 pointer action using window-relative coordinates.

    - `button`: 1=left, 2=middle, 3=right
    - `click` / `double_click`: executed atomically in the compositor at `(x, y)` (zero move/press gap)
    - `drag`: smoothly interpolated from `(x, y)` to `(to_x, to_y)` in the compositor
    - `scroll`: `dx` / `dy` are wheel notches (+dy=down, -dy=up, +dx=right, -dx=left; 1 = 1 wheel notch, clamped to ±20)
    """
    try:
        _enforce_gui_input(window_id, action_label=f"pointer.{action}")
        act_map = {
            "click": "クリック",
            "double_click": "ダブルクリック",
            "drag": "ドラッグ操作",
            "scroll": "スクロール",
            "move": "ポインタ移動",
        }
        _report_mcp_tool(f"マウス{act_map.get(action, action)} ({int(x)}, {int(y)}) (win #{window_id})")
        if action == "move":
            _bridge.inject_pointer_move(window_id, x, y)
        elif action == "click":
            _bridge.inject_pointer_click(window_id, x, y, button=button, count=1)
        elif action == "double_click":
            _bridge.inject_pointer_click(window_id, x, y, button=button, count=2)
        elif action == "drag":
            if to_x is None or to_y is None:
                raise MutaBridgeError("ERR_INVALID_ARGUMENT", "drag requires to_x and to_y")
            _bridge.inject_pointer_drag(window_id, x, y, to_x, to_y, button=button)
        elif action == "scroll":
            _bridge.inject_pointer_scroll_at(window_id, x, y, dx=dx, dy=dy)
        _bridge.log_gui_audit(f"pointer.{action}", window_id, "allow", {"x": x, "y": y, "button": button})
        return _ok({"ok": True, "action": action, "window_id": window_id})
    except MutaBridgeError as exc:
        return _err(exc)


@mcp.tool()
def desktop_type_text(
    window_id: int,
    text: str,
    ref: str | None = None,
    snapshot_id: str | None = None,
) -> str:
    """Inject committed UTF-8 text into an OWNER_AI or OWNER_SHARED window.

    Multi-line text (containing `\\n`) and long blocks (>=40 chars, such as code or LaTeX) are
    pasted verbatim in a single atomic operation (saving & restoring the human clipboard) so
    newlines, braces, and Japanese characters are preserved without editor auto-indent corruption.
    If both `snapshot_id` and `ref` are provided, focuses/clicks that AT-SPI2 node first.
    """
    try:
        _enforce_gui_input(window_id, action_label="type_text")
        one_line = " ".join(str(text or "").split())
        if len(one_line) > 40 or "\n" in str(text or ""):
            _report_mcp_tool(f"テキストを入力（{len(text)}文字） (win #{window_id})")
        else:
            _report_mcp_tool(f'テキストを入力: "{one_line}" (win #{window_id})')
        if snapshot_id and ref:
            focused = _bridge.invoke_a11y_action(window_id, snapshot_id, ref, "click")
            if not focused:
                bx, by, bw, bh = _bridge.get_a11y_ref_bounds(window_id, snapshot_id, ref)
                if bw > 0 and bh > 0:
                    _bridge.inject_pointer_click(window_id, bx + bw / 2.0, by + bh / 2.0, button=1, count=1)
            time.sleep(0.03)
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
        _report_mcp_tool(f"キー入力: {'+'.join(str(k) for k in keys)} (win #{window_id})")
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
    """Execute up to 50 GUI actions sequentially on `window_id` in a single tool call to avoid LLM roundtrips.

    Each item in `actions` is a dict with `type`:
    - `click`: {type, x, y, button=1}
    - `double_click`: {type, x, y, button=1}
    - `move`: {type, x, y}
    - `drag`: {type, x, y, to_x, to_y, button=1}
    - `scroll`: {type, x, y, dx=0.0, dy=0.0} (wheel notches: +dy=down, -dy=up, +dx=right, -dx=left)
    - `type`: {type, text}
    - `key`: {type, keys: list[int|str]}
    - `click_ref`: {type, snapshot_id, ref, button=1, action='click'}
    - `sleep_ms`: {type, ms: int (0..2000)}
    """
    try:
        if not isinstance(actions, list) or len(actions) > 50:
            raise MutaBridgeError("ERR_INVALID_ARGUMENT", "actions must be a list of at most 50 steps")

        _enforce_gui_input(window_id, action_label="batch_actions")
        _bmap = {
            "click": "クリック",
            "double_click": "Wクリック",
            "click_ref": "要素クリック",
            "type": "入力",
            "type_text": "入力",
            "key": "キー",
            "scroll": "スクロール",
            "drag": "ドラッグ",
            "move": "移動",
            "sleep_ms": "待機",
        }
        _bflow = "→".join(
            _bmap.get(str(s.get("type") or "").lower(), str(s.get("type") or ""))
            for s in actions[:4]
            if isinstance(s, dict)
        ) + ("…" if len(actions) > 4 else "")
        _report_mcp_tool(f"連続GUI操作（計{len(actions)}手: {_bflow}） (win #{window_id})")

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
                _bridge.inject_pointer_click(window_id, float(step["x"]), float(step["y"]), button=btn, count=1)
                results.append({"index": idx, "type": kind, "button": btn})
            elif kind == "double_click":
                btn = int(step.get("button", 1))
                _bridge.inject_pointer_click(window_id, float(step["x"]), float(step["y"]), button=btn, count=2)
                results.append({"index": idx, "type": kind, "button": btn})
            elif kind == "drag":
                btn = int(step.get("button", 1))
                _bridge.inject_pointer_drag(
                    window_id,
                    float(step["x"]),
                    float(step["y"]),
                    float(step["to_x"]),
                    float(step["to_y"]),
                    button=btn,
                )
                results.append({"index": idx, "type": kind, "button": btn})
            elif kind == "scroll":
                _bridge.inject_pointer_scroll_at(
                    window_id,
                    float(step["x"]),
                    float(step["y"]),
                    dx=float(step.get("dx", step.get("scroll_dx", 0.0))),
                    dy=float(step.get("dy", step.get("scroll_dy", 0.0))),
                )
                results.append({"index": idx, "type": kind})
            elif kind in ("type", "type_text"):
                txt = str(step.get("text", ""))
                _bridge.commit_text(window_id, txt)
                next_step = actions[idx + 1] if idx + 1 < len(actions) else None
                if isinstance(next_step, dict) and str(next_step.get("type") or "").strip().lower() == "key":
                    time.sleep(0.04)
                results.append({"index": idx, "type": "type", "length": len(txt)})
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
                        _bridge.inject_pointer_click(window_id, bx + bw / 2.0, by + bh / 2.0, button=btn, count=1)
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
    action: Literal["get", "set", "copy_from_window"],
    text: str | None = None,
    mime: str = "text/plain;charset=utf-8",
    window_id: int | None = None,
    select_all: bool = False,
    line_numbers: bool = False,
    start_line: int | None = None,
    end_line: int | None = None,
    scope: Literal["ai", "user"] = "ai",
) -> str:
    """Read/write the AI-isolated seat1 clipboard, access the user's seat0 clipboard with approval, or copy text from an OWNER_AI/OWNER_SHARED window.

    - `scope="ai"` (default) with `action="get"` / `"set"`: reads or writes ONLY the isolated seat1 clipboard buffer (zero contact with human seat0 clipboard).
    - `scope="user"` with `action="get"` / `"set"`: reads or writes the human user's seat0 clipboard after explicit user approval ('Allow Once' or 'Allow for This Chat').
    - `action="copy_from_window"`: atomically copies text from `window_id` via Wayland isolated seat1 selection capture (or approved fallback on X11 windows) without reading human clipboard contents. Optionally pass `line_numbers=True` and/or 1-indexed `start_line` / `end_line`.
    """
    try:
        norm_scope = str(scope or "ai").strip().lower()
        if norm_scope == "user" and action in ("get", "set"):
            if action == "get":
                _report_mcp_tool("ユーザークリップボードを読み取り（承認確認）")
                return _ok(_bridge.access_user_clipboard("read", ""))
            _report_mcp_tool(f"ユーザークリップボードへ書き込み（{len(text or '')}文字・承認確認）")
            return _ok(_bridge.access_user_clipboard("write", text or ""))

        perm_action = "gui.clipboard_write" if action == "set" else "gui.clipboard_read"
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

        if action == "copy_from_window":
            if window_id is None:
                raise MutaBridgeError("ERR_INVALID_ARGUMENT", "copy_from_window requires window_id")
            wid = int(window_id)
            _enforce_window_read(wid, action_label="copy_from_window")
            _enforce_gui_input(wid, action_label="copy_from_window")
            _report_mcp_tool(f"ウィンドウからテキスト取得（{'全文' if select_all else '選択範囲'}） (win #{wid})")
            copied = _bridge.copy_text_from_window(wid, select_all=bool(select_all))
            sliced = slice_and_number_text(
                copied,
                line_numbers=bool(line_numbers),
                start_line=start_line,
                end_line=end_line,
            )
            _bridge.log_gui_audit(
                "clipboard.copy_from_window",
                wid,
                "allow",
                {"select_all": bool(select_all), "chars": len(copied)},
            )
            res_obj: dict[str, Any] = {
                "window_id": wid,
                "select_all": bool(select_all),
                "text": sliced["text"],
                "char_count": len(sliced["text"]),
                "total_lines": sliced["total_lines"],
            }
            if line_numbers or start_line is not None or end_line is not None:
                res_obj["start_line"] = sliced["start_line"]
                res_obj["end_line"] = sliced["end_line"]
                res_obj["line_numbers"] = sliced["line_numbers"]
            return _ok(res_obj)

        _bridge.require_compositor_or_headless()
        if action == "get":
            _report_mcp_tool("AIクリップボードを読み取り")
            raw = _bridge.get_clipboard(mime)
            _bridge.log_gui_audit(perm_action, 0, "allow", {"mime": mime, "bytes": len(raw)})
            try:
                return _ok({"mime": mime, "text": raw.decode("utf-8")})
            except UnicodeDecodeError:
                return _ok({"mime": mime, "data_base64": base64.b64encode(raw).decode("ascii")})
        else:
            payload = (text or "").encode("utf-8")
            _report_mcp_tool(f"AIクリップボードへ書き込み（{len(text or '')}文字）")
            _bridge.set_clipboard(mime, payload)
            _bridge.log_gui_audit(perm_action, 0, "allow", {"mime": mime, "bytes": len(payload)})
            return _ok({"ok": True, "mime": mime, "bytes": len(payload)})
    except MutaBridgeError as exc:
        return _err(exc)


@mcp.tool()
def desktop_edit_window_text(
    window_id: int,
    edits: list[dict[str, Any]] | None = None,
    full_text: str | None = None,
    allow_empty: bool = False,
    verify: bool = True,
    save: bool = False,
) -> str:
    """Atomically patch or replace the active document inside an OWNER_AI/OWNER_SHARED GUI editor without touching disk.

    Copies the current document via SEC-05-safe GUI copy, strictly validates every edit before mutating anything,
    applies via a single Ctrl+A + atomic paste (preserving one Ctrl+Z undo step, unsaved buffers, and LSP),
    and re-copies to verify (`verify=True` by default). Leaves the file unsaved (`save=False`) by default so the
    user can review changes on screen; set `save=True` only when saving with Ctrl+S is explicitly desired.

    Provide EITHER `edits` (applied sequentially) OR `full_text`:
    - `{old_text, new_text, replace_all?: bool}`: exact match replacement (errors if not found or ambiguous)
    - `{start_line, end_line?, new_text}`: 1-indexed inclusive line range replacement
    - `{insert_at_line, text}`: insert line(s) before 1-indexed line (`total_lines + 1` appends at end)
    """
    try:
        for perm_action in ("gui.clipboard_read", "gui.clipboard_write"):
            decision, reason = _bridge.evaluate_permission(perm_action, {"mime": "text/plain;charset=utf-8"})
            if decision == "deny":
                _bridge.log_gui_audit(perm_action, window_id, "deny", {"reason": reason})
                raise MutaBridgeError("ERR_PERMISSION_DENIED", reason)
            if decision == "ask":
                if not _bridge.compositor_available():
                    _bridge.log_gui_audit(perm_action, window_id, "ask", {"reason": reason})
                    raise MutaBridgeError("ERR_APPROVAL_REQUIRED", reason)
                appr = _bridge.request_approval(
                    perm_action,
                    f"Allow AI {perm_action} for desktop_edit_window_text?",
                    {"window_id": window_id, "reason": reason},
                )
                if not appr.get("approved"):
                    _bridge.log_gui_audit(perm_action, window_id, "deny", {"reason": "User denied"})
                    raise MutaBridgeError("ERR_PERMISSION_DENIED", f"User denied {perm_action}")

        wid = int(window_id)
        _enforce_window_read(wid, action_label="edit_window_text")
        _enforce_gui_input(wid, action_label="edit_window_text")
        if save:
            _enforce_gui_input(wid, action_label="edit_window_text.save", keys=["Control_L", "s"])
        _ed_detail = (
            f"{len(edits)}箇所を編集"
            if isinstance(edits, list)
            else f"全文を置換（{len(full_text or '')}文字）"
        )
        _report_mcp_tool(f"テキストを編集（{_ed_detail}{'・保存' if save else ''}） (win #{wid})")

        original = _bridge.copy_text_from_window(wid, select_all=True)
        try:
            patch = apply_window_text_edits(
                original,
                edits=edits,
                full_text=full_text,
                allow_empty=bool(allow_empty),
            )
        except ValueError as exc:
            raise MutaBridgeError("ERR_INVALID_ARGUMENT", str(exc)) from exc

        verify_res: dict[str, Any] = {"verified": True}
        saved_flag = False
        if patch["changed"]:
            ctrl_kv = _resolve_keyval("Control_L")
            a_kv = _resolve_keyval("a")
            _bridge.inject_key_event(wid, ctrl_kv, True)
            _bridge.inject_key_event(wid, a_kv, True)
            _bridge.inject_key_event(wid, a_kv, False)
            _bridge.inject_key_event(wid, ctrl_kv, False)
            time.sleep(0.04)

            new_doc = str(patch["new_text"])
            if new_doc == "":
                bs_kv = _resolve_keyval("BackSpace")
                _bridge.inject_key_event(wid, bs_kv, True)
                _bridge.inject_key_event(wid, bs_kv, False)
            else:
                _bridge.commit_text(wid, new_doc)
            time.sleep(0.06)

            if verify:
                actual = _bridge.copy_text_from_window(wid, select_all=True)
                verify_res = verify_pasted_text(new_doc, actual, original)

        if save and (not verify or verify_res.get("verified", True)):
            ctrl_kv = _resolve_keyval("Control_L")
            s_kv = _resolve_keyval("s")
            _bridge.inject_key_event(wid, ctrl_kv, True)
            _bridge.inject_key_event(wid, s_kv, True)
            _bridge.inject_key_event(wid, s_kv, False)
            _bridge.inject_key_event(wid, ctrl_kv, False)
            saved_flag = True

        _bridge.log_gui_audit(
            "edit_window_text",
            wid,
            "allow",
            {
                "applied_edits": patch["applied_edits"],
                "changed": patch["changed"],
                "verified": verify_res.get("verified", True),
                "saved": saved_flag,
            },
        )
        return _ok({
            "ok": bool(verify_res.get("verified", True)) if verify else True,
            "window_id": wid,
            "changed": patch["changed"],
            "applied_edits": patch["applied_edits"],
            "lines_before": patch["lines_before"],
            "lines_after": patch["lines_after"],
            "added_lines": patch["added_lines"],
            "removed_lines": patch["removed_lines"],
            "diff_preview": patch["diff_preview"],
            "saved": saved_flag,
            **(verify_res if verify else {}),
        })
    except MutaBridgeError as exc:
        return _err(exc)


# ---------------------------------------------------------------------------
# MCP Tools — 3. Dedicated bwrap + PTY Console (§7.3.B.3)
# ---------------------------------------------------------------------------

@mcp.tool()
def console_exec(
    command: str,
    session_id: str | None = None,
    timeout_ms: int = 30000,
) -> str:
    """Execute a command in a persistent bwrap-isolated PTY console session."""
    try:
        eff_sid = (session_id or "").strip() or os.environ.get("MUTA_CONSOLE_SESSION_ID") or "default"
        cmd_first = str(command or "").strip().splitlines()[0] if str(command or "").strip() else ""
        _report_mcp_tool(f"コマンド実行: {cmd_first[:90]}" if cmd_first else "コマンドを実行")
        return _ok(_bridge.console_exec(eff_sid, command, timeout_ms))
    except MutaBridgeError as exc:
        return _err(exc)


@mcp.tool()
def console_interactive(
    session_id: str | None = None,
    input: str | None = None,
    since_seq: int = 0,
    read_only: bool = False,
) -> str:
    """Send raw interactive input to a PTY console and/or read buffered output since `since_seq`."""
    try:
        eff_sid = (session_id or "").strip() or os.environ.get("MUTA_CONSOLE_SESSION_ID") or "default"
        if input and not read_only:
            one = input.replace("\r", "").replace("\n", " ↵ ").strip()
            _report_mcp_tool(
                f"コンソールへ入力送信: {one[:60]}" if one and one != "↵" else "コンソールへ Enter を送信"
            )
            _bridge.console_send_input(eff_sid, input)
        else:
            _report_mcp_tool("コンソール出力を確認")
        return _ok(_bridge.console_read_buffer(eff_sid, since_seq))
    except MutaBridgeError as exc:
        return _err(exc)


# ---------------------------------------------------------------------------
# MCP Tools — 4. User Coordination, Window Overlays & Approval (§7.3.B.4)
# ---------------------------------------------------------------------------

@mcp.tool()
def desktop_window_overlay(
    window_id: int = 0,
    action: Literal["set", "add", "remove", "clear", "list"] = "set",
    items: list[dict[str, Any]] | None = None,
    item_ids: list[str] | None = None,
    ttl_ms: int | None = None,
) -> str:
    """Draw, update, list, or clear a transparent click-through visual overlay on a window to communicate with the user.

    Works on AI, Shared, and Read-enabled User windows (when window overlays are enabled in Settings or the
    active chat's Custom Instructions toggle; protected apps are always blocked). All coordinates are
    window-relative logical pixels with (0, 0) at the target window's top-left corner (matching
    `desktop_capture_window` and `desktop_pointer_action`). Overlays are completely click-through and do not
    appear in `desktop_capture_window`.

    Actions:
    - `set`: Replace all overlay items on `window_id` with `items` (empty list clears the window).
    - `add`: Add items to `window_id`, or update existing items in place when matching `id`.
    - `remove`: Remove specific items listed in `item_ids` from `window_id`.
    - `clear`: Clear all items on `window_id` (or all windows when `window_id=0`).
    - `list`: List active overlay items on `window_id` (or all windows when `window_id=0`).

    Item schemas (all accept optional `id`, `opacity` 0..1, `ttl_ms`, `z_index`):
    - `text`: `{type: "text", x, y, text, font_size?, bold?, italic?, monospace?, color?, bg_color?, border_color?, border_width?, padding?, border_radius?, max_width?, align?, anchor?, shadow?}`
    - `image`: `{type: "image", x, y, width?, height?, image_base64? | image_path? | svg?, fit?: "contain"|"cover"|"fill", border_radius?, bg_color?, border_color?, border_width?}`
    - `rect`: `{type: "rect", x, y, width, height, color?, fill_color?, stroke_width?, border_radius?, dashed?, label?, label_color?, label_bg_color?}`
    - `circle`: `{type: "circle", cx, cy, radius | rx, ry (or x, y, width, height), color?, fill_color?, stroke_width?, dashed?, label?, label_color?, label_bg_color?}`
    - `arrow`: `{type: "arrow", x1, y1, x2, y2, color?, stroke_width?, head_size?, dashed?, label?, label_color?, label_bg_color?}`
    - `line`: `{type: "line", x1, y1, x2, y2 (or points: [[x, y], ...]), color?, stroke_width?, dashed?}`
    """
    try:
        act = str(action or "set").strip().lower()
        wid = int(window_id)
        if act in ("set", "add", "upsert"):
            mode = "add" if act in ("add", "upsert") else "set"
            _report_mcp_tool(f"ウィンドウに注釈を表示（{len(items or [])}件） (win #{wid})")
            return _ok(
                _bridge.set_window_overlay(
                    wid,
                    mode,
                    list(items or []),
                    ttl_ms=ttl_ms,
                )
            )
        if act == "remove":
            clean_ids = [str(x) for x in (item_ids or []) if str(x)]
            if not clean_ids:
                raise MutaBridgeError("ERR_INVALID_ARGUMENT", "remove requires non-empty item_ids")
            _report_mcp_tool(f"ウィンドウの注釈を一部消去 (win #{wid})")
            return _ok(_bridge.clear_window_overlay(wid, clean_ids))
        if act == "clear":
            _report_mcp_tool(f"ウィンドウの注釈を消去 (win #{wid})" if wid > 0 else "全ウィンドウの注釈を消去")
            return _ok(_bridge.clear_window_overlay(wid, []))
        if act == "list":
            _report_mcp_tool(f"ウィンドウの注釈一覧を確認 (win #{wid})" if wid > 0 else "ウィンドウの注釈一覧を確認")
            return _ok(_bridge.list_window_overlays(wid))
        raise MutaBridgeError(
            "ERR_INVALID_ARGUMENT",
            f"Unknown desktop_window_overlay action {action!r} (expected set, add, remove, clear, or list)",
        )
    except MutaBridgeError as exc:
        return _err(exc)


@mcp.tool()
def desktop_request_approval(
    category: str,
    summary: str,
    detail: dict[str, Any] | None = None,
    timeout_ms: int = 60000,
) -> str:
    """Display an approval dialog in the Muta sidebar and block until the user responds."""
    try:
        _report_mcp_tool(f"ユーザー承認を待機: {' '.join(str(summary or '').split())[:70]}")
        return _ok(_bridge.request_approval(category, summary, detail, timeout_ms))
    except MutaBridgeError as exc:
        return _err(exc)


@mcp.tool()
async def desktop_ask_user(
    prompt: str,
    kind: Literal["question", "action"] = "question",
    choices: list[str] | None = None,
    allow_free_text: bool = True,
    window_id: int = 0,
    keep_readable: bool = False,
    action_label: str = "",
) -> str:
    """Ask the user a clarifying question (optional choices + free text) OR request a manual user action (e.g. login, 2FA, CAPTCHA) and wait until they respond or cancel.

    When `kind='action'` and `window_id` is currently `OWNER_AI` or `OWNER_SHARED` (including Boost Mode),
    Muta temporarily hands the window back to `OWNER_USER` under a hard privacy lock (non-readable and redacted
    from screen captures by default; set `keep_readable=True` only when visual observation is needed) and restores
    the previous ownership ONLY when the user clicks Done without manually changing window ownership.
    """
    try:
        tid = (os.environ.get("MUTA_THREAD_ID") or "").strip()
        payload = {
            "kind": kind,
            "prompt": prompt,
            "choices": list(choices or []),
            "allow_free_text": bool(allow_free_text),
            "window_id": int(window_id or 0),
            "keep_readable": bool(keep_readable),
            "action_label": str(action_label or ""),
        }
        res = await asyncio.to_thread(_bridge.ask_user, tid, payload)
        return _ok(res)
    except MutaBridgeError as exc:
        return _err(exc)


@mcp.tool()
def chat_report_progress(
    message: str,
    kind: Literal["plan", "step", "note", "verify"] = "note",
) -> str:
    """Report a concise human-readable progress update into the live Muta chat activity log."""
    try:
        tid = (os.environ.get("MUTA_THREAD_ID") or "").strip()
        ok = _bridge.report_progress(tid, message, kind)
        return _ok({"ok": ok})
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
        target = str(app_id or command or "").strip()
        _report_mcp_tool(f"アプリを起動: {target[:60]}" if target else "アプリを起動")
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
        _bridge.require_compositor_or_headless()
        _report_mcp_tool("デスクトップ全体を撮影して確認")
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
        _bridge.require_compositor_or_headless()
        _report_mcp_tool(f"ウィンドウ操作 ({action})" + (f" (win #{window_id})" if window_id > 0 else ""))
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
        comp_avail = _bridge.require_compositor_or_headless()
        shortcut_str = _format_shortcut_keys(keys)
        _report_mcp_tool(f"ショートカット実行: {shortcut_str}")
        decision, reason = _bridge.evaluate_permission("gui.shortcut", {"shortcut": shortcut_str})
        if decision == "deny":
            _bridge.log_gui_audit("global_shortcut", 0, "deny", {"shortcut": shortcut_str, "reason": reason})
            raise MutaBridgeError("ERR_PERMISSION_DENIED", reason)
        if decision == "ask":
            if not comp_avail:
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
