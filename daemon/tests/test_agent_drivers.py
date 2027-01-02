"""Unit tests for dynamic model discovery across Gemini API, Codex CLI, and Claude Code drivers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from muta_daemon import agent_driver
from muta_daemon.agent_driver import ClaudeCliDriver, CodexCliDriver, GeminiApiDriver


def test_gemini_api_dynamic_model_fetch_filters_sorts_and_caches(monkeypatch: Any) -> None:
    calls: list[tuple[str, dict[str, str]]] = []

    def fake_get(url: str, headers: dict[str, str] | None = None, timeout: int = 12) -> Any:
        calls.append((url, dict(headers or {})))
        if "pageToken=" not in url:
            return {
                "models": [
                    {
                        "name": "models/text-embedding-004",
                        "displayName": "Text Embedding 004",
                        "supportedGenerationMethods": ["embedContent"],
                    },
                    {
                        "name": "models/gemini-2.0-flash",
                        "displayName": "Gemini 2.0 Flash",
                        "supportedGenerationMethods": ["generateContent"],
                    },
                    {
                        "name": "models/imagen-3.0-generate-002",
                        "displayName": "Imagen 3",
                        "supportedGenerationMethods": ["generateContent"],
                    },
                    {
                        "name": "models/gemini-2.5-pro-preview-05-06",
                        "displayName": "Gemini 2.5 Pro Preview",
                        "supportedGenerationMethods": ["generateContent"],
                    },
                ],
                "nextPageToken": "page2",
            }
        return {
            "models": [
                {
                    "name": "models/gemini-2.5-pro",
                    "displayName": "Gemini 2.5 Pro",
                    "supportedGenerationMethods": ["generateContent", "countTokens"],
                },
                {
                    "name": "models/gemini-2.5-flash-tts",
                    "displayName": "Gemini 2.5 Flash TTS",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/nano-banana-pro-preview",
                    "displayName": "Nano Banana Pro",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemini-2.5-flash-image",
                    "displayName": "Gemini 2.5 Flash Image",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemma-3-27b-it",
                    "displayName": "Gemma 3 27B",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemini-2.5-computer-use-preview",
                    "displayName": "Gemini 2.5 Computer Use",
                    "supportedGenerationMethods": ["generateContent"],
                },
            ]
        }

    monkeypatch.setenv("GEMINI_API_KEY", "test-key-123")
    monkeypatch.setattr(agent_driver, "_http_get_json", fake_get)

    drv = GeminiApiDriver()
    models = drv.list_models(refresh=False)
    ids = [m["id"] for m in models]

    assert ids == [
        "gemini-2.5-pro@low",
        "gemini-2.5-pro@medium",
        "gemini-2.5-pro@high",
        "gemini-2.5-pro-preview-05-06@low",
        "gemini-2.5-pro-preview-05-06@medium",
        "gemini-2.5-pro-preview-05-06@high",
        "gemini-2.0-flash",
    ]
    assert models[0]["base"] == "Gemini 2.5 Pro"
    assert models[0]["effort"] == "Low"
    assert models[-1]["effort"] == ""
    assert calls[0][1]["x-goog-api-key"] == "test-key-123"
    assert len(calls) == 2

    # Thinking config mapping across Gemini 2.5 (thinkingBudget) and Gemini 3 (thinkingLevel)
    assert GeminiApiDriver._build_thinking_config("gemini-2.5-flash", "off") == {"thinkingBudget": 0}
    assert GeminiApiDriver._build_thinking_config("gemini-2.5-pro", "high") == {"thinkingBudget": 24576}
    assert GeminiApiDriver._build_thinking_config("gemini-3-pro-preview", "low") == {"thinkingLevel": "low"}
    assert GeminiApiDriver._build_thinking_config("gemini-3-pro-preview", "high") == {"thinkingLevel": "high"}
    assert GeminiApiDriver._build_thinking_config("gemini-3-flash-preview", "minimal") == {"thinkingLevel": "minimal"}
    assert GeminiApiDriver._build_thinking_config("gemini-3.1-pro-preview", "medium") == {"thinkingLevel": "medium"}

    # Bare thinking model IDs normalize automatically for sidebar matching
    drv.set_model("gemini-2.5-flash")
    assert drv.get_model() == "gemini-2.5-flash@medium"

    # Second call uses cache
    assert [m["id"] for m in drv.list_models(refresh=False)] == ids
    assert len(calls) == 2

    # Refresh re-queries API
    assert [m["id"] for m in drv.list_models(refresh=True)] == ids
    assert len(calls) == 4


def test_codex_dynamic_catalog_with_reasoning_efforts_and_openai_api(
    tmp_path: Path, monkeypatch: Any
) -> None:
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    (codex_home / "models_cache.json").write_text(
        json.dumps({
            "models": [
                {
                    "slug": "gpt-5.4-codex",
                    "display_name": "GPT-5.4 Codex",
                    "supported_reasoning_levels": [
                        {"effort": "high"},
                        {"effort": "low"},
                        {"effort": "medium"},
                    ],
                },
                {
                    "slug": "hidden-model",
                    "display_name": "Hidden",
                    "visibility": "hide",
                },
            ]
        }),
        encoding="utf-8",
    )
    (codex_home / "config.toml").write_text('model = "custom-local-coder"\n', encoding="utf-8")
    (codex_home / "auth.json").write_text(json.dumps({"OPENAI_API_KEY": "sk-test"}), encoding="utf-8")

    def fake_get(url: str, headers: dict[str, str] | None = None, timeout: int = 12) -> Any:
        assert url.endswith("/models")
        assert (headers or {}).get("Authorization") == "Bearer sk-test"
        return {
            "data": [
                {"id": "gpt-5.4-codex", "created": 300},
                {"id": "o4-mini", "created": 200},
                {"id": "whisper-1", "created": 400},
                {"id": "text-embedding-3-large", "created": 400},
                {"id": "gpt-4o-realtime-preview", "created": 400},
            ]
        }

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(agent_driver, "_http_get_json", fake_get)

    drv = CodexCliDriver(codex_home=codex_home)
    models = drv.list_models(refresh=True)
    ids = [m["id"] for m in models]

    assert ids == [
        "",
        "custom-local-coder",
        "gpt-5.4-codex@low",
        "gpt-5.4-codex@medium",
        "gpt-5.4-codex@high",
        "o4-mini@low",
        "o4-mini@medium",
        "o4-mini@high",
    ]
    low_entry = next(m for m in models if m["id"] == "gpt-5.4-codex@low")
    assert low_entry["base"] == "GPT-5.4 Codex"
    assert low_entry["effort"] == "Low"
    drv.set_model("o4-mini")
    assert drv.get_model() == "o4-mini@medium"


def test_claude_dynamic_anthropic_api_and_settings(tmp_path: Path, monkeypatch: Any) -> None:
    claude_home = tmp_path / ".claude"
    claude_home.mkdir()
    (claude_home / "settings.json").write_text(
        json.dumps({"model": "claude-opus-4-6", "env": {"ANTHROPIC_API_KEY": "ant-key"}}),
        encoding="utf-8",
    )

    def fake_get(url: str, headers: dict[str, str] | None = None, timeout: int = 12) -> Any:
        assert (headers or {}).get("x-api-key") == "ant-key"
        assert (headers or {}).get("anthropic-version") == "2023-06-01"
        return {
            "data": [
                {"id": "claude-sonnet-4-6", "display_name": "Claude Sonnet 4.6", "lifecycle": "active"},
                {"id": "claude-3-5-sonnet-20241022", "display_name": "Claude 3.5 Sonnet", "lifecycle": "active"},
                {"id": "claude-old", "display_name": "Claude Old", "lifecycle": "retired"},
            ],
            "has_more": False,
        }

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(agent_driver, "_http_get_json", fake_get)

    drv = ClaudeCliDriver(claude_home=claude_home)
    models = drv.list_models(refresh=True)
    assert [m["id"] for m in models] == [
        "",
        "claude-opus-4-6@low",
        "claude-opus-4-6@medium",
        "claude-opus-4-6@high",
        "claude-opus-4-6@max",
        "claude-sonnet-4-6@low",
        "claude-sonnet-4-6@medium",
        "claude-sonnet-4-6@high",
        "claude-sonnet-4-6@max",
        "claude-3-5-sonnet-20241022",
    ]
    sonnet_high = next(m for m in models if m["id"] == "claude-sonnet-4-6@high")
    assert sonnet_high["base"] == "Claude Sonnet 4.6"
    assert sonnet_high["effort"] == "High"
    legacy = next(m for m in models if m["id"] == "claude-3-5-sonnet-20241022")
    assert legacy["effort"] == ""

    # Verify CLI argv passes --model and --effort cleanly
    captured_argv: list[str] = []
    monkeypatch.setattr(agent_driver.shutil, "which", lambda name: "/usr/bin/claude" if name == "claude" else None)
    monkeypatch.setattr(drv, "_run_subprocess", lambda argv, *_a, **_kw: captured_argv.extend(argv))
    drv.set_model("claude-sonnet-4-6@max")
    drv.submit("hello", [], lambda *_a: None)
    assert "--model" in captured_argv and captured_argv[captured_argv.index("--model") + 1] == "claude-sonnet-4-6"
    assert "--effort" in captured_argv and captured_argv[captured_argv.index("--effort") + 1] == "max"


def test_gemini_sse_part_collection_merges_text_and_preserves_thought_and_calls() -> None:
    sse_lines = [
        b'data: {"candidates":[{"content":{"parts":[{"thought":true,"text":"internal plan"}]}}]}\n',
        b'\n',
        b'data: {"candidates":[{"content":{"parts":[{"text":"Hello, "}]}}]}\n',
        b'data: {"candidates":[{"content":{"parts":[{"text":"world!"}]}}]}\n',
        b'data: {"candidates":[{"content":{"parts":[{"functionCall":{"name":"desktop_list_windows","args":{}},"thoughtSignature":"sig123"}]}}]}\n',
    ]
    parts, cancelled = GeminiApiDriver._collect_sse_parts(sse_lines, lambda: False)
    assert not cancelled
    assert len(parts) == 3
    assert parts[0] == {"thought": True, "text": "internal plan"}
    assert parts[1] == {"text": "Hello, world!"}
    assert parts[2]["functionCall"]["name"] == "desktop_list_windows"
    assert parts[2]["thoughtSignature"] == "sig123"


def test_gemini_api_tool_loop_limit_wrapup_clean_history_and_screenshot_pruning(
    monkeypatch: Any,
) -> None:
    import threading

    monkeypatch.setenv("GEMINI_API_KEY", "test-key-xyz")
    monkeypatch.delenv("MUTA_API_MAX_TOOL_STEPS", raising=False)
    drv_default = GeminiApiDriver()
    assert drv_default._max_tool_steps() == 50
    monkeypatch.setenv("MUTA_API_MAX_TOOL_STEPS", "999")
    assert drv_default._max_tool_steps() == 200

    monkeypatch.setenv("MUTA_API_MAX_TOOL_STEPS", "6")
    posted: list[dict[str, Any]] = []

    class _FakeSseResp:
        def __init__(self, lines: list[bytes]) -> None:
            self._lines = lines

        def __iter__(self) -> Any:
            return iter(self._lines)

        def __enter__(self) -> "_FakeSseResp":
            return self

        def __exit__(self, *_a: Any) -> None:
            pass

    def fake_urlopen(req: Any, timeout: int = 90) -> _FakeSseResp:
        payload = json.loads(req.data.decode("utf-8"))
        posted.append(payload)
        if "tools" in payload:
            step_num = len(posted)
            chunk = {
                "candidates": [{
                    "content": {
                        "parts": [{
                            "functionCall": {
                                "name": "desktop_capture_window",
                                "args": {"window_id": 42, "step": step_num},
                            }
                        }]
                    },
                    "finishReason": "STOP",
                }]
            }
        else:
            chunk = {
                "candidates": [{
                    "content": {"parts": [{"text": "Completed 6 captures and ready to continue."}]},
                    "finishReason": "STOP",
                }]
            }
        return _FakeSseResp([f"data: {json.dumps(chunk)}\n".encode("utf-8")])

    monkeypatch.setattr(agent_driver.urllib.request, "urlopen", fake_urlopen)

    def fake_tool(name: str, args: dict[str, Any]) -> Any:
        return {
            "width": 100,
            "height": 80,
            "mime_type": "image/jpeg",
            "data_base64": f"IMG_{args.get('step', 0)}",
        }

    drv = GeminiApiDriver(tool_executor=fake_tool)
    drv.set_model("gemini-2.5-flash@off")

    done = threading.Event()
    events: list[tuple[str, str, dict[str, Any]]] = []

    def on_msg(role: str, text: str, meta: dict[str, Any]) -> None:
        events.append((role, text, meta))
        if role == "assistant" or meta.get("status") == "error":
            done.set()

    drv.submit("Inspect window 42 thoroughly", [42], on_msg)
    assert done.wait(timeout=5.0)

    # 6 tool steps + 1 no-tools wrap-up call
    assert len(posted) == 7
    assert "tools" in posted[0]
    assert "tools" not in posted[-1]

    # System prompt and tool declarations include expanded desktop capabilities
    sys_text = posted[0]["systemInstruction"]["parts"][0]["text"]
    assert "desktop_get_status" in sys_text
    assert "desktop_read_window_text" in sys_text
    assert "copy_from_window" in sys_text
    decl_names = {d["name"] for d in posted[0]["tools"][0]["functionDeclarations"]}
    assert {"desktop_get_status", "desktop_request_approval", "desktop_read_window_text"} <= decl_names

    # Screenshot pruning kept at most 4 inlineData images in the final wrap-up payload
    inline_count = sum(
        1
        for msg in posted[-1]["contents"]
        for p in msg.get("parts", [])
        if isinstance(p, dict) and "inlineData" in p
    )
    omitted_count = sum(
        1
        for msg in posted[-1]["contents"]
        for p in msg.get("parts", [])
        if isinstance(p, dict) and "earlier screenshot omitted" in str(p.get("text", ""))
    )
    assert inline_count == 4
    assert omitted_count == 2

    # Assistant received wrap-up summary with step_limit_reached flag
    assistant_ev = next(e for e in events if e[0] == "assistant")
    assert "Completed 6 captures" in assistant_ev[1]
    assert assistant_ev[2].get("step_limit_reached") == "true"

    # Saved history stores clean text-only turns (no functionCall/inlineData corruption)
    assert len(drv._history) == 2
    assert drv._history[0] == {"role": "user", "parts": [{"text": "Inspect window 42 thoroughly"}]}
    assert drv._history[1]["role"] == "model"
    assert all("inlineData" not in p and "functionCall" not in p for p in drv._history[1]["parts"])


def test_direct_api_tool_executor_status_approval_batch_click_ref_and_redaction(
    tmp_path: Path,
) -> None:
    import base64
    import io

    from PIL import Image

    from muta_daemon.audit import AuditLogger
    from muta_daemon.dbus_service import MutaDaemonService
    from muta_daemon.policy import PolicyEngine

    engine = PolicyEngine(tmp_path / "policy.toml")
    engine.set_profile("autonomous")
    engine.set_allowed_dirs([(str(tmp_path), "rw")])
    audit = AuditLogger(tmp_path / "audit.jsonl")
    daemon = MutaDaemonService(policy=engine, audit=audit, allow_headless_fallback=True)
    daemon._boost_active = True
    daemon._boost_paused = False

    # 1. desktop_get_status exposes boost, policy, allowed_dirs, sandboxes, sessions
    status = daemon._execute_agent_tool("desktop_get_status", {})
    assert status["boost"]["active"] is True
    assert status["policy"]["profile"] == "autonomous"
    assert any(d["path"] == str(tmp_path) and d["mode"] == "rw" for d in status["allowed_dirs"])
    assert isinstance(status["active_sandboxes"], list)
    assert isinstance(status["console_sessions"], list)

    # 2. desktop_request_approval parses detail_json and delegates to _request_approval_sync
    seen_approvals: list[tuple[str, str, dict[str, Any], int]] = []
    daemon._request_approval_sync = (  # type: ignore[method-assign]
        lambda cat, summ, det, timeout_ms=60000: (seen_approvals.append((cat, summ, det, timeout_ms)) or True, {"mode": "rw"})
    )
    appr = daemon._execute_agent_tool(
        "desktop_request_approval",
        {
            "category": "custom.confirm",
            "summary": "Proceed with edit?",
            "detail_json": '{"file": "slide.tex"}',
            "timeout_ms": 5000,
        },
    )
    assert appr == {"approved": True, "options": {"mode": "rw"}}
    assert seen_approvals == [("custom.confirm", "Proceed with edit?", {"file": "slide.tex"}, 5000)]

    # 3. desktop_capture_screen redacts protected_rects before returning base64
    img_in = Image.new("RGB", (40, 40), (200, 100, 50))
    buf = io.BytesIO()
    img_in.save(buf, format="PNG")
    raw_png = buf.getvalue()
    daemon.compositor.capture_screen = lambda _idx=-1: (raw_png, [{"x": 0, "y": 0, "width": 20, "height": 20}])  # type: ignore[method-assign]
    screen_res = daemon._execute_agent_tool("desktop_capture_screen", {"monitor_index": 0, "format": "png"})
    assert screen_res["mime_type"] == "image/png"
    assert screen_res["redacted_rects"] == 1
    out_img = Image.open(io.BytesIO(base64.b64decode(screen_res["data_base64"]))).convert("RGB")
    assert out_img.getpixel((5, 5)) == (0, 0, 0)
    assert out_img.getpixel((30, 30)) == (200, 100, 50)

    # 4. desktop_batch_actions supports click_ref and desktop_clipboard supports action alias
    daemon.compositor.is_available = lambda: False  # type: ignore[method-assign]
    invoked: list[tuple[int, str, str, str]] = []
    daemon.a11y.invoke_action = (  # type: ignore[method-assign]
        lambda wid, sid, ref, act, val="": (invoked.append((wid, sid, ref, act)) or True)
    )
    batch_res = daemon._execute_agent_tool(
        "desktop_batch_actions",
        {
            "window_id": 11,
            "actions": [{"type": "click_ref", "snapshot_id": "snap_1", "ref": "r5"}],
        },
    )
    assert batch_res["ok"] is True
    assert batch_res["executed"] == 1
    assert invoked == [(11, "snap_1", "r5", "click")]

    daemon.compositor.copy_text_from_window = lambda wid, select_all=False: f"doc-{wid}-{select_all}"  # type: ignore[method-assign]
    clip_res = daemon._execute_agent_tool(
        "desktop_clipboard",
        {"action": "copy_from_window", "window_id": 11, "select_all": True},
    )
    assert clip_res["text"] == "doc-11-True"
    assert clip_res["char_count"] == len("doc-11-True")


