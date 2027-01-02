"""Comprehensive unit & integration tests for transparent AI window overlays."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path

import pytest
from PIL import Image

from muta_daemon.agent_driver import (
    AGENT_DBUS_PROXY_COMPOSITOR_METHODS,
    AGENT_DBUS_PROXY_DAEMON_METHODS,
    MUTA_API_TOOL_SPECS,
)
from muta_daemon.audit import AuditLogger
from muta_daemon.chat_store import ChatStore
from muta_daemon.dbus_service import MutaDaemonService
from muta_daemon.errors import ERR_INVALID_ARGUMENT, ERR_PERMISSION_DENIED, MutaError
from muta_daemon.i18n import _STRINGS as DAEMON_I18N_STRINGS
from muta_daemon.instructions import (
    ChatThreadInstructions,
    InstructionsConfig,
    compose_prompt,
    resolve_overlay_allowed,
)
from muta_daemon.overlay import (
    MAX_IMAGE_DIM_PX,
    MAX_OVERLAY_ITEMS_PER_WINDOW,
    InMemoryOverlayStore,
    normalize_overlay_items,
    parse_color_rgba,
    sanitize_svg,
)
from muta_daemon.policy import PolicyConfig, PolicyEngine


def _make_png_bytes(width: int = 32, height: int = 24, color: tuple[int, int, int, int] = (20, 140, 240, 220)) -> bytes:
    img = Image.new("RGBA", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_jpeg_bytes(width: int = 40, height: int = 20) -> bytes:
    img = Image.new("RGB", (width, height), (200, 80, 40))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. Policy, Profiles, Per-Chat Override & Prompt Context
# ---------------------------------------------------------------------------


def test_overlay_policy_defaults_profiles_and_toml_roundtrip(tmp_path: Path) -> None:
    pol_path = tmp_path / "policy.toml"
    eng = PolicyEngine(pol_path)

    # Balanced defaults to allowed
    assert eng.config.windows.ai_overlay_default is True

    # Strict defaults to disabled
    eng.set_profile("strict")
    assert eng.config.windows.ai_overlay_default is False

    # Autonomous defaults to allowed
    eng.set_profile("autonomous")
    assert eng.config.windows.ai_overlay_default is True

    # Explicit toggle persists across TOML reload
    d = eng.config.to_dict()
    d["windows"]["ai_overlay_default"] = False
    eng.update_from_dict(d)
    reloaded = PolicyEngine(pol_path)
    assert reloaded.config.windows.ai_overlay_default is False


def test_overlay_policy_evaluation_boundaries(tmp_path: Path) -> None:
    eng = PolicyEngine(tmp_path / "policy.toml")

    # Readable OWNER_USER, OWNER_AI, OWNER_SHARED (even paused!) are allowed when default is True
    assert eng.evaluate("gui.overlay", {"owner": "OWNER_USER", "readable": True, "app_id": "firefox"}).decision == "allow"
    assert eng.evaluate("gui.overlay", {"owner": "OWNER_AI", "readable": True, "app_id": "code"}).decision == "allow"
    assert (
        eng.evaluate("gui.overlay", {"owner": "OWNER_SHARED", "readable": True, "paused": True, "app_id": "code"}).decision
        == "allow"
    )

    # Non-readable OWNER_USER is denied under flagged_only
    ev_hidden = eng.evaluate("gui.overlay", {"owner": "OWNER_USER", "readable": False, "app_id": "firefox"})
    assert ev_hidden.decision == "deny"
    assert ev_hidden.error_code == "ERR_PERMISSION_DENIED"

    # Hard-protected apps and password managers are ALWAYS denied even with per-chat override=True
    for blocked_app in ("org.muta.AiDesktop.Settings", "gcr-prompter", "org.keepassxc.KeePassXC", "1password"):
        ev = eng.evaluate(
            "gui.overlay",
            {"owner": "OWNER_AI", "readable": True, "app_id": blocked_app, "overlay_enabled": True},
        )
        assert ev.decision == "deny", f"{blocked_app} must be denied"

    # Per-chat override=False blocks even when global default is True
    ev_chat_off = eng.evaluate(
        "gui.overlay",
        {"owner": "OWNER_AI", "readable": True, "app_id": "code", "overlay_enabled": False},
    )
    assert ev_chat_off.decision == "deny"
    assert ev_chat_off.rule_source == "chat.allow_overlay"

    # Global default False blocks, but per-chat override=True re-enables for that chat
    d = eng.config.to_dict()
    d["windows"]["ai_overlay_default"] = False
    eng.update_from_dict(d)
    assert eng.evaluate("gui.overlay", {"owner": "OWNER_AI", "readable": True, "app_id": "code"}).decision == "deny"
    assert (
        eng.evaluate(
            "gui.overlay",
            {"owner": "OWNER_AI", "readable": True, "app_id": "code", "overlay_enabled": True},
        ).decision
        == "allow"
    )


def test_chat_thread_allow_overlay_persistence_and_prompt(tmp_path: Path) -> None:
    store = ChatStore(path=tmp_path / "chats.json")
    t = store.create_thread(driver="mock")
    assert t.instructions.allow_overlay is None
    assert t.instructions.has_customizations() is False
    assert resolve_overlay_allowed(True, t.instructions) is True
    assert resolve_overlay_allowed(False, t.instructions) is False

    saved = store.set_thread_instructions(t.id, {"allow_overlay": False, "custom_text": ""})
    assert saved is not None and saved["allow_overlay"] is False

    reloaded = ChatStore(path=tmp_path / "chats.json")
    td = reloaded.get_thread(t.id)
    assert td is not None
    inst = ChatThreadInstructions.from_dict(td["instructions"])
    assert inst.allow_overlay is False
    assert inst.has_customizations() is True
    assert resolve_overlay_allowed(True, inst) is False

    composed_on = compose_prompt(
        InstructionsConfig(),
        attached_window_ids=[10],
        driver_kind="cli",
        thread_instructions=inst,
        overlay_allowed=True,
    )
    assert "ENABLED" in composed_on.dynamic_context
    assert composed_on.overlay_allowed is True

    composed_off = compose_prompt(
        InstructionsConfig(),
        attached_window_ids=[10],
        driver_kind="api",
        thread_instructions=inst,
        overlay_allowed=False,
    )
    assert "DISABLED" in composed_off.dynamic_context
    assert composed_off.overlay_allowed is False


# ---------------------------------------------------------------------------
# 2. Color Parsing, SVG Sanitization & Item Normalization
# ---------------------------------------------------------------------------


def test_color_parsing_formats() -> None:
    assert parse_color_rgba("#ff0000") == [1.0, 0.0, 0.0, 1.0]
    assert parse_color_rgba("#0f0") == [0.0, 1.0, 0.0, 1.0]
    assert parse_color_rgba("#0000ff80")[:3] == [0.0, 0.0, 1.0]
    assert abs(parse_color_rgba("#0000ff80")[3] - (128 / 255)) < 0.01
    assert parse_color_rgba("rgba(255, 128, 0, 0.5)")[3] == 0.5
    assert parse_color_rgba("transparent") is None
    assert parse_color_rgba("white") == [1.0, 1.0, 1.0, 1.0]
    with pytest.raises(MutaError) as ei:
        parse_color_rgba("not-a-color")
    assert ei.value.code == ERR_INVALID_ARGUMENT


def test_svg_sanitizer_allows_safe_and_blocks_dangerous() -> None:
    safe_svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 100"><circle cx="50" cy="50" r="40" fill="#3584e4"/></svg>'
    xml_out, w, h = sanitize_svg(safe_svg)
    assert "<circle" in xml_out
    assert (w, h) == (200, 100)

    dangerous_cases = [
        '<!DOCTYPE svg [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><svg>&xxe;</svg>',
        '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg"><foreignObject><div>hi</div></foreignObject></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg" onload="evil()"><rect width="10" height="10"/></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg"><image href="file:///etc/passwd" width="10" height="10"/></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg"><image href="https://evil.example/leak.png" width="10" height="10"/></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg"><style>@import url("https://evil.example/x.css");</style></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg"><rect style="fill:url(http://evil.example/a)" width="10" height="10"/></svg>',
    ]
    for bad in dangerous_cases:
        with pytest.raises(MutaError) as ei:
            sanitize_svg(bad)
        assert ei.value.code == ERR_INVALID_ARGUMENT


def test_normalize_all_six_item_types_and_image_resizing(tmp_path: Path) -> None:
    png_b64 = base64.b64encode(_make_png_bytes(60, 30)).decode("ascii")
    jpg_data_uri = "data:image/jpeg;base64," + base64.b64encode(_make_jpeg_bytes(40, 20)).decode("ascii")
    svg_src = '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="80"><rect width="120" height="80" fill="blue"/></svg>'

    items = normalize_overlay_items(
        [
            {"id": "t1", "type": "text", "x": 20, "y": 30, "text": "ここをクリック！", "bold": True, "anchor": "top_left"},
            {"id": "i1", "type": "image", "x": 50, "y": 60, "width": 120, "image_base64": png_b64},
            {"id": "i2", "type": "image", "x": 10, "y": 10, "image_base64": jpg_data_uri},
            {"id": "i3", "type": "image", "x": 200, "y": 10, "svg": svg_src},
            {"id": "r1", "type": "rect", "x": 100, "y": 120, "width": 180, "height": 40, "label": "保存ボタン", "fill_color": "rgba(53,132,228,0.2)"},
            {"id": "c1", "type": "ellipse", "cx": 250, "cy": 200, "rx": 40, "ry": 25, "label": "注目"},
            {"id": "a1", "type": "arrow", "from_x": 10, "from_y": 10, "to_x": 100, "to_y": 120, "label": "Step 1"},
            {"id": "l1", "type": "line", "points": [[0, 0], [50, 50], [100, 20]], "dashed": True},
        ],
        default_ttl_ms=5000,
    )
    assert len(items) == 8
    by_id = {it["id"]: it for it in items}
    assert by_id["t1"]["type"] == "text" and by_id["t1"]["ttl_ms"] == 5000
    # Aspect ratio preserved (60x30 -> width 120 => height 60)
    assert by_id["i1"]["width"] == 120.0 and by_id["i1"]["height"] == 60.0
    assert by_id["i2"]["image_kind"] == "png_base64" and by_id["i2"]["natural_width"] == 40
    assert by_id["i3"]["image_kind"] == "svg" and by_id["i3"]["width"] == 120.0
    assert by_id["c1"]["type"] == "circle" and by_id["c1"]["rx"] == 40.0
    assert by_id["a1"]["x2"] == 100.0 and by_id["a1"]["y2"] == 120.0
    assert len(by_id["l1"]["points"]) == 3

    # Oversized raster image is automatically scaled down to <= MAX_IMAGE_DIM_PX
    huge = Image.new("RGBA", (MAX_IMAGE_DIM_PX + 400, 1000), (10, 20, 30, 255))
    buf = io.BytesIO()
    huge.save(buf, format="PNG")
    scaled_items = normalize_overlay_items([
        {"type": "image", "x": 0, "y": 0, "image_base64": base64.b64encode(buf.getvalue()).decode("ascii")}
    ])
    assert scaled_items[0]["natural_width"] <= MAX_IMAGE_DIM_PX
    assert scaled_items[0]["natural_height"] <= MAX_IMAGE_DIM_PX

    # Item count limit enforced
    with pytest.raises(MutaError) as ei:
        normalize_overlay_items([{"type": "text", "x": 0, "y": 0, "text": "x"}] * (MAX_OVERLAY_ITEMS_PER_WINDOW + 1))
    assert ei.value.code == ERR_INVALID_ARGUMENT


# ---------------------------------------------------------------------------
# 3. Daemon Execution, Sandbox Path Validation & Security Allowlists
# ---------------------------------------------------------------------------


def test_daemon_overlay_tool_path_isolation_and_chat_toggle(tmp_path: Path) -> None:
    policy = PolicyEngine(tmp_path / "policy.toml")
    allowed_dir = tmp_path / "allowed"
    forbidden_dir = tmp_path / "forbidden"
    allowed_dir.mkdir()
    forbidden_dir.mkdir()
    policy.set_allowed_dirs([(str(allowed_dir), "ro")])

    ok_img = allowed_dir / "diagram.png"
    ok_img.write_bytes(_make_png_bytes(48, 48))
    bad_img = forbidden_dir / "secret.png"
    bad_img.write_bytes(_make_png_bytes(48, 48))

    audit = AuditLogger(tmp_path / "audit.jsonl")
    daemon = MutaDaemonService(
        policy=policy,
        audit=audit,
        chat_store_path=tmp_path / "chats.json",
        use_bwrap=False,
        enforce_dbus_caller_auth=False,
        allow_headless_fallback=True,
    )
    # Force fallback memory store regardless of whether a real GNOME Shell is on host session bus
    daemon.compositor.is_available = lambda: False  # type: ignore[method-assign]

    # Allowed path works via API tool executor
    res_set = daemon._execute_agent_tool(
        "desktop_window_overlay",
        {
            "window_id": 42,
            "action": "set",
            "items": [
                {"id": "img1", "type": "image", "x": 10, "y": 10, "image_path": str(ok_img)},
                {"id": "txt1", "type": "text", "x": 10, "y": 70, "text": "Diagram explanation"},
            ],
        },
    )
    assert res_set["ok"] is True
    assert res_set["item_count"] == 2

    # Unpermitted path is blocked with ERR_PERMISSION_DENIED
    res_bad_path = daemon._execute_agent_tool(
        "desktop_window_overlay",
        {
            "window_id": 42,
            "action": "add",
            "items": [{"type": "image", "x": 0, "y": 0, "image_path": str(bad_img)}],
        },
    )
    assert res_bad_path["error_code"] == ERR_PERMISSION_DENIED

    # Upsert (`add`) updates existing id and appends new id
    res_add = daemon._execute_agent_tool(
        "desktop_window_overlay",
        {
            "window_id": 42,
            "action": "add",
            "items": [
                {"id": "txt1", "type": "text", "x": 15, "y": 75, "text": "Updated caption"},
                {"id": "arr1", "type": "arrow", "x1": 0, "y1": 0, "x2": 50, "y2": 50},
            ],
        },
    )
    assert res_add["item_count"] == 3
    txt_summary = next(it for it in res_add["items"] if it["id"] == "txt1")
    assert txt_summary["text_preview"] == "Updated caption"

    # Remove single item
    res_rm = daemon._execute_agent_tool(
        "desktop_window_overlay",
        {"window_id": 42, "action": "remove", "item_ids": ["arr1"]},
    )
    assert res_rm["ok"] is True and res_rm["remaining_count"] == 2

    # Per-chat toggle OFF blocks new set/add calls, while still allowing list & clear
    thread = daemon.chats.ensure_active()
    daemon.chats.set_thread_instructions(thread.id, {"allow_overlay": False})
    res_blocked = daemon._execute_agent_tool(
        "desktop_window_overlay",
        {"window_id": 42, "action": "set", "items": [{"type": "text", "x": 0, "y": 0, "text": "Blocked"}]},
    )
    assert res_blocked["error_code"] == ERR_PERMISSION_DENIED

    res_list = daemon._execute_agent_tool("desktop_window_overlay", {"window_id": 42, "action": "list"})
    assert res_list["item_count"] == 2
    assert res_list["overlay_allowed"] is False

    res_clear = daemon._execute_agent_tool("desktop_window_overlay", {"window_id": 42, "action": "clear"})
    assert res_clear["ok"] is True and res_clear["remaining_count"] == 0

    # Global policy OFF + per-chat override ON allows overlay again
    d = policy.config.to_dict()
    d["windows"]["ai_overlay_default"] = False
    policy.update_from_dict(d)
    daemon.chats.set_thread_instructions(thread.id, {"allow_overlay": True})
    res_override_on = daemon._execute_agent_tool(
        "desktop_window_overlay",
        {"window_id": 42, "action": "set", "items": [{"type": "rect", "x": 5, "y": 5, "width": 50, "height": 30}]},
    )
    assert res_override_on["ok"] is True and res_override_on["item_count"] == 1


def test_overlay_proxy_allowlist_api_spec_and_i18n() -> None:
    # Sandboxed CLI agents access overlays ONLY through Layer 3 Daemon (never bypassing to Compositor)
    for m in ("SetWindowOverlay", "ClearWindowOverlay", "ListWindowOverlays"):
        assert m in AGENT_DBUS_PROXY_DAEMON_METHODS
        assert m not in AGENT_DBUS_PROXY_COMPOSITOR_METHODS

    assert any(spec["name"] == "desktop_window_overlay" for spec in MUTA_API_TOOL_SPECS)

    for key in ("pol.overlay_default.title", "pol.overlay_default.sub"):
        assert key in DAEMON_I18N_STRINGS
        assert DAEMON_I18N_STRINGS[key].get("ja")
        assert DAEMON_I18N_STRINGS[key].get("en")
