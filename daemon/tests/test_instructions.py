"""Comprehensive unit & integration tests for Custom Instructions across
InstructionsEngine, ChatStore, all CLI/API AgentDrivers, D-Bus service, and security boundaries.
"""

from __future__ import annotations

import json
import os
import stat
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from gi.repository import GLib

from muta_daemon import agent_driver
from muta_daemon.agent_driver import (
    AGENT_DBUS_PROXY_DAEMON_METHODS,
    AgyCliDriver,
    ClaudeApiDriver,
    ClaudeCliDriver,
    CodexCliDriver,
    GeminiApiDriver,
    MockAgentDriver,
    OpenAiCompatApiDriver,
    build_xdg_dbus_proxy_argv,
)
from muta_daemon.audit import AuditLogger
from muta_daemon.chat_store import ChatStore
from muta_daemon.dbus_service import _PRIVILEGED_DBUS_METHODS, MutaDaemonService
from muta_daemon.errors import ERR_INVALID_ARGUMENT, MutaError
from muta_daemon.i18n import _STRINGS as DAEMON_I18N_STRINGS
from muta_daemon.instructions import (
    BUILTIN_API_SYSTEM_PROMPT,
    BUILTIN_CLI_SYSTEM_PROMPT,
    MAX_TOTAL_INSTRUCTIONS_BYTES,
    ChatThreadInstructions,
    InstructionRule,
    InstructionsConfig,
    InstructionsEngine,
    compose_prompt,
    resolve_active_rules,
)
from muta_daemon.policy import PolicyEngine


# ---------------------------------------------------------------------------
# 1. InstructionsEngine persistence, hot-reload, validation & policy isolation
# ---------------------------------------------------------------------------


def test_instructions_engine_toml_roundtrip_permissions_and_hot_reload(tmp_path: Path) -> None:
    inst_path = tmp_path / "instructions.toml"
    eng = InstructionsEngine(path=inst_path)
    assert eng.config.system_prompt_mode == "append"
    assert eng.config.system_prompt_override == ""
    assert eng.config.rules == []
    assert inst_path.is_file()
    assert stat.S_IMODE(inst_path.stat().st_mode) == 0o600

    updated = eng.update_from_dict({
        "system_prompt_mode": "replace",
        "system_prompt_override": 'Custom base "quoted"\nLine 2 \\ backslash',
        "rules": [
            {
                "id": "r1",
                "name": "日本語スタイル",
                "content": "常に簡潔な日本語で回答してください。\nコードは最小限の変更に留めること。",
                "enabled": True,
                "scope": "always",
            },
            {
                "id": "r2",
                "name": "Boost 安全ガード",
                "content": "破壊的操作の前に確認すること。",
                "enabled": True,
                "scope": "boost",
            },
            {
                "id": "r3",
                "name": "下書きルール",
                "content": "secret draft not enabled",
                "enabled": False,
                "scope": "always",
            },
        ],
    })
    assert updated.system_prompt_mode == "replace"
    assert len(updated.rules) == 3

    reloaded = InstructionsEngine(path=inst_path)
    assert reloaded.config.system_prompt_mode == "replace"
    assert reloaded.config.system_prompt_override == 'Custom base "quoted"\nLine 2 \\ backslash'
    assert [r.id for r in reloaded.config.rules] == ["r1", "r2", "r3"]
    assert reloaded.config.rules[0].name == "日本語スタイル"
    assert reloaded.config.rules[1].scope == "boost"
    assert reloaded.config.rules[2].enabled is False

    # External edit triggers mtime hot-reload and notifies listeners
    notified: list[str] = []
    reloaded.add_listener(lambda c: notified.append(c.system_prompt_mode))
    raw_toml = inst_path.read_text(encoding="utf-8").replace('"replace"', '"disable"', 1)
    inst_path.write_text(raw_toml, encoding="utf-8")
    # Bump mtime explicitly so fast filesystems detect change
    st = inst_path.stat()
    os.utime(inst_path, (st.st_atime + 2, st.st_mtime + 2))
    assert reloaded.config.system_prompt_mode == "disable"
    assert notified == ["disable"]


def test_instructions_validation_and_64kb_cap(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        InstructionsConfig.from_dict({"system_prompt_mode": "invalid"})
    with pytest.raises(ValueError):
        InstructionsConfig.from_dict({"rules": [{"name": "   ", "content": "abc"}]})
    with pytest.raises(ValueError):
        InstructionsConfig.from_dict({"rules": [{"name": "ok", "scope": "mcp", "content": "abc"}]})
    with pytest.raises(ValueError):
        InstructionsConfig.from_dict({
            "rules": [{"name": "huge", "content": "A" * (MAX_TOTAL_INSTRUCTIONS_BYTES + 10)}]
        })

    # Non-strict load safely truncates manually edited oversized TOML without crashing
    inst_path = tmp_path / "instructions.toml"
    oversized = "X" * (MAX_TOTAL_INSTRUCTIONS_BYTES + 4096)
    inst_path.write_text(
        f'system_prompt_mode = "append"\nsystem_prompt_override = ""\n\n'
        f'[[rules]]\nid = "big"\nname = "Big"\nenabled = true\nscope = "always"\ncontent = {json.dumps(oversized)}\n',
        encoding="utf-8",
    )
    eng = InstructionsEngine(path=inst_path)
    assert eng.config.total_bytes() <= MAX_TOTAL_INSTRUCTIONS_BYTES


def test_policy_profile_switch_does_not_affect_instructions(tmp_path: Path) -> None:
    pol = PolicyEngine(path=tmp_path / "policy.toml")
    inst = InstructionsEngine(path=tmp_path / "instructions.toml")
    inst.update_from_dict({
        "system_prompt_mode": "append",
        "rules": [{"id": "r1", "name": "Keep me", "content": "Must survive", "enabled": True, "scope": "always"}],
    })
    pol.set_profile("strict")
    pol.set_profile("autonomous")
    assert "instructions" not in pol.config.to_dict()
    assert len(inst.config.rules) == 1
    assert inst.config.rules[0].name == "Keep me"


# ---------------------------------------------------------------------------
# 2. Live delta inheritance, Boost gating, ChatStore persistence & composition order
# ---------------------------------------------------------------------------


def test_live_delta_inheritance_boost_gating_and_prompt_order() -> None:
    cfg = InstructionsConfig(
        system_prompt_mode="append",
        rules=[
            InstructionRule(id="r1", name="Rule One", content="First global rule", enabled=True, scope="always"),
            InstructionRule(id="r2", name="Boost Rule", content="Only during Boost", enabled=True, scope="boost"),
            InstructionRule(id="r3", name="Rule Three", content="Initially off", enabled=False, scope="always"),
        ],
    )

    # Normal thread with delta: turn off r1, turn on r3, add thread note
    ti = ChatThreadInstructions(
        disable_global=False,
        rule_overrides={"r1": False, "r3": True},
        custom_text="Respond in bullet points.",
    )

    # Without Boost: r2 stays gated OFF; only r3 activates
    active_normal = resolve_active_rules(cfg, ti, boost_active=False)
    assert [r.id for r in active_normal] == ["r3"]

    # Even if thread explicitly overrides boost rule r2=True, Boost OFF still gates it
    ti_boost_override = ChatThreadInstructions(rule_overrides={"r2": True})
    assert "r2" not in [r.id for r in resolve_active_rules(cfg, ti_boost_override, boost_active=False)]
    assert "r2" in [r.id for r in resolve_active_rules(cfg, ti_boost_override, boost_active=True)]

    # Adding a brand-new enabled global rule r4 automatically propagates to delta-customized thread!
    cfg.rules.append(InstructionRule(id="r4", name="New Global", content="Auto-inherited", enabled=True, scope="always"))
    active_with_boost = resolve_active_rules(cfg, ti, boost_active=True)
    # Preserves list order: r2 (Boost) -> r3 (delta ON) -> r4 (new global auto-inherited)
    assert [r.id for r in active_with_boost] == ["r2", "r3", "r4"]

    # Compose prompt and verify exact order: Base -> Dynamic Context -> Active Rules -> Thread Addendum
    composed = compose_prompt(cfg, attached_window_ids=[42], driver_kind="cli", thread_instructions=ti, boost_active=True)
    text = composed.system_prompt
    idx_base = text.index("GUI-FIRST PRINCIPLE")
    idx_ctx = text.index("Currently visible/AI-managed window IDs: [42]")
    idx_boost_ctx = text.index("Boost Mode is currently ACTIVE.")
    idx_r2 = text.index("### Boost Rule (Boost)")
    idx_r3 = text.index("### Rule Three")
    idx_r4 = text.index("### New Global")
    idx_thread = text.index("### Chat-Specific Instructions")
    assert idx_base < idx_ctx < idx_boost_ctx < idx_r2 < idx_r3 < idx_r4 < idx_thread
    assert "Rule One" not in text

    # disable_global mutes all global rules while retaining thread custom_text
    ti_muted = ChatThreadInstructions(disable_global=True, rule_overrides={"r3": True}, custom_text="Thread only")
    composed_muted = compose_prompt(cfg, attached_window_ids=[], driver_kind="api", thread_instructions=ti_muted, boost_active=True)
    assert composed_muted.active_rule_ids == []
    assert "Thread only" in composed_muted.system_prompt
    assert "Boost Rule" not in composed_muted.system_prompt


def test_system_prompt_modes_preserve_dynamic_context() -> None:
    cfg_replace = InstructionsConfig(
        system_prompt_mode="replace",
        system_prompt_override="CUSTOM BASE PROMPT ONLY",
        rules=[InstructionRule(id="r1", name="Style", content="Be terse.", enabled=True)],
    )
    comp_rep = compose_prompt(cfg_replace, attached_window_ids=[7, 9], driver_kind="api")
    assert "CUSTOM BASE PROMPT ONLY" in comp_rep.system_prompt
    assert BUILTIN_API_SYSTEM_PROMPT not in comp_rep.system_prompt
    assert "Currently visible/AI-managed window IDs: [7, 9]." in comp_rep.system_prompt
    assert "### Style\nBe terse." in comp_rep.system_prompt
    assert comp_rep.system_prompt.index("CUSTOM BASE PROMPT ONLY") < comp_rep.system_prompt.index("[7, 9]") < comp_rep.system_prompt.index("### Style")

    cfg_disable = InstructionsConfig(
        system_prompt_mode="disable",
        system_prompt_override="ignored when disabled",
        rules=[InstructionRule(id="r1", name="Style", content="Only custom rule", enabled=True)],
    )
    comp_dis = compose_prompt(cfg_disable, attached_window_ids=[5], driver_kind="cli")
    assert BUILTIN_CLI_SYSTEM_PROMPT not in comp_dis.system_prompt
    assert "ignored when disabled" not in comp_dis.system_prompt
    assert "Currently visible/AI-managed window IDs: [5]" in comp_dis.system_prompt
    assert "Only custom rule" in comp_dis.system_prompt


def test_chat_store_thread_instructions_persistence_and_empty_reuse_guard(tmp_path: Path) -> None:
    store = ChatStore(path=tmp_path / "chats.json")
    t1 = store.create_thread(driver="claude", model="sonnet")
    assert t1.instructions.has_customizations() is False

    saved = store.set_thread_instructions(
        t1.id,
        {"disable_global": False, "rule_overrides": {"r1": False}, "custom_text": "Focus on Python."},
    )
    assert saved is not None and saved["custom_text"] == "Focus on Python."

    # Creating a new thread must NOT reuse t1 since t1 has thread instructions set
    t2 = store.create_thread(driver="claude", model="sonnet")
    assert t2.id != t1.id

    reloaded = ChatStore(path=tmp_path / "chats.json")
    rt1 = reloaded.get_thread(t1.id)
    assert rt1 is not None
    assert rt1["instructions"]["rule_overrides"] == {"r1": False}
    assert rt1["instructions"]["custom_text"] == "Focus on Python."

    summaries = {s["id"]: s for s in reloaded.list_threads()["threads"]}
    assert summaries[t1.id]["has_custom_instructions"] is True
    assert summaries[t2.id]["has_custom_instructions"] is False


# ---------------------------------------------------------------------------
# 3. Driver-specific injection tests (CLI: claude / codex / agy; API: gemini / claude / openai; mock)
# ---------------------------------------------------------------------------


def test_cli_drivers_inject_custom_instructions_via_optimal_channels(
    tmp_path: Path, monkeypatch: Any
) -> None:
    ws = tmp_path / "ws"
    cfg = InstructionsConfig(
        system_prompt_mode="append",
        rules=[
            InstructionRule(id="r1", name="Global Rule", content="Always explain briefly.", enabled=True, scope="always"),
            InstructionRule(id="r2", name="Boost Rule", content="Verify before clicking.", enabled=True, scope="boost"),
        ],
    )
    ti = ChatThreadInstructions(custom_text="Use Japanese.")

    # 1) Claude CLI: uses --append-system-prompt; -p carries only user text
    claude_drv = ClaudeCliDriver(claude_home=tmp_path / ".claude", workspace_dir=ws, use_bwrap=False)
    claude_argv: list[str] = []
    monkeypatch.setattr(agent_driver.shutil, "which", lambda n: f"/usr/bin/{n}")
    monkeypatch.setattr(claude_drv, "_run_subprocess", lambda argv, *_a, **_kw: claude_argv.extend(argv))
    claude_drv.set_session_context("sess-99", [])
    claude_drv.set_prompt_context(cfg, ti, boost_active=True)
    claude_drv.submit("Open settings", [12], lambda *_a: None)

    assert "--append-system-prompt" in claude_argv
    sys_arg = claude_argv[claude_argv.index("--append-system-prompt") + 1]
    assert "### Global Rule\nAlways explain briefly." in sys_arg
    assert "### Boost Rule (Boost)\nVerify before clicking." in sys_arg
    assert "### Chat-Specific Instructions\nUse Japanese." in sys_arg
    assert "Currently visible/AI-managed window IDs: [12]" in sys_arg
    assert claude_argv[claude_argv.index("-p") + 1] == "Open settings"

    # 2) Codex CLI: uses -c developer_instructions=... after mcp_servers command; prompt carries history + user text
    codex_drv = CodexCliDriver(codex_home=tmp_path / ".codex", workspace_dir=ws, use_bwrap=False)
    codex_argv: list[str] = []
    monkeypatch.setattr(codex_drv, "_run_subprocess", lambda argv, *_a, **_kw: codex_argv.extend(argv))
    codex_drv.set_session_context("", [{"role": "user", "text": "Hi before"}])
    codex_drv.set_prompt_context(cfg, ti, boost_active=False)
    codex_drv.submit("Next step", [7], lambda *_a: None)

    c_vals = [codex_argv[i + 1] for i, tok in enumerate(codex_argv) if tok == "-c"]
    assert c_vals[0].startswith("mcp_servers.muta-desktop.command=")
    dev_cfg = next(v for v in c_vals if v.startswith("developer_instructions="))
    dev_text = json.loads(dev_cfg.split("=", 1)[1])
    assert "Always explain briefly." in dev_text
    assert "Verify before clicking." not in dev_text  # Boost is False
    assert "Use Japanese." in dev_text
    assert "Hi before" in codex_argv[-1]
    assert "Next step" in codex_argv[-1]

    # 3) Agy CLI: embeds composed prompt into -p dynamically (works across --conversation resumes)
    agy_drv = AgyCliDriver(workspace_dir=ws, use_bwrap=False)
    agy_argv: list[str] = []
    monkeypatch.setattr(agy_drv, "_resolve_binary", lambda: "/usr/bin/agy")
    monkeypatch.setattr(agy_drv, "_run_subprocess", lambda argv, *_a, **_kw: agy_argv.extend(argv))
    agy_drv.set_session_context("conv-42", [])
    agy_drv.set_prompt_context(cfg, ti, boost_active=True)
    agy_drv.submit("Do the task", [3], lambda *_a: None)

    agy_prompt = agy_argv[agy_argv.index("-p") + 1]
    assert "### Global Rule\nAlways explain briefly." in agy_prompt
    assert "### Boost Rule (Boost)\nVerify before clicking." in agy_prompt
    assert "### Chat-Specific Instructions\nUse Japanese." in agy_prompt
    assert "User request:\nDo the task" in agy_prompt
    assert agy_argv[agy_argv.index("--conversation") + 1] == "conv-42"


def test_api_and_mock_drivers_receive_custom_instructions(monkeypatch: Any) -> None:
    cfg = InstructionsConfig(
        system_prompt_mode="replace",
        system_prompt_override="Minimal custom base.",
        rules=[InstructionRule(id="r1", name="Tone", content="Polite Japanese.", enabled=True)],
    )
    ti = ChatThreadInstructions(custom_text="Return JSON.")

    # Mock driver reports active rules & mode in meta
    mock_drv = MockAgentDriver()
    mock_drv.set_prompt_context(cfg, ti, boost_active=False)
    mock_events: list[tuple[str, str, dict[str, Any]]] = []
    mock_drv.submit("ping", [1], lambda r, t, m: mock_events.append((r, t, m)))
    assert mock_events[0][2]["system_prompt_mode"] == "replace"
    assert mock_events[0][2]["active_instruction_rules"] == ["Tone"]
    assert mock_events[0][2]["has_thread_instructions"] is True

    # Gemini API driver
    monkeypatch.setenv("GEMINI_API_KEY", "test-gem")
    gem_posted: list[dict[str, Any]] = []
    gem_done = threading.Event()

    class _FakeGemResp:
        def __iter__(self) -> Any:
            return iter([b'data: {"candidates":[{"content":{"parts":[{"text":"ok"}]}}]}\n'])
        def __enter__(self) -> "_FakeGemResp":
            return self
        def __exit__(self, *_a: Any) -> None:
            pass

    def fake_gem_open(req: Any, timeout: int = 90) -> _FakeGemResp:
        gem_posted.append(json.loads(req.data.decode("utf-8")))
        return _FakeGemResp()

    monkeypatch.setattr(agent_driver.urllib.request, "urlopen", fake_gem_open)
    gem = GeminiApiDriver()
    gem.set_model("gemini-2.0-flash")
    gem.set_prompt_context(cfg, ti, boost_active=False)
    gem.submit("hello", [8], lambda r, _t, _m: gem_done.set() if r == "assistant" else None)
    assert gem_done.wait(3.0)
    gem_sys = gem_posted[0]["systemInstruction"]["parts"][0]["text"]
    assert "Minimal custom base." in gem_sys
    assert "Polite Japanese." in gem_sys
    assert "Return JSON." in gem_sys
    assert "Currently visible/AI-managed window IDs: [8]." in gem_sys

    # Claude API driver
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-ant")
    ant_posted: list[dict[str, Any]] = []
    ant_done = threading.Event()

    class _FakeJsonResp:
        def __init__(self, body: dict[str, Any]) -> None:
            self._body = json.dumps(body).encode("utf-8")
        def read(self) -> bytes:
            return self._body
        def __enter__(self) -> "_FakeJsonResp":
            return self
        def __exit__(self, *_a: Any) -> None:
            pass

    def fake_ant_open(req: Any, timeout: int = 90) -> _FakeJsonResp:
        ant_posted.append(json.loads(req.data.decode("utf-8")))
        return _FakeJsonResp({"content": [{"type": "text", "text": "done"}]})

    monkeypatch.setattr(agent_driver.urllib.request, "urlopen", fake_ant_open)
    cl_api = ClaudeApiDriver()
    cl_api.set_model("claude-3-5-sonnet-20241022")
    cl_api.set_prompt_context(cfg, ti, boost_active=False)
    cl_api.submit("hello", [8], lambda r, _t, _m: ant_done.set() if r == "assistant" else None)
    assert ant_done.wait(3.0)
    assert "Minimal custom base." in ant_posted[0]["system"]
    assert "Polite Japanese." in ant_posted[0]["system"]
    assert "Return JSON." in ant_posted[0]["system"]

    # OpenAI-Compat API driver
    oai_posted: list[dict[str, Any]] = []
    oai_done = threading.Event()

    def fake_oai_open(req: Any, timeout: int = 120) -> _FakeJsonResp:
        oai_posted.append(json.loads(req.data.decode("utf-8")))
        return _FakeJsonResp({"choices": [{"message": {"role": "assistant", "content": "done"}}]})

    monkeypatch.setattr(agent_driver.urllib.request, "urlopen", fake_oai_open)
    oai = OpenAiCompatApiDriver()
    oai.set_model("local-qwen")
    oai.set_prompt_context(cfg, ti, boost_active=False)
    oai.submit("hello", [8], lambda r, _t, _m: oai_done.set() if r == "assistant" else None)
    assert oai_done.wait(3.0)
    assert oai_posted[0]["messages"][0]["role"] == "system"
    assert "Minimal custom base." in oai_posted[0]["messages"][0]["content"]
    assert "Polite Japanese." in oai_posted[0]["messages"][0]["content"]
    assert "Return JSON." in oai_posted[0]["messages"][0]["content"]


# ---------------------------------------------------------------------------
# 4. D-Bus Service & Security Boundaries
# ---------------------------------------------------------------------------


def test_dbus_instructions_lifecycle_and_security_boundaries(tmp_path: Path) -> None:
    svc = MutaDaemonService(
        policy=PolicyEngine(path=tmp_path / "policy.toml"),
        audit=AuditLogger(path=tmp_path / "audit.jsonl"),
        chat_store_path=tmp_path / "chats.json",
        use_bwrap=False,
        enforce_dbus_caller_auth=False,
    )
    svc.agents.set_active("mock")

    # 1) Security boundary checks: privileged only, never exposed on CLI xdg-dbus-proxy
    for method in ("GetInstructions", "UpdateInstructions", "PreviewInstructions", "SetChatInstructions"):
        assert method in _PRIVILEGED_DBUS_METHODS
        assert method not in AGENT_DBUS_PROXY_DAEMON_METHODS

    proxy_sock = tmp_path / "proxy.sock"
    proxy_sock.touch()
    proxy_joined = " ".join(build_xdg_dbus_proxy_argv("unix:path=/run/user/1000/bus", proxy_sock))
    for forbidden in ("GetInstructions", "UpdateInstructions", "PreviewInstructions", "SetChatInstructions", "InstructionsChanged"):
        assert forbidden not in proxy_joined

    # 2) Initial GetInstructions returns empty rules + builtin prompt
    (raw_init,) = svc._dispatch("GetInstructions", (), ":1.test").unpack()
    init_data = json.loads(raw_init)
    assert init_data["rules"] == []
    assert init_data["system_prompt_mode"] == "append"
    assert "GUI-FIRST PRINCIPLE" in init_data["builtin_system_prompt"]

    # 3) UpdateInstructions persists to tmp_path/instructions.toml (not policy.toml)
    payload = {
        "system_prompt_mode": "append",
        "system_prompt_override": "",
        "rules": [
            {"id": "r1", "name": "Concise", "content": "Be concise.", "enabled": True, "scope": "always"},
            {"id": "r2", "name": "Boost Safe", "content": "Extra caution.", "enabled": True, "scope": "boost"},
        ],
    }
    (ok,) = svc._dispatch("UpdateInstructions", (json.dumps(payload),), ":1.test").unpack()
    assert ok is True
    assert (tmp_path / "instructions.toml").is_file()

    # GetPolicy does NOT expose instructions
    (raw_pol,) = svc._dispatch("GetPolicy", (), ":1.test").unpack()
    assert "Concise" not in raw_pol

    # 4) SetChatInstructions on active thread + PreviewInstructions
    (thread_json,) = svc._dispatch("CreateChatThread", (), ":1.test").unpack()
    tid = json.loads(thread_json)["id"]
    (ok_th,) = svc._dispatch(
        "SetChatInstructions",
        (tid, json.dumps({"disable_global": False, "rule_overrides": {}, "custom_text": "Thread note"})),
        ":1.test",
    ).unpack()
    assert ok_th is True

    (prev_normal_raw,) = svc._dispatch("PreviewInstructions", (False, tid), ":1.test").unpack()
    prev_normal = json.loads(prev_normal_raw)
    assert prev_normal["active_rule_ids"] == ["r1"]
    assert "Thread note" in prev_normal["effective_prompt"]
    assert "Extra caution." not in prev_normal["effective_prompt"]

    (prev_boost_raw,) = svc._dispatch("PreviewInstructions", (True, tid), ":1.test").unpack()
    prev_boost = json.loads(prev_boost_raw)
    assert prev_boost["active_rule_ids"] == ["r1", "r2"]
    assert "Extra caution." in prev_boost["effective_prompt"]

    # 5) Invalid UpdateInstructions raises ERR_INVALID_ARGUMENT
    with pytest.raises(MutaError) as exc_info:
        svc._dispatch("UpdateInstructions", (json.dumps({"system_prompt_mode": "bogus"}),), ":1.test")
    assert exc_info.value.code == ERR_INVALID_ARGUMENT

    # 6) SubmitChat passes instructions + boost state to active driver
    svc._boost_active = True
    svc._dispatch("SubmitChat", ("check desktop", [11]), ":1.test")
    t_after = svc.chats.get_thread(tid)
    assert t_after is not None
    assistant_msgs = [m for m in t_after["messages"] if m["role"] == "assistant"]
    assert assistant_msgs
    assert "Concise" in assistant_msgs[-1]["meta"]["active_instruction_rules"]
    assert "Boost Safe" in assistant_msgs[-1]["meta"]["active_instruction_rules"]

    # 7) Caller auth rejects untrusted callers on privileged instructions methods
    svc_auth = MutaDaemonService(
        policy=PolicyEngine(path=tmp_path / "policy2.toml"),
        audit=AuditLogger(path=tmp_path / "audit2.jsonl"),
        chat_store_path=tmp_path / "chats2.json",
        use_bwrap=False,
        enforce_dbus_caller_auth=True,
    )
    for m, a in (
        ("GetInstructions", ()),
        ("UpdateInstructions", ("{}",)),
        ("SetChatInstructions", (tid, "{}")),
    ):
        with pytest.raises(MutaError):
            svc_auth._dispatch(m, a, ":1.untrusted")


def test_settings_app_and_i18n_keys_complete() -> None:
    from muta_daemon import settings_app

    cat_ids = [c[0] for c in settings_app._CATEGORIES]
    assert "instructions" in cat_ids
    for key, langs in DAEMON_I18N_STRINGS.items():
        if key.startswith("inst.") or key == "nav.instructions":
            assert langs.get("ja"), f"Missing ja translation for {key}"
            assert langs.get("en"), f"Missing en translation for {key}"
