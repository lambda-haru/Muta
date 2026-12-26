"""Tests for flexible 3-value permission PolicyEngine."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from muta_daemon.policy import PolicyConfig, PolicyEngine


def test_profiles_and_toml_roundtrip(tmp_path: Path) -> None:
    policy_file = tmp_path / "policy.toml"
    engine = PolicyEngine(policy_file)
    assert policy_file.exists()
    assert engine.config.profile == "balanced"

    # Switch to strict and customize directories
    engine.set_profile("strict")
    assert engine.config.profile == "strict"
    assert engine.config.console.default_command == "ask"
    assert engine.config.gui.default_input == "ask"

    engine.set_allowed_dirs([
        (str(tmp_path / "workspace"), "rw"),
        (str(tmp_path / "workspace" / "readonly"), "ro"),
        (str(tmp_path / "workspace" / "secrets"), "deny"),
    ])

    # Reload from disk in a brand-new engine instance
    reloaded = PolicyEngine(policy_file)
    assert reloaded.config.profile == "strict"
    assert len(reloaded.config.directories) == 3
    assert reloaded.config.to_dict() == engine.config.to_dict()


def test_hot_reload_on_external_edit(tmp_path: Path) -> None:
    policy_file = tmp_path / "policy.toml"
    engine = PolicyEngine(policy_file)
    assert engine.config.console.network == "allow"

    # Modify policy.toml externally and bump mtime
    cfg = PolicyConfig.from_dict(engine.config.to_dict())
    cfg.console.network = "deny"
    policy_file.write_text(cfg.to_toml(), encoding="utf-8")
    new_mtime = time.time() + 5
    os.utime(policy_file, (new_mtime, new_mtime))

    assert engine.config.console.network == "deny"


def test_directory_subpath_precedence(tmp_path: Path) -> None:
    engine = PolicyEngine(tmp_path / "policy.toml")
    ws = tmp_path / "ws"
    ro = ws / "vendor"
    secret = ws / "secrets"
    engine.set_allowed_dirs([
        (str(ws), "rw"),
        (str(ro), "ro"),
        (str(secret), "deny"),
    ])

    assert engine.evaluate("console.path", {"path": str(ws / "app.py"), "write": True}).decision == "allow"
    assert engine.evaluate("console.path", {"path": str(ro / "lib.c"), "write": False}).decision == "allow"
    assert engine.evaluate("console.path", {"path": str(ro / "lib.c"), "write": True}).decision == "ask"
    assert engine.evaluate("console.path", {"path": str(secret / "key.pem"), "write": False}).decision == "deny"
    assert engine.evaluate("console.path", {"path": str(tmp_path / "outside"), "write": False}).decision == "ask"


def test_window_read_password_managers_denied_even_under_all_windows(tmp_path: Path) -> None:
    engine = PolicyEngine(tmp_path / "policy.toml")
    d = engine.config.to_dict()
    d["windows"]["ai_read_scope"] = "all_windows"
    engine.update_from_dict(d)

    # Normal user window readable under all_windows
    assert engine.evaluate("window.read", {"owner": "OWNER_USER", "readable": False, "app_id": "firefox"}).decision == "allow"
    # Password manager explicitly denied
    ev = engine.evaluate("window.read", {"owner": "OWNER_USER", "readable": True, "app_id": "org.keepassxc.KeePassXC"})
    assert ev.decision == "deny"
    assert ev.error_code == "ERR_PERMISSION_DENIED"


def test_hard_security_invariants_under_autonomous_profile(tmp_path: Path) -> None:
    engine = PolicyEngine(tmp_path / "policy.toml")
    engine.set_profile("autonomous")

    # OWNER_USER input ALWAYS denied
    ev_user = engine.evaluate("gui.input", {"owner": "OWNER_USER", "app_id": "firefox"})
    assert ev_user.decision == "deny"
    assert ev_user.error_code == "ERR_PERMISSION_DENIED"

    # Password field ALWAYS denied even on OWNER_AI
    ev_pw = engine.evaluate("gui.input", {"owner": "OWNER_AI", "is_password_field": True})
    assert ev_pw.decision == "deny"
    assert ev_pw.error_code == "ERR_PERMISSION_DENIED"

    # OWNER_SHARED while paused ALWAYS returns ERR_PAUSED_BY_USER
    ev_paused = engine.evaluate("gui.input", {"owner": "OWNER_SHARED", "paused": True})
    assert ev_paused.decision == "deny"
    assert ev_paused.error_code == "ERR_PAUSED_BY_USER"

    # Sensitive shortcut asks even under autonomous
    ev_sc = engine.evaluate("gui.input", {"owner": "OWNER_AI", "keys": "<Ctrl>q"})
    assert ev_sc.decision == "ask"


def test_command_rules_evaluation(tmp_path: Path) -> None:
    engine = PolicyEngine(tmp_path / "policy.toml")
    assert engine.evaluate("console.exec", {"command": "ls -la"}).decision == "allow"
    assert engine.evaluate("console.exec", {"command": "sudo apt update"}).decision == "ask"
    assert engine.evaluate("console.exec", {"command": "rm -rf /"}).decision == "deny"


def test_ui_and_agent_policy_roundtrip_and_profile_preservation(tmp_path: Path) -> None:
    policy_file = tmp_path / "policy.toml"
    engine = PolicyEngine(policy_file)
    d = engine.config.to_dict()
    d["ui"]["language"] = "en"
    d["ui"]["sidebar_mode"] = "push"
    d["ui"]["overlay_pinned"] = True
    d["ui"]["sidebar_width"] = 460
    d["ui"]["font_size"] = 15
    d["agent"]["driver"] = "codex"
    d["agent"]["model"] = "gpt-5-codex"
    d["agent"]["timeout_sec"] = 300
    engine.update_from_dict(d)

    # Clamping bounds check
    d_bad = engine.config.to_dict()
    d_bad["ui"]["sidebar_width"] = 9999
    d_bad["ui"]["font_size"] = 3
    cfg_clamped = PolicyConfig.from_dict(d_bad)
    assert cfg_clamped.ui.sidebar_width == 720
    assert cfg_clamped.ui.font_size == 10

    # Switching profile preserves UI & Agent settings
    engine.set_profile("strict")
    reloaded = PolicyEngine(policy_file)
    assert reloaded.config.profile == "strict"
    assert reloaded.config.ui.language == "en"
    assert reloaded.config.ui.sidebar_mode == "push"
    assert reloaded.config.ui.overlay_pinned is True
    assert reloaded.config.ui.sidebar_width == 460
    assert reloaded.config.ui.font_size == 15
    assert reloaded.config.agent.driver == "codex"
    assert reloaded.config.agent.model == "gpt-5-codex"
    assert reloaded.config.agent.timeout_sec == 300


def test_muta_settings_window_is_unconditionally_protected(tmp_path: Path) -> None:
    engine = PolicyEngine(tmp_path / "policy.toml")
    engine.set_profile("autonomous")
    d = engine.config.to_dict()
    d["windows"]["ai_read_scope"] = "all_windows"
    engine.update_from_dict(d)

    ev_r = engine.evaluate(
        "window.read",
        {"owner": "OWNER_USER", "readable": True, "app_id": "org.muta.AiDesktop.Settings"},
    )
    assert ev_r.decision == "deny"
    assert ev_r.error_code == "ERR_PERMISSION_DENIED"

    ev_i = engine.evaluate(
        "gui.input",
        {"owner": "OWNER_AI", "app_id": "org.muta.AiDesktop.Settings"},
    )
    assert ev_i.decision == "deny"
    assert ev_i.error_code == "ERR_PERMISSION_DENIED"


def test_i18n_and_settings_app_import() -> None:
    from muta_daemon import settings_app
    from muta_daemon.i18n import resolve_lang, tr

    assert resolve_lang("ja") == "ja"
    assert resolve_lang("en") == "en"
    assert tr("ja", "app.title") == "Muta 設定"
    assert tr("en", "app.title") == "Muta Settings"
    assert settings_app.APP_ID == "org.muta.AiDesktop.Settings"
