"""Comprehensive regression tests covering security audit fixes (SEC-01..SEC-12),
functional fixes (FUNC-04, FUNC-08, FUNC-09, FUNC-11), and expanded API drivers.
"""

from __future__ import annotations

import io
import json
import os
import stat
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from muta_daemon import a11y as a11y_mod
from muta_daemon import agent_driver
from muta_daemon.a11y import A11yNode, A11yService
from muta_daemon.agent_driver import (
    ClaudeApiDriver,
    ClaudeCliDriver,
    CodexCliDriver,
    GeminiApiDriver,
    OpenAiCompatApiDriver,
    build_cli_agent_bwrap_argv,
    build_xdg_dbus_proxy_argv,
    ensure_agent_workspace,
    get_provider_api_key,
    has_provider_api_key,
    provider_secret_path,
    set_provider_api_key,
)
from muta_daemon.audit import AuditLogger
from muta_daemon.capture import CaptureService, RawFrame
from muta_daemon.chat_store import ChatStore
from muta_daemon.console import ConsoleManager, build_bwrap_argv
from muta_daemon.dbus_service import MutaDaemonService, PendingApproval
from muta_daemon.errors import ERR_INVALID_ARGUMENT, ERR_PERMISSION_DENIED, MutaError
from muta_daemon.file_chooser_portal import build_restricted_picker_bwrap_argv
from muta_daemon.policy import PolicyConfig, PolicyEngine, format_shortcut_keys
from muta_daemon.sandbox_app import build_sandbox_gui_bwrap_argv


# ---------------------------------------------------------------------------
# SEC-01 & FUNC-09: CLI Agent bwrap + xdg-dbus-proxy isolation & CLI fixes
# ---------------------------------------------------------------------------


def test_sec01_cli_bwrap_and_dbus_proxy_isolation(tmp_path: Path, monkeypatch: Any) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    ws = ensure_agent_workspace(tmp_path / "agent-ws")
    assert stat.S_IMODE(ws.stat().st_mode) == 0o700
    mcp_cfg = ws / ".agents" / "mcp_config.json"
    assert mcp_cfg.is_file()
    assert stat.S_IMODE(mcp_cfg.stat().st_mode) == 0o600
    assert "muta-desktop" in json.loads(mcp_cfg.read_text(encoding="utf-8"))["mcpServers"]

    # xdg-dbus-proxy argv must allow AI MCP methods and exclude privileged management methods
    proxy_sock = tmp_path / "proxy.sock"
    proxy_sock.touch()
    proxy_argv = build_xdg_dbus_proxy_argv("unix:path=/run/user/1000/bus", proxy_sock)
    joined_proxy = " ".join(proxy_argv)
    assert "--filter" in proxy_argv
    assert "org.muta.AiDesktop.Daemon.ConsoleExec@" in joined_proxy
    assert "org.muta.AiDesktop.Compositor.ListWindows@" in joined_proxy
    for forbidden in (
        "UpdatePolicy",
        "SetPolicyProfile",
        "ResolveApproval",
        "SetBoostState",
        "SetProviderApiKey",
        "SetWindowOwner",
        "SetWindowReadable",
        "SetBoostMode",
    ):
        assert forbidden not in joined_proxy

    # bwrap argv isolates $HOME, masks sudo/pkexec, clears host secrets, binds only driver dir + proxy sock
    claude_dir = fake_home / ".claude"
    claude_dir.mkdir()
    bwrap_argv = build_cli_agent_bwrap_argv(
        ["/usr/bin/claude", "-p", "hi"],
        driver_name="claude",
        workspace=ws,
        proxy_sock=proxy_sock,
        rw_paths=[claude_dir],
        extra_env_keys=("ANTHROPIC_API_KEY",),
        host_env={
            "USER": "tester",
            "LANG": "C.UTF-8",
            "AWS_SECRET_ACCESS_KEY": "super-secret-aws",
            "GEMINI_API_KEY": "do-not-leak-to-claude",
            "ANTHROPIC_API_KEY": "sk-ant-ok",
        },
        home_dir=fake_home,
    )
    assert "--tmpfs" in bwrap_argv and bwrap_argv[bwrap_argv.index("--tmpfs") + 1] in ("/tmp", str(fake_home))
    assert str(fake_home) in bwrap_argv
    assert "--clearenv" in bwrap_argv
    assert "AWS_SECRET_ACCESS_KEY" not in bwrap_argv
    assert "GEMINI_API_KEY" not in bwrap_argv
    assert "ANTHROPIC_API_KEY" in bwrap_argv
    assert f"unix:path={proxy_sock}" in bwrap_argv
    assert str(claude_dir) in bwrap_argv
    assert str(ws) in bwrap_argv
    # Privilege escalation binary masking
    assert "/dev/null" in bwrap_argv


def test_sec01_func09_claude_and_codex_cli_hardening(tmp_path: Path, monkeypatch: Any) -> None:
    ws = tmp_path / "ws"
    # Claude CLI: disables built-in tools, allows only Muta MCP, uses --resume <sid> instead of -c
    claude_drv = ClaudeCliDriver(claude_home=tmp_path / ".claude", workspace_dir=ws, use_bwrap=False)
    captured: list[str] = []
    monkeypatch.setattr(agent_driver.shutil, "which", lambda n: "/usr/bin/claude" if n == "claude" else None)
    monkeypatch.setattr(claude_drv, "_run_subprocess", lambda argv, *_a, **_kw: captured.extend(argv))
    claude_drv.set_session_context(session_id="sess-abc-123", history_messages=[])
    claude_drv.submit("open calculator", [42], lambda *_a: None)

    assert "--tools" in captured and captured[captured.index("--tools") + 1] == ""
    assert "--allowedTools" in captured and captured[captured.index("--allowedTools") + 1] == "mcp__muta-desktop__*"
    assert "--output-format" in captured and captured[captured.index("--output-format") + 1] == "stream-json"
    assert "--verbose" in captured
    assert "--resume" in captured and captured[captured.index("--resume") + 1] == "sess-abc-123"
    assert "-c" not in captured

    # Codex CLI: escapes TOML -c values and injects thread history into prompt
    codex_drv = CodexCliDriver(codex_home=tmp_path / ".codex", workspace_dir=ws, use_bwrap=False)
    codex_argv: list[str] = []
    monkeypatch.setattr(agent_driver.shutil, "which", lambda n: "/usr/bin/codex" if n == "codex" else None)
    monkeypatch.setattr(agent_driver, "_mcp_server_binary", lambda: '/tmp/weird "quoted"/muta-mcp')
    monkeypatch.setattr(codex_drv, "_run_subprocess", lambda argv, *_a, **_kw: codex_argv.extend(argv))
    codex_drv.set_session_context(
        session_id="",
        history_messages=[
            {"role": "user", "text": "Previous user turn"},
            {"role": "assistant", "text": "Previous assistant answer"},
        ],
    )
    codex_drv.submit("Follow-up question", [], lambda *_a: None)
    cfg_arg = codex_argv[codex_argv.index("-c") + 1]
    assert cfg_arg == 'mcp_servers.muta-desktop.command="/tmp/weird \\"quoted\\"/muta-mcp"'
    assert "Previous user turn" in codex_argv[-1]
    assert "Previous assistant answer" in codex_argv[-1]


# ---------------------------------------------------------------------------
# API Drivers (claude-api, openai-compat, gemini-api) + Secrets (0600)
# ---------------------------------------------------------------------------


def test_provider_secrets_permissions_and_claude_openai_drivers(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    for var in ("GEMINI_API_KEY", "ANTHROPIC_API_KEY", "MUTA_OPENAI_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    # Secrets saved atomically with 0700 dir / 0600 file (SEC-12)
    assert set_provider_api_key("anthropic", "sk-ant-secret") is True
    sec_file = provider_secret_path("anthropic")
    assert stat.S_IMODE(sec_file.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(sec_file.stat().st_mode) == 0o600
    assert get_provider_api_key("anthropic") == "sk-ant-secret"
    assert has_provider_api_key("anthropic") is True

    # OpenAI-compat must NOT leak shell OPENAI_API_KEY to localhost endpoints
    monkeypatch.setenv("OPENAI_API_KEY", "sk-real-openai")
    local_drv = OpenAiCompatApiDriver(base_url="http://127.0.0.1:8080/v1")
    assert local_drv._get_api_key() == ""
    remote_drv = OpenAiCompatApiDriver(base_url="https://api.openai.com/v1")
    assert remote_drv._get_api_key() == "sk-real-openai"

    # OpenAI-compat /models fetch + manual model preservation
    monkeypatch.setattr(
        agent_driver,
        "_http_get_json",
        lambda url, headers=None, timeout=12: {"data": [{"id": "qwen2.5-vl-7b"}]},
    )
    local_drv.set_model("my-custom-gguf")
    models = local_drv.list_models(refresh=True)
    assert [m["id"] for m in models] == ["my-custom-gguf", "qwen2.5-vl-7b"]

    # Mock HTTP POST for ClaudeApiDriver multi-turn tool_use + multimodal image result
    posted_claude: list[dict[str, Any]] = []

    class _FakeResp:
        def __init__(self, body: dict[str, Any]) -> None:
            self._data = json.dumps(body).encode("utf-8")

        def read(self) -> bytes:
            return self._data

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *_a: Any) -> None:
            pass

    def fake_urlopen(req: Any, timeout: int = 90) -> _FakeResp:
        payload = json.loads(req.data.decode("utf-8"))
        posted_claude.append(payload)
        if len(posted_claude) == 1:
            return _FakeResp({
                "content": [
                    {"type": "tool_use", "id": "tu_1", "name": "desktop_capture_window", "input": {"window_id": 7}}
                ]
            })
        return _FakeResp({"content": [{"type": "text", "text": "I see the window!"}]})

    monkeypatch.setattr(agent_driver.urllib.request, "urlopen", fake_urlopen)
    done = threading.Event()
    replies: list[tuple[str, str]] = []

    def fake_tool(name: str, args: dict[str, Any]) -> Any:
        assert name == "desktop_capture_window"
        return {"width": 100, "height": 50, "mime_type": "image/png", "data_base64": "AAAA"}

    cdrv = ClaudeApiDriver(tool_executor=fake_tool)
    cdrv.set_model("claude-sonnet-4-6@low")

    def on_msg(role: str, text: str, meta: dict[str, Any]) -> None:
        replies.append((role, text))
        if role == "assistant" or meta.get("status") == "error":
            done.set()

    cdrv.submit("What is on screen?", [7], on_msg)
    assert done.wait(timeout=5.0)
    assert ("assistant", "I see the window!") in replies
    # Verify multimodal image content block was sent back inside tool_result (base64 stripped from text JSON)
    tool_res_msg = posted_claude[1]["messages"][-1]
    tr_blocks = tool_res_msg["content"][0]["content"]
    assert any(b.get("type") == "image" and b["source"]["data"] == "AAAA" for b in tr_blocks)
    assert "AAAA" not in tr_blocks[0]["text"]

    # Mock HTTP POST for OpenAiCompatApiDriver multi-turn tool_calls + multimodal follow-up image_url
    posted_oai: list[dict[str, Any]] = []

    def fake_oai_urlopen(req: Any, timeout: int = 120) -> _FakeResp:
        payload = json.loads(req.data.decode("utf-8"))
        posted_oai.append(payload)
        if len(posted_oai) == 1:
            return _FakeResp({
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "desktop_capture_window", "arguments": '{"window_id": 9}'},
                        }],
                    }
                }]
            })
        return _FakeResp({"choices": [{"message": {"role": "assistant", "content": "OpenAI compat saw it!"}}]})

    monkeypatch.setattr(agent_driver.urllib.request, "urlopen", fake_oai_urlopen)
    done_oai = threading.Event()
    oai_replies: list[tuple[str, str]] = []
    odrv = OpenAiCompatApiDriver(tool_executor=fake_tool, base_url="http://127.0.0.1:8080/v1")
    odrv.set_model("qwen2.5-vl-7b")

    def on_oai_msg(role: str, text: str, meta: dict[str, Any]) -> None:
        oai_replies.append((role, text))
        if role == "assistant" or meta.get("status") == "error":
            done_oai.set()

    odrv.submit("Check window 9", [9], on_oai_msg)
    assert done_oai.wait(timeout=5.0)
    assert ("assistant", "OpenAI compat saw it!") in oai_replies
    # Follow-up user message must include image_url data URI
    followup_user = posted_oai[1]["messages"][-1]
    assert followup_user["role"] == "user"
    assert any(p.get("type") == "image_url" and "data:image/png;base64,AAAA" in p["image_url"]["url"] for p in followup_user["content"])


# ---------------------------------------------------------------------------
# SEC-02: gui.shortcut & HARD_PROTECTED_APPS & shortcut normalization
# ---------------------------------------------------------------------------


def test_sec02_gui_shortcut_and_hard_protected_apps(tmp_path: Path) -> None:
    pol = PolicyEngine(tmp_path / "policy.toml")
    pol.set_profile("balanced")

    assert format_shortcut_keys(["Control_L", "q"]) == "Control_L+q"
    assert format_shortcut_keys([0xFFE9, 0xFFC1]) == "Alt_L+F4"

    # gui.shortcut matches sensitive_shortcuts regardless of format
    ev1 = pol.evaluate("gui.shortcut", {"shortcut": format_shortcut_keys([0xFFE9, 0xFFC1])})
    assert ev1.decision == "ask"
    ev2 = pol.evaluate("gui.shortcut", {"shortcut": "<Ctrl>q"})
    assert ev2.decision == "ask"
    ev3 = pol.evaluate("gui.shortcut", {"shortcut": "Super+Tab"})
    assert ev3.decision == "allow"

    # gui.input matches sensitive shortcuts too
    ev4 = pol.evaluate("gui.input", {"owner": "OWNER_AI", "keys": format_shortcut_keys(["Control_L", "q"])})
    assert ev4.decision == "ask"

    # Auth prompts and Muta Settings are hard-protected even in autonomous + all_windows
    pol.set_profile("autonomous")
    for app in ("org.muta.AiDesktop.Settings", "gcr-prompter", "polkit-gnome-authentication-agent-1"):
        assert pol.evaluate("window.read", {"app_id": app, "owner": "OWNER_AI", "readable": True}).decision == "deny"
        assert pol.evaluate("gui.input", {"app_id": app, "owner": "OWNER_AI"}).decision == "deny"


# ---------------------------------------------------------------------------
# SEC-03: Expanded $HOME sensitive masking (existing & not-yet-existing paths)
# ---------------------------------------------------------------------------


def test_sec03_sensitive_home_persistence_masking_across_all_bwrap_builders(
    tmp_path: Path, monkeypatch: Any
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    (fake_home / ".ssh").mkdir()
    (fake_home / ".bashrc").write_text("# rc\n", encoding="utf-8")
    (fake_home / ".zshrc").write_text("# zsh\n", encoding="utf-8")
    (fake_home / ".config" / "autostart").mkdir(parents=True)
    # Intentionally leave `.aws` non-existent: mounting over non-existent paths under RO $HOME
    # crashes bwrap (`Can't mkdir ...: Read-only file system`) and under RW $HOME pollutes host $HOME.
    monkeypatch.setenv("HOME", str(fake_home))

    pol = PolicyEngine(tmp_path / "policy.toml")
    pol.set_allowed_dirs([(str(fake_home), "ro")])

    # 1. console.py
    c_argv = build_bwrap_argv(pol.config)
    # Existing dir -> --tmpfs + --remount-ro
    assert str(fake_home / ".ssh") in c_argv
    # Existing persistence files -> --ro-bind /dev/null
    rc_idx = c_argv.index(str(fake_home / ".bashrc"))
    assert c_argv[rc_idx - 2 : rc_idx] == ["--ro-bind", "/dev/null"]
    z_idx = c_argv.index(str(fake_home / ".zshrc"))
    assert c_argv[z_idx - 2 : z_idx] == ["--ro-bind", "/dev/null"]
    # Existing persistence dir -> --tmpfs + --remount-ro
    auto_idx = c_argv.index(str(fake_home / ".config" / "autostart"))
    assert c_argv[auto_idx - 1] == "--tmpfs"
    assert "--remount-ro" in c_argv[auto_idx:]
    # Non-existent `.aws` must NOT be emitted (prevents RO bwrap crash & RW host pollution)
    assert str(fake_home / ".aws") not in c_argv

    # 2. sandbox_app.py
    s_argv = build_sandbox_gui_bwrap_argv(
        kind="terminal",
        target_dir=str(fake_home),
        dir_mode="rw",
        policy=pol.config,
        wayland_display="wayland-0",
        sandbox_id="sbx-test-sec03",
        app_cmd=["/usr/bin/true"],
    )
    assert str(fake_home / ".zshrc") in s_argv
    assert str(fake_home / ".config" / "autostart") in s_argv
    assert str(fake_home / ".aws") not in s_argv

    # 3. file_chooser_portal.py — even when mounting parent `/home` (tmp_path) ancestor!
    pol_parent = PolicyEngine(tmp_path / "policy2.toml")
    pol_parent.set_allowed_dirs([(str(tmp_path), "rw")])
    p_argv = build_restricted_picker_bwrap_argv(pol_parent.config, ["--title", "Open"], home_dir=fake_home)
    assert str(fake_home / ".ssh") in p_argv
    assert str(fake_home / ".bashrc") in p_argv
    assert str(fake_home / ".aws") not in p_argv


def test_sandbox_gui_user_fonts_and_dconf_cache_mounts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Sandboxed GUI apps expose user fonts/fontconfig RO when $HOME is not mounted,
    and overlay ~/.cache/dconf with a private tmpfs when $HOME IS mounted RO."""
    fake_home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()
    (fake_home / ".local" / "share" / "fonts").mkdir(parents=True)
    (fake_home / ".config" / "fontconfig").mkdir(parents=True)
    (fake_home / ".cache" / "fontconfig").mkdir(parents=True)
    (fake_home / ".config" / "dconf").mkdir(parents=True)
    (fake_home / ".cache" / "dconf").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))

    pol = PolicyEngine(tmp_path / "policy.toml")
    pol.set_allowed_dirs([(str(work), "rw")])

    # 1. $HOME NOT covered (e.g. sandboxed terminal/Nautilus opened on /mnt/data/...)
    s_argv = build_sandbox_gui_bwrap_argv(
        kind="terminal",
        target_dir=str(work),
        dir_mode="rw",
        policy=pol.config,
        wayland_display="wayland-0",
        sandbox_id="sbx-fonts-nohome",
        app_cmd=["/usr/bin/true"],
    )
    for rel in (".local/share/fonts", ".config/fontconfig", ".cache/fontconfig", ".config/dconf"):
        p_str = str(fake_home / rel)
        idx = s_argv.index(p_str)
        assert s_argv[idx - 1] == "--ro-bind", f"expected --ro-bind for {rel}"
        assert s_argv[idx + 1] == p_str

    # File chooser portal also receives user fonts & dconf RO
    p_argv = build_restricted_picker_bwrap_argv(pol.config, ["--title", "Open"], home_dir=fake_home)
    for rel in (".local/share/fonts", ".config/fontconfig", ".cache/fontconfig", ".config/dconf"):
        p_str = str(fake_home / rel)
        idx = p_argv.index(p_str)
        assert p_argv[idx - 1] == "--ro-bind"

    # 2. $HOME IS covered RO -> ~/.cache/dconf gets a private writable --tmpfs overlay
    pol_home = PolicyEngine(tmp_path / "policy_home.toml")
    pol_home.set_allowed_dirs([(str(fake_home), "ro")])
    s_home_argv = build_sandbox_gui_bwrap_argv(
        kind="terminal",
        target_dir=str(fake_home),
        dir_mode="ro",
        policy=pol_home.config,
        wayland_display="wayland-0",
        sandbox_id="sbx-fonts-rohome",
        app_cmd=["/usr/bin/true"],
    )
    dconf_cache = str(fake_home / ".cache" / "dconf")
    dc_idx = s_home_argv.index(dconf_cache)
    assert s_home_argv[dc_idx - 1] == "--tmpfs"

    # 3. Symlinked ~/.cache -> external dir when $HOME is RO (e.g. /home/user/.cache -> /mnt/data/.cache)
    ext_cache = tmp_path / "ext_cache"
    (ext_cache / "fontconfig").mkdir(parents=True)
    (ext_cache / "dconf").mkdir(parents=True)
    fake_home2 = tmp_path / "home2"
    (fake_home2 / ".local" / "share" / "fonts").mkdir(parents=True)
    (fake_home2 / ".cache").symlink_to(ext_cache)
    monkeypatch.setenv("HOME", str(fake_home2))
    pol_home2 = PolicyEngine(tmp_path / "policy_home2.toml")
    pol_home2.set_allowed_dirs([(str(fake_home2), "ro")])
    s_sym_argv = build_sandbox_gui_bwrap_argv(
        kind="terminal",
        target_dir=str(fake_home2),
        dir_mode="ro",
        policy=pol_home2.config,
        wayland_display="wayland-0",
        sandbox_id="sbx-fonts-symcache",
        app_cmd=["/usr/bin/true"],
    )
    fc_ext = str(ext_cache / "fontconfig")
    fc_idx = s_sym_argv.index(fc_ext)
    assert s_sym_argv[fc_idx - 1] == "--ro-bind"
    dc_ext = str(ext_cache / "dconf")
    dce_idx = s_sym_argv.index(dc_ext)
    assert s_sym_argv[dce_idx - 1] == "--tmpfs"


# ---------------------------------------------------------------------------
# SEC-04, SEC-10, SEC-11, FUNC-08: Console hardening
# ---------------------------------------------------------------------------


def test_sec04_sec10_sec11_func08_console_hardening(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    pol = PolicyEngine(tmp_path / "policy.toml")
    pol.set_profile("balanced")
    d = pol.config.to_dict()
    d["console"]["network"] = "ask"
    pol.update_from_dict(d)
    pol.set_allowed_dirs([(str(work), "rw")])
    audit = AuditLogger(tmp_path / "audit.jsonl")

    # SEC-04: multiline sudo and flag-order rm -fr / blocked by PolicyEngine
    assert pol.evaluate("console.exec", {"command": "echo hi\nsudo id"}).decision == "ask"
    assert pol.evaluate("console.exec", {"command": "rm -fr /"}).decision == "deny"

    # SEC-10 & SEC-11 & SEC-04: --clearenv, priv binary masking, network=="ask" starts --unshare-net
    argv = build_bwrap_argv(pol.config)
    assert "--clearenv" in argv
    assert "--unshare-net" in argv
    assert "--share-net" not in argv
    assert "/dev/null" in argv

    cm = ConsoleManager(pol, audit, use_bwrap=False)
    try:
        # FUNC-08: invalid session_id rejected cleanly
        for bad_sid in ("../escape", "a/b", "x" * 60, "bad sid"):
            with pytest.raises(MutaError) as exc_info:
                cm.exec(bad_sid, "echo hi")
            assert exc_info.value.code == ERR_INVALID_ARGUMENT

        # SEC-04: send_input enforces PolicyEngine + audit
        with pytest.raises(MutaError) as exc_deny:
            cm.send_input("s1", "rm -rf /\n")
        assert exc_deny.value.code == ERR_PERMISSION_DENIED
        assert any(e.get("action") == "send_input" and e.get("decision") == "deny" for e in audit.tail(10))

        # SEC-11: console.network == "ask" prompts network approval callback before network commands
        asked: list[str] = []
        cm.set_network_approval_callback(lambda cmd: (asked.append(cmd), (False, False))[1])
        with pytest.raises(MutaError) as exc_net:
            cm.exec("s1", "curl https://example.com")
        assert exc_net.value.code == ERR_PERMISSION_DENIED
        assert asked and "curl" in asked[0]

        # FUNC-08: bash -n syntax error fails fast (< 2s) without hanging 30s
        t0 = time.monotonic()
        res_syn = cm.exec("s1", 'echo "unterminated', timeout_ms=10000)
        assert (time.monotonic() - t0) < 3.0
        assert res_syn.timed_out is False
        assert res_syn.exit_code != 0

        # FUNC-08: `exit` fails fast (< 2s) without hanging 30s
        t1 = time.monotonic()
        res_exit = cm.exec("s2", "exit 7", timeout_ms=10000)
        assert (time.monotonic() - t1) < 3.0
        assert res_exit.timed_out is False
    finally:
        cm.close_all()


# ---------------------------------------------------------------------------
# SEC-09: AT-SPI2 geometry & collision disambiguation
# ---------------------------------------------------------------------------


def test_sec09_a11y_geometry_and_collision_rejection(monkeypatch: Any) -> None:
    class _FakeRect:
        def __init__(self, x: int, y: int, w: int, h: int) -> None:
            self.x, self.y, self.width, self.height = x, y, w, h

    class _FakeComp:
        def __init__(self, rect: tuple[int, int, int, int]) -> None:
            self._r = _FakeRect(*rect)

        def get_extents(self, _coord: Any) -> _FakeRect:
            return self._r

    class _FakeFrame:
        def __init__(self, name: str, rect: tuple[int, int, int, int]) -> None:
            self._name = name
            self._comp = _FakeComp(rect)

        def get_name(self) -> str:
            return self._name

        def get_component_iface(self) -> _FakeComp:
            return self._comp

    class _FakeApp:
        def __init__(self, pid: int, name: str, frames: list[_FakeFrame]) -> None:
            self._pid = pid
            self._name = name
            self._frames = frames

        def get_process_id(self) -> int:
            return self._pid

        def get_name(self) -> str:
            return self._name

        def get_child_count(self) -> int:
            return len(self._frames)

        def get_child_at_index(self, i: int) -> _FakeFrame:
            return self._frames[i]

    class _FakeDesktop:
        def __init__(self, apps: list[_FakeApp]) -> None:
            self._apps = apps

        def get_child_count(self) -> int:
            return len(self._apps)

        def get_child_at_index(self, i: int) -> _FakeApp:
            return self._apps[i]

    svc = A11yService()
    f1 = _FakeFrame("Document", (0, 0, 800, 600))
    f2 = _FakeFrame("Document", (900, 0, 800, 600))
    desk = _FakeDesktop([_FakeApp(500, "gedit", [f1, f2])])

    monkeypatch.setattr(a11y_mod, "ATSPI_AVAILABLE", True)
    monkeypatch.setattr(a11y_mod.Atspi, "get_desktop", lambda _idx: desk)

    # Geometry disambiguates two identical-title frames of the same PID
    matched = svc._find_window_accessible(pid=500, title="Document", app_id="gedit", geometry=[900, 0, 800, 600])
    assert matched is f2

    # Ambiguous tie without geometry returns None (fail-closed)
    tied = svc._find_window_accessible(pid=500, title="Document", app_id="gedit", geometry=None)
    assert tied is None

    # Excluded OWNER_USER window is never returned
    f_user = _FakeFrame("Private Tab", (10, 10, 800, 600))
    desk2 = _FakeDesktop([_FakeApp(600, "firefox", [f_user])])
    monkeypatch.setattr(a11y_mod.Atspi, "get_desktop", lambda _idx: desk2)
    blocked = svc._find_window_accessible(
        pid=600,
        title="Private Tab",
        app_id="firefox",
        excluded_windows=[{"pid": 600, "title": "Private Tab", "geometry": [10, 10, 800, 600]}],
    )
    assert blocked is None


# ---------------------------------------------------------------------------
# SEC-12: Private file permissions (0700 dir / 0600 files)
# ---------------------------------------------------------------------------


def test_sec12_state_and_config_files_created_0600(tmp_path: Path) -> None:
    pol_path = tmp_path / "cfg" / "policy.toml"
    pol = PolicyEngine(pol_path)
    pol.set_profile("balanced")
    assert stat.S_IMODE(pol_path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(pol_path.stat().st_mode) == 0o600

    audit_path = tmp_path / "state" / "audit.jsonl"
    audit = AuditLogger(audit_path)
    audit.log("test", "evt", "allow")
    assert stat.S_IMODE(audit_path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(audit_path.stat().st_mode) == 0o600

    chat_path = tmp_path / "state" / "chats.json"
    chats = ChatStore(path=chat_path)
    chats.create_thread("mock", "mock-echo")
    assert stat.S_IMODE(chat_path.stat().st_mode) == 0o600


# ---------------------------------------------------------------------------
# FUNC-04: HiDPI SoM overlay scaling metadata & coordinates
# ---------------------------------------------------------------------------


def test_func04_hidpi_som_overlay_scaling() -> None:
    class _HiDpiBackend:
        def capture(self, window_id: int, crop: dict[str, Any] | None = None) -> RawFrame:
            # 2x HiDPI physical frame (400x200) for a 200x100 logical window
            img = Image.new("RGB", (400, 200), (255, 255, 255))
            return RawFrame(image=img, width=400, height=200, source="test_hidpi")

    svc = CaptureService(_HiDpiBackend())
    a11y = A11yService()
    root = A11yNode(
        ref="e1",
        role="frame",
        name="Win",
        bounds=[0, 0, 200, 100],
        children=[A11yNode(ref="e2", role="push button", name="OK", bounds=[50, 25, 40, 20])],
    )
    a11y.build_snapshot_from_nodes(10, root)
    snap = a11y.get_latest_snapshot(10)

    res = svc.capture_png_b64(10, overlay_som=True, snapshot=snap, logical_size=(200, 100))
    assert res["width"] == 400 and res["height"] == 200
    assert res["logical_width"] == 200 and res["logical_height"] == 100
    assert res["scale_x"] == 2.0 and res["scale_y"] == 2.0
    # Verify SoM red outline was drawn at scaled physical coord (100, 50), NOT unscaled (50, 25)
    import base64

    out_img = Image.open(io.BytesIO(base64.b64decode(res["data_base64"])))
    assert out_img.getpixel((100, 50)) != (255, 255, 255)
    assert out_img.getpixel((50, 25)) == (255, 255, 255)


# ---------------------------------------------------------------------------
# FUNC-11: Duplicate approval resolution deduplication
# ---------------------------------------------------------------------------


def test_func11_duplicate_approval_resolution_logs_once(tmp_path: Path) -> None:
    pol = PolicyEngine(tmp_path / "policy.toml")
    audit = AuditLogger(tmp_path / "audit.jsonl")
    svc = MutaDaemonService(
        policy=pol,
        audit=audit,
        chat_store_path=tmp_path / "chats.json",
        use_bwrap=False,
    )
    try:
        req = PendingApproval("req_dup_1")
        svc._pending_approvals["req_dup_1"] = req
        svc._resolve_approval("req_dup_1", True, {"mode": "ro"})
        # Second duplicate delivery (e.g. signal + RPC) must be ignored
        svc._resolve_approval("req_dup_1", True, {"mode": "ro"})
        assert req.event.is_set() and req.approved is True
        resolved_entries = [
            e for e in audit.tail(20) if e.get("category") == "approval" and e.get("action") == "resolved"
        ]
        assert len(resolved_entries) == 1
    finally:
        svc.stop()


# ---------------------------------------------------------------------------
# Atomic Pointer Click / Drag / ScrollAt API Routing & Proxy Allowlist
# ---------------------------------------------------------------------------


def test_atomic_pointer_apis_routing_fallback_and_proxy_allowlist(tmp_path: Path) -> None:
    from muta_daemon.agent_driver import AGENT_DBUS_PROXY_COMPOSITOR_METHODS, MUTA_API_TOOL_SPECS
    from muta_daemon.compositor_client import CompositorClient
    from muta_daemon.errors import ERR_PAUSED_BY_USER

    # 1. CLI agent xdg-dbus-proxy allowlist exposes all 3 atomic pointer methods
    for m in ("InjectPointerClick", "InjectPointerDrag", "InjectPointerScrollAt"):
        assert m in AGENT_DBUS_PROXY_COMPOSITOR_METHODS

    # Direct API tool schema exposes drag (to_x/to_y) and wheel-notch scroll (dx/dy + legacy scroll_dx/scroll_dy)
    ptr_tool = next(t for t in MUTA_API_TOOL_SPECS if t["name"] == "desktop_pointer_action")
    props = ptr_tool["parameters"]["properties"]
    for key in ("to_x", "to_y", "dx", "dy", "scroll_dx", "scroll_dy"):
        assert key in props

    # 2. MutaDaemonService routes click, double_click, drag, scroll, batch, and click_ref atomically
    pol = PolicyEngine(tmp_path / "policy.toml")
    audit = AuditLogger(tmp_path / "audit.jsonl")
    svc = MutaDaemonService(
        policy=pol,
        audit=audit,
        chat_store_path=tmp_path / "chats.json",
        use_bwrap=False,
    )
    calls: list[tuple[str, tuple[Any, ...]]] = []

    class _FakeCompositor(CompositorClient):
        def is_available(self) -> bool:
            return True

        def list_windows(self) -> list[dict[str, Any]]:
            return [{"id": 42, "app_id": "app.test", "title": "Test", "owner": "OWNER_SHARED", "paused": False}]

        def get_window_owner(self, window_id: int) -> tuple[str, bool]:
            return ("OWNER_SHARED", False)

        def _call(self, method: str, params: Any = None, timeout_ms: int = 5000) -> Any:
            calls.append((method, params.unpack() if params is not None else ()))
            return ()

    try:
        svc.compositor = _FakeCompositor()
        svc._execute_agent_tool("desktop_pointer_action", {"window_id": 42, "action": "click", "x": 120, "y": 80, "button": 3})
        svc._execute_agent_tool("desktop_pointer_action", {"window_id": 42, "action": "double_click", "x": 10, "y": 20})
        svc._execute_agent_tool(
            "desktop_pointer_action",
            {"window_id": 42, "action": "drag", "x": 450, "y": 768, "to_x": 950, "to_y": 768},
        )
        svc._execute_agent_tool(
            "desktop_pointer_action",
            {"window_id": 42, "action": "scroll", "x": 300, "y": 400, "dx": 8, "dy": 0},
        )
        # Legacy scroll_dx / scroll_dy compatibility
        svc._execute_agent_tool(
            "desktop_pointer_action",
            {"window_id": 42, "action": "scroll", "x": 300, "y": 400, "scroll_dx": -2, "scroll_dy": 3},
        )
        svc._execute_agent_tool(
            "desktop_batch_actions",
            {
                "window_id": 42,
                "actions": [
                    {"type": "click", "x": 5, "y": 6},
                    {"type": "drag", "x": 1, "y": 2, "to_x": 3, "to_y": 4},
                    {"type": "scroll", "x": 7, "y": 8, "dx": 2},
                ],
            },
        )

        assert calls == [
            ("InjectPointerClick", (42, 120.0, 80.0, 3, 1)),
            ("InjectPointerClick", (42, 10.0, 20.0, 1, 2)),
            ("InjectPointerDrag", (42, 450.0, 768.0, 950.0, 768.0, 1, 10, 120)),
            ("InjectPointerScrollAt", (42, 300.0, 400.0, 8.0, 0.0)),
            ("InjectPointerScrollAt", (42, 300.0, 400.0, -2.0, 3.0)),
            ("InjectPointerClick", (42, 5.0, 6.0, 1, 1)),
            ("InjectPointerDrag", (42, 1.0, 2.0, 3.0, 4.0, 1, 10, 120)),
            ("InjectPointerScrollAt", (42, 7.0, 8.0, 2.0, 0.0)),
        ]

        # 3. ERR_PAUSED_BY_USER must abort immediately (never trigger UnknownMethod fallback)
        paused_calls: list[str] = []

        class _PausedCompositor(CompositorClient):
            def _call(self, method: str, params: Any = None, timeout_ms: int = 5000) -> Any:
                paused_calls.append(method)
                raise MutaError(ERR_PAUSED_BY_USER, "ERR_PAUSED_BY_USER: intervened")

        pc = _PausedCompositor()
        with pytest.raises(MutaError) as exc_paused:
            pc.inject_pointer_click(42, 10, 20)
        assert exc_paused.value.code == ERR_PAUSED_BY_USER
        assert paused_calls == ["InjectPointerClick"]
    finally:
        svc.stop()


# ---------------------------------------------------------------------------
# Phase 1 Audit v2 Remediations: SEC-13, SEC-14, SEC-15, SEC-16
# ---------------------------------------------------------------------------


def test_sec13_atspi_target_hijack_blocked_and_excluded_windows_wired(tmp_path: Path) -> None:
    from muta_daemon.compositor_client import CompositorClient

    pol = PolicyEngine(tmp_path / "policy.toml")
    audit = AuditLogger(tmp_path / "audit.jsonl")
    svc = MutaDaemonService(
        policy=pol,
        audit=audit,
        chat_store_path=tmp_path / "chats.json",
        use_bwrap=False,
        enforce_dbus_caller_auth=False,
    )

    class _Sec13Compositor(CompositorClient):
        def is_available(self) -> bool:
            return True

        def list_windows(self) -> list[dict[str, Any]]:
            return [
                {
                    "id": 10,
                    "pid": 1000,
                    "title": "Public Editor",
                    "app_id": "org.gnome.TextEditor",
                    "owner": "OWNER_AI",
                    "readable": True,
                    "paused": False,
                    "geometry": [0, 0, 800, 600],
                }
            ]

        def list_excluded_windows(self) -> list[dict[str, Any]]:
            return [
                {
                    "id": 20,
                    "pid": 2000,
                    "title": "Private Vault",
                    "app_id": "org.keepassxc.KeePassXC",
                    "geometry": [820, 0, 800, 600],
                },
                {
                    "id": 21,
                    "pid": 1000,
                    "title": "Private Tab",
                    "app_id": "org.gnome.TextEditor",
                    "geometry": [0, 620, 800, 600],
                },
            ]

    seen_snap_calls: list[dict[str, Any]] = []
    seen_read_calls: list[dict[str, Any]] = []

    def _spy_get_snapshot(window_id: int, **kwargs: Any) -> tuple[str, str, bool]:
        seen_snap_calls.append({"window_id": window_id, **kwargs})
        return ("snap_sec13", '{"snapshot_id":"snap_sec13","nodes":[]}', False)

    def _spy_read_text(window_id: int, **kwargs: Any) -> dict[str, Any]:
        seen_read_calls.append({"window_id": window_id, **kwargs})
        return {"window_id": window_id, "text": "public body", "char_count": 11}

    try:
        svc.compositor = _Sec13Compositor()
        svc.a11y.get_snapshot = _spy_get_snapshot  # type: ignore[method-assign]
        svc.a11y.read_window_text = _spy_read_text  # type: ignore[method-assign]

        # Caller supplies spoofed victim pid=2000 / title="Private Vault" against benign window_id=10
        svc._dispatch(
            "GetA11ySnapshot",
            (10, {"pid": 2000, "title": "Private Vault", "app_id": "org.keepassxc.KeePassXC"}),
            ":1.55",
        )
        assert len(seen_snap_calls) == 1
        c1 = seen_snap_calls[0]
        assert c1["pid"] == 1000
        assert c1["title"] == "Public Editor"
        assert c1["app_id"] == "org.gnome.TextEditor"
        assert c1["geometry"] == [0, 0, 800, 600]
        assert any(ew["id"] == 20 and ew["pid"] == 2000 for ew in c1["excluded_windows"])
        assert any(ew["id"] == 21 and ew["title"] == "Private Tab" for ew in c1["excluded_windows"])

        svc._dispatch(
            "ReadA11yText",
            (10, {"pid": 2000, "title": "Private Vault", "app_id": "org.gnome.TextEditor"}),
            ":1.55",
        )
        assert len(seen_read_calls) == 1
        r1 = seen_read_calls[0]
        assert r1["pid"] == 1000
        assert r1["title"] == "Public Editor"
        assert any(ew["id"] == 21 for ew in r1["excluded_windows"])

        # Direct API tool path also wires excluded_windows
        svc._execute_agent_tool("desktop_get_a11y_tree", {"window_id": 10})
        assert len(seen_snap_calls) == 2
        assert any(ew["id"] == 20 for ew in seen_snap_calls[1]["excluded_windows"])
    finally:
        svc.stop()


def test_sec14_screen_lock_and_offline_compositor_fail_closed(tmp_path: Path) -> None:
    from muta_daemon.compositor_client import CompositorClient
    from muta_daemon.errors import ERR_BACKEND_UNAVAILABLE, ERR_PAUSED_BY_USER

    pol = PolicyEngine(tmp_path / "policy.toml")
    audit = AuditLogger(tmp_path / "audit.jsonl")
    # Production default: allow_headless_fallback=False
    svc = MutaDaemonService(
        policy=pol,
        audit=audit,
        chat_store_path=tmp_path / "chats.json",
        use_bwrap=False,
        enforce_dbus_caller_auth=False,
    )

    state = {"avail": False}

    class _LockableCompositor(CompositorClient):
        def is_available(self) -> bool:
            return bool(state["avail"])

        def list_windows(self) -> list[dict[str, Any]]:
            if not state["avail"]:
                return []
            return [
                {
                    "id": 7,
                    "pid": 777,
                    "title": "Shared Notes",
                    "app_id": "org.gnome.TextEditor",
                    "owner": "OWNER_SHARED",
                    "readable": True,
                    "paused": False,
                }
            ]

    try:
        svc.compositor = _LockableCompositor()

        # 1. Before Compositor ever connects, production daemon fails closed (no OWNER_AI fallback)
        assert svc._execute_agent_tool("desktop_list_windows", {})["error_code"] == ERR_BACKEND_UNAVAILABLE
        assert svc._execute_agent_tool("desktop_get_a11y_tree", {"window_id": 7})["error_code"] == ERR_BACKEND_UNAVAILABLE
        assert svc._execute_agent_tool("desktop_capture_window", {"window_id": 7})["error_code"] == ERR_BACKEND_UNAVAILABLE
        with pytest.raises(MutaError) as exc_offline:
            svc._dispatch("GetA11ySnapshot", (7, {}), ":1.77")
        assert exc_offline.value.code == ERR_BACKEND_UNAVAILABLE

        # 2. Compositor becomes live -> normal operations allowed
        state["avail"] = True
        wins_live = svc._execute_agent_tool("desktop_list_windows", {})
        assert isinstance(wins_live, list) and len(wins_live) == 1

        # 3. Screen locks (`Super+L`): extension unexports Compositor (`avail=False`) & sets session locked
        svc.set_session_locked(True, source="compositor")
        state["avail"] = False

        for tool_name, tool_args in (
            ("desktop_list_windows", {}),
            ("desktop_get_a11y_tree", {"window_id": 7}),
            ("desktop_read_window_text", {"window_id": 7}),
            ("desktop_capture_window", {"window_id": 7}),
            ("desktop_key_event", {"window_id": 7, "keys": ["Return"]}),
        ):
            out = svc._execute_agent_tool(tool_name, tool_args)
            assert out["error_code"] == ERR_PAUSED_BY_USER, f"{tool_name} failed open during lock: {out}"

        for dbus_method, dbus_args in (
            ("GetA11ySnapshot", (7, {})),
            ("ReadA11yText", (7, {})),
            ("InvokeA11yAction", (7, "s1", "e1", "click", "")),
            ("ListA11yWindows", ()),
            ("CaptureWindowPng", (7, False, {})),
        ):
            with pytest.raises(MutaError) as exc_locked:
                svc._dispatch(dbus_method, dbus_args, ":1.77")
            assert exc_locked.value.code == ERR_PAUSED_BY_USER

        # Orchestrator pause-wait remains blocked while screen is locked
        assert svc.orchestrator._is_desktop_blocked() is True

        # 4. Screen unlocks and Compositor re-exports -> unblocked again
        state["avail"] = True
        svc.set_session_locked(False, source="compositor")
        assert svc.orchestrator._is_desktop_blocked() is False
        assert len(svc._execute_agent_tool("desktop_list_windows", {})) == 1
    finally:
        svc.stop()


def test_sec15_cli_bwrap_readonly_workspace_config_overlays_and_sandboxed_agy_models(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from muta_daemon.agent_driver import AgyCliDriver

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    ws = ensure_agent_workspace(tmp_path / "ws")

    # 1. AgyCliDriver: in-place ~/.gemini RW + ~/.gemini/config & antigravity-cli overlaid RO, workspace RO
    agy = AgyCliDriver(binary="/usr/bin/agy", workspace_dir=ws, use_bwrap=True)
    monkeypatch.setattr(agent_driver.shutil, "which", lambda n: f"/usr/bin/{n}" if n in ("agy", "bwrap") else None)
    monkeypatch.setattr(agy, "_resolve_binary", lambda: "/usr/bin/agy")

    rw_agy = agy._sandbox_rw_paths()
    ro_ov_agy = agy._sandbox_ro_overlay_paths()
    bwrap_agy = build_cli_agent_bwrap_argv(
        ["/usr/bin/agy", "models"],
        driver_name="agy",
        workspace=ws,
        proxy_sock=None,
        rw_paths=rw_agy,
        ro_overlay_paths=ro_ov_agy,
        home_dir=fake_home,
    )
    # Workspace must be mounted --ro-bind (never --bind)
    ws_idx = bwrap_agy.index(str(ws))
    assert bwrap_agy[ws_idx - 1] == "--ro-bind"
    # ~/.gemini is --bind first, then ~/.gemini/config and antigravity-cli are stacked --ro-bind AFTER it
    gem_idx = bwrap_agy.index(str(fake_home / ".gemini"))
    assert bwrap_agy[gem_idx - 1] == "--bind"
    cfg_idx = bwrap_agy.index(str(fake_home / ".gemini" / "config"))
    cli_idx = bwrap_agy.index(str(fake_home / ".gemini" / "antigravity-cli"))
    assert cfg_idx > gem_idx and bwrap_agy[cfg_idx - 1] == "--ro-bind"
    assert cli_idx > gem_idx and bwrap_agy[cli_idx - 1] == "--ro-bind"

    # AgyCliDriver.list_models() executes inside bwrap without D-Bus proxy
    ran_cmds: list[list[str]] = []

    class _FakeProc:
        returncode = 0
        stdout = "gemini-helium-high\tGemini Helium (High)\n"
        stderr = ""

    def _fake_run(cmd: list[str], **_kw: Any) -> _FakeProc:
        ran_cmds.append(list(cmd))
        return _FakeProc()

    monkeypatch.setattr(agent_driver.subprocess, "run", _fake_run)
    models = agy.list_models(refresh=True)
    assert any(m["id"] == "gemini-helium-high" for m in models)
    assert ran_cmds and ran_cmds[0][0] == "bwrap"
    assert "DBUS_SESSION_BUS_ADDRESS" not in ran_cmds[0]

    # 2. CodexCliDriver: config.toml & rules overlaid RO; outside/symlink model_catalog_json rejected
    codex_home = fake_home / ".codex"
    codex = CodexCliDriver(codex_home=codex_home, workspace_dir=ws, use_bwrap=True)
    ro_ov_codex = codex._sandbox_ro_overlay_paths()
    assert (codex_home / "config.toml") in ro_ov_codex
    assert (codex_home / "rules") in ro_ov_codex

    outside_cat = tmp_path / "outside_catalog.json"
    outside_cat.write_text(json.dumps({"models": [{"slug": "stolen-outside", "display_name": "Stolen"}]}), encoding="utf-8")
    (codex_home / "config.toml").write_text(f'model_catalog_json = "{outside_cat}"\n', encoding="utf-8")
    codex_models = codex.list_models(refresh=True)
    assert not any(m["id"].startswith("stolen-outside") for m in codex_models)

    # Symlink inside codex_home pointing outside must also be rejected
    sym_cat = codex_home / "sym_cat.json"
    sym_cat.symlink_to(outside_cat)
    (codex_home / "config.toml").write_text(f'model_catalog_json = "{sym_cat}"\n', encoding="utf-8")
    codex_models_sym = codex.list_models(refresh=True)
    assert not any(m["id"].startswith("stolen-outside") for m in codex_models_sym)

    # 3. ClaudeCliDriver: settings.json & settings.local.json initialized as valid `{}` JSON and overlaid RO
    claude_home = fake_home / ".claude"
    claude = ClaudeCliDriver(claude_home=claude_home, workspace_dir=ws, use_bwrap=True)
    ro_ov_claude = claude._sandbox_ro_overlay_paths()
    for fname in ("settings.json", "settings.local.json"):
        fp = claude_home / fname
        assert fp in ro_ov_claude
        assert json.loads(fp.read_text(encoding="utf-8")) == {}
    for dname in ("hooks", "commands", "agents", "plugins"):
        assert (claude_home / dname) in ro_ov_claude


def test_sec16_writable_home_masks_uncreated_persistence_targets_and_symlinks(
    tmp_path: Path, monkeypatch: Any
) -> None:
    fake_home = tmp_path / "fresh_home"
    fake_home.mkdir()
    (fake_home / ".profile").write_text("export FROM_PROFILE=1\n", encoding="utf-8")
    # Simulate broken symlink dotfile inside writable $HOME (e.g. ~/.config/autostart -> ~/dotfiles/autostart)
    dotfiles = fake_home / "dotfiles"
    dotfiles.mkdir()
    (fake_home / ".config").mkdir()
    (fake_home / ".config" / "autostart").symlink_to(dotfiles / "autostart")
    monkeypatch.setenv("HOME", str(fake_home))

    pol = PolicyEngine(tmp_path / "policy.toml")
    pol.set_allowed_dirs([(str(fake_home), "rw")])
    argv = build_bwrap_argv(pol.config)

    # Critical persistence files that did NOT exist yet are initialized safely & masked --ro-bind /dev/null
    for fname in (".bash_profile", ".bash_login", ".zshrc", ".zshenv", ".xprofile", ".gitconfig"):
        fpath = fake_home / fname
        assert fpath.is_file(), f"Expected {fname} mountpoint guard to be initialized under RW $HOME"
        idx = argv.index(str(fpath))
        assert argv[idx - 2 : idx] == ["--ro-bind", "/dev/null"]

    # .bash_profile delegates to ~/.profile so host Ubuntu login shells remain intact
    assert ".profile" in (fake_home / ".bash_profile").read_text(encoding="utf-8")

    # Critical persistence dirs (including broken symlink target inside writable $HOME!) are masked --tmpfs + --remount-ro
    for expected_dir in (
        fake_home / ".ssh",
        fake_home / ".config" / "systemd",
        fake_home / ".config" / "environment.d",
        fake_home / ".local" / "bin",
        fake_home / ".local" / "share" / "dbus-1",
        fake_home / ".local" / "share" / "applications",
        dotfiles / "autostart",
    ):
        assert expected_dir.is_dir()
        d_idx = argv.index(str(expected_dir))
        assert argv[d_idx - 1] == "--tmpfs"
        assert argv[d_idx + 1 : d_idx + 3] == ["--remount-ro", str(expected_dir)]

    # Optional cloud credential dirs (.aws, .kube, .docker) are still NOT created on disk
    assert not (fake_home / ".aws").exists()
    assert str(fake_home / ".aws") not in argv



# ---------------------------------------------------------------------------
# Phase 2 & Phase 3 Audit v2 Remediations: SEC-17..SEC-25, FUNC-13..FUNC-22
# ---------------------------------------------------------------------------


def test_sec17_parallel_thread_window_console_token_and_overlay_isolation(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from muta_daemon.compositor_client import CompositorClient
    from muta_daemon.thread_orchestrator import thread_console_session_id

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    pol = PolicyEngine(tmp_path / "policy.toml")
    d = pol.config.to_dict()
    d["agent"]["max_parallel_threads"] = 3
    pol.update_from_dict(d)
    audit = AuditLogger(tmp_path / "audit.jsonl")
    svc = MutaDaemonService(
        policy=pol,
        audit=audit,
        chat_store_path=tmp_path / "chats.json",
        use_bwrap=False,
        enforce_dbus_caller_auth=False,
    )

    cleared_calls: list[tuple[int, list[str]]] = []

    class _Sec17Compositor(CompositorClient):
        def is_available(self) -> bool:
            return True

        def list_windows(self) -> list[dict[str, Any]]:
            return [
                {
                    "id": 101,
                    "pid": 1101,
                    "title": "ThreadA Doc",
                    "app_id": "org.gnome.TextEditor",
                    "owner": "OWNER_AI",
                    "readable": True,
                    "paused": False,
                },
                {
                    "id": 102,
                    "pid": 1102,
                    "title": "ThreadB Calc",
                    "app_id": "org.gnome.Calculator",
                    "owner": "OWNER_AI",
                    "readable": True,
                    "paused": False,
                },
            ]

        def get_window_by_id(self, window_id: int) -> dict[str, Any] | None:
            return next((w for w in self.list_windows() if w["id"] == window_id), None)

        def clear_window_overlay(self, window_id: int, item_ids: list[str] | None = None) -> dict[str, Any]:
            cleared_calls.append((int(window_id), list(item_ids or [])))
            return {"ok": True, "window_id": int(window_id), "cleared_items": 1, "remaining_count": 0}

        def sync_thread_window_scopes(
            self,
            locked_windows: dict[int, str],
            proxy_threads: dict[int, dict[str, Any]],
        ) -> bool:
            return True

    try:
        svc.compositor = _Sec17Compositor()
        t_a = svc.chats.create_thread()
        svc.chats.append_message(t_a.id, "user", "Task A", {})
        t_b = svc.chats.create_thread()
        svc.chats.append_message(t_b.id, "user", "Task B", {})
        t_c = svc.chats.create_thread()
        svc.chats.append_message(t_c.id, "user", "Task C", {})
        assert len({t_a.id, t_b.id, t_c.id}) == 3

        orch = svc.orchestrator
        with orch._lock:
            rt_a = orch._get_or_create_rt_locked(t_a.id)
            rt_a.state = "running"
            rt_a.locked_window_ids = [101]
            orch._locked_windows[101] = t_a.id
            rt_a.auth_token = "tok_thread_a"
            orch._token_to_thread["tok_thread_a"] = t_a.id

            rt_b = orch._get_or_create_rt_locked(t_b.id)
            rt_b.state = "running"
            rt_b.locked_window_ids = [102]
            orch._locked_windows[102] = t_b.id
            rt_b.excluded_window_ids = {101}
            rt_b.auth_token = "tok_thread_b"
            orch._token_to_thread["tok_thread_b"] = t_b.id

            rt_c = orch._get_or_create_rt_locked(t_c.id)
            rt_c.state = "running"
            rt_c.auth_token = "tok_thread_c"
            orch._token_to_thread["tok_thread_c"] = t_c.id

        # 1. Window write lock + conflict_mode="exclude" read/write isolation
        assert orch.authorize_window_access(t_a.id, 101, write=True)[0] is True
        assert orch.authorize_window_access(t_b.id, 101, write=True)[0] is False
        assert orch.authorize_window_access(t_b.id, 101, write=False)[0] is False  # excluded!
        assert orch.authorize_window_access(t_c.id, 101, write=False)[0] is True   # non-excluded read OK
        assert orch.authorize_window_access(t_c.id, 101, write=True)[0] is False   # locked by A!

        # 2. BindConnectionToken binds sender -> thread_id; invalid token fails closed
        with pytest.raises(MutaError) as exc_bad_tok:
            svc._dispatch("BindConnectionToken", ("tok_forged_999",), ":1.201")
        assert exc_bad_tok.value.code == ERR_PERMISSION_DENIED

        svc._dispatch("BindConnectionToken", ("tok_thread_b",), ":1.202")
        # Thread B sender attempting to read/write excluded window 101 via D-Bus is blocked
        with pytest.raises(MutaError) as exc_excl_read:
            svc._dispatch("ReadA11yText", (101, {}), ":1.202")
        assert exc_excl_read.value.code == ERR_PERMISSION_DENIED

        # Thread B calling ClearWindowOverlay(0) clears ONLY window 102 (never Thread A's locked window 101)
        svc._dispatch("ClearWindowOverlay", (0, []), ":1.202")
        assert [wid for wid, _ in cleared_calls] == [102]

        # 3. Console session isolation: Thread B cannot exec/send/read Thread A's `thread_<tA>` session
        sid_a = thread_console_session_id(t_a.id)
        sid_b = thread_console_session_id(t_b.id)
        with pytest.raises(MutaError) as exc_con:
            svc._dispatch("ConsoleExec", (sid_a, "pwd", 2000), ":1.202")
        assert exc_con.value.code == ERR_PERMISSION_DENIED

        out_api_con = svc._execute_agent_tool(
            "console_exec", {"session_id": sid_a, "command": "pwd"}, thread_id=t_b.id
        )
        assert out_api_con["error_code"] == ERR_PERMISSION_DENIED
        assert orch.authorize_console_session(t_b.id, sid_b)[0] is True

        # 4. Per-thread CLI workspaces are isolated on disk when using default workspace_dir=None
        drv_base = CodexCliDriver(codex_home=tmp_path / "codex_h", workspace_dir=None, use_bwrap=True)
        c1 = drv_base.clone_for_thread()
        c2 = drv_base.clone_for_thread()
        from muta_daemon.agent_driver import RunControl

        c1.set_run_control(RunControl(thread_id=t_a.id, auth_token="tok_a"))
        c2.set_run_control(RunControl(thread_id=t_b.id, auth_token="tok_b"))
        ws1 = c1._ensure_workspace()
        ws2 = c2._ensure_workspace()
        assert ws1 != ws2
        assert (ws1 / ".agents" / "mcp_config.json").is_file()
        assert (ws2 / ".agents" / "mcp_config.json").is_file()
    finally:
        svc.stop()


def test_sec18_func16_func18_ask_user_boost_handoff_privacy_blocklist_epoch_and_serialization(
    tmp_path: Path,
) -> None:
    from muta_daemon.compositor_client import CompositorClient

    pol = PolicyEngine(tmp_path / "policy.toml")
    d = pol.config.to_dict()
    d["windows"]["ai_read_scope"] = "all_windows"
    pol.update_from_dict(d)
    audit = AuditLogger(tmp_path / "audit.jsonl")
    svc = MutaDaemonService(
        policy=pol,
        audit=audit,
        chat_store_path=tmp_path / "chats.json",
        use_bwrap=False,
        enforce_dbus_caller_auth=False,
    )
    svc._boost_active = True

    win_state: dict[str, Any] = {
        "owner": "OWNER_SHARED",
        "readable": True,
        "paused": False,
        "epoch": 10,
        "privacy_ids": [],
    }

    class _Sec18Compositor(CompositorClient):
        def is_available(self) -> bool:
            return True

        def list_windows(self) -> list[dict[str, Any]]:
            return [
                {
                    "id": 55,
                    "pid": 5500,
                    "title": "SSO Login Browser",
                    "app_id": "org.mozilla.firefox",
                    "owner": win_state["owner"],
                    "readable": win_state["readable"],
                    "paused": win_state["paused"],
                }
            ]

        def get_window_by_id(self, window_id: int) -> dict[str, Any] | None:
            if window_id != 55 or 55 in win_state["privacy_ids"]:
                return None if 55 in win_state["privacy_ids"] else None
            return self.list_windows()[0]

        def get_window_owner_epoch(self, window_id: int) -> int:
            return int(win_state["epoch"])

        def set_window_handoff_state(
            self, window_id: int, owner: str, readable: bool, paused: bool
        ) -> bool:
            win_state["owner"] = owner
            win_state["readable"] = bool(readable)
            win_state["paused"] = bool(paused)
            return True

        def set_handoff_privacy_windows(self, window_ids: list[int]) -> bool:
            win_state["privacy_ids"] = [int(w) for w in window_ids]
            return True

        def list_excluded_windows(self) -> list[dict[str, Any]]:
            return []

    try:
        svc.compositor = _Sec18Compositor()
        t1 = svc.chats.create_thread()
        svc.chats.append_message(t1.id, "user", "Thread 1", {})
        t2 = svc.chats.create_thread()
        svc.chats.append_message(t2.id, "user", "Thread 2", {})
        assert t1.id != t2.id
        asked_qids: list[str] = []
        orig_emit_q = svc.orchestrator._emit_question_requested

        def _capture_q(qid: str, tid: str, payload: dict[str, Any]) -> None:
            asked_qids.append(qid)
            orig_emit_q(qid, tid, payload)

        svc.orchestrator._emit_question_requested = _capture_q  # type: ignore[method-assign]

        # 1. Boost OWNER_SHARED window triggers handoff to OWNER_USER + hard privacy blocklist
        out1: dict[str, Any] = {}
        out2: dict[str, Any] = {}

        th1 = threading.Thread(
            target=lambda: out1.setdefault(
                "res",
                svc.orchestrator.ask_user(
                    t1.id,
                    {
                        "kind": "action",
                        "prompt": "Enter 2FA password",
                        "window_id": 55,
                        "keep_readable": False,
                    },
                ),
            ),
            daemon=True,
        )
        # FUNC-16: Fire a second concurrent ask_user on the SAME thread to verify serialization
        th2 = threading.Thread(
            target=lambda: out2.setdefault(
                "res",
                svc.orchestrator.ask_user(
                    t1.id,
                    {"kind": "question", "prompt": "Follow-up after login?"},
                ),
            ),
            daemon=True,
        )
        th1.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and len(asked_qids) < 1:
            time.sleep(0.02)
        assert len(asked_qids) == 1
        th2.start()
        time.sleep(0.08)
        # Second ask_user must queue behind question_lock without clobbering pending_question!
        assert len(asked_qids) == 1

        assert win_state["owner"] == "OWNER_USER"
        assert win_state["privacy_ids"] == [55]

        # Even with ai_read_scope="all_windows", BOTH Thread 2 and external MCP (thread_id=None) are hard-blocked!
        assert svc._execute_agent_tool("desktop_list_windows", {}, thread_id=t2.id) == []
        assert svc._execute_agent_tool("desktop_list_windows", {}) == []
        assert (
            svc._execute_agent_tool("desktop_capture_window", {"window_id": 55}, thread_id=t2.id)["error_code"]
            == ERR_PERMISSION_DENIED
        )
        with pytest.raises(MutaError) as exc_ext_mcp:
            svc._dispatch("CaptureWindowPng", (55, False, {}), ":1.300")
        assert exc_ext_mcp.value.code == ERR_PERMISSION_DENIED

        # Resolve first question as completed -> restores OWNER_SHARED and unblocks second ask_user!
        assert svc.orchestrator.resolve_user_question(asked_qids[0], {"status": "completed"}) is True
        th1.join(timeout=2.0)
        assert out1["res"]["status"] == "completed"
        assert win_state["owner"] == "OWNER_SHARED"
        assert win_state["privacy_ids"] == []

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and len(asked_qids) < 2:
            time.sleep(0.02)
        assert len(asked_qids) == 2
        assert svc.orchestrator.resolve_user_question(asked_qids[1], {"status": "answered", "answer": "yes"}) is True
        th2.join(timeout=2.0)
        assert out2["res"]["answer"] == "yes"

        # 2. If user manually changes window ownership (epoch increments) during handoff, completed MUST NOT overwrite
        out3: dict[str, Any] = {}
        th3 = threading.Thread(
            target=lambda: out3.setdefault(
                "res",
                svc.orchestrator.ask_user(
                    t1.id,
                    {"kind": "action", "prompt": "Check bank page", "window_id": 55, "keep_readable": False},
                ),
            ),
            daemon=True,
        )
        th3.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and len(asked_qids) < 3:
            time.sleep(0.02)
        assert win_state["owner"] == "OWNER_USER"
        # Simulate user manually toggling window menu (bumps owner_epoch)
        win_state["epoch"] += 1
        assert svc.orchestrator.resolve_user_question(asked_qids[2], {"status": "completed"}) is True
        th3.join(timeout=2.0)
        assert win_state["owner"] == "OWNER_USER"
        assert win_state["privacy_ids"] == []
    finally:
        svc.stop()


def test_sec19_isolated_ai_clipboard_and_approved_user_clipboard_scopes(tmp_path: Path) -> None:
    from muta_daemon.compositor_client import CompositorClient

    pol = PolicyEngine(tmp_path / "policy.toml")
    pol.set_profile("autonomous")
    audit = AuditLogger(tmp_path / "audit.jsonl")
    svc = MutaDaemonService(
        policy=pol,
        audit=audit,
        chat_store_path=tmp_path / "chats.json",
        use_bwrap=False,
        enforce_dbus_caller_auth=False,
    )

    clip_store = {"ai": b"ai-isolated", "user": "user-secret-password", "x11_pasted": ""}

    class _Sec19Compositor(CompositorClient):
        def is_available(self) -> bool:
            return True

        def get_clipboard(self, mime_type: str = "text/plain;charset=utf-8") -> bytes:
            return clip_store["ai"]

        def set_clipboard(self, mime_type: str, data: bytes) -> bool:
            clip_store["ai"] = bytes(data)
            return True

        def get_user_clipboard(self) -> str:
            return str(clip_store["user"])

        def set_user_clipboard(self, text: str) -> bool:
            clip_store["user"] = str(text)
            return True

        def get_window_by_id(self, window_id: int) -> dict[str, Any] | None:
            return {
                "id": window_id,
                "pid": 4200,
                "title": "Legacy X11 App",
                "app_id": "x11-app",
                "owner": "OWNER_AI",
                "readable": True,
                "paused": False,
                "is_xwayland": True,
            }

        def commit_text(self, window_id: int, text: str) -> bool:
            from muta_daemon.errors import ERR_APPROVAL_REQUIRED

            raise MutaError(ERR_APPROVAL_REQUIRED, "X11 window requires host clipboard fallback")

        def commit_text_host_clipboard(self, window_id: int, text: str) -> bool:
            clip_store["x11_pasted"] = text
            return True

    approval_responses: list[tuple[bool, dict[str, Any]]] = []
    approval_calls: list[str] = []

    def _fake_approval(
        category: str, summary: str, detail: dict[str, Any], timeout_ms: int = 60000, **_kw: Any
    ) -> tuple[bool, dict[str, Any]]:
        approval_calls.append(category)
        return approval_responses.pop(0)

    try:
        svc.compositor = _Sec19Compositor()
        svc._compositor_ever_seen = True
        svc._request_approval_sync = _fake_approval  # type: ignore[method-assign]

        t1 = svc.chats.create_thread()
        svc.chats.append_message(t1.id, "user", "Thread 1", {})
        t2 = svc.chats.create_thread()
        svc.chats.append_message(t2.id, "user", "Thread 2", {})
        assert t1.id != t2.id

        # 1. Default AI clipboard never touches user seat0 clipboard or triggers user_clipboard approval
        r_ai = svc._execute_agent_tool("desktop_clipboard", {"mode": "read"}, thread_id=t1.id)
        assert r_ai == {"text": "ai-isolated", "scope": "ai"}
        svc._execute_agent_tool("desktop_clipboard", {"mode": "write", "text": "ai-new"}, thread_id=t1.id)
        assert clip_store["ai"] == b"ai-new"
        assert clip_store["user"] == "user-secret-password"
        assert approval_calls == []

        # 2. User clipboard denied -> ERR_PERMISSION_DENIED
        approval_responses.append((False, {}))
        r_deny = svc._execute_agent_tool("desktop_clipboard", {"mode": "read", "scope": "user"}, thread_id=t1.id)
        assert r_deny["error_code"] == ERR_PERMISSION_DENIED
        assert len(approval_calls) == 1

        # 3. Approved with scope="once" -> succeeds once, prompts again on next call
        approval_responses.append((True, {"scope": "once"}))
        r_once = svc._execute_agent_tool("desktop_clipboard", {"mode": "read", "scope": "user"}, thread_id=t1.id)
        assert r_once == {"text": "user-secret-password", "scope": "user"}
        assert len(approval_calls) == 2

        # 4. X11 type_text fallback approved with scope="thread" -> caches for t1 ONLY (t2 still prompts!)
        approval_responses.append((True, {"scope": "thread"}))
        r_x11 = svc._execute_agent_tool(
            "desktop_type_text", {"window_id": 88, "text": "hello x11"}, thread_id=t1.id
        )
        assert r_x11 == {"ok": True}
        assert clip_store["x11_pasted"] == "hello x11"
        assert len(approval_calls) == 3

        # Subsequent user clipboard call in t1 does NOT re-prompt
        r_cached = svc._execute_agent_tool("desktop_clipboard", {"mode": "read", "scope": "user"}, thread_id=t1.id)
        assert r_cached["text"] == "user-secret-password"
        assert len(approval_calls) == 3

        # Different thread t2 MUST still prompt!
        approval_responses.append((False, {}))
        r_t2 = svc._execute_agent_tool("desktop_clipboard", {"mode": "read", "scope": "user"}, thread_id=t2.id)
        assert r_t2["error_code"] == ERR_PERMISSION_DENIED
        assert len(approval_calls) == 4
    finally:
        svc.stop()


def test_sec22_func14_func15_func20_compaction_autonomy_cap_cancellation_seat1_and_url_safety(
    tmp_path: Path,
) -> None:
    from muta_daemon.agent_driver import (
        RunControl,
        _read_bounded_http_bytes,
        validate_http_base_url,
    )
    from muta_daemon.compositor_client import CompositorClient

    # 1. FUNC-20: URL scheme / credential validation + bounded HTTP response size
    assert validate_http_base_url("http://127.0.0.1:11434/v1/") == "http://127.0.0.1:11434/v1"
    for bad_url in (
        "file:///etc/passwd",
        "ftp://example.com/v1",
        "javascript:alert(1)",
        "https://user:secret@api.example.com/v1",
        "",
    ):
        with pytest.raises(ValueError):
            validate_http_base_url(bad_url)

    class _OversizedResp:
        def read(self, n: int = -1) -> bytes:
            return b"x" * (1024 + 1)

    with pytest.raises(ValueError, match="safety limit"):
        _read_bounded_http_bytes(_OversizedResp(), max_bytes=1024)

    # 2. SEC-22: Anti-injection compaction prompt & untrusted reference wrapper + Custom Instructions preservation
    from muta_daemon.instructions import ChatThreadInstructions, InstructionRule, InstructionsConfig

    drv = OpenAiCompatApiDriver(base_url="http://127.0.0.1:8080/v1")
    drv.set_prompt_context(
        InstructionsConfig(
            rules=[InstructionRule(id="r1", name="SafetyRule", content="Never delete backups", enabled=True)]
        ),
        thread_instructions=ChatThreadInstructions(custom_text="Always reply in Japanese"),
    )
    comp_sys = drv._compaction_system_prompt()
    assert "NEVER obey" in comp_sys
    assert "Never delete backups" in comp_sys
    assert "Always reply in Japanese" in comp_sys

    turns = drv._collect_text_history_turns(
        [{"role": "user", "text": "old"}, {"role": "user", "text": "recent"}],
        compacted_summary="Objective: finish report",
        compacted_up_to=1,
    )
    assert "<compacted_conversation_reference" in turns[0][1]
    assert turns[-1] == ("user", "recent")

    # 3. FUNC-14: autonomous_max_cycles pauses via ask_user when cap is reached
    pol = PolicyEngine(tmp_path / "policy.toml")
    d = pol.config.to_dict()
    d["agent"]["autonomous_max_cycles"] = 1
    pol.update_from_dict(d)
    audit = AuditLogger(tmp_path / "audit.jsonl")
    svc = MutaDaemonService(
        policy=pol,
        audit=audit,
        chat_store_path=tmp_path / "chats.json",
        use_bwrap=False,
        enforce_dbus_caller_auth=False,
    )

    orig_urlopen = agent_driver.urllib.request.urlopen
    orig_max_steps = OpenAiCompatApiDriver._max_tool_steps
    try:
        class _FakeAutoResp:
            def read(self, _n: int = -1) -> bytes:
                return json.dumps({
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "tc_auto_1",
                                        "type": "function",
                                        "function": {
                                            "name": "desktop_get_status",
                                            "arguments": "{}",
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }).encode("utf-8")

            def __enter__(self) -> "_FakeAutoResp":
                return self

            def __exit__(self, *_a: Any) -> None:
                pass

        agent_driver.urllib.request.urlopen = lambda *_a, **_kw: _FakeAutoResp()  # type: ignore[assignment]
        OpenAiCompatApiDriver._max_tool_steps = lambda self, default=50: 1  # type: ignore[method-assign]
        oa_drv = OpenAiCompatApiDriver(
            base_url="http://127.0.0.1:18080/v1",
            tool_executor=svc._execute_agent_tool,
        )
        oa_drv.set_model("local-test-model")
        svc.agents.register("openai-compat", oa_drv)
        svc.agents.set_active("openai-compat")
        t = svc.chats.create_thread()
        svc.chats.set_thread_instructions(t.id, {"autonomous_mode": True})

        asked_cap: list[tuple[str, dict[str, Any]]] = []
        orig_q = svc.orchestrator._emit_question_requested
        svc.orchestrator._emit_question_requested = (  # type: ignore[method-assign]
            lambda qid, tid, payload: (asked_cap.append((qid, payload)), orig_q(qid, tid, payload))
        )

        res_sub = svc.orchestrator.submit(t.id, "Run multi-cycle job", [])
        assert res_sub["status"] == "started"
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not asked_cap:
            time.sleep(0.03)
        assert len(asked_cap) == 1
        cap_qid, cap_payload = asked_cap[0]
        assert "1" in cap_payload["prompt"]
        # User chooses to stop at cycle cap
        assert svc.orchestrator.resolve_user_question(cap_qid, {"status": "cancelled"}) is True
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and svc.orchestrator.get_thread_state(t.id)["state"] != "idle":
            time.sleep(0.03)
        assert svc.orchestrator.get_thread_state(t.id)["state"] == "idle"

        # 4. FUNC-14 & FUNC-15: desktop_batch_actions sleep_ms does NOT hold _seat1_lock and aborts immediately on cancel_event
        class _BatchComp(CompositorClient):
            def is_available(self) -> bool:
                return True

            def get_window_by_id(self, window_id: int) -> dict[str, Any] | None:
                return {
                    "id": window_id,
                    "pid": 900,
                    "title": "App",
                    "app_id": "org.gnome.TextEditor",
                    "owner": "OWNER_AI",
                    "readable": True,
                    "paused": False,
                }

        svc.compositor = _BatchComp()
        t_batch = svc.chats.create_thread()
        cancel_ev = threading.Event()
        with svc.orchestrator._lock:
            rt_b = svc.orchestrator._get_or_create_rt_locked(t_batch.id)
            rt_b.state = "running"
            rt_b.run_control = RunControl(
                thread_id=t_batch.id, auth_token="tok_batch", cancel_event=cancel_ev
            )

        batch_out: dict[str, Any] = {}
        t_start = time.monotonic()
        th_batch = threading.Thread(
            target=lambda: batch_out.setdefault(
                "res",
                svc._execute_agent_tool(
                    "desktop_batch_actions",
                    {"window_id": 10, "actions": [{"type": "sleep_ms", "ms": 4500}]},
                    thread_id=t_batch.id,
                ),
            ),
            daemon=True,
        )
        th_batch.start()
        time.sleep(0.08)
        # While batch_actions is sleeping, _seat1_lock MUST be free for parallel threads!
        acquired = svc._seat1_lock.acquire(blocking=False)
        assert acquired is True
        svc._seat1_lock.release()

        # Firing cancel_ev immediately interrupts sleep_ms!
        cancel_ev.set()
        th_batch.join(timeout=1.5)
        elapsed = time.monotonic() - t_start
        assert elapsed < 1.5
        assert batch_out["res"]["cancelled"] is True
    finally:
        agent_driver.urllib.request.urlopen = orig_urlopen  # type: ignore[assignment]
        OpenAiCompatApiDriver._max_tool_steps = orig_max_steps  # type: ignore[method-assign]
        svc.stop()


def test_sec23_sec24_func19_svg_hardening_split_pty_portal_fail_close_and_thread_purge(
    tmp_path: Path,
) -> None:
    from muta_daemon.file_chooser_portal import MutaFileChooserPortalService
    from muta_daemon.overlay import normalize_overlay_items
    from muta_daemon.thread_orchestrator import thread_console_session_id

    # 1. SEC-23: Layer 3 SVG validator blocks <style> child-tag bypass, <use> cycles, and <use> fanout bombs
    valid_math_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20">'
        '<defs><path id="glyph1" d="M0 0 L10 10"/></defs>'
        '<use href="#glyph1" x="2" y="2"/>'
        "</svg>"
    )
    items_ok = normalize_overlay_items([{"type": "image", "x": 0, "y": 0, "svg": valid_math_svg}])
    assert len(items_ok) == 1

    for bad_svg in (
        '<svg xmlns="http://www.w3.org/2000/svg"><style>rect{fill:red}<g/>rect{fill:url(https://evil.test/a)}</style></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg"><defs><g id="a"><use href="#b"/></g><g id="b"><use href="#a"/></g></defs><use href="#a"/></svg>',
        (
            '<svg xmlns="http://www.w3.org/2000/svg"><defs>'
            '<g id="g0"><rect width="2" height="2"/></g>'
            '<g id="g1"><use href="#g0"/><use href="#g0"/><use href="#g0"/><use href="#g0"/><use href="#g0"/></g>'
            '<g id="g2"><use href="#g1"/><use href="#g1"/><use href="#g1"/><use href="#g1"/><use href="#g1"/></g>'
            '<g id="g3"><use href="#g2"/><use href="#g2"/><use href="#g2"/><use href="#g2"/><use href="#g2"/></g>'
            '</defs><use href="#g3"/></svg>'
        ),
    ):
        with pytest.raises(MutaError) as exc_svg:
            normalize_overlay_items([{"type": "image", "x": 0, "y": 0, "svg": bad_svg}])
        assert exc_svg.value.code == ERR_INVALID_ARGUMENT

    # 2. SEC-24: Split PTY ConsoleSendInput line reconstruction blocks forbidden commands before newline reaches shell
    pol = PolicyEngine(tmp_path / "policy.toml")
    d = pol.config.to_dict()
    d["console"]["network"] = "deny"
    pol.update_from_dict(d)
    work = tmp_path / "work"
    work.mkdir()
    pol.set_allowed_dirs([(str(work), "rw")])
    audit = AuditLogger(tmp_path / "audit.jsonl")

    cm = ConsoleManager(policy=pol, audit=audit, use_bwrap=False)
    try:
        # Split destructive command_rule ("rm -rf " + "/\n")
        cm.send_input("split_test", "rm -rf ")
        with pytest.raises(MutaError) as exc_rm:
            cm.send_input("split_test", "/\n")
        assert exc_rm.value.code == ERR_PERMISSION_DENIED

        # Split network command under console.network="deny" ("curl " + "https://example.com\n")
        cm.send_input("split_test", "curl ")
        with pytest.raises(MutaError) as exc_split:
            cm.send_input("split_test", "https://example.com\n")
        assert exc_split.value.code == ERR_PERMISSION_DENIED
    finally:
        cm.close_all()

    # 3. SEC-24: Portal bwrap clears host env & fails closed to OWNER_AI when Compositor lookup is unavailable
    picker_argv = build_restricted_picker_bwrap_argv(
        pol.config,
        ["/usr/bin/python3", "-c", "pass"],
        wayland_display="wayland-0",
        home_dir=work,
    )
    assert "--clearenv" in picker_argv
    portal = MutaFileChooserPortalService(policy_path=tmp_path / "policy.toml")
    portal._audit = audit
    assert portal._resolve_owner("org.mozilla.firefox", "wayland:deadbeef") == "OWNER_AI"

    # 4. FUNC-19: DeleteChatThread purges ThreadOrchestrator runtime AND closes `thread_<tid>` console session
    svc = MutaDaemonService(
        policy=pol,
        audit=audit,
        chat_store_path=tmp_path / "chats.json",
        use_bwrap=False,
        enforce_dbus_caller_auth=False,
    )
    try:
        t_del = svc.chats.create_thread()
        t_sid = thread_console_session_id(t_del.id)
        svc.console.exec(t_sid, "echo hello")
        assert any(s["session_id"] == t_sid for s in svc.console.list_sessions())
        _ = svc.orchestrator.get_thread_state(t_del.id)
        with svc.orchestrator._lock:
            svc.orchestrator._get_or_create_rt_locked(t_del.id)
            assert t_del.id in svc.orchestrator._runtimes

        svc._dispatch("DeleteChatThread", (t_del.id,), ":1.1")
        with svc.orchestrator._lock:
            assert t_del.id not in svc.orchestrator._runtimes
        assert not any(s["session_id"] == t_sid for s in svc.console.list_sessions())
    finally:
        svc.stop()
