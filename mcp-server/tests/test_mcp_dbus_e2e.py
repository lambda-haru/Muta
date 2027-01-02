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
        enforce_dbus_caller_auth=False,
        allow_headless_fallback=True,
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

        # 8. Synthetic A11y snapshot -> GetA11yRefBounds & ReadA11yText over D-Bus
        from muta_daemon.a11y import A11yNode
        from muta_daemon.agent_driver import (
            AGENT_DBUS_PROXY_COMPOSITOR_METHODS,
            AGENT_DBUS_PROXY_DAEMON_METHODS,
        )

        assert "ReadA11yText" in AGENT_DBUS_PROXY_DAEMON_METHODS
        assert "CopyTextFromWindow" in AGENT_DBUS_PROXY_COMPOSITOR_METHODS

        long_body = "Line 1: \\frac{a}{b}\n" + ("数理工学テキスト " * 30)
        root = A11yNode(
            ref="e1",
            role="frame",
            name="Editor",
            bounds=[0, 0, 600, 400],
            children=[
                A11yNode(ref="e2", role="push button", name="Save", bounds=[20, 40, 80, 30]),
                A11yNode(ref="e3", role="text", name="Doc", bounds=[20, 80, 500, 300], text_preview=long_body),
            ],
        )
        sid, _, _ = daemon.a11y.build_snapshot_from_nodes(999, root)
        assert bridge.get_a11y_ref_bounds(999, sid, "e2") == [20, 40, 80, 30]
        read_res = json.loads(mcp_server.desktop_read_window_text(999, snapshot_id=sid, ref="e3"))
        assert read_res["text"] == long_body
        assert read_res["char_count"] == len(long_body)
        read_numbered = json.loads(
            mcp_server.desktop_read_window_text(
                999, snapshot_id=sid, ref="e3", line_numbers=True, start_line=1, end_line=1
            )
        )
        assert read_numbered["text"] == "1: Line 1: \\frac{a}{b}"
        assert read_numbered["total_lines"] == 2
        # Missing window_id for copy_from_window returns ERR_INVALID_ARGUMENT cleanly
        copy_missing = json.loads(mcp_server.desktop_clipboard(action="copy_from_window"))
        assert copy_missing["error_code"] == "ERR_INVALID_ARGUMENT"

        # MCP desktop_clipboard(copy_from_window, line_numbers=True) & desktop_edit_window_text E2E
        orig_copy = bridge.copy_text_from_window
        orig_key = bridge.inject_key_event
        orig_commit = bridge.commit_text
        sim_buf = {"text": "line A\nline B\nline C\n", "keys": []}
        try:
            bridge.copy_text_from_window = lambda wid, select_all=False: sim_buf["text"]  # type: ignore[method-assign]
            bridge.inject_key_event = lambda wid, kv, pressed: sim_buf["keys"].append((kv, pressed))  # type: ignore[method-assign]

            def _sim_commit(wid: int, txt: str) -> None:
                sim_buf["text"] = txt

            bridge.commit_text = _sim_commit  # type: ignore[method-assign]

            clip_ln = json.loads(
                mcp_server.desktop_clipboard(
                    action="copy_from_window",
                    window_id=999,
                    select_all=True,
                    line_numbers=True,
                    start_line=2,
                    end_line=3,
                )
            )
            assert clip_ln["text"] == "2: line B\n3: line C"
            assert clip_ln["total_lines"] == 3

            edit_ok = json.loads(
                mcp_server.desktop_edit_window_text(
                    999,
                    edits=[{"old_text": "line B", "new_text": "line B (edited)"}],
                )
            )
            assert edit_ok["ok"] is True
            assert edit_ok["verified"] is True
            assert edit_ok["saved"] is False
            assert sim_buf["text"] == "line A\nline B (edited)\nline C\n"
            assert (ord("s"), True) not in sim_buf["keys"]
        finally:
            bridge.copy_text_from_window = orig_copy  # type: ignore[method-assign]
            bridge.inject_key_event = orig_key  # type: ignore[method-assign]
            bridge.commit_text = orig_commit  # type: ignore[method-assign]
        # Named AT-SPI2 action on synthetic node cleanly reports atspi_action_failed (does not crash)
        named_res = json.loads(
            mcp_server.desktop_click_ref(999, sid, "e2", action="view.current-directory-xdg-terminal")
        )
        assert named_res["method"] == "atspi_action_failed"

        # 8b. Transparent window overlay tool over real Session D-Bus (set/add/list/remove/clear + chat toggle)
        assert "SetWindowOverlay" in AGENT_DBUS_PROXY_DAEMON_METHODS
        assert "ClearWindowOverlay" in AGENT_DBUS_PROXY_DAEMON_METHODS
        assert "ListWindowOverlays" in AGENT_DBUS_PROXY_DAEMON_METHODS

        ov_set = json.loads(
            mcp_server.desktop_window_overlay(
                window_id=999,
                action="set",
                items=[
                    {"id": "note1", "type": "text", "x": 20, "y": 24, "text": "ここを確認してください"},
                    {"id": "box1", "type": "rect", "x": 10, "y": 80, "width": 160, "height": 44, "label": "対象"},
                    {"id": "arr1", "type": "arrow", "x1": 20, "y1": 50, "x2": 90, "y2": 80},
                    {
                        "id": "svg1",
                        "type": "image",
                        "x": 200,
                        "y": 20,
                        "svg": '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64"><circle cx="32" cy="32" r="28" fill="#2ec27e"/></svg>',
                    },
                ],
                ttl_ms=30000,
            )
        )
        assert ov_set["ok"] is True
        assert ov_set["item_count"] == 4

        ov_add = json.loads(
            mcp_server.desktop_window_overlay(
                window_id=999,
                action="add",
                items=[
                    {"id": "note1", "type": "text", "x": 20, "y": 24, "text": "更新済み注釈"},
                    {"id": "circ1", "type": "circle", "cx": 120, "cy": 180, "radius": 24},
                ],
            )
        )
        assert ov_add["ok"] is True
        assert ov_add["item_count"] == 5

        ov_list = json.loads(mcp_server.desktop_window_overlay(window_id=999, action="list"))
        assert ov_list["item_count"] == 5
        assert ov_list["overlay_allowed"] is True

        ov_rm = json.loads(
            mcp_server.desktop_window_overlay(window_id=999, action="remove", item_ids=["circ1", "arr1"])
        )
        assert ov_rm["ok"] is True
        assert ov_rm["remaining_count"] == 3

        # Per-chat Custom Instructions toggle OFF blocks new draws via MCP D-Bus
        active_t = daemon.chats.ensure_active()
        daemon.chats.set_thread_instructions(active_t.id, {"allow_overlay": False})
        ov_denied = json.loads(
            mcp_server.desktop_window_overlay(
                window_id=999,
                action="set",
                items=[{"type": "text", "x": 0, "y": 0, "text": "Should be denied"}],
            )
        )
        assert ov_denied["error_code"] == "ERR_PERMISSION_DENIED"
        status_off = json.loads(mcp_server.desktop_get_status())
        assert status_off["policy"]["window_overlay_allowed"] is False

        # Clear still succeeds and re-enabling chat toggle restores draw permission
        ov_clear = json.loads(mcp_server.desktop_window_overlay(window_id=999, action="clear"))
        assert ov_clear["ok"] is True
        assert ov_clear["remaining_count"] == 0
        daemon.chats.set_thread_instructions(active_t.id, {"allow_overlay": None})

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
        assert {d["name"] for d in models_info["drivers"]} == {
            "agy",
            "codex",
            "claude",
            "gemini-api",
            "claude-api",
            "openai-compat",
            "mock",
        }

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

        # Per-session window contexts & Global windows D-Bus roundtrip
        (w_ok,) = conn.call_sync(
            DAEMON_BUS_NAME,
            "/org/muta/AiDesktop/Daemon",
            DAEMON_BUS_NAME,
            "SetChatWindows",
            GLib.Variant(
                "(ss)",
                (
                    t1["id"],
                    json.dumps([
                        {
                            "window_id": 501,
                            "owner": "OWNER_SHARED",
                            "readable": True,
                            "app_id": "com.microsoft.VSCode",
                            "title": "main.tex",
                            "login_session": "sess_a",
                        }
                    ]),
                ),
            ),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        ).unpack()
        assert w_ok is True
        (g_ok,) = conn.call_sync(
            DAEMON_BUS_NAME,
            "/org/muta/AiDesktop/Daemon",
            DAEMON_BUS_NAME,
            "SetGlobalWindows",
            GLib.Variant(
                "(s)",
                (
                    json.dumps([
                        {
                            "window_id": 601,
                            "owner": "OWNER_AI",
                            "readable": True,
                            "app_id": "org.mozilla.firefox",
                            "title": "Reference",
                            "login_session": "sess_a",
                        }
                    ]),
                ),
            ),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        ).unpack()
        assert g_ok is True
        (g_raw,) = conn.call_sync(
            DAEMON_BUS_NAME,
            "/org/muta/AiDesktop/Daemon",
            DAEMON_BUS_NAME,
            "GetGlobalWindows",
            None,
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        ).unpack()
        assert json.loads(g_raw)[0]["window_id"] == 601
        (t1_after_raw,) = conn.call_sync(
            DAEMON_BUS_NAME,
            "/org/muta/AiDesktop/Daemon",
            DAEMON_BUS_NAME,
            "GetChatThread",
            GLib.Variant("(s)", (t1["id"],)),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        ).unpack()
        assert json.loads(t1_after_raw)["window_contexts"][0]["window_id"] == 501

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

        # 11. Boost Mode state, LaunchApp gating, screen redaction, and resource notifications
        boost_initial = json.loads(mcp_server.resource_boost())
        assert boost_initial["active"] is False
        assert boost_initial["sandbox_mode"] == "follow_policy"

        # LaunchApp denied while Boost OFF
        launch_denied = json.loads(mcp_server.desktop_launch_app(command="true"))
        assert launch_denied["error_code"] == "ERR_PERMISSION_DENIED"

        # Enable Boost via D-Bus, verify resource & paused gating
        conn.call_sync(
            DAEMON_BUS_NAME,
            "/org/muta/AiDesktop/Daemon",
            DAEMON_BUS_NAME,
            "SetBoostState",
            GLib.Variant("(bb)", (True, True)),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        )
        launch_paused = json.loads(mcp_server.desktop_launch_app(command="true"))
        assert launch_paused["error_code"] == "ERR_PAUSED_BY_USER"

        # Unpause Boost & verify muta-settings is ALWAYS blocked even in unrestricted mode
        pol_u = policy.config.to_dict()
        pol_u["boost"] = {"sandbox_mode": "unrestricted"}
        policy.update_from_dict(pol_u)
        conn.call_sync(
            DAEMON_BUS_NAME,
            "/org/muta/AiDesktop/Daemon",
            DAEMON_BUS_NAME,
            "SetBoostState",
            GLib.Variant("(bb)", (True, False)),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        )
        boost_on = json.loads(mcp_server.resource_boost())
        assert boost_on == {"active": True, "paused": False, "sandbox_mode": "unrestricted"}

        launch_protected = json.loads(mcp_server.desktop_launch_app(app_id="org.muta.AiDesktop.Settings"))
        assert launch_protected["error_code"] == "ERR_PERMISSION_DENIED"

        launch_ok = json.loads(mcp_server.desktop_launch_app(command="/bin/true"))
        assert launch_ok["ok"] is True
        assert launch_ok["sandbox_mode"] == "unrestricted"

        # Power state D-Bus query
        clamshell, disp_off = conn.call_sync(
            DAEMON_BUS_NAME,
            "/org/muta/AiDesktop/Daemon",
            DAEMON_BUS_NAME,
            "GetPowerState",
            None,
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        ).unpack()
        assert clamshell is False and disp_off is False

        # Protected-window screenshot redaction (muta-settings rect blacked out)
        import base64
        import io
        from PIL import Image

        raw_img = Image.new("RGB", (60, 40), (255, 255, 255))
        raw_buf = io.BytesIO()
        raw_img.save(raw_buf, format="PNG")
        b64_redacted, mime = mcp_server._redact_protected_rects_png(
            raw_buf.getvalue(),
            [{"x": 10, "y": 5, "width": 20, "height": 15}],
            output_format="png",
        )
        assert mime == "image/png"
        out_img = Image.open(io.BytesIO(base64.b64decode(b64_redacted)))
        assert out_img.getpixel((15, 10)) == (0, 0, 0)
        assert out_img.getpixel((2, 2)) == (255, 255, 255)

        # Turn Boost OFF cleanly
        conn.call_sync(
            DAEMON_BUS_NAME,
            "/org/muta/AiDesktop/Daemon",
            DAEMON_BUS_NAME,
            "SetBoostState",
            GLib.Variant("(bb)", (False, False)),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        )
        assert json.loads(mcp_server.resource_boost())["active"] is False

        # Verify GUI actions recorded into audit.jsonl (SEC-02)
        audit_entries = audit.tail(limit=100)
        assert any(e.get("category") == "gui" and e.get("action") == "batch_actions" for e in audit_entries)
    finally:
        daemon.stop()
        GLib.idle_add(loop.quit)
        thread.join(timeout=3.0)


def test_dbus_caller_auth_blocks_untrusted_management_and_mcp_enforces_gui_policy(tmp_path: Path) -> None:
    """SEC-10 & SEC-02: Privileged Daemon D-Bus methods reject untrusted callers; MCP enforces GUI policy."""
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
        enforce_dbus_caller_auth=True,
        allow_headless_fallback=True,
    )
    daemon.start()

    thread = threading.Thread(target=loop.run, daemon=True)
    thread.start()

    try:
        bridge = MutaDBusBridge()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not bridge._has_owner(DAEMON_BUS_NAME):
            time.sleep(0.05)
        assert bridge._has_owner(DAEMON_BUS_NAME)
        mcp_server.set_bridge(bridge)

        # Separate untrusted peer process must be rejected on privileged management methods (SEC-10)
        import subprocess
        import sys

        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                """
import json
from gi.repository import Gio, GLib
conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
results = {}
for method, sig, vals in (
    ("SetPolicyProfile", "(s)", ("autonomous",)),
    ("SetBoostState", "(bb)", (True, False)),
    ("SetProviderApiKey", "(ss)", ("gemini", "stolen-key")),
    ("SetAgentDriver", "(s)", ("mock",)),
    ("ResolveApproval", "(sbs)", ("req_fake", True, "{}")),
    ("SetChatWindows", "(ss)", ("chat_1", "[]")),
    ("SetGlobalWindows", "(s)", ("[]",)),
):
    try:
        conn.call_sync(
            "org.muta.AiDesktop.Daemon",
            "/org/muta/AiDesktop/Daemon",
            "org.muta.AiDesktop.Daemon",
            method,
            GLib.Variant(sig, vals),
            None,
            Gio.DBusCallFlags.NONE,
            3000,
            None,
        )
        results[method] = "ALLOWED"
    except GLib.Error as exc:
        results[method] = exc.message or str(exc)
print(json.dumps(results))
""",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        probe_res = json.loads(probe.stdout.strip())
        for method, msg in probe_res.items():
            assert "ERR_PERMISSION_DENIED" in msg, f"Privileged method {method} was not rejected: {msg}"

        # Non-privileged MCP calls still work and enforce sensitive shortcuts / protected apps (SEC-02)
        status_res = json.loads(mcp_server.desktop_get_status())
        assert status_res["boost"]["active"] is False
        assert status_res["policy"]["profile"] == "balanced"
        assert isinstance(status_res["allowed_dirs"], list)
        assert isinstance(status_res["console_sessions"], list)

        shortcut_res = json.loads(mcp_server.desktop_key_event(1234, ["Control_L", "q"]))
        assert shortcut_res["error_code"] == "ERR_APPROVAL_REQUIRED"

        global_sc_res = json.loads(mcp_server.desktop_global_shortcut(["Alt_L", "F4"]))
        assert global_sc_res["error_code"] == "ERR_APPROVAL_REQUIRED"

        pw_read_res = json.loads(mcp_server.desktop_get_a11y_tree(1234, app_id="org.keepassxc.KeePassXC"))
        assert pw_read_res["error_code"] == "ERR_PERMISSION_DENIED"

        pw_text_res = json.loads(mcp_server.desktop_read_window_text(1234, app_id="org.keepassxc.KeePassXC"))
        assert pw_text_res["error_code"] == "ERR_PERMISSION_DENIED"

        # Audit log captured both dbus_auth denials and gui policy enforcement
        entries = audit.tail(limit=50)
        assert any(e.get("category") == "dbus_auth" and e.get("decision") == "deny" for e in entries)
        assert any(e.get("category") == "gui" and e.get("action") == "key_event" for e in entries)
    finally:
        daemon.stop()
        GLib.idle_add(loop.quit)
        thread.join(timeout=3.0)
