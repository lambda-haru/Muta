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
