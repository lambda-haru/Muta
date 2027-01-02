"""Comprehensive tests for Autonomous Task Mode, HITL Ask-User, Mid-Run Queue/Steer,
Parallel Thread Orchestration, Console Concurrency, Full History Pagination,
LLM Context Compaction, and Inactivity TTL Auto-Deletion.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import Any

from gi.repository import GLib

from muta_daemon import agent_driver
from muta_daemon.agent_driver import (
    AGENT_DBUS_PROXY_COMPOSITOR_METHODS,
    AGENT_DBUS_PROXY_DAEMON_METHODS,
    AgyCliDriver,
    AgentDriver,
    AgentDriverRegistry,
    ClaudeCliDriver,
    CodexCliDriver,
    GeminiApiDriver,
    RunControl,
    build_cli_agent_bwrap_argv,
)
from muta_daemon.audit import AuditLogger
from muta_daemon.chat_store import ChatStore
from muta_daemon.console import ConsoleManager
from muta_daemon.dbus_service import DAEMON_BUS_NAME, MutaDaemonService, _PRIVILEGED_DBUS_METHODS
from muta_daemon.i18n import _STRINGS
from muta_daemon.instructions import (
    ChatThreadInstructions,
    InstructionsEngine,
    compose_prompt,
    resolve_autonomous_mode,
)
from muta_daemon.policy import PolicyEngine
from muta_daemon.thread_orchestrator import ChatThreadOrchestrator


# ---------------------------------------------------------------------------
# 1. Policy, Instructions & i18n
# ---------------------------------------------------------------------------


def test_policy_autonomy_fields_roundtrip_clamping_and_profile_preservation(tmp_path: Path) -> None:
    pol_path = tmp_path / "policy.toml"
    pe = PolicyEngine(pol_path)
    assert pe.config.agent.autonomous_default is False
    assert pe.config.agent.max_parallel_threads == 3
    assert pe.config.agent.history_ttl_days == 30

    d = pe.config.to_dict()
    d["agent"]["autonomous_default"] = True
    d["agent"]["max_parallel_threads"] = 99  # clamped to 10
    d["agent"]["history_ttl_days"] = 99999  # clamped to 3650
    pe.update_from_dict(d)

    assert pe.config.agent.autonomous_default is True
    assert pe.config.agent.max_parallel_threads == 10
    assert pe.config.agent.history_ttl_days == 3650

    # Reload from TOML verifies persistence
    pe2 = PolicyEngine(pol_path)
    assert pe2.config.agent.autonomous_default is True
    assert pe2.config.agent.max_parallel_threads == 10
    assert pe2.config.agent.history_ttl_days == 3650

    # Switching profiles preserves user's autonomy/parallel/TTL preferences
    pe2.set_profile("strict")
    assert pe2.config.agent.autonomous_default is True
    assert pe2.config.agent.max_parallel_threads == 10
    assert pe2.config.agent.history_ttl_days == 3650

    # Clamping lower bounds (max_parallel >= 1, history_ttl_days == 0 disables TTL)
    d2 = pe2.config.to_dict()
    d2["agent"]["max_parallel_threads"] = 0
    d2["agent"]["history_ttl_days"] = 0
    pe2.update_from_dict(d2)
    assert pe2.config.agent.max_parallel_threads == 1
    assert pe2.config.agent.history_ttl_days == 0


def test_autonomous_instructions_resolution_prompt_and_i18n(tmp_path: Path) -> None:
    assert resolve_autonomous_mode(False, None) is False
    assert resolve_autonomous_mode(True, None) is True
    assert resolve_autonomous_mode(False, ChatThreadInstructions(autonomous_mode=True)) is True
    assert resolve_autonomous_mode(True, ChatThreadInstructions(autonomous_mode=False)) is False
    assert resolve_autonomous_mode(True, ChatThreadInstructions(autonomous_mode=None)) is True

    ie = InstructionsEngine(tmp_path / "instructions.toml")
    prompt_on = compose_prompt(
        ie.config,
        attached_window_ids=[42],
        driver_kind="api",
        autonomous_mode=True,
        boost_active=False,
        overlay_allowed=True,
    ).system_prompt
    assert "AUTONOMOUS TASK MODE IS ACTIVE" in prompt_on
    assert "desktop_ask_user" in prompt_on
    assert "chat_report_progress" in prompt_on

    prompt_off = compose_prompt(
        ie.config,
        attached_window_ids=[],
        driver_kind="cli",
        autonomous_mode=False,
    ).system_prompt
    assert "AUTONOMOUS TASK MODE IS ACTIVE" not in prompt_off
    assert "desktop_ask_user" in prompt_off

    # Settings UI i18n keys must exist for both Japanese and English
    for key in (
        "plat.group.autonomy",
        "plat.autonomous.title",
        "plat.max_parallel.title",
        "plat.history_ttl.title",
    ):
        assert key in _STRINGS, f"Missing i18n key: {key}"
        assert _STRINGS[key]["ja"] and _STRINGS[key]["en"]


# ---------------------------------------------------------------------------
# 2. Full History Retention, Pagination & Inactivity TTL
# ---------------------------------------------------------------------------


def test_chat_store_unlimited_retention_pagination_pin_and_ttl(tmp_path: Path) -> None:
    store = ChatStore(tmp_path / "chats.json")
    t1 = store.create_thread(driver="gemini-api", model="gemini-2.5-pro")

    # Append 260 messages (exceeds legacy 200 cap — all must be preserved)
    for i in range(260):
        role = "user" if i % 2 == 0 else "assistant"
        log = [{"kind": "step", "text": f"step {i}", "timestamp": "12:00"}] if role == "assistant" else None
        store.append_message(t1.id, role, f"msg-{i}", activity_log=log)

    loaded = store.get_thread(t1.id)
    assert loaded is not None
    assert len(loaded["messages"]) == 260
    assert loaded["messages"][-1]["activity_log"][0]["text"] == "step 259"

    # Pagination: latest 50 then previous 50
    page1 = store.get_thread_messages_page(t1.id, before_index=-1, limit=50)
    assert page1["total_count"] == 260
    assert page1["start_index"] == 210
    assert page1["end_index"] == 260
    assert page1["has_more"] is True
    assert len(page1["messages"]) == 50
    assert page1["messages"][0]["text"] == "msg-210"
    assert page1["messages"][-1]["text"] == "msg-259"

    page2 = store.get_thread_messages_page(t1.id, before_index=210, limit=50)
    assert page2["start_index"] == 160
    assert page2["end_index"] == 210
    assert page2["has_more"] is True
    assert page2["messages"][0]["text"] == "msg-160"

    # Compaction metadata persists without altering display messages
    assert store.set_thread_compaction(t1.id, "Summary of early turns", 180) is True
    t1_reloaded = ChatStore(tmp_path / "chats.json").get_thread_obj(t1.id)
    assert t1_reloaded is not None
    assert len(t1_reloaded.messages) == 260
    assert t1_reloaded.compacted_summary == "Summary of early turns"
    assert t1_reloaded.compacted_up_to == 180

    # TTL pruning: create 4 threads (expired, pinned-expired, protected-expired, recent)
    now = time.time()
    old_ts = now - (35 * 86400)
    near_ts = now - (26 * 86400)

    t_expired = store.create_thread()
    store.append_message(t_expired.id, "user", "old inactive")
    t_pinned = store.create_thread()
    store.append_message(t_pinned.id, "user", "old pinned")
    store.set_thread_pinned(t_pinned.id, True)
    t_protected = store.create_thread()
    store.append_message(t_protected.id, "user", "old running")
    t_near = store.create_thread()
    store.append_message(t_near.id, "user", "expiring soon")

    # Backdate last_used_at directly for deterministic testing
    for tid, ts in (
        (t_expired.id, old_ts),
        (t_pinned.id, old_ts),
        (t_protected.id, old_ts),
        (t_near.id, near_ts),
    ):
        obj = store.get_thread_obj(tid)
        assert obj is not None
        obj.last_used_at = ts

    # Summary exposes expires_in_days for near-expiry unpinned threads and None for pinned
    summaries = {s["id"]: s for s in store.list_threads(ttl_days=30)["threads"]}
    assert summaries[t_pinned.id]["pinned"] is True
    assert summaries[t_pinned.id]["expires_in_days"] is None
    assert summaries[t_near.id]["expires_in_days"] is not None
    assert 3 <= summaries[t_near.id]["expires_in_days"] <= 5

    # TTL = 0 disables deletion completely
    assert store.prune_expired_threads(0, protected_ids={t_protected.id}, now=now) == []

    # TTL = 30 deletes ONLY t_expired (pinned, protected, recent/near remain intact)
    removed = store.prune_expired_threads(30, protected_ids={t_protected.id}, now=now)
    assert removed == [t_expired.id]
    assert store.get_thread(t_expired.id) is None
    assert store.get_thread(t_pinned.id) is not None
    assert store.get_thread(t_protected.id) is not None
    assert store.get_thread(t_near.id) is not None

    # Viewing/selecting t_near refreshes last_used_at so it won't expire next week
    store.select_thread(t_near.id)
    near_obj = store.get_thread_obj(t_near.id)
    assert near_obj is not None
    assert near_obj.last_used_at >= now - 1.0


# ---------------------------------------------------------------------------
# 3. Console Parallel Safety (Deferred Reconfigure While Busy)
# ---------------------------------------------------------------------------


def test_console_manager_defers_reconfigure_for_busy_session(tmp_path: Path) -> None:
    policy = PolicyEngine(tmp_path / "policy.toml")
    work = tmp_path / "work"
    work.mkdir()
    policy.set_allowed_dirs([(str(work), "rw")])
    mgr = ConsoleManager(policy, AuditLogger(tmp_path / "audit.jsonl"), use_bwrap=False)
    try:
        # Warm up session A and session B
        r1 = mgr.exec("thread_A", "echo hi_a", timeout_ms=5000)
        r2 = mgr.exec("thread_B", "echo hi_b", timeout_ms=5000)
        assert r1.exit_code == 0 and "hi_a" in r1.stdout
        assert r2.exit_code == 0 and "hi_b" in r2.stdout

        sess_a_before = mgr.get_or_create("thread_A")
        sess_b_before = mgr.get_or_create("thread_B")

        # Start a slow command in thread_A so it is actively busy
        res_holder: dict[str, Any] = {}
        started = threading.Event()

        def _run_slow() -> None:
            started.set()
            res_holder["res"] = mgr.exec("thread_A", "sleep 0.4; echo done_a", timeout_ms=5000)

        t = threading.Thread(target=_run_slow)
        t.start()
        started.wait(2.0)
        # Wait briefly until thread_A actually acquires its exec lock
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not sess_a_before.is_busy():
            time.sleep(0.02)
        assert sess_a_before.is_busy() is True
        assert sess_b_before.is_busy() is False

        # Trigger policy reconfigure (simulating another thread approving a new mount dir)
        extra_dir = tmp_path / "extra"
        extra_dir.mkdir()
        policy.set_allowed_dirs([(str(work), "rw"), (str(extra_dir), "ro")])

        # Idle thread_B was immediately rebuilt into a fresh session; busy thread_A was spared & marked pending
        assert mgr._sessions["thread_B"] is not sess_b_before
        assert mgr._sessions["thread_A"] is sess_a_before
        assert sess_a_before._pending_reconfigure is True

        # thread_A finishes its in-flight command cleanly without being killed!
        t.join(timeout=5.0)
        assert res_holder["res"].exit_code == 0
        assert "done_a" in res_holder["res"].stdout

        # Next get_or_create on now-idle thread_A lazily recreates the session with fresh mounts
        sess_a_after = mgr.get_or_create("thread_A")
        assert sess_a_after is not sess_a_before
        assert sess_a_after._pending_reconfigure is False
    finally:
        mgr.close_all()


# ---------------------------------------------------------------------------
# 4. API & CLI Drivers: Autonomy, Parallel Tool Calls, Pause Wait, Steer, Compaction
# ---------------------------------------------------------------------------


def test_api_driver_parallel_tools_pause_resume_steer_and_compaction(monkeypatch: Any) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("MUTA_HISTORY_COMPACT_CHARS", "500")

    # Track concurrency of tool calls inside a single turn
    active_tools = 0
    max_concurrent = 0
    tool_lock = threading.Lock()
    pause_attempts = 0
    unpause_called = threading.Event()
    compactions: list[tuple[str, int]] = []
    progress_events: list[dict[str, Any]] = []
    queued_messages = [{"id": "q1", "text": "Also summarize in 1 line"}]

    def tool_exec(name: str, args: dict[str, Any]) -> Any:
        nonlocal active_tools, max_concurrent, pause_attempts
        if name == "slow_tool":
            with tool_lock:
                active_tools += 1
                max_concurrent = max(max_concurrent, active_tools)
            time.sleep(0.08)
            with tool_lock:
                active_tools -= 1
            return {"ok": True, "tag": args.get("tag")}
        if name == "paused_tool":
            pause_attempts += 1
            if pause_attempts == 1:
                return {"error_code": "ERR_PAUSED_BY_USER", "message": "User paused window"}
            return {"ok": True, "resumed": True}
        return {"ok": True}

    turn_calls: list[dict[str, Any]] = []

    class _FakeSseResp:
        def __init__(self, parts: list[dict[str, Any]]) -> None:
            chunk = {"candidates": [{"content": {"parts": parts}, "finishReason": "STOP"}]}
            self._lines = [f"data: {json.dumps(chunk)}\n".encode("utf-8")]
            self._raw = json.dumps(chunk).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __iter__(self) -> Any:
            return iter(self._lines)

        def __enter__(self) -> "_FakeSseResp":
            return self

        def __exit__(self, *_a: Any) -> None:
            pass

    def fake_urlopen(req: Any, timeout: int = 90) -> _FakeSseResp:
        payload = json.loads(req.data.decode("utf-8"))
        turn_calls.append(payload)
        # Compaction call uses a single summarization prompt without tools
        if "tools" not in payload:
            return _FakeSseResp([{"text": "COMPACTED_SUMMARY_OK"}])
        step = sum(1 for p in turn_calls if "tools" in p)
        if step == 1:
            return _FakeSseResp([
                {"text": "Checking two sources in parallel."},
                {"functionCall": {"name": "slow_tool", "args": {"tag": "A"}}},
                {"functionCall": {"name": "slow_tool", "args": {"tag": "B"}}},
            ])
        if step == 2:
            # Trigger ERR_PAUSED_BY_USER -> should wait_for_unpause and retry in autonomous mode
            return _FakeSseResp([
                {"functionCall": {"name": "paused_tool", "args": {"window_id": 77}}},
            ])
        if step == 3:
            # Should see the mid-run queued follow-up injected before producing final reply!
            all_texts = json.dumps(payload)
            assert "Also summarize in 1 line" in all_texts
            return _FakeSseResp([{"text": "All tasks completed autonomously!"}])
        return _FakeSseResp([{"text": "unexpected"}])

    monkeypatch.setattr(agent_driver.urllib.request, "urlopen", fake_urlopen)

    drv = GeminiApiDriver(tool_executor=tool_exec)
    drv.set_model("gemini-2.5-flash")

    # Seed long history (>500 chars across 16 turns) to trigger automatic compaction
    long_hist = [
        {"role": "user" if i % 2 == 0 else "assistant", "text": f"Long historical turn {i}: " + ("x" * 60)}
        for i in range(16)
    ]
    drv.set_session_context("", long_hist)

    def _drain(immediate: bool) -> list[dict[str, Any]]:
        if not queued_messages:
            return []
        # Drain right after step 2 finishes (once ERR_PAUSED_BY_USER was handled & resumed)
        if unpause_called.is_set() or immediate:
            out = list(queued_messages)
            queued_messages.clear()
            return out
        return []

    def _wait_unpause(wid: int, _is_stopped: Any) -> bool:
        assert wid == 77
        unpause_called.set()
        return True

    ctrl = RunControl(
        thread_id="t_auto",
        autonomous_mode=True,
        drain_queued_messages=_drain,
        on_progress=progress_events.append,
        on_compaction=lambda s, u: compactions.append((s, u)),
        wait_for_unpause=_wait_unpause,
    )
    drv.set_run_control(ctrl)

    replies: list[tuple[str, str, dict[str, Any]]] = []
    done = threading.Event()

    def _on_msg(role: str, text: str, meta: dict[str, Any]) -> None:
        replies.append((role, text, meta))
        if role == "assistant" or meta.get("status") == "error":
            done.set()

    drv.submit("Research and summarize", [77], _on_msg)
    assert done.wait(5.0), f"Timed out; replies={replies}"

    # 1. Parallel tool execution ran concurrently
    assert max_concurrent == 2
    # 2. ERR_PAUSED_BY_USER waited and reported resume cleanly to model
    assert unpause_called.is_set()
    assert pause_attempts == 1
    # 3. Automatic compaction ran and emitted compacted summary
    assert len(compactions) == 1
    assert compactions[0][0] == "COMPACTED_SUMMARY_OK"
    assert compactions[0][1] > 0
    # 4. Final reply carries persisted activity_log including pause wait & follow-up injection
    assistant_msgs = [r for r in replies if r[0] == "assistant"]
    assert len(assistant_msgs) == 1, f"Expected assistant reply, got: {replies}"
    assert assistant_msgs[0][1] == "All tasks completed autonomously!"
    act_log = assistant_msgs[0][2].get("activity_log")
    assert isinstance(act_log, list) and len(act_log) >= 3
    assert any(item.get("kind") == "paused_wait" for item in act_log)
    assert any("Also summarize in 1 line" in str(item.get("text") or "") for item in act_log)


def test_cli_drivers_streaming_parser_bwrap_thread_env_and_codex_resume(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # 1. bwrap injects per-thread MUTA_THREAD_ID & MUTA_CONSOLE_SESSION_ID
    ws = tmp_path / "ws"
    ws.mkdir()
    bwrap = build_cli_agent_bwrap_argv(
        ["/usr/bin/agy", "-p", "hi"],
        driver_name="agy",
        workspace=ws,
        proxy_sock=tmp_path / "proxy.sock",
        rw_paths=[],
        extra_env_values={
            "MUTA_THREAD_ID": "thr_99",
            "MUTA_CONSOLE_SESSION_ID": "thread_thr_99",
        },
    )
    assert "MUTA_THREAD_ID" in bwrap and bwrap[bwrap.index("MUTA_THREAD_ID") + 1] == "thr_99"
    assert "MUTA_CONSOLE_SESSION_ID" in bwrap and bwrap[bwrap.index("MUTA_CONSOLE_SESSION_ID") + 1] == "thread_thr_99"

    # 2. Stream JSONL parser across agy / claude / codex shapes
    st_agy: dict[str, Any] = {}
    prog_agy: list[tuple[str, str, str]] = []
    assert agent_driver._parse_cli_stream_event(
        json.dumps({"type": "tool_use", "name": "desktop_list_windows"}),
        st_agy,
        lambda k, m, t: prog_agy.append((k, m, t)),
    ) is True
    assert prog_agy and prog_agy[0][0] == "tool"
    assert agent_driver._parse_cli_stream_event(
        json.dumps({"type": "result", "conversation_id": "conv-42", "response": "Done from agy"}),
        st_agy,
        lambda k, m, t: prog_agy.append((k, m, t)),
    ) is True
    assert st_agy["session_id"] == "conv-42"
    assert st_agy["final_text"] == "Done from agy"

    st_cl: dict[str, Any] = {}
    prog_cl: list[tuple[str, str, str]] = []
    assert agent_driver._parse_cli_stream_event(
        json.dumps({
            "type": "assistant",
            "session_id": "cl-1",
            "message": {
                "content": [
                    {"type": "text", "text": "Inspecting desktop"},
                    {"type": "tool_use", "name": "console_exec"},
                ]
            },
        }),
        st_cl,
        lambda k, m, t: prog_cl.append((k, m, t)),
    ) is True
    assert st_cl["session_id"] == "cl-1"
    assert any(t == "console_exec" for _, _, t in prog_cl)

    st_cdx: dict[str, Any] = {}
    prog_cdx: list[tuple[str, str, str]] = []
    assert agent_driver._parse_cli_stream_event(
        json.dumps({"type": "thread.started", "thread_id": "cdx-7"}),
        st_cdx,
        lambda k, m, t: prog_cdx.append((k, m, t)),
    ) is True
    assert st_cdx["session_id"] == "cdx-7"
    assert agent_driver._parse_cli_stream_event(
        json.dumps({
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "Codex completed summary"},
        }),
        st_cdx,
        lambda k, m, t: prog_cdx.append((k, m, t)),
    ) is True
    assert st_cdx["final_text"] == "Codex completed summary"

    # 3. Codex CLI uses `codex exec resume [OPTIONS] <sid> <prompt>` with --skip-git-repo-check & --json
    codex = CodexCliDriver(codex_home=tmp_path / ".codex", workspace_dir=ws, use_bwrap=False)
    captured: list[str] = []
    monkeypatch.setattr(agent_driver.shutil, "which", lambda n: "/usr/bin/codex" if n == "codex" else None)
    monkeypatch.setattr(codex, "_run_subprocess", lambda argv, *_a, **_kw: captured.extend(argv))
    codex.set_session_context("cdx-7", [])
    codex.submit("Continue step 2", [], lambda *_a: None)
    assert captured[1:3] == ["exec", "resume"]
    assert "--skip-git-repo-check" in captured
    assert "--dangerously-bypass-approvals-and-sandbox" in captured
    assert "--json" in captured
    assert captured[-2:] == ["cdx-7", "Continue step 2"]


def test_agy_stream_json_envelope_extracts_clean_markdown_and_never_leaks_raw_ndjson(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Verify real `agy --output-format stream-json` envelope (`event` + nested `step_update`/`result`)."""
    import io

    ws = tmp_path / "ws"
    ws.mkdir()

    expected_md = (
        "TransformerやLLMの仕組みをまとめました。\n\n"
        "### 参考資料\n"
        "1. **Attention Is All You Need**\n"
        "   https://arxiv.org/abs/1706.03762"
    )
    ndjson_lines = [
        json.dumps({
            "event": "step_update",
            "step_update": {
                "conversation_id": "37acf9fe-034d-431b-9294-0f8c8e09d55b",
                "step_index": 5,
                "state": "ACTIVE",
                "step_type": "mcp_tool",
                "tool_name": "desktop_capture_window",
                "args": {"window_id": 42},
            },
        }),
        json.dumps({
            "event": "step_update",
            "step_update": {
                "conversation_id": "37acf9fe-034d-431b-9294-0f8c8e09d55b",
                "step_index": 5,
                "state": "DONE",
                "step_type": "mcp_tool",
                "tool_name": "desktop_capture_window",
            },
        }),
        json.dumps({
            "event": "step_update",
            "step_update": {
                "conversation_id": "37acf9fe-034d-431b-9294-0f8c8e09d55b",
                "step_index": 31,
                "state": "ACTIVE",
                "step_type": "agent_response",
                "text_delta": "TransformerやLLMの仕組みをまとめました。\n\n",
            },
        }),
        json.dumps({
            "event": "step_update",
            "step_update": {
                "conversation_id": "37acf9fe-034d-431b-9294-0f8c8e09d55b",
                "step_index": 31,
                "state": "DONE",
                "step_type": "agent_response",
                "text_delta": "\n",
                "duration_seconds": 3.48,
            },
        }),
        json.dumps({
            "event": "result",
            "result": {
                "conversation_id": "37acf9fe-034d-431b-9294-0f8c8e09d55b",
                "status": "SUCCESS",
                "response": expected_md + "\n",
                "duration_seconds": 44.0,
                "num_turns": 1,
            },
        }),
    ]

    class _FakeProc:
        def __init__(self, lines: list[str], rc: int = 0) -> None:
            self.stdout = io.StringIO("\n".join(lines) + "\n")
            self.stderr = io.StringIO("")
            self.returncode = rc

        def poll(self) -> int:
            return self.returncode

        def wait(self) -> int:
            return self.returncode

        def terminate(self) -> None:
            pass

    monkeypatch.setattr(agent_driver.shutil, "which", lambda n: "/usr/bin/agy" if n == "agy" else None)
    monkeypatch.setattr(agent_driver.subprocess, "Popen", lambda *_a, **_kw: _FakeProc(ndjson_lines, 0))

    agy = AgyCliDriver(workspace_dir=ws, use_bwrap=False)
    events: list[tuple[str, str, dict[str, Any]]] = []
    done = threading.Event()

    def _on_msg(role: str, text: str, meta: dict[str, Any]) -> None:
        events.append((role, text, meta))
        if role == "assistant" or meta.get("status") == "error":
            done.set()

    agy.submit("LLMについてまとめて", [42], _on_msg)
    assert done.wait(5.0)

    assistant_msgs = [e for e in events if e[0] == "assistant"]
    assert len(assistant_msgs) == 1
    reply_text = assistant_msgs[0][1]
    reply_meta = assistant_msgs[0][2]
    assert reply_text == expected_md
    assert '{"event"' not in reply_text
    assert reply_meta.get("backend_session_id") == "37acf9fe-034d-431b-9294-0f8c8e09d55b"
    # Tool step was deduplicated (step_index=5 emitted once, not twice for ACTIVE+DONE)
    act_log = reply_meta.get("activity_log") or []
    tool_entries = [item for item in act_log if item.get("kind") == "tool"]
    assert len(tool_entries) == 1
    assert tool_entries[0]["tool"] == "desktop_capture_window"

    # Error-only NDJSON stream must NEVER dump raw JSON lines into an assistant bubble
    err_lines = [
        json.dumps({"event": "result", "result": {"status": "ERROR", "error": "Quota exceeded"}}),
    ]
    monkeypatch.setattr(agent_driver.subprocess, "Popen", lambda *_a, **_kw: _FakeProc(err_lines, 1))
    err_events: list[tuple[str, str, dict[str, Any]]] = []
    err_done = threading.Event()

    def _on_err(role: str, text: str, meta: dict[str, Any]) -> None:
        err_events.append((role, text, meta))
        if role == "assistant" or meta.get("status") == "error":
            err_done.set()

    agy.submit("retry", [], _on_err)
    assert err_done.wait(5.0)
    assert not any(r == "assistant" for r, _, _ in err_events)
    err_msgs = [t for r, t, m in err_events if r == "system" and m.get("status") == "error"]
    assert len(err_msgs) == 1
    assert "Quota exceeded" in err_msgs[0]
    assert '{"event"' not in err_msgs[0]


def test_claude_and_codex_stream_json_extract_clean_markdown_and_dedup_tools(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import io

    ws = tmp_path / "ws"
    ws.mkdir()

    class _FakeProc:
        def __init__(self, lines: list[str], rc: int = 0) -> None:
            self.stdout = io.StringIO("\n".join(lines) + "\n")
            self.stderr = io.StringIO("")
            self.returncode = rc

        def poll(self) -> int:
            return self.returncode

        def wait(self) -> int:
            return self.returncode

        def terminate(self) -> None:
            pass

    # 1) Claude Code `--output-format stream-json --verbose`
    claude_lines = [
        json.dumps({"type": "system", "subtype": "init", "session_id": "cl-sess-1"}),
        json.dumps({
            "type": "assistant",
            "session_id": "cl-sess-1",
            "message": {
                "content": [
                    {"type": "tool_use", "id": "tu_1", "name": "mcp__muta-desktop__desktop_list_windows", "input": {}},
                ]
            },
        }),
        json.dumps({
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "[]"}]},
        }),
        json.dumps({
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "session_id": "cl-sess-1",
            "result": "## Summary\n- Item 1\n- Item 2",
        }),
    ]
    monkeypatch.setattr(agent_driver.shutil, "which", lambda n: f"/usr/bin/{n}")
    monkeypatch.setattr(agent_driver.subprocess, "Popen", lambda *_a, **_kw: _FakeProc(claude_lines, 0))
    claude = ClaudeCliDriver(claude_home=tmp_path / ".claude", workspace_dir=ws, use_bwrap=False)
    c_events: list[tuple[str, str, dict[str, Any]]] = []
    c_done = threading.Event()

    def _on_c(role: str, text: str, meta: dict[str, Any]) -> None:
        c_events.append((role, text, meta))
        if role == "assistant" or meta.get("status") == "error":
            c_done.set()

    claude.submit("Summarize", [], _on_c)
    assert c_done.wait(5.0)
    c_asst = [e for e in c_events if e[0] == "assistant"]
    assert len(c_asst) == 1
    assert c_asst[0][1] == "## Summary\n- Item 1\n- Item 2"
    assert c_asst[0][2].get("backend_session_id") == "cl-sess-1"
    assert len([x for x in (c_asst[0][2].get("activity_log") or []) if x.get("kind") == "tool"]) == 1

    # 2) Codex CLI `--json` (deduplicates item.started + item.completed by item.id)
    codex_lines = [
        json.dumps({"type": "thread.started", "thread_id": "cdx-thread-9"}),
        json.dumps({"type": "turn.started"}),
        json.dumps({
            "type": "item.started",
            "item": {"id": "it_1", "type": "mcp_tool_call", "tool": "console_exec", "arguments": {"command": "ls"}},
        }),
        json.dumps({
            "type": "item.completed",
            "item": {"id": "it_1", "type": "mcp_tool_call", "tool": "console_exec", "arguments": {"command": "ls"}},
        }),
        json.dumps({
            "type": "item.completed",
            "item": {"id": "it_2", "type": "agent_message", "text": "### Done\nAll files listed."},
        }),
        json.dumps({"type": "turn.completed"}),
    ]
    monkeypatch.setattr(agent_driver.subprocess, "Popen", lambda *_a, **_kw: _FakeProc(codex_lines, 0))
    codex = CodexCliDriver(codex_home=tmp_path / ".codex", workspace_dir=ws, use_bwrap=False)
    x_events: list[tuple[str, str, dict[str, Any]]] = []
    x_done = threading.Event()

    def _on_x(role: str, text: str, meta: dict[str, Any]) -> None:
        x_events.append((role, text, meta))
        if role == "assistant" or meta.get("status") == "error":
            x_done.set()

    codex.submit("List files", [], _on_x)
    assert x_done.wait(5.0)
    x_asst = [e for e in x_events if e[0] == "assistant"]
    assert len(x_asst) == 1
    assert x_asst[0][1] == "### Done\nAll files listed."
    assert x_asst[0][2].get("backend_session_id") == "cdx-thread-9"
    assert len([x for x in (x_asst[0][2].get("activity_log") or []) if x.get("kind") == "tool"]) == 1

    # 3) Codex `turn.failed` surfaces clean error without leaking JSONL
    codex_err_lines = [
        json.dumps({"type": "thread.started", "thread_id": "cdx-thread-10"}),
        json.dumps({"type": "turn.failed", "error": {"message": "Rate limit reached"}}),
    ]
    monkeypatch.setattr(agent_driver.subprocess, "Popen", lambda *_a, **_kw: _FakeProc(codex_err_lines, 1))
    xe_events: list[tuple[str, str, dict[str, Any]]] = []
    xe_done = threading.Event()

    def _on_xe(role: str, text: str, meta: dict[str, Any]) -> None:
        xe_events.append((role, text, meta))
        if role == "assistant" or meta.get("status") == "error":
            xe_done.set()

    codex.submit("Fail gracefully", [], _on_xe)
    assert xe_done.wait(5.0)
    assert not any(r == "assistant" for r, _, _ in xe_events)
    err_texts = [t for r, t, m in xe_events if r == "system" and m.get("status") == "error"]
    assert len(err_texts) == 1 and "Rate limit reached" in err_texts[0] and '{"type"' not in err_texts[0]


def test_readable_mcp_activity_log_noise_suppression_window_title_and_repeat_collapse(
    tmp_path: Path,
) -> None:
    # 1. Bare `agy` wrapper/internal steps (`call_mcp_tool`, `read_file`, `system_message`, `schedule`)
    #    produce zero noise, while real tool args and narration are clearly formatted.
    st: dict[str, Any] = {}
    prog: list[tuple[str, str, str]] = []
    for idx, noisy_type in enumerate(("read_file", "call_mcp_tool", "system_message", "schedule", "thinking")):
        agent_driver._parse_cli_stream_event(
            json.dumps({
                "event": "step_update",
                "step_update": {"step_index": idx, "state": "ACTIVE", "step_type": noisy_type},
            }),
            st,
            lambda k, m, t: prog.append((k, m, t)),
        )
    # Also ignore internal MCP schema json read even with a path
    agent_driver._parse_cli_stream_event(
        json.dumps({
            "event": "step_update",
            "step_update": {
                "step_index": 9,
                "state": "ACTIVE",
                "step_type": "read_file",
                "args": {"Path": "/home/user/.gemini/antigravity/mcp/muta-desktop/console_exec.json"},
            },
        }),
        st,
        lambda k, m, t: prog.append((k, m, t)),
    )
    assert prog == []

    # Rich human-readable summaries for Muta tools (including Claude's `mcp__muta-desktop__` prefix)
    assert "コマンド実行: sudo apt update" == agent_driver._summarize_tool_call(
        "mcp__muta-desktop__console_exec", {"command": "sudo apt update\nsudo apt upgrade"}
    )
    assert "画面を撮影して確認 (win #101)" == agent_driver._summarize_tool_call(
        "desktop_capture_window", {"window_id": 101}
    )
    assert "連続GUI操作（計2手: クリック→入力） (win #101)" == agent_driver._summarize_tool_call(
        "desktop_batch_actions", {"window_id": 101, "actions": [{"type": "click"}, {"type": "type"}]}
    )

    # 2. Orchestrator enriches `win #<id>` with real window titles, collapses repeated polls,
    #    and deduplicates cross-layer (driver + mcp) observations of the same tool call.
    orch, chats, _comp, _ctrl, _posted = _make_orchestrator(tmp_path)
    t = chats.create_thread()
    rt = orch._get_or_create_rt_locked(t.id)
    rt.state = "running"

    assert orch.report_progress(t.id, "画面を撮影して確認 (win #101)", "tool") is True
    # Duplicate driver observation of the same tool right afterward must NOT become (×2)
    with orch._lock:
        orch._append_progress_locked(
            rt, {"kind": "tool", "text": "画面を撮影して確認 (win #101)"}, source="driver"
        )
    # 3 consecutive MCP polls of console output collapse into a single (×3) entry
    assert orch.report_progress(t.id, "コンソール出力を確認", "tool") is True
    assert orch.report_progress(t.id, "コンソール出力を確認", "tool") is True
    assert orch.report_progress(t.id, "コンソール出力を確認", "tool") is True

    items = orch.get_thread_state(t.id)["progress_items"]
    assert len(items) == 2
    assert items[0]["text"] == "画面を撮影して確認 (「Browser」)"
    assert items[1]["text"] == "コンソール出力を確認 (×3)"
    # Internal helper keys must not leak into serialized payloads
    assert all(not k.startswith("_") for item in items for k in item)


# ---------------------------------------------------------------------------
# 5. Orchestrator: Parallel Runs, Boost Serial, Window Locks, Queue/Steer, HITL Handoff
# ---------------------------------------------------------------------------


class _FakeBlockingDriver(AgentDriver):
    """Deterministic controllable driver for testing orchestrator concurrency & steering."""

    name = "fake"
    label = "Fake"

    def __init__(self, controller: dict[str, Any]) -> None:
        super().__init__()
        self._ctrl = controller
        self._stopped = threading.Event()
        self._steer = threading.Event()

    def clone_for_thread(self, tool_executor: Any = None) -> AgentDriver:
        return _FakeBlockingDriver(self._ctrl)

    def stop(self) -> None:
        self._stopped.set()
        self._steer.set()
        ev = self._ctrl.get("release_events", {}).get(self._run_control.thread_id if self._run_control else "")
        if ev is not None:
            ev.set()

    def trigger_steer(self) -> None:
        self._steer.set()

    def submit(self, prompt: str, attached_window_ids: list[int], on_message: Any) -> None:
        tid = self._run_control.thread_id if self._run_control else "unknown"

        def _worker() -> None:
            self._ctrl.setdefault("started_order", []).append((tid, prompt, list(attached_window_ids)))
            started_ev = self._ctrl.setdefault("started_events", {}).setdefault(tid, threading.Event())
            started_ev.set()

            rel_ev = self._ctrl.setdefault("release_events", {}).setdefault(tid, threading.Event())
            # Wait until released, steered, or stopped
            while not (rel_ev.is_set() or self._stopped.is_set()):
                if self._steer.is_set():
                    self._steer.clear()
                    if self._run_control and self._run_control.drain_queued_messages:
                        drained = self._run_control.drain_queued_messages(True)
                        self._ctrl.setdefault("steered", []).append((tid, drained))
                    break
                time.sleep(0.01)

            if self._stopped.is_set():
                return

            if self._run_control and self._run_control.drain_queued_messages:
                extra = self._run_control.drain_queued_messages(False)
                if extra:
                    self._ctrl.setdefault("appended", []).append((tid, extra))

            on_message("assistant", f"reply:{tid}:{prompt}", {"driver": "fake", "model": "fake"})

        threading.Thread(target=_worker, daemon=True).start()


class _FakeCompositor:
    def __init__(self) -> None:
        self.windows: dict[int, dict[str, Any]] = {
            101: {"window_id": 101, "owner": "OWNER_AI", "readable": True, "paused": False, "title": "Browser"},
            102: {"window_id": 102, "owner": "OWNER_AI", "readable": True, "paused": False, "title": "Editor"},
        }
        self.handoff_calls: list[tuple[int, str, bool, bool]] = []

    def is_available(self) -> bool:
        return True

    def get_window_by_id(self, wid: int) -> dict[str, Any] | None:
        w = self.windows.get(int(wid))
        return dict(w) if w else None

    def set_window_handoff_state(self, wid: int, owner: str, readable: bool, paused: bool) -> bool:
        self.handoff_calls.append((int(wid), owner, bool(readable), bool(paused)))
        if int(wid) in self.windows:
            self.windows[int(wid)]["owner"] = owner
            self.windows[int(wid)]["readable"] = bool(readable)
            self.windows[int(wid)]["paused"] = bool(paused)
            return True
        return False


def _make_orchestrator(
    tmp_path: Path,
    *,
    max_parallel: int = 2,
    boost: list[bool] | None = None,
) -> tuple[ChatThreadOrchestrator, ChatStore, _FakeCompositor, dict[str, Any], list[tuple[str, str, dict[str, Any]]]]:
    policy = PolicyEngine(tmp_path / "policy.toml")
    d = policy.config.to_dict()
    d["agent"]["max_parallel_threads"] = max_parallel
    policy.update_from_dict(d)
    inst = InstructionsEngine(tmp_path / "instructions.toml")
    chats = ChatStore(tmp_path / "chats.json")
    ctrl: dict[str, Any] = {}
    reg = AgentDriverRegistry()
    reg.register("fake", _FakeBlockingDriver(ctrl))
    reg.set_active("fake")
    comp = _FakeCompositor()
    boost_flag = boost if boost is not None else [False]
    posted: list[tuple[str, str, dict[str, Any]]] = []
    states: list[tuple[str, dict[str, Any]]] = []
    ctrl["posted"] = posted
    ctrl["states"] = states

    orch = ChatThreadOrchestrator(
        policy=policy,
        instructions=inst,
        chats=chats,
        agents=reg,
        compositor_getter=lambda: comp,  # type: ignore[arg-type]
        boost_state_getter=lambda: (boost_flag[0], False),
        tool_executor_factory=lambda _tid: (lambda _n, _a: {"ok": True}),
        emit_chat_message=lambda r, t, m: posted.append((r, t, m)),
        emit_thread_state=lambda tid, st: states.append((tid, st)),
        emit_question_requested=lambda qid, tid, p: ctrl.setdefault("q_req", []).append((qid, tid, p)),
        emit_question_resolved=lambda qid, tid: ctrl.setdefault("q_res", []).append((qid, tid)),
    )
    return orch, chats, comp, ctrl, posted


def test_orchestrator_parallel_limit_window_conflicts_boost_serial_and_steer(tmp_path: Path) -> None:
    boost_flag = [False]
    orch, chats, _comp, ctrl, _posted = _make_orchestrator(tmp_path, max_parallel=2, boost=boost_flag)

    t1 = chats.create_thread()
    chats.append_message(t1.id, "user", "seed 1")
    t2 = chats.create_thread()
    chats.append_message(t2.id, "user", "seed 2")
    t3 = chats.create_thread()
    chats.append_message(t3.id, "user", "seed 3")
    assert len({t1.id, t2.id, t3.id}) == 3
    chats.set_thread_windows(t1.id, [{"window_id": 101, "owner": "OWNER_AI", "readable": True}])
    chats.set_thread_windows(t2.id, [{"window_id": 101, "owner": "OWNER_AI", "readable": True}])

    # 1. Start t1 locking window 101
    r1 = orch.submit(t1.id, "task 1", [101])
    assert r1["status"] == "started"
    assert r1["locked_window_ids"] == [101]
    assert ctrl["started_events"][t1.id].wait(2.0)

    # 2. Starting t2 with overlapping window 101 triggers conflict choice in 'ask' mode
    r2_ask = orch.submit(t2.id, "task 2", [101, 102], conflict_mode="ask")
    assert r2_ask["status"] == "window_conflict"
    assert r2_ask["conflicts"][0]["window_id"] == 101
    assert r2_ask["conflicts"][0]["holder_thread_id"] == t1.id
    # Saved window_contexts of idle thread t2 must NOT be deleted!
    assert len(chats.get_thread(t2.id)["window_contexts"]) == 1

    # 3. Starting t2 with conflict_mode='exclude' starts immediately in parallel without window 101!
    r2_excl = orch.submit(t2.id, "task 2", [101, 102], conflict_mode="exclude")
    assert r2_excl["status"] == "started"
    assert r2_excl["locked_window_ids"] == [102]
    assert ctrl["started_events"][t2.id].wait(2.0)

    # 4. Starting t3 exceeds max_parallel=2 -> auto-queued with reason='concurrency_limit'
    r3 = orch.submit(t3.id, "task 3", [])
    assert r3["status"] == "queued"
    assert r3["reason"] == "concurrency_limit"
    assert orch.get_thread_state(t3.id)["state"] == "queued"

    # 5. Mid-run append queue + cancel + immediate steer on t1
    q_a = orch.queue_message(t1.id, "first follow-up")
    q_b = orch.queue_message(t1.id, "delete me")
    q_c = orch.queue_message(t1.id, "later follow-up")
    assert q_a["ok"] and q_b["ok"] and q_c["ok"]
    assert orch.cancel_queued_message(t1.id, q_b["item"]["id"]) is True
    assert len(orch.get_thread_state(t1.id)["queued_messages"]) == 2

    # Immediate steer up to q_a interrupts t1 and drains q_a immediately
    t3_started = ctrl.setdefault("started_events", {}).setdefault(t3.id, threading.Event())
    assert orch.steer_thread(t1.id, q_a["item"]["id"]) is True
    # Wait for t1 to finish (releasing its slot -> t3 should auto-start!)
    assert t3_started.wait(2.0)
    assert any(tid == t1.id and len(items) == 1 and items[0]["text"] == "first follow-up" for tid, items in ctrl["steered"])

    # Stop ONLY t2; t3 remains running!
    assert orch.stop_thread(t2.id) is True
    assert orch.get_thread_state(t2.id)["state"] == "idle"
    assert orch.get_thread_state(t3.id)["state"] == "running"

    # StopAll stops remaining threads
    assert orch.stop_all() >= 1
    assert orch.get_thread_state(t3.id)["state"] == "idle"

    # 6. Boost Mode enforces strict 1-at-a-time serial auto-queue
    boost_flag[0] = True
    ctrl["started_events"].clear()
    ctrl["release_events"].clear()
    b1_started = ctrl["started_events"].setdefault(t1.id, threading.Event())
    b2_started = ctrl["started_events"].setdefault(t2.id, threading.Event())
    rb1 = orch.submit(t1.id, "boost 1", [101])
    assert rb1["status"] == "started"
    assert b1_started.wait(2.0)
    rb2 = orch.submit(t2.id, "boost 2", [102])
    assert rb2["status"] == "queued"
    assert rb2["reason"] == "boost_serial"

    # Releasing boost 1 automatically starts boost 2
    ctrl["release_events"][t1.id].set()
    assert b2_started.wait(2.0)
    orch.stop_all()


def test_orchestrator_ask_user_private_and_shared_handoff_and_cancel(tmp_path: Path) -> None:
    orch, chats, comp, ctrl, _posted = _make_orchestrator(tmp_path)
    t = chats.create_thread()

    # Case A: kind="action" with default keep_readable=False -> OWNER_AI -> OWNER_USER (private), then restore
    res_a: dict[str, Any] = {}

    def _ask_private() -> None:
        res_a["out"] = orch.ask_user(
            t.id,
            {
                "kind": "action",
                "prompt": "Please log in to the website",
                "window_id": 101,
                "keep_readable": False,
            },
        )

    th_a = threading.Thread(target=_ask_private)
    th_a.start()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not ctrl.get("q_req"):
        time.sleep(0.02)
    assert len(ctrl["q_req"]) == 1
    qid_a, tid_a, payload_a = ctrl["q_req"][0]
    assert tid_a == t.id
    assert payload_a["handoff_applied"] is True
    assert payload_a["handoff_target_owner"] == "OWNER_USER"
    # Window 101 is now private OWNER_USER (readable=False)
    assert comp.windows[101]["owner"] == "OWNER_USER"
    assert comp.windows[101]["readable"] is False
    # Protected from TTL pruning while waiting indefinitely
    assert t.id in orch.protected_thread_ids()

    # User completes action -> automatically restores OWNER_AI!
    assert orch.resolve_user_question(qid_a, {"status": "completed", "answer": "Logged in"}) is True
    th_a.join(timeout=2.0)
    assert res_a["out"]["status"] == "completed"
    assert res_a["out"]["answer"] == "Logged in"
    assert comp.windows[101]["owner"] == "OWNER_AI"
    assert comp.windows[101]["readable"] is True

    # Case B: kind="action" with keep_readable=True -> OWNER_AI -> OWNER_SHARED (paused), cancel restores OWNER_AI
    res_b: dict[str, Any] = {}

    def _ask_shared() -> None:
        res_b["out"] = orch.ask_user(
            t.id,
            {
                "kind": "action",
                "prompt": "Please select the target file",
                "window_id": 101,
                "keep_readable": True,
            },
        )

    th_b = threading.Thread(target=_ask_shared)
    th_b.start()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and len(ctrl.get("q_req", [])) < 2:
        time.sleep(0.02)
    qid_b, _tid_b, payload_b = ctrl["q_req"][1]
    assert payload_b["handoff_applied"] is True
    assert payload_b["handoff_target_owner"] == "OWNER_SHARED"
    assert comp.windows[101]["owner"] == "OWNER_SHARED"
    assert comp.windows[101]["readable"] is True
    assert comp.windows[101]["paused"] is True

    # SEC-18: User cancels -> returns status="cancelled" AND keeps window with OWNER_USER (never auto-reclaims AI)
    assert orch.resolve_user_question(qid_b, {"status": "cancelled"}) is True
    th_b.join(timeout=2.0)
    assert res_b["out"]["status"] == "cancelled"
    assert comp.windows[101]["owner"] == "OWNER_USER"
    assert comp.windows[101]["readable"] is False
    assert comp.windows[101]["paused"] is False

    # Case C: kind="question" answered directly via normal chat submit()
    res_c: dict[str, Any] = {}

    def _ask_question() -> None:
        res_c["out"] = orch.ask_user(
            t.id,
            {"kind": "question", "prompt": "Output format?", "choices": ["Markdown", "CSV"]},
        )

    th_c = threading.Thread(target=_ask_question)
    th_c.start()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and len(ctrl.get("q_req", [])) < 3:
        time.sleep(0.02)

    sub_res = orch.submit(t.id, "Markdown", [])
    assert sub_res["status"] == "answered_question"
    th_c.join(timeout=2.0)
    assert res_c["out"]["status"] == "answered"
    assert res_c["out"]["answer"] == "Markdown"


# ---------------------------------------------------------------------------
# 6. D-Bus Security Boundaries & Real D-Bus + MCP E2E for AskUser / Progress / Console Session
# ---------------------------------------------------------------------------


def test_dbus_security_boundaries_for_autonomy_methods() -> None:
    # Sandboxed CLI agents may call AskUser & ReportAgentProgress via proxy
    assert "AskUser" in AGENT_DBUS_PROXY_DAEMON_METHODS
    assert "ReportAgentProgress" in AGENT_DBUS_PROXY_DAEMON_METHODS
    assert "AskUser" not in _PRIVILEGED_DBUS_METHODS
    assert "ReportAgentProgress" not in _PRIVILEGED_DBUS_METHODS

    # Privileged UI-only management methods must NEVER be in proxy allowlist
    for priv in (
        "ResolveUserQuestion",
        "SubmitChatToThread",
        "QueueChatMessage",
        "CancelQueuedMessage",
        "SteerChatThread",
        "StopChatThread",
        "StopAllChats",
        "SetChatPinned",
        "PruneExpiredChatThreads",
    ):
        assert priv not in AGENT_DBUS_PROXY_DAEMON_METHODS
        assert priv in _PRIVILEGED_DBUS_METHODS

    assert "SetWindowHandoffState" not in AGENT_DBUS_PROXY_COMPOSITOR_METHODS


def test_mcp_ask_user_progress_and_thread_console_session_over_real_dbus(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from muta_mcp import server as mcp_server
    from muta_mcp.dbus_bridge import MutaDBusBridge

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
    )
    daemon.start()
    loop_thread = threading.Thread(target=loop.run, daemon=True)
    loop_thread.start()

    try:
        bridge = MutaDBusBridge()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not bridge._has_owner(DAEMON_BUS_NAME):
            time.sleep(0.05)
        assert bridge._has_owner(DAEMON_BUS_NAME)

        mcp_server.set_bridge(bridge)
        active_t = daemon.chats.ensure_active()
        monkeypatch.setenv("MUTA_THREAD_ID", active_t.id)
        monkeypatch.setenv("MUTA_CONSOLE_SESSION_ID", f"thread_{active_t.id}")

        # 1. console_exec without explicit session_id uses MUTA_CONSOLE_SESSION_ID automatically
        exec_res = json.loads(mcp_server.console_exec("echo per_thread_console_ok"))
        assert exec_res["exit_code"] == 0
        assert "per_thread_console_ok" in exec_res["stdout"]
        sessions = json.loads(mcp_server.resource_console_sessions())
        assert any(s["session_id"] == f"thread_{active_t.id}" for s in sessions)

        # 2. chat_report_progress updates runtime progress for thread
        daemon.orchestrator._get_or_create_rt_locked(active_t.id).state = "running"
        prog = json.loads(mcp_server.chat_report_progress("Collecting references", kind="plan"))
        assert prog["ok"] is True
        st = daemon.orchestrator.get_thread_state(active_t.id)
        assert any(p["text"] == "Collecting references" for p in st["progress_items"])

        # 3. desktop_ask_user blocks asynchronously over D-Bus until ResolveUserQuestion resolves it
        def _resolve_later() -> None:
            end = time.monotonic() + 3.0
            while time.monotonic() < end:
                cur = daemon.orchestrator.get_thread_state(active_t.id)
                pq = cur.get("pending_question")
                if pq and pq.get("question_id"):
                    daemon.orchestrator.resolve_user_question(
                        pq["question_id"],
                        {"status": "answered", "answer": "Use bullet points", "selected_choice": "Bullets"},
                    )
                    return
                time.sleep(0.03)

        resolver = threading.Thread(target=_resolve_later, daemon=True)
        resolver.start()
        ask_json = asyncio.run(
            mcp_server.desktop_ask_user(
                prompt="How should I format the summary?",
                kind="question",
                choices=["Bullets", "Table"],
            )
        )
        resolver.join(timeout=2.0)
        ask_out = json.loads(ask_json)
        assert ask_out["status"] == "answered"
        assert ask_out["answer"] == "Use bullet points"
        assert ask_out["selected_choice"] == "Bullets"
    finally:
        daemon.stop()
        loop.quit()
        loop_thread.join(timeout=3.0)
