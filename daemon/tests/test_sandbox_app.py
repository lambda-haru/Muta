"""Tests for high-privilege app classification, sandboxed GUI bwrap argv, masking, and policy roundtrip."""

from __future__ import annotations

from pathlib import Path

from muta_daemon.policy import DirectoryRule, PolicyConfig, PolicyEngine
from muta_daemon.sandbox_app import (
    _extract_path_from_title,
    build_sandbox_gui_bwrap_argv,
    classify_high_privilege_app,
)


def test_policy_handover_fields_toml_roundtrip(tmp_path: Path) -> None:
    pol_path = tmp_path / "policy.toml"
    eng = PolicyEngine(pol_path)
    cfg = eng.config
    assert cfg.windows.nautilus_handover_mode == "ask"
    assert cfg.windows.terminal_handover_mode == "ask"
    assert cfg.windows.sandbox_default_dir_mode == "rw"
    assert cfg.windows.apply_handover_to_shared is True
    assert cfg.windows.warn_high_privilege_confirm is True
    assert cfg.windows.warn_high_privilege_badge is True
    assert cfg.windows.mask_sensitive_home_dirs is True
    assert cfg.windows.inherit_ai_spawned_windows == "sandboxed_only"

    d = cfg.to_dict()
    d["windows"]["nautilus_handover_mode"] = "sandbox_clone"
    d["windows"]["terminal_handover_mode"] = "direct"
    d["windows"]["sandbox_default_dir_mode"] = "ro"
    d["windows"]["apply_handover_to_shared"] = False
    d["windows"]["warn_high_privilege_confirm"] = False
    d["windows"]["inherit_ai_spawned_windows"] = "all_ai_spawned"
    eng.update_from_dict(d)

    eng2 = PolicyEngine(pol_path)
    c2 = eng2.config
    assert c2.windows.nautilus_handover_mode == "sandbox_clone"
    assert c2.windows.terminal_handover_mode == "direct"
    assert c2.windows.sandbox_default_dir_mode == "ro"
    assert c2.windows.apply_handover_to_shared is False
    assert c2.windows.warn_high_privilege_confirm is False
    assert c2.windows.inherit_ai_spawned_windows == "all_ai_spawned"


def test_classify_high_privilege_apps() -> None:
    cfg = PolicyConfig.for_profile("balanced")
    assert classify_high_privilege_app("org.gnome.Nautilus", cfg) == (True, "nautilus")
    assert classify_high_privilege_app("org.gnome.Ptyxis", cfg) == (True, "terminal")
    assert classify_high_privilege_app("Alacritty", cfg) == (True, "terminal")
    assert classify_high_privilege_app("org.gnome.Calculator", cfg) == (False, "")


def test_build_sandbox_gui_bwrap_mounts_and_subpath_masking(tmp_path: Path) -> None:
    proj = tmp_path / "project"
    secret = proj / "secrets"
    readonly = proj / "docs"
    proj.mkdir()
    secret.mkdir()
    readonly.mkdir()

    cfg = PolicyConfig.for_profile("balanced")
    cfg.console.network = "deny"
    cfg.directories = [
        DirectoryRule(str(secret), "deny"),
        DirectoryRule(str(readonly), "ro"),
    ]

    argv = build_sandbox_gui_bwrap_argv(
        kind="nautilus",
        target_dir=str(proj),
        dir_mode="rw",
        policy=cfg,
        wayland_display="wayland-1",
        sandbox_id="sbx_test1",
    )

    assert "--unshare-net" in argv
    assert "--bind" in argv
    bind_idx = argv.index("--bind", argv.index("--unshare-net"))
    assert argv[bind_idx + 1] == str(proj.resolve())
    assert "--tmpfs" in argv[bind_idx:]
    assert str(secret.resolve()) in argv
    assert "--ro-bind" in argv[bind_idx:]
    assert str(readonly.resolve()) in argv
    assert "dbus-run-session" in argv
    assert "--new-window" in argv
    assert "--unsetenv" in argv
    assert "DBUS_SESSION_BUS_ADDRESS" in argv


def test_build_sandbox_gui_bwrap_masks_sensitive_home_dirs(monkeypatch, tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    ssh_dir = fake_home / ".ssh"
    ssh_dir.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    cfg = PolicyConfig.for_profile("balanced")
    cfg.windows.mask_sensitive_home_dirs = True
    cfg.windows.sensitive_home_dirs = [".ssh"]

    argv = build_sandbox_gui_bwrap_argv(
        kind="terminal",
        target_dir=str(fake_home),
        dir_mode="rw",
        policy=cfg,
        wayland_display="wayland-1",
        sandbox_id="sbx_test2",
    )

    # $HOME mounted RW, but ~/.ssh masked with --tmpfs afterwards
    target_idx = argv.index(str(fake_home.resolve()))
    tail = argv[target_idx:]
    assert "--tmpfs" in tail
    assert str(ssh_dir.resolve()) in tail
    assert "--share-net" in argv


def test_extract_path_from_terminal_title(tmp_path: Path) -> None:
    sub = tmp_path / "work"
    sub.mkdir()
    assert _extract_path_from_title(f"user@host:{sub}") == str(sub.resolve())


def test_nautilus_portable_detection_xdg_bookmarks_and_locales(monkeypatch, tmp_path: Path) -> None:
    from muta_daemon import sandbox_app
    from muta_daemon.sandbox_app import _reconstruct_nautilus_path_from_tree

    fake_home = tmp_path / "home"
    shots = fake_home / "Pictures" / "Screenshots"
    custom_proj = tmp_path / "external_volume" / "projects" / "alpha"
    nested = fake_home / "Desktop" / "course" / "week02-lecture-notes" / "7.4-7.6"
    shots.mkdir(parents=True)
    custom_proj.mkdir(parents=True)
    nested.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    # Simulate an arbitrary non-English locale (e.g., German) via gettext catalog without hardcoding
    fake_catalog = {"Home": {"Home", "Persönlicher Ordner"}, "Pictures": {"Pictures", "Bilder"}}
    monkeypatch.setattr(
        sandbox_app,
        "_dgettext_variants",
        lambda w: fake_catalog.get(w, {w}),
    )

    # Write a standard GTK bookmark pointing to an external directory
    bm_file = fake_home / ".config" / "gtk-3.0" / "bookmarks"
    bm_file.parent.mkdir(parents=True, exist_ok=True)
    bm_file.write_text(f"file://{custom_proj.parent} MyProjects\n", encoding="utf-8")

    # 1. Title fallback finds subdirectory under any XDG user dir or GTK bookmark
    assert _extract_path_from_title("Screenshots") == str(shots.resolve())
    assert _extract_path_from_title("alpha") == str(custom_proj.resolve())

    # 2. AT-SPI2 pathbar starting from a localized XDG root ("Bilder") with duplicate button/label tokens
    tree_localized_root = {
        "role": "frame",
        "name": "Screenshots",
        "children": [
            {"role": "label", "name": "Persönlicher Ordner"},
            {"role": "label", "name": "Recent"},
            {
                "role": "toggle button",
                "name": "Bilder",
                "children": [{"role": "label", "name": "Bilder"}],
            },
            {"role": "label", "name": "/"},
            {
                "role": "toggle button",
                "name": "Screenshots",
                "children": [{"role": "label", "name": "Screenshots"}],
            },
        ],
    }
    assert _reconstruct_nautilus_path_from_tree(tree_localized_root, "Screenshots") == str(shots.resolve())

    # 3. AT-SPI2 pathbar starting from localized Home + duplicate button/label tokens
    tree_home_root = {
        "role": "frame",
        "name": "Screenshots",
        "children": [
            {"role": "push button", "name": "Persönlicher Ordner", "children": [{"role": "label", "name": "Persönlicher Ordner"}]},
            {"role": "push button", "name": "Pictures", "children": [{"role": "label", "name": "Pictures"}]},
            {"role": "push button", "name": "Screenshots", "children": [{"role": "label", "name": "Screenshots"}]},
        ],
    }
    assert _reconstruct_nautilus_path_from_tree(tree_home_root, "Screenshots") == str(shots.resolve())

    # 4. AT-SPI2 pathbar starting from a GTK bookmark label ("MyProjects")
    tree_bookmark = {
        "role": "frame",
        "name": "alpha",
        "children": [
            {"role": "toggle button", "name": "MyProjects"},
            {"role": "toggle button", "name": "alpha"},
        ],
    }
    assert _reconstruct_nautilus_path_from_tree(tree_bookmark, "alpha") == str(custom_proj.resolve())

    # 5. Ellipsized intermediate breadcrumb segment resolves full path on disk
    tree_ellipsized = {
        "role": "frame",
        "name": "7.4-7.6",
        "children": [
            {"role": "push button", "name": "Home"},
            {"role": "push button", "name": "Desktop"},
            {"role": "push button", "name": "course"},
            {"role": "push button", "name": "week02..."},
            {"role": "push button", "name": "7.4-7.6"},
        ],
    }
    assert _reconstruct_nautilus_path_from_tree(tree_ellipsized, "7.4-7.6") == str(nested.resolve())


def test_console_bwrap_mounts_active_sandbox_dirs_with_masking(monkeypatch, tmp_path: Path) -> None:
    from muta_daemon.console import build_bwrap_argv

    fake_home = tmp_path / "home"
    ssh_dir = fake_home / ".ssh"
    photos = fake_home / "Photos"
    priv = photos / "private"
    ssh_dir.mkdir(parents=True)
    priv.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    cfg = PolicyConfig.for_profile("balanced")
    cfg.directories = [DirectoryRule(str(priv), "deny")]
    cfg.windows.mask_sensitive_home_dirs = True
    cfg.windows.sensitive_home_dirs = [".ssh"]

    # 1. Mounting a sandboxed subfolder mounts it RW while preserving deeper deny masks
    argv = build_bwrap_argv(cfg, extra_dirs=[(str(photos), "rw")])
    assert "--bind" in argv
    p_idx = argv.index(str(photos.resolve()))
    assert "--tmpfs" in argv[p_idx:]
    assert str(priv.resolve()) in argv[p_idx:]

    # 2. Mounting $HOME via sandboxed GUI still auto-masks ~/.ssh
    argv_home = build_bwrap_argv(cfg, extra_dirs=[(str(fake_home), "rw")])
    h_idx = argv_home.index(str(fake_home.resolve()))
    assert "--tmpfs" in argv_home[h_idx:]
    assert str(ssh_dir.resolve()) in argv_home[h_idx:]


def test_find_busy_commands_ignores_background_daemons_and_catches_tty_jobs() -> None:
    from muta_daemon.sandbox_app import _find_busy_commands

    # 1. Sandboxed Nautilus with many D-Bus/GVFS/thumbnailer/portal background daemons (tty_nr == 0)
    nautilus_tree = {
        100: (1, "S", "bwrap", 0, "bwrap"),
        101: (100, "S", "dbus-run-sessio", 0, "dbus-run-session"),
        102: (101, "S", "dbus-daemon", 0, "dbus-daemon"),
        103: (101, "S", "nautilus", 0, "nautilus"),
        104: (102, "S", "at-spi-bus-laun", 0, "at-spi-bus-launcher"),
        105: (102, "S", "gvfs-udisks2-vo", 0, "gvfs-udisks2-volume-monitor"),
        106: (102, "S", "goa-daemon", 0, "goa-daemon"),
        107: (103, "S", "glycin-image-rs", 0, "glycin-image-rs"),
        108: (102, "S", "localsearch-3", 0, "localsearch-3"),
        109: (102, "S", "xdg-desktop-por", 0, "xdg-desktop-portal"),
    }
    assert _find_busy_commands(100, nautilus_tree) == []

    # 2. Idle sandboxed terminal (shell attached to PTY, no child commands)
    idle_term_tree = {
        200: (1, "S", "bwrap", 0, "bwrap"),
        201: (200, "S", "ptyxis", 0, "ptyxis"),
        202: (201, "S", "bash", 34816, "bash"),
    }
    assert _find_busy_commands(200, idle_term_tree) == []

    # 3. Sandboxed terminal running foreground (TTY) & detached child commands
    busy_term_tree = {
        **idle_term_tree,
        203: (202, "R", "ffmpeg", 34816, "ffmpeg"),
        204: (202, "S", "python3", 0, "python3"),  # background job spawned by shell
        205: (202, "Z", "defunct", 34816, "defunct"),  # zombie ignored
    }
    assert _find_busy_commands(200, busy_term_tree) == ["ffmpeg", "python3"]


def test_ptyxis_sandbox_argv_uses_supported_flags(monkeypatch, tmp_path: Path) -> None:
    import shutil

    proj = tmp_path / "work_dir"
    proj.mkdir()
    orig_which = shutil.which

    def fake_which(name: str) -> str | None:
        if name == "ptyxis":
            return "/usr/bin/ptyxis"
        if name == "systemd-run":
            return "/usr/bin/systemd-run"
        return orig_which(name)

    monkeypatch.setattr(shutil, "which", fake_which)
    argv = build_sandbox_gui_bwrap_argv(
        kind="terminal",
        target_dir=str(proj),
        dir_mode="ro",
        policy=PolicyConfig.for_profile("balanced"),
        wayland_display="wayland-0",
        sandbox_id="sbx_ptyxis",
    )
    sep = argv.index("--")
    bwrap_opts = argv[:sep]
    assert "/dev/null" in bwrap_opts
    assert str(Path("/usr/bin/systemd-run").resolve()) in bwrap_opts
    inner = argv[sep + 1 :]
    assert "--title-prefix" not in inner
    assert "--standalone" in inner
    assert "--new-window" in inner
    assert "-d" in inner
    assert inner[inner.index("-d") + 1] == str(proj.resolve())
    assert "-T" in inner
    assert "[Muta Sandbox RO]" in inner[inner.index("-T") + 1]


def test_nautilus_filemanager1_detection_and_disambiguation(monkeypatch, tmp_path: Path) -> None:
    from muta_daemon import sandbox_app
    from muta_daemon.sandbox_app import _match_nautilus_locations_by_title, detect_window_directory

    dir_a = tmp_path / "alpha" / "レポート"
    dir_b = tmp_path / "beta" / "src"
    dir_c = tmp_path / "gamma" / "src"
    dir_a.mkdir(parents=True)
    dir_b.mkdir(parents=True)
    dir_c.mkdir(parents=True)

    # 1. Single open Nautilus window with non-ASCII path resolves directly via FileManager1
    resolved, ambig = _match_nautilus_locations_by_title(
        {"/org/gnome/Nautilus/window/1": [dir_a.as_uri()]},
        [dir_a.as_uri()],
        "レポート",
    )
    assert resolved == str(dir_a.resolve())
    assert ambig == []

    # 2. Multiple windows with distinct names select the matching window
    resolved2, ambig2 = _match_nautilus_locations_by_title(
        {
            "/org/gnome/Nautilus/window/1": [dir_a.as_uri()],
            "/org/gnome/Nautilus/window/2": [dir_b.as_uri()],
        },
        [dir_a.as_uri(), dir_b.as_uri()],
        "src",
    )
    assert resolved2 == str(dir_b.resolve())
    assert ambig2 == []

    # 3. Two windows with identical folder name ("src") return candidates for AT-SPI2 disambiguation
    resolved3, ambig3 = _match_nautilus_locations_by_title(
        {
            "/org/gnome/Nautilus/window/1": [dir_b.as_uri()],
            "/org/gnome/Nautilus/window/2": [dir_c.as_uri()],
        },
        [dir_b.as_uri(), dir_c.as_uri()],
        "src",
    )
    assert resolved3 is None
    assert {p.resolve() for p in ambig3} == {dir_b.resolve(), dir_c.resolve()}

    # 4. detect_window_directory uses FileManager1 as primary source
    monkeypatch.setattr(
        sandbox_app,
        "_query_nautilus_filemanager1_locations",
        lambda: ({"/org/gnome/Nautilus/window/1": [dir_a.as_uri()]}, [dir_a.as_uri()]),
    )
    det = detect_window_directory(
        window_id=1,
        pid=1234,
        app_id="org.gnome.Nautilus",
        title="レポート",
        kind="nautilus",
        a11y_service=None,
    )
    assert det["confident"] is True
    assert det["source"] == "filemanager1_dbus"
    assert det["path"] == str(dir_a.resolve())


def test_sandbox_gui_bwrap_ime_proxy_and_clean_env(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    fake_sock = tmp_path / "ime-dbus-proxy.sock"
    fake_sock.write_text("", encoding="utf-8")

    argv = build_sandbox_gui_bwrap_argv(
        kind="other",
        target_dir=str(proj),
        dir_mode="rw",
        policy=PolicyConfig.for_profile("balanced"),
        wayland_display="wayland-0",
        sandbox_id="sbx_ime",
        app_cmd=["dbus-run-session", "--", "/bin/true"],
        ime_proxy_sock=str(fake_sock),
        im_module="ibus",
    )
    assert str(fake_sock) in argv
    assert f"unix:path={fake_sock}" in argv
    idx_gtk = argv.index("GTK_IM_MODULE")
    assert argv[idx_gtk + 1] == "ibus"
    idx_qt = argv.index("QT_IM_MODULE")
    assert argv[idx_qt + 1] == "ibus"
    assert "DISPLAY" in argv and argv[argv.index("DISPLAY") - 1] == "--unsetenv"
    assert "XMODIFIERS" in argv and argv[argv.index("XMODIFIERS") - 1] == "--unsetenv"


def test_per_terminal_sandbox_profiles_and_ro_config_mounts(monkeypatch, tmp_path: Path) -> None:
    import shutil

    from muta_daemon.errors import ERR_INVALID_ARGUMENT, MutaError
    from muta_daemon.sandbox_app import resolve_terminal_sandbox_target

    fake_home = tmp_path / "home"
    proj = tmp_path / "proj"
    proj.mkdir()
    (fake_home / ".config" / "alacritty").mkdir(parents=True)
    (fake_home / ".config" / "kitty").mkdir(parents=True)
    (fake_home / ".config" / "ghostty").mkdir(parents=True)
    (fake_home / ".config" / "wezterm").mkdir(parents=True)
    (fake_home / ".config" / "foot").mkdir(parents=True)
    (fake_home / ".local" / "share" / "konsole").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    orig_which = shutil.which
    all_terms = {
        "ptyxis": "/usr/bin/ptyxis",
        "kgx": "/usr/bin/kgx",
        "alacritty": "/usr/bin/alacritty",
        "kitty": "/usr/bin/kitty",
        "foot": "/usr/bin/foot",
        "ghostty": "/usr/bin/ghostty",
        "wezterm": "/usr/bin/wezterm",
        "konsole": "/usr/bin/konsole",
        "xterm": "/usr/bin/xterm",
        "gnome-terminal": "/usr/bin/gnome-terminal",
    }
    monkeypatch.setattr(shutil, "which", lambda n: all_terms.get(n) or orig_which(n))

    cases = [
        ("org.gnome.Console", "/usr/bin/kgx", ["--working-directory", str(proj.resolve())], None),
        ("Alacritty", "/usr/bin/alacritty", ["--working-directory", str(proj.resolve())], fake_home / ".config" / "alacritty"),
        ("kitty", "/usr/bin/kitty", ["--single-instance=no", "--directory", str(proj.resolve())], fake_home / ".config" / "kitty"),
        ("foot", "/usr/bin/foot", ["--working-directory", str(proj.resolve())], fake_home / ".config" / "foot"),
        ("com.mitchellh.ghostty", "/usr/bin/ghostty", ["--gtk-single-instance=false", f"--working-directory={proj.resolve()}"], fake_home / ".config" / "ghostty"),
        ("org.wezfurlong.wezterm", "/usr/bin/wezterm", ["start", "--always-new-process", "--cwd", str(proj.resolve())], fake_home / ".config" / "wezterm"),
        ("org.kde.konsole", "/usr/bin/konsole", ["--separate", "--workdir", str(proj.resolve())], fake_home / ".local" / "share" / "konsole"),
    ]
    cfg = PolicyConfig.for_profile("balanced")
    for app_id, expected_bin, expected_flags, expected_ro_cfg in cases:
        prof, exe, native, reason = resolve_terminal_sandbox_target(app_id)
        assert prof is not None and exe == expected_bin
        assert native is True and reason == ""
        argv = build_sandbox_gui_bwrap_argv(
            kind="terminal",
            target_dir=str(proj),
            dir_mode="rw",
            policy=cfg,
            wayland_display="wayland-0",
            sandbox_id="sbx_term",
            source_app_id=app_id,
        )
        assert "QT_QPA_PLATFORM" in argv
        sep = argv.index("--")
        inner = argv[sep + 1 :]
        assert expected_bin in inner
        for fl in expected_flags:
            assert fl in inner
        if expected_ro_cfg is not None:
            bwrap_opts = argv[:sep]
            idx = bwrap_opts.index(str(expected_ro_cfg.resolve()))
            assert bwrap_opts[idx - 1] == "--ro-bind"
            # Unrelated terminal config must NOT be mounted
            if expected_ro_cfg.name != "kitty":
                assert str((fake_home / ".config" / "kitty").resolve()) not in bwrap_opts

    # Unsupported terminals (xterm, gnome-terminal) explicitly fall back to Ptyxis
    prof_x, exe_x, native_x, reason_x = resolve_terminal_sandbox_target("xterm")
    assert prof_x is not None and prof_x.id == "ptyxis" and exe_x == "/usr/bin/ptyxis"
    assert native_x is False and reason_x == "x11_only"

    prof_gt, exe_gt, native_gt, reason_gt = resolve_terminal_sandbox_target("org.gnome.Terminal")
    assert prof_gt is not None and prof_gt.id == "ptyxis" and exe_gt == "/usr/bin/ptyxis"
    assert native_gt is False and reason_gt == "dbus_server_coupled"

    # kind="other" without explicit app_cmd must raise ERR_INVALID_ARGUMENT (not silently launch terminal)
    import pytest

    with pytest.raises(MutaError) as exc_info:
        build_sandbox_gui_bwrap_argv(
            kind="other",
            target_dir=str(proj),
            dir_mode="rw",
            policy=cfg,
            wayland_display="wayland-0",
            sandbox_id="sbx_other",
        )
    assert exc_info.value.code == ERR_INVALID_ARGUMENT


def test_terminal_multi_shell_cwd_disambiguation(monkeypatch, tmp_path: Path) -> None:
    from muta_daemon import sandbox_app
    from muta_daemon.sandbox_app import detect_window_directory

    dir_a = tmp_path / "tab_a"
    dir_b = tmp_path / "tab_b"
    dir_a.mkdir()
    dir_b.mkdir()

    # Simulate single-instance terminal PID 1000 owning two shells in different directories
    monkeypatch.setattr(
        sandbox_app,
        "_read_proc_ppid_map",
        lambda: {1000: (1, "kitty"), 1001: (1000, "bash"), 1002: (1000, "zsh")},
    )
    cwd_map = {1001: str(dir_a.resolve()), 1002: str(dir_b.resolve())}
    monkeypatch.setattr(sandbox_app, "_read_proc_cwd", lambda pid: cwd_map.get(pid))

    # Title matching tab_a disambiguates confidently
    det_match = detect_window_directory(
        window_id=1,
        pid=1000,
        app_id="kitty",
        title=f"user@host:{dir_a}",
        kind="terminal",
    )
    assert det_match["confident"] is True
    assert det_match["path"] == str(dir_a.resolve())
    assert det_match["source"] == "proc_shell_cwd_title_match"

    # Generic title without path marks detection ambiguous (confident=False) so user confirms path
    det_ambig = detect_window_directory(
        window_id=2,
        pid=1000,
        app_id="kitty",
        title="kitty",
        kind="terminal",
    )
    assert det_ambig["confident"] is False
    assert det_ambig["source"] == "proc_shell_cwd_ambiguous"
