"""Gio.DBus bridge connecting Layer 4 MCP server to Layer 3 Daemon and Layer 2 Compositor."""

from __future__ import annotations

import json
import os
from typing import Any, Callable

from gi.repository import Gio, GLib

DAEMON_BUS = "org.muta.AiDesktop.Daemon"
DAEMON_PATH = "/org/muta/AiDesktop/Daemon"
DAEMON_IFACE = "org.muta.AiDesktop.Daemon"

COMPOSITOR_BUS = "org.muta.AiDesktop.Compositor"
COMPOSITOR_PATH = "/org/muta/AiDesktop/Compositor"
COMPOSITOR_IFACE = "org.muta.AiDesktop.Compositor"


class MutaBridgeError(RuntimeError):
    """Structured error carrying Muta protocol error codes."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _parse_dbus_error(exc: GLib.Error) -> MutaBridgeError:
    msg = exc.message or str(exc)
    prefix = "org.muta.AiDesktop.Error."
    if prefix in msg:
        after = msg.split(prefix, 1)[1]
        code = after.split(":", 1)[0].strip()
        detail = after.split(":", 1)[1].strip() if ":" in after else msg
        return MutaBridgeError(code, detail)
    return MutaBridgeError("ERR_BACKEND_UNAVAILABLE", msg)


class MutaDBusBridge:
    """Synchronous Gio.DBus client for Daemon and Compositor services."""

    def __init__(
        self,
        connection: Gio.DBusConnection | None = None,
        *,
        thread_token: str | None = None,
    ) -> None:
        self._conn = connection
        self._explicit_token = thread_token
        self._bound_token = ""

    def _effective_thread_token(self) -> str:
        if self._explicit_token is not None:
            return self._explicit_token.strip()
        return os.environ.get("MUTA_THREAD_TOKEN", "").strip()

    def _ensure_token_bound(self) -> str:
        tok = self._effective_thread_token()
        if not tok or tok == self._bound_token:
            return tok
        try:
            self._conn_sync().call_sync(
                DAEMON_BUS,
                DAEMON_PATH,
                DAEMON_IFACE,
                "BindConnectionToken",
                GLib.Variant("(s)", (tok,)),
                None,
                Gio.DBusCallFlags.NONE,
                3000,
                None,
            )
            self._bound_token = tok
        except GLib.Error as exc:
            err = _parse_dbus_error(exc)
            if "UnknownMethod" not in err.message:
                raise err from exc
        return tok

    def _conn_sync(self) -> Gio.DBusConnection:
        if self._conn is None:
            self._conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        return self._conn

    def _has_owner(self, bus_name: str) -> bool:
        try:
            res = self._conn_sync().call_sync(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus",
                "NameHasOwner",
                GLib.Variant("(s)", (bus_name,)),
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
        bus: str,
        path: str,
        iface: str,
        method: str,
        params: GLib.Variant | None = None,
        timeout_ms: int = 35000,
    ) -> tuple[Any, ...]:
        try:
            if bus == DAEMON_BUS and method != "BindConnectionToken":
                self._ensure_token_bound()
            res = self._conn_sync().call_sync(
                bus,
                path,
                iface,
                method,
                params,
                None,
                Gio.DBusCallFlags.NONE,
                timeout_ms,
                None,
            )
            return res.unpack() if res is not None else ()
        except GLib.Error as exc:
            raise _parse_dbus_error(exc) from exc

    # --- Daemon methods ---
    def get_policy(self) -> dict[str, Any]:
        (raw,) = self._call(DAEMON_BUS, DAEMON_PATH, DAEMON_IFACE, "GetPolicy")
        return json.loads(raw)

    def get_allowed_dirs(self) -> list[dict[str, str]]:
        (dirs,) = self._call(DAEMON_BUS, DAEMON_PATH, DAEMON_IFACE, "GetAllowedDirs")
        return [{"path": p, "mode": m} for p, m in dirs]

    def evaluate_permission(self, action: str, context: dict[str, Any]) -> tuple[str, str]:
        vctx = {k: _to_variant(v) for k, v in context.items()}
        tok = self._effective_thread_token()
        if tok and "thread_token" not in vctx:
            vctx["thread_token"] = GLib.Variant("s", tok)
        decision, reason = self._call(
            DAEMON_BUS,
            DAEMON_PATH,
            DAEMON_IFACE,
            "EvaluatePermission",
            GLib.Variant("(sa{sv})", (action, vctx)),
        )
        return str(decision), str(reason)

    def log_gui_audit(
        self,
        action: str,
        window_id: int,
        decision: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        try:
            self._call(
                DAEMON_BUS,
                DAEMON_PATH,
                DAEMON_IFACE,
                "LogGuiAudit",
                GLib.Variant(
                    "(stss)",
                    (action, int(window_id), decision, json.dumps(detail or {}, ensure_ascii=False)),
                ),
                timeout_ms=3000,
            )
        except Exception:
            pass

    def get_window_by_id(self, window_id: int) -> dict[str, Any] | None:
        if not self.compositor_available():
            return None
        try:
            (wins,) = self._call(COMPOSITOR_BUS, COMPOSITOR_PATH, COMPOSITOR_IFACE, "ListWindows", timeout_ms=5000)
            for w in wins:
                if int(w.get("id", -1)) == int(window_id):
                    return dict(w)
        except Exception:
            pass
        return None

    def get_a11y_snapshot(
        self,
        window_id: int,
        *,
        diff_from: str | None = None,
        max_depth: int = 12,
        max_nodes: int = 250,
        meta_hint: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        opts: dict[str, GLib.Variant] = {
            "max_depth": GLib.Variant("u", max_depth),
            "max_nodes": GLib.Variant("u", max_nodes),
        }
        if diff_from:
            opts["diff_from"] = GLib.Variant("s", diff_from)
        if meta_hint:
            for k in ("pid", "title", "app_id"):
                if k in meta_hint and meta_hint[k] is not None:
                    opts[k] = _to_variant(meta_hint[k])

        snap_id, tree_json, truncated = self._call(
            DAEMON_BUS,
            DAEMON_PATH,
            DAEMON_IFACE,
            "GetA11ySnapshot",
            GLib.Variant("(ta{sv})", (window_id, opts)),
        )
        data = json.loads(tree_json)
        data.setdefault("snapshot_id", snap_id)
        data.setdefault("truncated", truncated)
        return data

    def read_a11y_text(
        self,
        window_id: int,
        *,
        snapshot_id: str | None = None,
        ref_id: str | None = None,
        max_chars: int = 32000,
        meta_hint: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        opts: dict[str, GLib.Variant] = {
            "max_chars": GLib.Variant("u", max(1, min(int(max_chars), 200_000))),
        }
        if snapshot_id:
            opts["snapshot_id"] = GLib.Variant("s", snapshot_id)
        if ref_id:
            opts["ref_id"] = GLib.Variant("s", ref_id)
        if meta_hint:
            for k in ("pid", "title", "app_id"):
                if k in meta_hint and meta_hint[k] is not None:
                    opts[k] = _to_variant(meta_hint[k])

        (raw,) = self._call(
            DAEMON_BUS,
            DAEMON_PATH,
            DAEMON_IFACE,
            "ReadA11yText",
            GLib.Variant("(ta{sv})", (window_id, opts)),
            timeout_ms=15000,
        )
        return json.loads(raw)

    def invoke_a11y_action(
        self, window_id: int, snapshot_id: str, ref_id: str, action: str, value: str = ""
    ) -> bool:
        (handled,) = self._call(
            DAEMON_BUS,
            DAEMON_PATH,
            DAEMON_IFACE,
            "InvokeA11yAction",
            GLib.Variant("(tssss)", (window_id, snapshot_id, ref_id, action, value)),
        )
        return bool(handled)

    def get_a11y_ref_bounds(
        self, window_id: int, snapshot_id: str, ref_id: str
    ) -> list[int]:
        x, y, w, h = self._call(
            DAEMON_BUS,
            DAEMON_PATH,
            DAEMON_IFACE,
            "GetA11yRefBounds",
            GLib.Variant("(tss)", (window_id, snapshot_id, ref_id)),
        )
        return [int(x), int(y), int(w), int(h)]

    def list_a11y_windows(self) -> list[dict[str, Any]]:
        (raw,) = self._call(DAEMON_BUS, DAEMON_PATH, DAEMON_IFACE, "ListA11yWindows")
        return json.loads(raw)

    def capture_window_png(
        self,
        window_id: int,
        *,
        overlay_som: bool = False,
        crop: dict[str, int] | None = None,
        image_format: str | None = None,
    ) -> dict[str, Any]:
        vcrop: dict[str, GLib.Variant] = {k: GLib.Variant("i", int(v)) for k, v in (crop or {}).items()}
        if image_format:
            vcrop["format"] = GLib.Variant("s", str(image_format))
        (raw,) = self._call(
            DAEMON_BUS,
            DAEMON_PATH,
            DAEMON_IFACE,
            "CaptureWindowPng",
            GLib.Variant("(tba{sv})", (window_id, overlay_som, vcrop)),
        )
        return json.loads(raw)

    def set_window_overlay(
        self,
        window_id: int,
        mode: str,
        items: list[dict[str, Any]],
        *,
        ttl_ms: int | None = None,
    ) -> dict[str, Any]:
        (raw,) = self._call(
            DAEMON_BUS,
            DAEMON_PATH,
            DAEMON_IFACE,
            "SetWindowOverlay",
            GLib.Variant(
                "(tssi)",
                (
                    int(window_id),
                    str(mode),
                    json.dumps(items, ensure_ascii=False),
                    int(ttl_ms) if ttl_ms is not None else 0,
                ),
            ),
            timeout_ms=15000,
        )
        return json.loads(raw)

    def clear_window_overlay(
        self,
        window_id: int,
        item_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        (raw,) = self._call(
            DAEMON_BUS,
            DAEMON_PATH,
            DAEMON_IFACE,
            "ClearWindowOverlay",
            GLib.Variant("(tas)", (int(window_id), [str(x) for x in (item_ids or [])])),
            timeout_ms=5000,
        )
        return json.loads(raw)

    def list_window_overlays(self, window_id: int = 0) -> dict[str, Any]:
        (raw,) = self._call(
            DAEMON_BUS,
            DAEMON_PATH,
            DAEMON_IFACE,
            "ListWindowOverlays",
            GLib.Variant("(t)", (int(window_id),)),
            timeout_ms=5000,
        )
        return json.loads(raw)

    def list_sandboxes(self) -> list[dict[str, Any]]:
        try:
            (raw,) = self._call(DAEMON_BUS, DAEMON_PATH, DAEMON_IFACE, "ListSandboxes", timeout_ms=5000)
            return json.loads(raw)
        except MutaBridgeError:
            return []

    def match_window_pid(self, pid: int, ai_window_pids: list[int] | None = None) -> dict[str, Any]:
        try:
            (raw,) = self._call(
                DAEMON_BUS,
                DAEMON_PATH,
                DAEMON_IFACE,
                "MatchWindowPid",
                GLib.Variant("(iai)", (int(pid), [int(p) for p in (ai_window_pids or [])])),
                timeout_ms=5000,
            )
            return json.loads(raw)
        except MutaBridgeError:
            return {"matched": False, "source": "none"}

    def console_exec(self, session_id: str, command: str, timeout_ms: int = 30000) -> dict[str, Any]:
        # Allow headroom for inline 60s path/command/network approval prompts + retry
        dbus_timeout = min(max(int(timeout_ms) + 70000, 95000), GLib.MAXINT)
        exit_code, stdout, stderr, cwd, timed_out = self._call(
            DAEMON_BUS,
            DAEMON_PATH,
            DAEMON_IFACE,
            "ConsoleExec",
            GLib.Variant("(ssu)", (session_id, command, timeout_ms)),
            timeout_ms=dbus_timeout,
        )
        return {
            "exit_code": int(exit_code),
            "stdout": str(stdout),
            "stderr": str(stderr),
            "cwd": str(cwd),
            "timed_out": bool(timed_out),
        }

    def console_send_input(self, session_id: str, data: str) -> None:
        self._call(
            DAEMON_BUS,
            DAEMON_PATH,
            DAEMON_IFACE,
            "ConsoleSendInput",
            GLib.Variant("(ss)", (session_id, data)),
        )

    def console_read_buffer(self, session_id: str, since_seq: int = 0) -> dict[str, Any]:
        next_seq, text = self._call(
            DAEMON_BUS,
            DAEMON_PATH,
            DAEMON_IFACE,
            "ConsoleReadBuffer",
            GLib.Variant("(su)", (session_id, since_seq)),
        )
        return {"next_seq": int(next_seq), "text": str(text)}

    def console_list_sessions(self) -> list[dict[str, Any]]:
        (raw,) = self._call(DAEMON_BUS, DAEMON_PATH, DAEMON_IFACE, "ConsoleListSessions")
        return json.loads(raw)

    def request_approval(
        self, category: str, summary: str, detail: dict[str, Any] | None = None, timeout_ms: int = 60000
    ) -> dict[str, Any]:
        vdetail = {k: _to_variant(v) for k, v in (detail or {}).items()}
        eff_ms = int(timeout_ms) if int(timeout_ms) > 0 else 60000
        dbus_timeout = min(eff_ms + 5000, GLib.MAXINT)
        approved, opts_json = self._call(
            DAEMON_BUS,
            DAEMON_PATH,
            DAEMON_IFACE,
            "RequestApproval",
            GLib.Variant("(ssa{sv}u)", (category, summary, vdetail, eff_ms)),
            timeout_ms=dbus_timeout,
        )
        return {"approved": bool(approved), "options": json.loads(opts_json or "{}")}

    def ask_user(self, thread_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Request user clarification or manual action and wait indefinitely over D-Bus."""
        tid = (thread_id or os.environ.get("MUTA_THREAD_ID") or "").strip()
        body = dict(payload)
        tok = self._effective_thread_token()
        if tok:
            body["_thread_token"] = tok
        (raw,) = self._call(
            DAEMON_BUS,
            DAEMON_PATH,
            DAEMON_IFACE,
            "AskUser",
            GLib.Variant("(ss)", (tid, json.dumps(body, ensure_ascii=False))),
            timeout_ms=GLib.MAXINT,
        )
        return json.loads(raw or "{}")

    def access_user_clipboard(self, action: str, text: str = "") -> dict[str, Any]:
        tok = self._effective_thread_token()
        (raw,) = self._call(
            DAEMON_BUS,
            DAEMON_PATH,
            DAEMON_IFACE,
            "AccessUserClipboard",
            GLib.Variant("(sss)", (str(action), str(text), tok)),
            timeout_ms=65000,
        )
        return json.loads(raw or "{}")

    def window_host_clipboard_action(
        self,
        window_id: int,
        action: str,
        *,
        text: str = "",
        select_all: bool = False,
    ) -> dict[str, Any]:
        tok = self._effective_thread_token()
        (raw,) = self._call(
            DAEMON_BUS,
            DAEMON_PATH,
            DAEMON_IFACE,
            "WindowHostClipboardAction",
            GLib.Variant("(tssbs)", (int(window_id), str(action), str(text), bool(select_all), tok)),
            timeout_ms=65000,
        )
        return json.loads(raw or "{}")

    def report_progress(self, thread_id: str, message: str, kind: str = "note") -> bool:
        tid = (thread_id or os.environ.get("MUTA_THREAD_ID") or "").strip()
        (ok,) = self._call(
            DAEMON_BUS,
            DAEMON_PATH,
            DAEMON_IFACE,
            "ReportAgentProgress",
            GLib.Variant("(sss)", (tid, str(message or ""), str(kind or "note"))),
            timeout_ms=1500,
        )
        return bool(ok)

    def get_boost_state(self) -> dict[str, Any]:
        active, paused, sandbox_mode = self._call(
            DAEMON_BUS,
            DAEMON_PATH,
            DAEMON_IFACE,
            "GetBoostState",
            timeout_ms=5000,
        )
        return {
            "active": bool(active),
            "paused": bool(paused),
            "sandbox_mode": str(sandbox_mode),
        }

    def get_session_state(self) -> tuple[bool, bool]:
        try:
            locked, headless_ok = self._call(
                DAEMON_BUS,
                DAEMON_PATH,
                DAEMON_IFACE,
                "GetSessionState",
                timeout_ms=2000,
            )
            return bool(locked), bool(headless_ok)
        except MutaBridgeError as exc:
            if "UnknownMethod" in str(exc):
                return False, False
            raise

    def require_compositor_or_headless(self) -> bool:
        """Return True when live Compositor is ready, False in explicit headless test mode, else fail-close (SEC-14)."""
        locked, headless_ok = self.get_session_state()
        if locked:
            raise MutaBridgeError(
                "ERR_PAUSED_BY_USER",
                "ERR_PAUSED_BY_USER: Desktop session is locked",
            )
        if self.compositor_available():
            return True
        if headless_ok:
            return False
        raise MutaBridgeError(
            "ERR_BACKEND_UNAVAILABLE",
            "ERR_BACKEND_UNAVAILABLE: Desktop session is locked or compositor is unavailable",
        )

    def launch_app(
        self,
        app_id: str = "",
        command: str = "",
        working_dir: str = "",
        wayland_display: str = "",
    ) -> dict[str, Any]:
        wl = wayland_display or os.environ.get("WAYLAND_DISPLAY", "")
        (raw,) = self._call(
            DAEMON_BUS,
            DAEMON_PATH,
            DAEMON_IFACE,
            "LaunchApp",
            GLib.Variant("(ssss)", (app_id or "", command or "", working_dir or "", wl)),
            timeout_ms=15000,
        )
        return json.loads(raw)

    def capture_screen(self, monitor_index: int = -1) -> tuple[bytes, list[dict[str, int]]]:
        png_bytes, rects_json = self._call(
            COMPOSITOR_BUS,
            COMPOSITOR_PATH,
            COMPOSITOR_IFACE,
            "CaptureScreen",
            GLib.Variant("(i)", (int(monitor_index),)),
            timeout_ms=15000,
        )
        rects = json.loads(str(rects_json) or "[]")
        return bytes(png_bytes), rects if isinstance(rects, list) else []

    def manage_window(
        self, window_id: int, action: str, params: dict[str, Any] | None = None
    ) -> bool:
        vparams = {k: _to_variant(v) for k, v in (params or {}).items() if v is not None}
        (ok,) = self._call(
            COMPOSITOR_BUS,
            COMPOSITOR_PATH,
            COMPOSITOR_IFACE,
            "ManageWindow",
            GLib.Variant("(tsa{sv})", (int(window_id), str(action), vparams)),
            timeout_ms=10000,
        )
        return bool(ok)

    def trigger_global_shortcut(self, keys: list[str]) -> bool:
        (ok,) = self._call(
            COMPOSITOR_BUS,
            COMPOSITOR_PATH,
            COMPOSITOR_IFACE,
            "TriggerGlobalShortcut",
            GLib.Variant("(as)", ([str(k) for k in keys],)),
            timeout_ms=10000,
        )
        return bool(ok)

    def subscribe_resource_signals(self, on_uris_updated: Callable[[list[str]], None]) -> list[int]:
        """Subscribe to Layer 2 & Layer 3 D-Bus signals and map them to MCP resource URIs."""
        conn = self._conn_sync()
        sub_ids: list[int] = []

        def _on_window_state(_c: Any, _s: str, _p: str, _i: str, _sig: str, params: GLib.Variant) -> None:
            try:
                wid = int(params.unpack()[0])
                on_uris_updated(["desktop://windows", f"desktop://window/{wid}/state"])
            except Exception:
                on_uris_updated(["desktop://windows"])

        def _on_user_intervened(_c: Any, _s: str, _p: str, _i: str, _sig: str, params: GLib.Variant) -> None:
            try:
                wid = int(params.unpack()[0])
                on_uris_updated(["desktop://windows", f"desktop://window/{wid}/state"])
            except Exception:
                on_uris_updated(["desktop://windows"])

        def _on_policy(_c: Any, _s: str, _p: str, _i: str, _sig: str, _params: GLib.Variant) -> None:
            on_uris_updated(["desktop://policy/current", "desktop://policy/dirs"])

        def _on_boost(_c: Any, _s: str, _p: str, _i: str, _sig: str, _params: GLib.Variant) -> None:
            on_uris_updated(["desktop://boost", "desktop://windows"])

        sub_ids.append(
            conn.signal_subscribe(
                COMPOSITOR_BUS,
                COMPOSITOR_IFACE,
                "WindowStateChanged",
                COMPOSITOR_PATH,
                None,
                Gio.DBusSignalFlags.NONE,
                _on_window_state,
            )
        )
        sub_ids.append(
            conn.signal_subscribe(
                COMPOSITOR_BUS,
                COMPOSITOR_IFACE,
                "UserIntervened",
                COMPOSITOR_PATH,
                None,
                Gio.DBusSignalFlags.NONE,
                _on_user_intervened,
            )
        )
        sub_ids.append(
            conn.signal_subscribe(
                DAEMON_BUS,
                DAEMON_IFACE,
                "PolicyChanged",
                DAEMON_PATH,
                None,
                Gio.DBusSignalFlags.NONE,
                _on_policy,
            )
        )
        sub_ids.append(
            conn.signal_subscribe(
                DAEMON_BUS,
                DAEMON_IFACE,
                "BoostStateChanged",
                DAEMON_PATH,
                None,
                Gio.DBusSignalFlags.NONE,
                _on_boost,
            )
        )
        return sub_ids

    def unsubscribe_signals(self, sub_ids: list[int]) -> None:
        if self._conn is None:
            return
        for sid in sub_ids:
            try:
                self._conn.signal_unsubscribe(sid)
            except Exception:
                pass

    # --- Compositor methods (Layer 2) ---
    def compositor_available(self) -> bool:
        return self._has_owner(COMPOSITOR_BUS)

    def list_windows(self) -> list[dict[str, Any]]:
        comp_avail = self.require_compositor_or_headless()
        if comp_avail:
            (wins,) = self._call(COMPOSITOR_BUS, COMPOSITOR_PATH, COMPOSITOR_IFACE, "ListWindows")
            result = [dict(w) for w in wins]
        else:
            # Explicit headless test fallback only (never active during screen lock or production)
            result = list(self.list_a11y_windows())

        sandboxes = self.list_sandboxes()
        if sandboxes:
            for w in result:
                wpid = int(w.get("pid") or 0)
                if wpid <= 0:
                    continue
                matched = self.match_window_pid(wpid)
                if matched.get("matched") and matched.get("source") == "sandbox":
                    sbx = matched.get("sandbox") or {}
                    w["sandbox_dir"] = sbx.get("target_dir", "")
                    w["sandbox_mode"] = sbx.get("dir_mode", "")
                    w["sandbox_id"] = sbx.get("sandbox_id", "")
                    w["console_mounted"] = True
        return result

    def inject_pointer_move(self, window_id: int, rel_x: float, rel_y: float) -> None:
        self._call(
            COMPOSITOR_BUS,
            COMPOSITOR_PATH,
            COMPOSITOR_IFACE,
            "InjectPointerMove",
            GLib.Variant("(tdd)", (window_id, float(rel_x), float(rel_y))),
        )

    def inject_pointer_button(self, window_id: int, button: int, pressed: bool) -> None:
        self._call(
            COMPOSITOR_BUS,
            COMPOSITOR_PATH,
            COMPOSITOR_IFACE,
            "InjectPointerButton",
            GLib.Variant("(tub)", (window_id, int(button), bool(pressed))),
        )

    def inject_pointer_scroll(self, window_id: int, dx: float, dy: float) -> None:
        self._call(
            COMPOSITOR_BUS,
            COMPOSITOR_PATH,
            COMPOSITOR_IFACE,
            "InjectPointerScroll",
            GLib.Variant("(tdd)", (window_id, float(dx), float(dy))),
        )

    def inject_pointer_click(
        self, window_id: int, rel_x: float, rel_y: float, button: int = 1, count: int = 1
    ) -> None:
        wid, fx, fy, btn, cnt = int(window_id), float(rel_x), float(rel_y), int(button), max(1, min(3, int(count)))
        try:
            self._call(
                COMPOSITOR_BUS,
                COMPOSITOR_PATH,
                COMPOSITOR_IFACE,
                "InjectPointerClick",
                GLib.Variant("(tdduu)", (wid, fx, fy, btn, cnt)),
            )
            return
        except MutaBridgeError as exc:
            if "UnknownMethod" not in str(exc):
                raise
        import time

        self.inject_pointer_move(wid, fx, fy)
        for i in range(cnt):
            self.inject_pointer_button(wid, btn, True)
            time.sleep(0.02)
            self.inject_pointer_button(wid, btn, False)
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
                COMPOSITOR_BUS,
                COMPOSITOR_PATH,
                COMPOSITOR_IFACE,
                "InjectPointerDrag",
                GLib.Variant("(tdddduuu)", (wid, fx, fy, tx, ty, btn, n_steps, dur)),
                timeout_ms=max(5000, dur + 3000),
            )
            return
        except MutaBridgeError as exc:
            if "UnknownMethod" not in str(exc):
                raise
        import time

        delay = max(0.004, (dur / 1000.0) / n_steps)
        self.inject_pointer_move(wid, fx, fy)
        self.inject_pointer_button(wid, btn, True)
        time.sleep(delay)
        for i in range(1, n_steps + 1):
            t = i / n_steps
            self.inject_pointer_move(wid, fx + (tx - fx) * t, fy + (ty - fy) * t)
            time.sleep(delay)
        self.inject_pointer_button(wid, btn, False)

    def inject_pointer_scroll_at(
        self, window_id: int, rel_x: float, rel_y: float, dx: float = 0.0, dy: float = 0.0
    ) -> None:
        wid, fx, fy, fdx, fdy = int(window_id), float(rel_x), float(rel_y), float(dx), float(dy)
        try:
            self._call(
                COMPOSITOR_BUS,
                COMPOSITOR_PATH,
                COMPOSITOR_IFACE,
                "InjectPointerScrollAt",
                GLib.Variant("(tdddd)", (wid, fx, fy, fdx, fdy)),
            )
            return
        except MutaBridgeError as exc:
            if "UnknownMethod" not in str(exc):
                raise
        self.inject_pointer_move(wid, fx, fy)
        self.inject_pointer_scroll(wid, fdx, fdy)

    def inject_key_event(self, window_id: int, keyval: int, pressed: bool) -> None:
        self._call(
            COMPOSITOR_BUS,
            COMPOSITOR_PATH,
            COMPOSITOR_IFACE,
            "InjectKeyEvent",
            GLib.Variant("(tub)", (window_id, int(keyval), bool(pressed))),
        )

    def commit_text(self, window_id: int, text: str) -> None:
        try:
            self._call(
                COMPOSITOR_BUS,
                COMPOSITOR_PATH,
                COMPOSITOR_IFACE,
                "CommitText",
                GLib.Variant("(ts)", (window_id, text)),
            )
        except MutaBridgeError as exc:
            if exc.code != "ERR_APPROVAL_REQUIRED":
                raise
            self.window_host_clipboard_action(window_id, "paste", text=text)

    def copy_text_from_window(self, window_id: int, select_all: bool = False) -> str:
        try:
            (text,) = self._call(
                COMPOSITOR_BUS,
                COMPOSITOR_PATH,
                COMPOSITOR_IFACE,
                "CopyTextFromWindow",
                GLib.Variant("(tb)", (int(window_id), bool(select_all))),
                timeout_ms=5000,
            )
            return str(text)
        except MutaBridgeError as exc:
            if exc.code != "ERR_APPROVAL_REQUIRED":
                raise
            res = self.window_host_clipboard_action(
                window_id, "copy", select_all=bool(select_all)
            )
            return str(res.get("text") or "")

    def get_clipboard(self, mime: str = "text/plain;charset=utf-8") -> bytes:
        (data,) = self._call(
            COMPOSITOR_BUS,
            COMPOSITOR_PATH,
            COMPOSITOR_IFACE,
            "GetClipboard",
            GLib.Variant("(s)", (mime,)),
        )
        return bytes(data)

    def set_clipboard(self, mime: str, data: bytes) -> None:
        self._call(
            COMPOSITOR_BUS,
            COMPOSITOR_PATH,
            COMPOSITOR_IFACE,
            "SetClipboard",
            GLib.Variant("(say)", (mime, list(data))),
        )


def _to_variant(val: Any) -> GLib.Variant:
    if isinstance(val, bool):
        return GLib.Variant("b", val)
    if isinstance(val, int):
        return GLib.Variant("x", val)
    if isinstance(val, float):
        return GLib.Variant("d", val)
    return GLib.Variant("s", str(val))
