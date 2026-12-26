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

