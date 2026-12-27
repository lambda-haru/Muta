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
    assert "--output-format" in captured and captured[captured.index("--output-format") + 1] == "json"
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
