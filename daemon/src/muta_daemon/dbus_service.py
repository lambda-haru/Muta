"""Layer 3 D-Bus service (`org.muta.AiDesktop.Daemon`) built on Gio.DBus + GLib MainLoop."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from gi.repository import Gio, GLib

from .a11y import A11yService
from .agent_driver import AgentDriverRegistry
from .audit import AuditLogger
from .capture import CaptureService, FallbackMockCaptureBackend, RawFrame
from .chat_store import ChatStore
from .compositor_client import COMPOSITOR_BUS_NAME, COMPOSITOR_IFACE, COMPOSITOR_OBJ_PATH, CompositorClient
from .console import ConsoleManager
from .errors import (
    ERR_BACKEND_UNAVAILABLE,
    ERR_PAUSED_BY_USER,
    ERR_PERMISSION_DENIED,
    MutaError,
)
from .policy import PolicyEngine, is_hard_protected_app
from .power import PowerManager
from .sandbox_app import SandboxAppManager
from .watchdog import AgentWatchdog

DAEMON_BUS_NAME = "org.muta.AiDesktop.Daemon"
DAEMON_OBJ_PATH = "/org/muta/AiDesktop/Daemon"
DAEMON_IFACE = "org.muta.AiDesktop.Daemon"

DAEMON_INTROSPECTION_XML = f"""
<node>
  <interface name='{DAEMON_IFACE}'>
    <!-- Flexible Policy Management -->
    <method name='GetPolicy'>
      <arg type='s' name='policy_json' direction='out'/>
    </method>
    <method name='UpdatePolicy'>
      <arg type='s' name='policy_json' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='SetPolicyProfile'>
      <arg type='s' name='profile' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='EvaluatePermission'>
      <arg type='s' name='action' direction='in'/>
      <arg type='a{{sv}}' name='context' direction='in'/>
      <arg type='s' name='decision' direction='out'/>
      <arg type='s' name='reason' direction='out'/>
    </method>
    <method name='GetAllowedDirs'>
      <arg type='a(ss)' name='dirs' direction='out'/>
    </method>
    <method name='SetAllowedDirs'>
      <arg type='a(ss)' name='dirs' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>

    <!-- AT-SPI2 Accessibility -->
    <method name='GetA11ySnapshot'>
      <arg type='t' name='window_id' direction='in'/>
      <arg type='a{{sv}}' name='opts' direction='in'/>
      <arg type='s' name='snapshot_id' direction='out'/>
      <arg type='s' name='tree_json' direction='out'/>
      <arg type='b' name='truncated' direction='out'/>
    </method>
    <method name='InvokeA11yAction'>
      <arg type='t' name='window_id' direction='in'/>
      <arg type='s' name='snapshot_id' direction='in'/>
      <arg type='s' name='ref_id' direction='in'/>
      <arg type='s' name='action' direction='in'/>
      <arg type='s' name='value' direction='in'/>
      <arg type='b' name='handled' direction='out'/>
    </method>
    <method name='GetA11yRefBounds'>
      <arg type='t' name='window_id' direction='in'/>
      <arg type='s' name='snapshot_id' direction='in'/>
      <arg type='s' name='ref_id' direction='in'/>
      <arg type='i' name='x' direction='out'/>
      <arg type='i' name='y' direction='out'/>
      <arg type='i' name='width' direction='out'/>
      <arg type='i' name='height' direction='out'/>
    </method>
    <method name='ListA11yWindows'>
      <arg type='s' name='windows_json' direction='out'/>
    </method>

    <!-- Capture / Zoom / SoM -->
    <method name='CaptureWindowPng'>
      <arg type='t' name='window_id' direction='in'/>
      <arg type='b' name='overlay_som' direction='in'/>
      <arg type='a{{sv}}' name='crop' direction='in'/>
      <arg type='s' name='result_json' direction='out'/>
    </method>

    <!-- Dedicated Console (bwrap + PTY) -->
    <method name='ConsoleExec'>
      <arg type='s' name='session_id' direction='in'/>
      <arg type='s' name='command' direction='in'/>
      <arg type='u' name='timeout_ms' direction='in'/>
      <arg type='i' name='exit_code' direction='out'/>
      <arg type='s' name='stdout' direction='out'/>
      <arg type='s' name='stderr' direction='out'/>
      <arg type='s' name='cwd' direction='out'/>
      <arg type='b' name='timed_out' direction='out'/>
    </method>
    <method name='ConsoleSendInput'>
      <arg type='s' name='session_id' direction='in'/>
      <arg type='s' name='data' direction='in'/>
    </method>
    <method name='ConsoleReadBuffer'>
      <arg type='s' name='session_id' direction='in'/>
      <arg type='u' name='since_seq' direction='in'/>
      <arg type='u' name='next_seq' direction='out'/>
      <arg type='s' name='text' direction='out'/>
    </method>
    <method name='ConsoleListSessions'>
      <arg type='s' name='sessions_json' direction='out'/>
    </method>
    <method name='ConsoleOpenExternalTerminal'>
      <arg type='s' name='session_id' direction='in'/>
      <arg type='s' name='wayland_display' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>

    <!-- Sandboxed GUI Handover & Process-Tree Ownership Tracking -->
    <method name='DetectWindowDirectory'>
      <arg type='t' name='window_id' direction='in'/>
      <arg type='i' name='pid' direction='in'/>
      <arg type='s' name='app_id' direction='in'/>
      <arg type='s' name='title' direction='in'/>
      <arg type='s' name='info_json' direction='out'/>
    </method>
    <method name='LaunchSandboxedApp'>
      <arg type='s' name='kind' direction='in'/>
      <arg type='s' name='target_dir' direction='in'/>
      <arg type='s' name='dir_mode' direction='in'/>
      <arg type='s' name='target_owner' direction='in'/>
      <arg type='t' name='original_window_id' direction='in'/>
      <arg type='s' name='wayland_display' direction='in'/>
      <arg type='s' name='instance_json' direction='out'/>
    </method>
    <method name='CheckSandboxBusy'>
      <arg type='s' name='sandbox_id' direction='in'/>
      <arg type='s' name='busy_json' direction='out'/>
    </method>
    <method name='CloseSandbox'>
      <arg type='s' name='sandbox_id' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='MatchWindowPid'>
      <arg type='i' name='pid' direction='in'/>
      <arg type='ai' name='ai_window_pids' direction='in'/>
      <arg type='s' name='match_json' direction='out'/>
    </method>
    <method name='ListSandboxes'>
      <arg type='s' name='sandboxes_json' direction='out'/>
    </method>

    <!-- Agent / Chat / Approval / Audit -->
    <method name='SubmitChat'>
      <arg type='s' name='text' direction='in'/>
      <arg type='at' name='attached_window_ids' direction='in'/>
    </method>
    <method name='SetAgentDriver'>
      <arg type='s' name='driver_name' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='GetAgentDriver'>
      <arg type='s' name='driver_name' direction='out'/>
      <arg type='as' name='available' direction='out'/>
    </method>
    <method name='ListAgentModels'>
      <arg type='b' name='refresh' direction='in'/>
      <arg type='s' name='info_json' direction='out'/>
    </method>
    <method name='SetAgentModel'>
      <arg type='s' name='model_id' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='StopChat'/>
    <method name='ResetChatSession'/>
    <method name='ListChatThreads'>
      <arg type='s' name='threads_json' direction='out'/>
    </method>
    <method name='GetChatThread'>
      <arg type='s' name='thread_id' direction='in'/>
      <arg type='s' name='thread_json' direction='out'/>
    </method>
    <method name='CreateChatThread'>
      <arg type='s' name='thread_json' direction='out'/>
    </method>
    <method name='SelectChatThread'>
      <arg type='s' name='thread_id' direction='in'/>
      <arg type='s' name='thread_json' direction='out'/>
    </method>
    <method name='DeleteChatThread'>
      <arg type='s' name='thread_id' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='OpenSettings'>
      <arg type='s' name='page' direction='in'/>
      <arg type='s' name='wayland_display' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='GetGeminiApiKeyStatus'>
      <arg type='b' name='configured' direction='out'/>
    </method>
    <method name='SetGeminiApiKey'>
      <arg type='s' name='api_key' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='RequestApproval'>
      <arg type='s' name='category' direction='in'/>
      <arg type='s' name='summary' direction='in'/>
      <arg type='a{{sv}}' name='detail' direction='in'/>
      <arg type='u' name='timeout_ms' direction='in'/>
      <arg type='b' name='approved' direction='out'/>
      <arg type='s' name='options_json' direction='out'/>
    </method>
    <method name='ResolveApproval'>
      <arg type='s' name='req_id' direction='in'/>
      <arg type='b' name='approved' direction='in'/>
      <arg type='s' name='options_json' direction='in'/>
    </method>
    <method name='GetAuditTail'>
      <arg type='u' name='limit' direction='in'/>
      <arg type='s' name='entries_json' direction='out'/>
    </method>

    <!-- Power & Watchdog (Step 4 hooks) -->
    <method name='SetClamshellMode'>
      <arg type='b' name='enabled' direction='in'/>
    </method>
    <method name='SetDisplayPowerSave'>
      <arg type='b' name='off' direction='in'/>
    </method>
    <method name='RegisterAgent'>
      <arg type='s' name='agent_name' direction='in'/>
      <arg type='s' name='lease_id' direction='out'/>
    </method>
    <method name='Heartbeat'>
      <arg type='s' name='lease_id' direction='in'/>
    </method>

    <signal name='PolicyChanged'>
      <arg type='s' name='policy_json'/>
    </signal>
    <signal name='ChatMessagePosted'>
      <arg type='s' name='role'/>
      <arg type='s' name='text'/>
      <arg type='s' name='meta_json'/>
    </signal>
  </interface>
</node>
"""


class PendingApproval:
    def __init__(self, req_id: str) -> None:
        self.req_id = req_id
        self.event = threading.Event()
        self.approved = False
        self.options: dict[str, Any] = {}


class _AutoCaptureBackend:
    """Uses Layer 1/2 Mutter memfd capture when Compositor is available, else fallback mock."""

    def __init__(self, compositor_getter: Any, fallback: FallbackMockCaptureBackend) -> None:
        self._get_compositor = compositor_getter
        self._fallback = fallback

    def capture(self, window_id: int, crop: dict | None = None) -> RawFrame:
        comp: CompositorClient = self._get_compositor()
        if comp.is_available():
            try:
                return comp.capture_window_memfd(window_id, crop=crop)
            except MutaError as exc:
                if exc.code != ERR_BACKEND_UNAVAILABLE:
                    raise
        return self._fallback.capture(window_id, crop=crop)


class MutaDaemonService:
    """Core Layer 3 daemon object exposed over Session D-Bus."""

    def __init__(
        self,
        *,
        policy: PolicyEngine | None = None,
        audit: AuditLogger | None = None,
        chat_store_path: Path | None = None,
        use_bwrap: bool = True,
    ) -> None:
        self.policy = policy or PolicyEngine()
        self.audit = audit or AuditLogger()
        self.chats = ChatStore(path=chat_store_path)
        self.console = ConsoleManager(self.policy, self.audit, use_bwrap=use_bwrap)
        self.a11y = A11yService()
        self.sandbox_apps = SandboxAppManager(
            self.policy,
            self.audit,
            a11y=self.a11y,
            on_mounts_changed=self.console.refresh_sandbox_mounts,
        )
        self.console.set_extra_dirs_provider(self.sandbox_apps.active_mounts)
        self.agents = AgentDriverRegistry()
        self.compositor = CompositorClient()
        self.capture = CaptureService(
            _AutoCaptureBackend(lambda: self.compositor, FallbackMockCaptureBackend())
        )
        self.power = PowerManager(self.audit, on_prepare_for_sleep=self._on_prepare_for_sleep)
        self.watchdog = AgentWatchdog(self.audit, self.compositor)

        self._conn: Gio.DBusConnection | None = None
        self._reg_id: int = 0
        self._owner_id: int = 0
        self._signal_sub_ids: list[int] = []
        self._pending_approvals: dict[str, PendingApproval] = {}
        self._approval_lock = threading.Lock()

        self.policy.add_listener(self._emit_policy_changed)
        self.policy.add_listener(self._sync_agent_from_policy)
        # Apply any persisted agent driver/model/timeout from policy.toml
        self._sync_agent_from_policy(self.policy.config)
        # Wire native Muta tool executor for direct API drivers (e.g. gemini-api)
        gemini_drv = self.agents._drivers.get("gemini-api")
        if hasattr(gemini_drv, "set_tool_executor"):
            gemini_drv.set_tool_executor(self._execute_agent_tool)

    def _sync_agent_from_policy(self, cfg: Any) -> None:
        try:
            drv_name = (cfg.agent.driver or "").strip()
            if drv_name and drv_name in self.agents._drivers and drv_name != self.agents.active_name:
                self.agents.set_active(drv_name)
            model_id = (cfg.agent.model or "").strip()
            if model_id != self.agents.active().get_model() and (drv_name or model_id):
                self.agents.active().set_model(model_id)
            timeout_sec = int(getattr(cfg.agent, "timeout_sec", 0) or 0)
            if timeout_sec > 0:
                os.environ["MUTA_AGENT_TIMEOUT_SEC"] = str(timeout_sec)
            else:
                os.environ.pop("MUTA_AGENT_TIMEOUT_SEC", None)
        except Exception:
            pass

    def _launch_settings_window(self, page: str = "", wayland_display: str = "") -> bool:
        venv_bin = Path(sys.executable).parent / "muta-settings"
        if venv_bin.exists():
            cmd = [str(venv_bin)]
        else:
            found = shutil.which("muta-settings")
            cmd = [found] if found else [sys.executable, "-m", "muta_daemon.settings_app"]
        if page:
            cmd.extend(["--page", page])

        env = os.environ.copy()
        for var in ("LD_PRELOAD", "LD_LIBRARY_PATH", "GI_TYPELIB_PATH", "GSETTINGS_BACKEND"):
            env.pop(var, None)
        if wayland_display:
            env["WAYLAND_DISPLAY"] = wayland_display
            env["GDK_BACKEND"] = "wayland"

        subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.audit.log("settings", "open", "allow", actor="user", detail={"page": page})
        return True

    def _execute_agent_tool(self, name: str, args: dict[str, Any]) -> Any:
        """Direct in-process tool execution for API-based drivers (e.g. GeminiApiDriver)."""
        if name == "desktop_list_windows":
            wins = self.compositor.list_windows() if self.compositor.is_available() else self.a11y.list_atspi_windows()
            if self.sandbox_apps.list_instances():
                for w in wins:
                    wpid = int(w.get("pid") or 0)
                    if wpid > 0:
                        m = self.sandbox_apps.match_pid(wpid)
                        if m.get("matched") and m.get("source") == "sandbox":
                            sbx = m["sandbox"]
                            w["sandbox_dir"] = sbx["target_dir"]
                            w["sandbox_mode"] = sbx["dir_mode"]
                            w["sandbox_id"] = sbx["sandbox_id"]
                            w["console_mounted"] = True
            return wins
        if name == "desktop_get_a11y_tree":
            wid = int(args["window_id"])
            win_meta = self.compositor.get_window_by_id(wid) if self.compositor.is_available() else None
            if self.compositor.is_available() and win_meta is None:
                return {"error": "ERR_PERMISSION_DENIED: window not readable"}
            _, tree_json, _ = self.a11y.get_snapshot(
                wid,
                pid=int(win_meta["pid"]) if win_meta and win_meta.get("pid") else None,
                title=str(win_meta["title"]) if win_meta and win_meta.get("title") else None,
                app_id=str(win_meta["app_id"]) if win_meta and win_meta.get("app_id") else None,
            )
            return json.loads(tree_json)
        if name == "desktop_click_ref":
            wid = int(args["window_id"])
            sid = str(args["snapshot_id"])
            ref = str(args["ref"])
            act = str(args.get("action") or "click")
            btn = int(args.get("button", 1))
            if self.compositor.is_available():
                win_meta = self.compositor.get_window_by_id(wid)
                if not win_meta or win_meta.get("owner") == "OWNER_USER":
                    return {"error": "ERR_PERMISSION_DENIED"}
                if win_meta.get("owner") == "OWNER_SHARED" and win_meta.get("paused"):
                    return {"error": "ERR_PAUSED_BY_USER"}
            if btn == 1 or act != "click":
                handled = self.a11y.invoke_action(wid, sid, ref, act, "")
                if handled:
                    return {"handled": True, "method": "atspi", "action": act}
                if act != "click":
                    return {"handled": False, "method": "atspi_action_failed", "action": act}
            x, y, w, h = self.a11y.get_ref_bounds(wid, sid, ref)
            cx, cy = x + w / 2.0, y + h / 2.0
            self.compositor._call("InjectPointerMove", GLib.Variant("(tdd)", (wid, cx, cy)))
            self.compositor._call("InjectPointerButton", GLib.Variant("(tub)", (wid, btn, True)))
            self.compositor._call("InjectPointerButton", GLib.Variant("(tub)", (wid, btn, False)))
            return {"handled": True, "method": "seat1_pointer_fallback", "x": cx, "y": cy, "button": btn}
        if name == "desktop_pointer_action":
            wid = int(args["window_id"])
            act = str(args.get("action", "click"))
            x, y = float(args["x"]), float(args["y"])
            btn = int(args.get("button", 1))
            self.compositor._call("InjectPointerMove", GLib.Variant("(tdd)", (wid, x, y)))
            if act == "click":
                self.compositor._call("InjectPointerButton", GLib.Variant("(tub)", (wid, btn, True)))
                self.compositor._call("InjectPointerButton", GLib.Variant("(tub)", (wid, btn, False)))
            elif act == "double_click":
                for _ in range(2):
                    self.compositor._call("InjectPointerButton", GLib.Variant("(tub)", (wid, btn, True)))
                    self.compositor._call("InjectPointerButton", GLib.Variant("(tub)", (wid, btn, False)))
            return {"ok": True}
        if name == "desktop_type_text":
            wid = int(args["window_id"])
            self.compositor._call("CommitText", GLib.Variant("(ts)", (wid, str(args["text"]))))
            return {"ok": True}
        if name == "desktop_key_event":
            wid = int(args["window_id"])
            key_map = {
                "return": 0xFF0D, "enter": 0xFF0D, "tab": 0xFF09, "escape": 0xFF1B,
                "backspace": 0xFF08, "space": 0x0020, "control_l": 0xFFE3, "shift_l": 0xFFE1, "alt_l": 0xFFE9,
            }
            kvs = [
                int(k) if isinstance(k, int) else key_map.get(str(k).lower(), ord(str(k)[0]) if str(k) else 0)
                for k in args.get("keys", [])
            ]
            for kv in kvs:
                self.compositor._call("InjectKeyEvent", GLib.Variant("(tub)", (wid, kv, True)))
            for kv in reversed(kvs):
                self.compositor._call("InjectKeyEvent", GLib.Variant("(tub)", (wid, kv, False)))
            return {"ok": True}
        if name == "console_exec":
            res = self.console.exec("default", str(args["command"]))
            return {"exit_code": res.exit_code, "stdout": res.stdout, "stderr": res.stderr, "cwd": res.cwd}
        return {"error": f"Unknown tool: {name}"}

    def _on_prepare_for_sleep(self, going_to_sleep: bool) -> None:
        if going_to_sleep:
            self.agents.active().stop()
            try:
                self.compositor.emergency_reset_seat()
            except Exception:
                pass

    def start(self, connection: Gio.DBusConnection | None = None) -> None:
        if connection is not None:
            self._register_on_connection(connection)
            return

        self._owner_id = Gio.bus_own_name(
            Gio.BusType.SESSION,
            DAEMON_BUS_NAME,
            Gio.BusNameOwnerFlags.REPLACE,
            self._on_bus_acquired,
            self._on_name_acquired,
            self._on_name_lost,
        )

    def stop(self) -> None:
        self.power.stop()
        self.watchdog.stop()
        self.sandbox_apps.close_all()
        self.console.close_all()
        if self._conn is not None:
            for sub_id in self._signal_sub_ids:
                self._conn.signal_unsubscribe(sub_id)
            self._signal_sub_ids.clear()
            if self._reg_id:
                self._conn.unregister_object(self._reg_id)
                self._reg_id = 0
        if self._owner_id:
            Gio.bus_unown_name(self._owner_id)
            self._owner_id = 0

    def _on_bus_acquired(self, conn: Gio.DBusConnection, _name: str) -> None:
        self._register_on_connection(conn)

    def _on_name_acquired(self, _conn: Gio.DBusConnection, name: str) -> None:
        self.audit.log("daemon", "start", "allow", actor="system", detail={"bus_name": name})

    def _on_name_lost(self, _conn: Gio.DBusConnection, name: str) -> None:
        self.audit.log("daemon", "name_lost", "deny", actor="system", detail={"bus_name": name})

    def _register_on_connection(self, conn: Gio.DBusConnection) -> None:
        self._conn = conn
        self.compositor = CompositorClient(conn)
        self.power.start(conn)
        self.watchdog.start(conn, self.compositor)
        node_info = Gio.DBusNodeInfo.new_for_xml(DAEMON_INTROSPECTION_XML)
        self._reg_id = conn.register_object(
            DAEMON_OBJ_PATH,
            node_info.interfaces[0],
            self._handle_method_call,
            None,
            None,
        )
        # Subscribe to Layer 2 Compositor approval signal
        self._signal_sub_ids.append(
            conn.signal_subscribe(
                COMPOSITOR_BUS_NAME,
                COMPOSITOR_IFACE,
                "ApprovalResolved",
                COMPOSITOR_OBJ_PATH,
                None,
                Gio.DBusSignalFlags.NONE,
                self._on_compositor_approval_resolved,
            )
        )

    def _emit_policy_changed(self, cfg: Any) -> None:
        if self._conn is None:
            return
        payload = json.dumps(cfg.to_dict(), ensure_ascii=False)
        try:
            self._conn.emit_signal(
                None,
                DAEMON_OBJ_PATH,
                DAEMON_IFACE,
                "PolicyChanged",
                GLib.Variant("(s)", (payload,)),
            )
        except Exception:
            pass

    def _emit_chat_message(self, role: str, text: str, meta: dict[str, Any]) -> None:
        if self._conn is not None:
            try:
                self._conn.emit_signal(
                    None,
                    DAEMON_OBJ_PATH,
                    DAEMON_IFACE,
                    "ChatMessagePosted",
                    GLib.Variant("(sss)", (role, text, json.dumps(meta, ensure_ascii=False))),
                )
            except Exception:
                pass

    def _on_compositor_chat_submitted(
        self, _conn: Any, _sender: str, _path: str, _iface: str, _sig: str, params: GLib.Variant
    ) -> None:
        text, attached_ids = params.unpack()
        self.agents.active().submit(str(text), [int(x) for x in attached_ids], self._emit_chat_message)

    def _on_compositor_approval_resolved(
        self, _conn: Any, _sender: str, _path: str, _iface: str, _sig: str, params: GLib.Variant
    ) -> None:
        req_id, approved, options = params.unpack()
        self._resolve_approval(str(req_id), bool(approved), dict(options))

    def _resolve_approval(self, req_id: str, approved: bool, options: dict[str, Any]) -> None:
        with self._approval_lock:
            pending = self._pending_approvals.get(req_id)
        if pending is not None:
            pending.approved = approved
            pending.options = options
            pending.event.set()
        self.audit.log(
            "approval",
            "resolved",
            "allow" if approved else "deny",
            actor="user",
            detail={"req_id": req_id, "options": options},
        )

    def _handle_method_call(
        self,
        _conn: Gio.DBusConnection,
        sender: str,
        _obj_path: str,
        _iface_name: str,
        method_name: str,
        params: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        # Dispatch potentially blocking calls on worker threads so GLib MainLoop stays responsive
        blocking_methods = {
            "ConsoleExec",
            "RequestApproval",
            "GetA11ySnapshot",
            "CaptureWindowPng",
            "ListAgentModels",
            "DetectWindowDirectory",
        }
        if method_name in blocking_methods:
            threading.Thread(
                target=self._invoke_and_reply,
                args=(method_name, params, sender, invocation),
                daemon=True,
            ).start()
        else:
            self._invoke_and_reply(method_name, params, sender, invocation)

    def _invoke_and_reply(
        self,
        method_name: str,
        params: GLib.Variant,
        sender: str,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        try:
            result = self._dispatch(method_name, params.unpack() if params else (), sender)
            invocation.return_value(result)
        except MutaError as exc:
            invocation.return_dbus_error(f"org.muta.AiDesktop.Error.{exc.code}", exc.message)
        except Exception as exc:
            invocation.return_dbus_error("org.muta.AiDesktop.Error.INTERNAL", str(exc))

    def _dispatch(self, method: str, args: tuple[Any, ...], sender: str) -> GLib.Variant | None:
        if method == "GetPolicy":
            return GLib.Variant("(s)", (json.dumps(self.policy.config.to_dict(), ensure_ascii=False),))

        if method == "UpdatePolicy":
            data = json.loads(args[0])
            self.policy.update_from_dict(data)
            self.audit.log("policy", "update", "allow", actor="user")
            return GLib.Variant("(b)", (True,))

        if method == "SetPolicyProfile":
            self.policy.set_profile(args[0])
            self.audit.log("policy", "set_profile", "allow", actor="user", detail={"profile": args[0]})
            return GLib.Variant("(b)", (True,))

        if method == "EvaluatePermission":
            action, ctx = args[0], dict(args[1])
            ev = self.policy.evaluate(action, ctx)
            return GLib.Variant("(ss)", (ev.decision, ev.reason))

        if method == "GetAllowedDirs":
            dirs = self.policy.get_allowed_dirs()
            return GLib.Variant("(a(ss))", (dirs,))

        if method == "SetAllowedDirs":
            dirs = [(str(p), str(m)) for p, m in args[0]]
            self.policy.set_allowed_dirs(dirs)  # type: ignore[arg-type]
            self.audit.log("policy", "set_allowed_dirs", "allow", actor="user", detail={"dirs": dirs})
            return GLib.Variant("(b)", (True,))

        if method == "GetA11ySnapshot":
            window_id = int(args[0])
            opts = dict(args[1])
            pid = int(opts["pid"]) if "pid" in opts else None
            title = str(opts["title"]) if "title" in opts else None
            app_id = str(opts["app_id"]) if "app_id" in opts else None
            if self.compositor.is_available():
                win_meta = self.compositor.get_window_by_id(window_id)
                if win_meta is None:
                    raise MutaError(
                        ERR_PERMISSION_DENIED,
                        f"Window {window_id} is not readable by AI (OWNER_USER and not flagged readable)",
                    )
                if is_hard_protected_app(str(win_meta.get("app_id") or "")):
                    raise MutaError(
                        ERR_PERMISSION_DENIED,
                        "ERR_PERMISSION_DENIED: Muta Settings window is unconditionally protected",
                    )
                if pid is None and win_meta.get("pid"):
                    pid = int(win_meta["pid"])
                if title is None and win_meta.get("title"):
                    title = str(win_meta["title"])
                if app_id is None and win_meta.get("app_id"):
                    app_id = str(win_meta["app_id"])
            snap_id, tree_json, truncated = self.a11y.get_snapshot(
                window_id,
                pid=pid,
                title=title,
                app_id=app_id,
                diff_from=str(opts["diff_from"]) if opts.get("diff_from") else None,
                max_depth=int(opts.get("max_depth", 12)),
                max_nodes=int(opts.get("max_nodes", 250)),
            )
            return GLib.Variant("(ssb)", (snap_id, tree_json, truncated))

        if method == "InvokeA11yAction":
            window_id, snap_id, ref_id, action, value = args
            wid = int(window_id)
            if self.compositor.is_available():
                win_meta = self.compositor.get_window_by_id(wid)
                owner = str(win_meta.get("owner", "OWNER_USER")) if win_meta else "OWNER_USER"
                paused = bool(win_meta.get("paused", False)) if win_meta else False
                if owner == "OWNER_USER":
                    raise MutaError(
                        ERR_PERMISSION_DENIED,
                        "ERR_PERMISSION_DENIED: AT-SPI2 action blocked on OWNER_USER window",
                    )
                if owner == "OWNER_SHARED" and paused:
                    raise MutaError(
                        ERR_PAUSED_BY_USER,
                        "ERR_PAUSED_BY_USER: OWNER_SHARED window is paused by user intervention",
                    )
            handled = self.a11y.invoke_action(wid, str(snap_id), str(ref_id), str(action), str(value))
            return GLib.Variant("(b)", (handled,))

        if method == "GetA11yRefBounds":
            window_id, snap_id, ref_id = args
            bounds = self.a11y.get_ref_bounds(int(window_id), str(snap_id), str(ref_id))
            return GLib.Variant("(iiii)", (int(bounds[0]), int(bounds[1]), int(bounds[2]), int(bounds[3])))

        if method == "ListA11yWindows":
            wins = self.a11y.list_atspi_windows()
            return GLib.Variant("(s)", (json.dumps(wins, ensure_ascii=False),))

        if method == "CaptureWindowPng":
            window_id = int(args[0])
            overlay_som = bool(args[1])
            crop = dict(args[2]) or None
            snap = self.a11y.get_latest_snapshot(window_id) if overlay_som else None
            payload = self.capture.capture_png_b64(window_id, crop=crop, overlay_som=overlay_som, snapshot=snap)
            return GLib.Variant("(s)", (json.dumps(payload, ensure_ascii=False),))

        if method == "ConsoleExec":
            session_id, command, timeout_ms = str(args[0]), str(args[1]), int(args[2])
            res = self.console.exec(session_id, command, timeout_ms=timeout_ms)
            return GLib.Variant(
                "(isssb)",
                (res.exit_code, res.stdout, res.stderr, res.cwd, res.timed_out),
            )

        if method == "ConsoleSendInput":
            self.console.send_input(str(args[0]), str(args[1]))
            return None

        if method == "ConsoleReadBuffer":
            next_seq, text = self.console.read_buffer(str(args[0]), int(args[1]))
            return GLib.Variant("(us)", (next_seq, text))

        if method == "ConsoleListSessions":
            return GLib.Variant("(s)", (json.dumps(self.console.list_sessions(), ensure_ascii=False),))

        if method == "ConsoleOpenExternalTerminal":
            ok = self.console.open_external_terminal(str(args[0]), wayland_display=str(args[1]))
            return GLib.Variant("(b)", (ok,))

        if method == "DetectWindowDirectory":
            window_id, pid, app_id, title = int(args[0]), int(args[1]), str(args[2]), str(args[3])
            info = self.sandbox_apps.detect_directory(
                window_id=window_id, pid=pid, app_id=app_id, title=title
            )
            return GLib.Variant("(s)", (json.dumps(info, ensure_ascii=False),))

        if method == "LaunchSandboxedApp":
            kind, target_dir, dir_mode, target_owner, orig_wid, wl_disp = (
                str(args[0]),
                str(args[1]),
                str(args[2]),
                str(args[3]),
                int(args[4]),
                str(args[5]),
            )
            mode_val = "ro" if dir_mode == "ro" else "rw"
            inst = self.sandbox_apps.launch_sandboxed_app(
                kind=kind,
                target_dir=target_dir,
                dir_mode=mode_val,
                target_owner=target_owner,
                original_window_id=orig_wid,
                wayland_display=wl_disp,
            )
            return GLib.Variant("(s)", (json.dumps(inst, ensure_ascii=False),))

        if method == "CheckSandboxBusy":
            busy = self.sandbox_apps.check_busy(str(args[0]))
            return GLib.Variant("(s)", (json.dumps(busy, ensure_ascii=False),))

        if method == "CloseSandbox":
            ok = self.sandbox_apps.close_sandbox(str(args[0]))
            return GLib.Variant("(b)", (ok,))

        if method == "MatchWindowPid":
            pid = int(args[0])
            ai_pids = [int(p) for p in args[1]]
            res = self.sandbox_apps.match_pid(pid, ai_window_pids=ai_pids)
            return GLib.Variant("(s)", (json.dumps(res, ensure_ascii=False),))

        if method == "ListSandboxes":
            return GLib.Variant("(s)", (json.dumps(self.sandbox_apps.list_instances(), ensure_ascii=False),))

        if method == "SubmitChat":
            text, attached = str(args[0]), [int(x) for x in args[1]]
            drv = self.agents.active()
            thread = self.chats.ensure_active(driver=self.agents.active_name, model=drv.get_model())
            thread_id = thread.id
            prior_messages = list(thread.messages)
            backend_sid = thread.backend_session_id
            self.chats.append_message(
                thread_id,
                "user",
                text,
                {"thread_id": thread_id},
                driver=self.agents.active_name,
                model=drv.get_model(),
            )
            drv.set_session_context(backend_sid, prior_messages)

            def _on_thread_msg(role: str, msg_text: str, meta: dict[str, Any]) -> None:
                enriched = {**meta, "thread_id": thread_id}
                bsid = str(enriched.get("backend_session_id") or "").strip()
                if bsid:
                    self.chats.set_backend_session_id(thread_id, bsid)
                if not (role == "system" and enriched.get("status") == "running"):
                    self.chats.append_message(
                        thread_id,
                        role,
                        msg_text,
                        enriched,
                        driver=str(enriched.get("driver") or self.agents.active_name),
                        model=str(enriched.get("model") or drv.get_model()),
                    )
                self._emit_chat_message(role, msg_text, enriched)

            drv.submit(text, attached, _on_thread_msg)
            return None

        if method == "SetAgentDriver":
            drv_name = str(args[0])
            self.agents.set_active(drv_name)
            d = self.policy.config.to_dict()
            d["agent"]["driver"] = drv_name
            d["agent"]["model"] = self.agents.active().get_model()
            self.policy.update_from_dict(d)
            return GLib.Variant("(b)", (True,))

        if method == "GetAgentDriver":
            return GLib.Variant("(sas)", (self.agents.active_name, self.agents.list_drivers()))

        if method == "ListAgentModels":
            refresh = bool(args[0])
            drv = self.agents.active()
            payload = {
                "driver": self.agents.active_name,
                "current_model": drv.get_model(),
                "models": drv.list_models(refresh=refresh),
                "drivers": self.agents.driver_metadata(),
            }
            return GLib.Variant("(s)", (json.dumps(payload, ensure_ascii=False),))

        if method == "SetAgentModel":
            mid = str(args[0])
            self.agents.active().set_model(mid)
            d = self.policy.config.to_dict()
            d["agent"]["driver"] = self.agents.active_name
            d["agent"]["model"] = mid
            self.policy.update_from_dict(d)
            return GLib.Variant("(b)", (True,))

        if method == "StopChat":
            self.agents.active().stop()
            return None

        if method == "ResetChatSession":
            drv = self.agents.active()
            drv.reset_session()
            self.chats.create_thread(driver=self.agents.active_name, model=drv.get_model())
            return None

        if method == "ListChatThreads":
            return GLib.Variant("(s)", (json.dumps(self.chats.list_threads(), ensure_ascii=False),))

        if method == "GetChatThread":
            tid = str(args[0]).strip() or None
            thread_dict = self.chats.get_thread(tid)
            if thread_dict is None:
                drv = self.agents.active()
                thread_dict = self.chats.ensure_active(
                    driver=self.agents.active_name, model=drv.get_model()
                ).to_dict()
            return GLib.Variant("(s)", (json.dumps(thread_dict, ensure_ascii=False),))

        if method == "CreateChatThread":
            drv = self.agents.active()
            drv.reset_session()
            thread = self.chats.create_thread(driver=self.agents.active_name, model=drv.get_model())
            return GLib.Variant("(s)", (json.dumps(thread.to_dict(), ensure_ascii=False),))

        if method == "SelectChatThread":
            tid = str(args[0]).strip()
            drv = self.agents.active()
            drv.stop()
            thread_dict = self.chats.select_thread(tid)
            drv.set_session_context(
                str(thread_dict.get("backend_session_id") or ""),
                list(thread_dict.get("messages") or []),
            )
            return GLib.Variant("(s)", (json.dumps(thread_dict, ensure_ascii=False),))

        if method == "DeleteChatThread":
            tid = str(args[0]).strip()
            ok = self.chats.delete_thread(tid)
            return GLib.Variant("(b)", (ok,))

        if method == "OpenSettings":
            ok = self._launch_settings_window(str(args[0]).strip(), str(args[1]).strip())
            return GLib.Variant("(b)", (ok,))

        if method == "GetGeminiApiKeyStatus":
            key_file = Path.home() / ".config" / "muta" / "gemini_api_key"
            configured = bool(os.environ.get("GEMINI_API_KEY", "").strip()) or (
                key_file.is_file() and bool(key_file.read_text(encoding="utf-8", errors="ignore").strip())
            )
            return GLib.Variant("(b)", (configured,))

        if method == "SetGeminiApiKey":
            key_val = str(args[0]).strip()
            key_file = Path.home() / ".config" / "muta" / "gemini_api_key"
            if not key_val:
                if key_file.exists():
                    key_file.unlink()
            else:
                key_file.parent.mkdir(parents=True, exist_ok=True)
                key_file.write_text(key_val + "\n", encoding="utf-8")
                os.chmod(key_file, 0o600)
            self.agents.invalidate_model_cache("gemini-api")
            self.audit.log("settings", "set_gemini_api_key", "allow", actor="user", detail={"cleared": not bool(key_val)})
            return GLib.Variant("(b)", (True,))

        if method == "RequestApproval":
            category, summary, detail, timeout_ms = str(args[0]), str(args[1]), dict(args[2]), int(args[3])
            req_id = f"req_{uuid.uuid4().hex[:10]}"
            pending = PendingApproval(req_id)
            with self._approval_lock:
                self._pending_approvals[req_id] = pending
            self.audit.log("approval", "requested", "ask", detail={"req_id": req_id, "category": category, "summary": summary})
            if self.compositor.is_available():
                self.compositor.show_approval_request(req_id, category, summary, detail)
            wait_sec = max(1.0, (timeout_ms or 60000) / 1000.0)
            pending.event.wait(timeout=wait_sec)
            with self._approval_lock:
                self._pending_approvals.pop(req_id, None)
            return GLib.Variant("(bs)", (pending.approved, json.dumps(pending.options, ensure_ascii=False)))

        if method == "ResolveApproval":
            req_id, approved, opts_json = str(args[0]), bool(args[1]), str(args[2])
            opts = json.loads(opts_json) if opts_json else {}
            self._resolve_approval(req_id, approved, opts)
            return None

        if method == "GetAuditTail":
            entries = self.audit.tail(limit=int(args[0]))
            return GLib.Variant("(s)", (json.dumps(entries, ensure_ascii=False),))

        if method == "SetClamshellMode":
            self.power.set_clamshell_mode(bool(args[0]))
            return None

        if method == "SetDisplayPowerSave":
            self.power.set_display_power_save(bool(args[0]))
            return None

        if method == "RegisterAgent":
            lease_id = self.watchdog.register(str(args[0]), sender)
            return GLib.Variant("(s)", (lease_id,))

        if method == "Heartbeat":
            self.watchdog.heartbeat(str(args[0]))
            return None

        raise ValueError(f"Unknown D-Bus method: {method}")
