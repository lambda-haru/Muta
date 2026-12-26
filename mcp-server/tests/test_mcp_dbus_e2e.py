"""End-to-end tests of Layer 4 MCP tools & resources over a real Session D-Bus + Layer 3 Daemon."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from gi.repository import Gio, GLib

from muta_daemon.audit import AuditLogger
from muta_daemon.dbus_service import DAEMON_BUS_NAME, MutaDaemonService
from muta_daemon.policy import PolicyEngine
from muta_mcp import server as mcp_server
from muta_mcp.dbus_bridge import MutaDBusBridge


def test_mcp_to_daemon_over_real_dbus(tmp_path: Path) -> None:
    """Starts MutaDaemonService on the private test session bus and calls MCP tools."""
    loop = GLib.MainLoop()
    policy = PolicyEngine(tmp_path / "policy.toml")
    work = tmp_path / "work"
    work.mkdir()
    policy.set_allowed_dirs([(str(work), "rw")])
    audit = AuditLogger(tmp_path / "audit.jsonl")

    daemon = MutaDaemonService(
        policy=policy,
        audit=audit,
        chat_store_path=tmp_path / "chats.json",
        use_bwrap=False,
    )
    daemon.start()

    thread = threading.Thread(target=loop.run, daemon=True)
    thread.start()

    try:
        bridge = MutaDBusBridge()
        # Wait for bus name acquisition
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not bridge._has_owner(DAEMON_BUS_NAME):
            time.sleep(0.05)
        assert bridge._has_owner(DAEMON_BUS_NAME), "Daemon failed to acquire Session D-Bus name"

        mcp_server.set_bridge(bridge)

        # 1. Policy resources
        dirs = json.loads(mcp_server.resource_policy_dirs())
        assert dirs == [{"path": str(work), "mode": "rw"}]
        pol = json.loads(mcp_server.resource_policy_current())
        assert pol["profile"] == "balanced"

        # 2. Console exec tool over D-Bus
        exec_res = json.loads(mcp_server.console_exec("echo muta_e2e_ok", session_id="e2e"))
        assert exec_res["exit_code"] == 0
        assert "muta_e2e_ok" in exec_res["stdout"]

        # 3. Denied command returns unified error code
        denied = json.loads(mcp_server.console_exec("rm -rf /", session_id="e2e"))
        assert denied["error_code"] == "ERR_PERMISSION_DENIED"

        # 4. Sessions resource reflects active PTY session
        sessions = json.loads(mcp_server.resource_console_sessions())
        assert any(s["session_id"] == "e2e" and s["alive"] for s in sessions)

        # 5. Vision capture (fast JPEG default, optional PNG) & zoom (lossless PNG)
        img_full = mcp_server.desktop_capture_window(1234, overlay_som=False)
        assert img_full.mime_type == "image/jpeg"
        assert len(img_full.data) > 100

        img_full_png = mcp_server.desktop_capture_window(1234, overlay_som=False, format="png")
        assert img_full_png.mime_type == "image/png"

        img_zoom = mcp_server.desktop_zoom_region(1234, 10, 10, 100, 80)
        assert img_zoom.mime_type == "image/png"

        # 5b. Batch actions & sandboxes resource over D-Bus
        batch_ok = json.loads(mcp_server.desktop_batch_actions(1234, [{"type": "sleep_ms", "ms": 10}]))
        assert batch_ok["ok"] is True
        assert batch_ok["executed"] == 1

        batch_err = json.loads(mcp_server.desktop_batch_actions(1234, [{"type": "unknown_op"}]))
        assert batch_err["error_code"] == "ERR_INVALID_ARGUMENT"

        sbxs = json.loads(mcp_server.resource_sandboxes())
        assert isinstance(sbxs, list)

        # 6. AT-SPI2 tree tool returns structured JSON (with vision fallback if no live window)
        a11y = json.loads(mcp_server.desktop_get_a11y_tree(1234))
        assert "snapshot_id" in a11y
        assert "fallback_to_vision" in a11y

        # 7. Window listing tool and key name resolution
        wins = json.loads(mcp_server.desktop_list_windows())
        assert isinstance(wins, list)
        assert mcp_server._resolve_keyval("Return") == 0xFF0D
        assert mcp_server._resolve_keyval("Control_L") == 0xFFE3
        assert mcp_server._resolve_keyval("a") == ord("a")
        assert mcp_server._resolve_keyval(0xFF1B) == 0xFF1B

        # 8. Synthetic A11y snapshot -> GetA11yRefBounds over D-Bus
        from muta_daemon.a11y import A11yNode

        root = A11yNode(
            ref="e1",
            role="frame",
            name="Editor",
            bounds=[0, 0, 600, 400],
            children=[A11yNode(ref="e2", role="push button", name="Save", bounds=[20, 40, 80, 30])],
        )
        sid, _, _ = daemon.a11y.build_snapshot_from_nodes(999, root)
        assert bridge.get_a11y_ref_bounds(999, sid, "e2") == [20, 40, 80, 30]
        # Named AT-SPI2 action on synthetic node cleanly reports atspi_action_failed (does not crash)
        named_res = json.loads(
            mcp_server.desktop_click_ref(999, sid, "e2", action="view.current-directory-xdg-terminal")
        )
        assert named_res["method"] == "atspi_action_failed"

        # 9. Agent driver & model listing/selection over D-Bus
        from muta_daemon.agent_driver import AgyCliDriver

        parsed = AgyCliDriver.parse_models_output(
            "gemini-4-neon-high\tGemini Neon (High)\n"
            "gemini-helium-low\tGemini Helium (Low)\n"
            "gemini-helium-xhigh\tGemini Helium (XHigh)\n"
            "gemini-pro-orchestrator-neon\tOrchestrator (Neon)\n"
            "claude-sonnet-5-5-medium      Claude Sonnet 5.5 (Medium)\n"
        )
        assert parsed[0]["id"] == ""
        helium_low = next(m for m in parsed if m["id"] == "gemini-helium-low")
        assert helium_low["base"] == "Gemini Helium" and helium_low["effort"] == "Low"
        orch = next(m for m in parsed if m["id"] == "gemini-pro-orchestrator-neon")
        assert orch["base"] == "Orchestrator (Neon)" and orch["effort"] == ""
        assert any(m["id"] == "claude-sonnet-5-5-medium" for m in parsed)

        conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        conn.call_sync(
            DAEMON_BUS_NAME,
            "/org/muta/AiDesktop/Daemon",
            DAEMON_BUS_NAME,
            "SetAgentDriver",
            GLib.Variant("(s)", ("gemini-api",)),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        )
        (models_raw,) = conn.call_sync(
            DAEMON_BUS_NAME,
            "/org/muta/AiDesktop/Daemon",
            DAEMON_BUS_NAME,
            "ListAgentModels",
            GLib.Variant("(b)", (False,)),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        ).unpack()
        models_info = json.loads(models_raw)
        assert models_info["driver"] == "gemini-api"
        assert any(m["id"] == "gemini-2.5-pro@high" and m["effort"] == "High" for m in models_info["models"])
        assert {d["name"] for d in models_info["drivers"]} == {"agy", "codex", "claude", "gemini-api", "mock"}

        conn.call_sync(
            DAEMON_BUS_NAME,
            "/org/muta/AiDesktop/Daemon",
            DAEMON_BUS_NAME,
            "SetAgentModel",
            GLib.Variant("(s)", ("gemini-2.5-pro",)),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        )
        assert daemon.agents.active().get_model() == "gemini-2.5-pro@medium"

        # 10. Multi-thread persistent chat history & switching over D-Bus
        conn.call_sync(
            DAEMON_BUS_NAME,
            "/org/muta/AiDesktop/Daemon",
            DAEMON_BUS_NAME,
            "SetAgentDriver",
            GLib.Variant("(s)", ("mock",)),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        )
        (t1_raw,) = conn.call_sync(
            DAEMON_BUS_NAME,
            "/org/muta/AiDesktop/Daemon",
            DAEMON_BUS_NAME,
            "CreateChatThread",
            None,
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        ).unpack()
        t1 = json.loads(t1_raw)
        conn.call_sync(
            DAEMON_BUS_NAME,
            "/org/muta/AiDesktop/Daemon",
            DAEMON_BUS_NAME,
            "SubmitChat",
            GLib.Variant("(sat)", ("First thread hello", [])),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        )
        daemon.chats.set_backend_session_id(t1["id"], "agy-conv-uuid-1")

        # Create second thread & send a message there
        (t2_raw,) = conn.call_sync(
            DAEMON_BUS_NAME,
            "/org/muta/AiDesktop/Daemon",
            DAEMON_BUS_NAME,
            "CreateChatThread",
            None,
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        ).unpack()
        t2 = json.loads(t2_raw)
        assert t2["id"] != t1["id"]
        conn.call_sync(
            DAEMON_BUS_NAME,
            "/org/muta/AiDesktop/Daemon",
            DAEMON_BUS_NAME,
            "SubmitChat",
            GLib.Variant("(sat)", ("Second thread question", [])),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        )

        # List threads shows both threads, switch back to t1 restores messages & backend_session_id
        (list_raw,) = conn.call_sync(
            DAEMON_BUS_NAME,
            "/org/muta/AiDesktop/Daemon",
            DAEMON_BUS_NAME,
            "ListChatThreads",
            None,
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        ).unpack()
        listed = json.loads(list_raw)
        assert len(listed["threads"]) == 2
        assert listed["active_id"] == t2["id"]

        (sel_raw,) = conn.call_sync(
            DAEMON_BUS_NAME,
            "/org/muta/AiDesktop/Daemon",
            DAEMON_BUS_NAME,
            "SelectChatThread",
            GLib.Variant("(s)", (t1["id"],)),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        ).unpack()
        sel = json.loads(sel_raw)
        assert sel["id"] == t1["id"]
        assert sel["title"] == "First thread hello"
        assert sel["backend_session_id"] == "agy-conv-uuid-1"
        assert len(sel["messages"]) >= 2

        # Delete second thread
        (del_ok,) = conn.call_sync(
            DAEMON_BUS_NAME,
            "/org/muta/AiDesktop/Daemon",
            DAEMON_BUS_NAME,
            "DeleteChatThread",
            GLib.Variant("(s)", (t2["id"],)),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        ).unpack()
        assert del_ok is True

        # Verify persistence across ChatStore reload
        from muta_daemon.chat_store import ChatStore

        reloaded = ChatStore(path=tmp_path / "chats.json")
        assert reloaded.active_id == t1["id"]
        t1_reloaded = reloaded.get_thread(t1["id"])
        assert t1_reloaded is not None
        assert t1_reloaded["backend_session_id"] == "agy-conv-uuid-1"
    finally:
        daemon.stop()
        GLib.idle_add(loop.quit)
        thread.join(timeout=3.0)
