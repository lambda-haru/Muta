"""Tests for bwrap argv generation and persistent PTY ConsoleManager."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from muta_daemon.audit import AuditLogger
from muta_daemon.console import ConsoleManager, build_bwrap_argv
from muta_daemon.errors import ERR_APPROVAL_REQUIRED, ERR_PERMISSION_DENIED, MutaError
from muta_daemon.policy import PolicyEngine


def _bwrap_works_here() -> bool:
    try:
        r = subprocess.run(
            ["bwrap", "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
             "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64", "/bin/true"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        return r.returncode == 0
    except Exception:
        return False


def test_build_bwrap_argv_mounts_and_network(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ro = ws / "ro"
    secret = ws / "secret"
    ws.mkdir()
    ro.mkdir()
    secret.mkdir()

    engine = PolicyEngine(tmp_path / "policy.toml")
    engine.set_allowed_dirs([
        (str(secret), "deny"),
        (str(ws), "rw"),
        (str(ro), "ro"),
    ])

    argv = build_bwrap_argv(engine.config)
    assert "--share-net" in argv
    # Shallowest parent (--bind ws) must appear before subpath overrides (--ro-bind ro, --tmpfs secret)
    idx_ws = argv.index(str(ws.resolve()))
    idx_ro = argv.index(str(ro.resolve()))
    idx_sec = argv.index(str(secret.resolve()))
    assert idx_ws < idx_ro
    assert idx_ws < idx_sec
    assert argv[idx_sec - 1] == "--tmpfs"

    # Toggle network deny -> --unshare-net
    d = engine.config.to_dict()
    d["console"]["network"] = "deny"
    engine.update_from_dict(d)
    argv2 = build_bwrap_argv(engine.config)
    assert "--unshare-net" in argv2


def test_pty_console_exec_persistence_and_policy(tmp_path: Path) -> None:
    engine = PolicyEngine(tmp_path / "policy.toml")
    audit = AuditLogger(tmp_path / "audit.jsonl")
    work = tmp_path / "work"
    work.mkdir()
    engine.set_allowed_dirs([(str(work), "rw")])

    use_bwrap = _bwrap_works_here()
    mgr = ConsoleManager(engine, audit, use_bwrap=use_bwrap)
    try:
        # Basic stdout, stderr, exit_code
        r1 = mgr.exec("s1", "echo hello_out; echo hello_err >&2")
        assert r1.exit_code == 0
        assert "hello_out" in r1.stdout
        assert "hello_err" in r1.stderr
        assert not r1.timed_out

        # Persistent cd & env var across calls
        r2 = mgr.exec("s1", f"cd {work} && export MUTA_TEST_VAR=42")
        assert r2.exit_code == 0
        assert r2.cwd == str(work.resolve())

        r3 = mgr.exec("s1", 'printf "%s|%s" "$PWD" "$MUTA_TEST_VAR"')
        assert r3.exit_code == 0
        assert f"{work.resolve()}|42" in r3.stdout

        # Non-zero exit code preserved
        r4 = mgr.exec("s1", "false")
        assert r4.exit_code == 1

        # Policy deny & ask enforcement
        with pytest.raises(MutaError) as exc_deny:
            mgr.exec("s1", "rm -rf /")
        assert exc_deny.value.code == ERR_PERMISSION_DENIED

        with pytest.raises(MutaError) as exc_ask:
            mgr.exec("s1", "sudo id")
        assert exc_ask.value.code == ERR_APPROVAL_REQUIRED

        # Ring buffer captured output
        seq, buf = mgr.read_buffer("s1", 0)
        assert seq > 0
        assert "hello_out" in buf

        # If running under real bwrap, verify host /home sibling outside allowed dir is hidden
        if use_bwrap:
            hidden = tmp_path / "hidden_secret.txt"
            hidden.write_text("top-secret", encoding="utf-8")
            r_iso = mgr.exec("s1", f"test -e {hidden} && echo EXPOSED || echo ISOLATED")
            assert "ISOLATED" in r_iso.stdout
    finally:
        mgr.close_all()


def test_console_disallowed_path_detection_and_approval_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from muta_daemon import console as console_mod
    from muta_daemon.console import (
        ExecResult,
        detect_disallowed_path_from_error,
        detect_disallowed_paths_in_command,
    )

    engine = PolicyEngine(tmp_path / "policy.toml")
    audit = AuditLogger(tmp_path / "audit.jsonl")
    allowed = tmp_path / "allowed"
    extra = tmp_path / "extra_dir"
    allowed.mkdir()
    extra.mkdir()
    secret_file = extra / "hello.txt"
    secret_file.write_text("hi-from-extra\n", encoding="utf-8")
    engine.set_allowed_dirs([(str(allowed), "rw")])
    rules = engine.config.directories

    # 0. By default, /tmp scratch paths inside bwrap do NOT falsely prompt for host mount
    assert detect_disallowed_paths_in_command(f"cat {secret_file}", str(allowed), rules) == []

    # Exclude /tmp from system prefixes so tmp_path simulates a non-system host path (e.g. ~/Documents)
    monkeypatch.setattr(
        console_mod,
        "_SYSTEM_READONLY_PREFIXES",
        tuple(p for p in console_mod._SYSTEM_READONLY_PREFIXES if p != "/tmp"),
    )

    # 1. Static pre-check detects disallowed existing host path in command
    hits = detect_disallowed_paths_in_command(f"cat {secret_file}", str(allowed), rules)
    assert hits == [(extra.resolve(), False)]

    # Write redirection requests write=True
    hits_w = detect_disallowed_paths_in_command(f"echo x > {extra}/out.txt", str(allowed), rules)
    assert hits_w == [(extra.resolve(), True)]

    # Already-allowed paths are NOT flagged
    assert detect_disallowed_paths_in_command(f"ls {allowed}", str(allowed), rules) == []

    # 2. Post-failure stderr detection extracts host path that exists outside bwrap
    fake_err = ExecResult(
        exit_code=1,
        stdout="",
        stderr=f"cat: {secret_file}: No such file or directory",
        cwd=str(allowed),
        timed_out=False,
    )
    err_hits = detect_disallowed_path_from_error(f"cat {secret_file}", fake_err, rules)
    assert err_hits == [(extra.resolve(), False)]

    # 3. Approval callback grants temporary RO -> remounts & succeeds without persisting to policy
    if _bwrap_works_here():
        requests_seen: list[tuple[str, bool, str]] = []

        def _approve_temp(path: str, write: bool, cmd: str) -> tuple[bool, str, bool]:
            requests_seen.append((path, write, cmd))
            return True, "ro", False

        mgr = ConsoleManager(engine, audit, use_bwrap=True, path_approval_callback=_approve_temp)
        try:
            res = mgr.exec("s_appr", f"cat {secret_file}")
            assert res.exit_code == 0
            assert "hi-from-extra" in res.stdout
            assert len(requests_seen) == 1
            assert requests_seen[0][0] == str(extra.resolve())
            assert mgr._temp_extra_dirs.get(str(extra.resolve())) == "ro"
            assert not any(
                str(d.normalized_path()) == str(extra.resolve()) for d in engine.config.directories
            )
        finally:
            mgr.close_all()

        # 4. Denied approval raises ERR_PERMISSION_DENIED
        mgr_deny = ConsoleManager(
            engine, audit, use_bwrap=True, path_approval_callback=lambda _p, _w, _c: (False, "ro", False)
        )
        try:
            with pytest.raises(MutaError) as exc_info:
                mgr_deny.exec("s_deny", f"cat {secret_file}")
            assert exc_info.value.code == ERR_PERMISSION_DENIED
        finally:
            mgr_deny.close_all()


def test_console_path_detection_handles_spaces_japanese_and_home_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from muta_daemon import console as console_mod
    from muta_daemon.console import (
        ExecResult,
        detect_disallowed_path_from_error,
        detect_disallowed_paths_in_command,
    )

    monkeypatch.setattr(
        console_mod,
        "_SYSTEM_READONLY_PREFIXES",
        tuple(p for p in console_mod._SYSTEM_READONLY_PREFIXES if p != "/tmp"),
    )
    monkeypatch.setenv("HOME", str(tmp_path))

    allowed = tmp_path / "allowed"
    spaced_dir = tmp_path / "Desktop" / "課題" / "金2 数理工学セミナー"
    allowed.mkdir()
    spaced_dir.mkdir(parents=True)
    tex_file = spaced_dir / "handout 7.4-7.6.tex"
    tex_file.write_text("\\section{Test}\n", encoding="utf-8")

    engine = PolicyEngine(tmp_path / "policy.toml")
    engine.set_allowed_dirs([(str(allowed), "rw")])
    rules = engine.config.directories

    # Quoted path with spaces & Japanese characters in command
    hits_quoted = detect_disallowed_paths_in_command(f'cat "{tex_file}"', str(allowed), rules)
    assert hits_quoted == [(spaced_dir.resolve(), False)]

    # $HOME/... path with spaces
    hits_home = detect_disallowed_paths_in_command(
        'cat "$HOME/Desktop/課題/金2 数理工学セミナー/handout 7.4-7.6.tex"', str(allowed), rules
    )
    assert hits_home == [(spaced_dir.resolve(), False)]

    # Quoted path with spaces in bash stderr (post-failure detection)
    err = ExecResult(
        exit_code=1,
        stdout="",
        stderr=f"ls: cannot access '{spaced_dir}': No such file or directory",
        cwd=str(allowed),
        timed_out=False,
    )
    assert detect_disallowed_path_from_error(f"ls '{spaced_dir}'", err, rules) == [
        (spaced_dir.resolve(), False)
    ]

    # Heredoc body (e.g. LaTeX '% /sidenote' or embedded paths) must NOT trigger path prompts or '/'
    heredoc_allowed = (
        f'cat << \'EOF\' > "{allowed}/slide.tex"\n'
        f"% /sidenote\n"
        f"% {spaced_dir}/ignored_in_heredoc.tex\n"
        f"EOF"
    )
    assert detect_disallowed_paths_in_command(heredoc_allowed, str(allowed), rules) == []

    # Heredoc targeting an unmounted dir detects ONLY the redirect target dir, never '/'
    heredoc_unmounted = (
        f'cat << \'EOF\' > "{spaced_dir}/new_slide.tex"\n'
        f"% /sidenote\n"
        f"EOF"
    )
    assert detect_disallowed_paths_in_command(heredoc_unmounted, str(allowed), rules) == [
        (spaced_dir.resolve(), True)
    ]

    # Inline python containing '% /sidenote' and direct 'ls /' must never request '/'
    py_cmd = "python3 -c 's = \"% /sidenote\"; print(s)'"
    assert detect_disallowed_paths_in_command(py_cmd, str(allowed), rules) == []
    assert detect_disallowed_paths_in_command("ls /", str(allowed), rules) == []

    # Existing non-root directories (e.g. /opt if present) remain supported
    if Path("/opt").is_dir():
        assert detect_disallowed_paths_in_command("ls /opt", str(allowed), rules) == [
            (Path("/opt").resolve(), False)
        ]

    # add_temp_dir('/') is ignored so bwrap root mounts cannot be overwritten
    mgr = ConsoleManager(engine, AuditLogger(tmp_path / "audit.jsonl"), use_bwrap=False)
    try:
        mgr.add_temp_dir("/", "ro")
        assert "/" not in mgr._temp_extra_dirs
    finally:
        mgr.close_all()


