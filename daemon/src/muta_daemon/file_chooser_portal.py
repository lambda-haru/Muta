"""Custom xdg-desktop-portal FileChooser backend enforcing Muta directory policies (§3.3).

Registered exclusively for the dedicated Muta session (`XDG_CURRENT_DESKTOP=Muta:...`)
via `/usr/share/xdg-desktop-portal/portals/muta.portal` and
`~/.config/xdg-desktop-portal/Muta-portals.conf` so stock Ubuntu/GNOME sessions are unaffected.

Behavior:
- `OWNER_USER` requests: transparently proxied to `org.freedesktop.impl.portal.desktop.gnome`
  (fallback `org.freedesktop.impl.portal.desktop.gtk`).
- `OWNER_AI` / `OWNER_SHARED` requests:
  - Unless Boost `unrestricted` mode is active, launches a `bwrap`-sandboxed GTK4
    restricted file picker exposing ONLY allowed directories, and double-checks every
    selected `file://` URI against `PolicyEngine` before returning it to the portal.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlparse

from .audit import AuditLogger
from .policy import (
    DirectoryRule,
    PolicyConfig,
    PolicyEngine,
    append_bwrap_directory_mounts,
    append_bwrap_gui_font_mounts,
)

PORTAL_BUS_NAME = "org.freedesktop.impl.portal.desktop.muta"
PORTAL_OBJ_PATH = "/org/freedesktop/portal/desktop"
PORTAL_FILECHOOSER_IFACE = "org.freedesktop.impl.portal.FileChooser"
PORTAL_REQUEST_IFACE = "org.freedesktop.impl.portal.Request"
UPSTREAM_BACKENDS = (
    "org.freedesktop.impl.portal.desktop.gnome",
    "org.freedesktop.impl.portal.desktop.gtk",
)

DAEMON_BUS_NAME = "org.muta.AiDesktop.Daemon"
DAEMON_OBJ_PATH = "/org/muta/AiDesktop/Daemon"
DAEMON_IFACE = "org.muta.AiDesktop.Daemon"
COMPOSITOR_BUS_NAME = "org.muta.AiDesktop.Compositor"
COMPOSITOR_OBJ_PATH = "/org/muta/AiDesktop/Compositor"
COMPOSITOR_IFACE = "org.muta.AiDesktop.Compositor"

PORTAL_INTROSPECTION_XML = """
<node>
  <interface name='org.freedesktop.impl.portal.FileChooser'>
    <method name='OpenFile'>
      <arg type='o' name='handle' direction='in'/>
      <arg type='s' name='app_id' direction='in'/>
      <arg type='s' name='parent_window' direction='in'/>
      <arg type='s' name='title' direction='in'/>
      <arg type='a{sv}' name='options' direction='in'/>
      <arg type='u' name='response' direction='out'/>
      <arg type='a{sv}' name='results' direction='out'/>
    </method>
    <method name='SaveFile'>
      <arg type='o' name='handle' direction='in'/>
      <arg type='s' name='app_id' direction='in'/>
      <arg type='s' name='parent_window' direction='in'/>
      <arg type='s' name='title' direction='in'/>
      <arg type='a{sv}' name='options' direction='in'/>
      <arg type='u' name='response' direction='out'/>
      <arg type='a{sv}' name='results' direction='out'/>
    </method>
    <method name='SaveFiles'>
      <arg type='o' name='handle' direction='in'/>
      <arg type='s' name='app_id' direction='in'/>
      <arg type='s' name='parent_window' direction='in'/>
      <arg type='s' name='title' direction='in'/>
      <arg type='a{sv}' name='options' direction='in'/>
      <arg type='u' name='response' direction='out'/>
      <arg type='a{sv}' name='results' direction='out'/>
    </method>
    <property name='version' type='u' access='read'/>
  </interface>
</node>
"""

REQUEST_INTROSPECTION_XML = """
<node>
  <interface name='org.freedesktop.impl.portal.Request'>
    <method name='Close'/>
  </interface>
</node>
"""


def uri_to_local_path(uri: str) -> Path | None:
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return None
    return Path(unquote(parsed.path)).resolve(strict=False)


def local_path_to_uri(path: str | Path) -> str:
    resolved = str(Path(path).resolve(strict=False))
    return "file://" + quote(resolved, safe="/:@!$&'()*+,;=-._~")


def effective_allowed_dirs(
    config: PolicyConfig,
    *,
    write: bool = False,
    boost_active: bool = False,
) -> list[DirectoryRule]:
    """Compute effective allowed directory rules, honoring Boost home_plus_policy."""
    rules: list[DirectoryRule] = list(config.directories)
    if boost_active and config.boost.sandbox_mode == "home_plus_policy":
        home_str = str(Path.home().resolve())
        if not any(str(r.normalized_path()) == home_str for r in rules):
            rules.append(DirectoryRule(path=home_str, mode="rw"))
    if write:
        return [r for r in rules if r.mode == "rw"]
    return [r for r in rules if r.mode in ("rw", "ro")]


def _is_sensitive_home_subpath(path: Path, config: PolicyConfig) -> bool:
    if not config.windows.mask_sensitive_home_dirs:
        return False
    home = Path.home().resolve()
    for rel in config.windows.sensitive_home_dirs:
        rel_clean = rel.strip().lstrip("/")
        if not rel_clean:
            continue
        sens = (home / rel_clean).resolve(strict=False)
        if path == sens or sens in path.parents:
            return True
    return False


def _eval_path_against_rules(path: Path, rules: list[DirectoryRule], *, write: bool) -> bool:
    """Evaluate a path against depth-sorted directory rules (rw / ro / deny)."""
    res = path.resolve(strict=False)
    order = {"rw": 0, "ro": 1, "deny": 2}
    sorted_rules = sorted(
        rules,
        key=lambda r: (len(r.normalized_path().parts), order.get(r.mode, 9)),
    )
    matched: str | None = None
    for rule in sorted_rules:
        rp = rule.normalized_path()
        if res == rp or rp in res.parents:
            matched = rule.mode
    if matched == "rw":
        return True
    if matched == "ro":
        return not write
    return False


def filter_uris_for_owner(
    uris: list[str],
    owner: str,
    policy: PolicyEngine,
    *,
    write: bool = False,
    boost_active: bool = False,
) -> tuple[list[str], list[str]]:
    """Return (allowed_uris, rejected_uris) enforcing PolicyEngine for AI/SHARED windows."""
    if owner == "OWNER_USER":
        return list(uris), []

    cfg = policy.config
    if boost_active and cfg.boost.sandbox_mode == "unrestricted":
        return list(uris), []

    use_augmented = boost_active and cfg.boost.sandbox_mode == "home_plus_policy"
    augmented_rules: list[DirectoryRule] = []
    if use_augmented:
        augmented_rules = list(cfg.directories)
        home_str = str(Path.home().resolve())
        if not any(str(r.normalized_path()) == home_str for r in augmented_rules):
            augmented_rules.append(DirectoryRule(path=home_str, mode="rw"))

    allowed: list[str] = []
    rejected: list[str] = []
    for uri in uris:
        path = uri_to_local_path(uri)
        if path is None:
            rejected.append(uri)
            continue
        if _is_sensitive_home_subpath(path, cfg):
            rejected.append(uri)
            continue
        if use_augmented:
            ok = _eval_path_against_rules(path, augmented_rules, write=write)
        else:
            ok = policy.evaluate("console.path", {"path": str(path), "write": write}).decision == "allow"
        if ok:
            allowed.append(uri)
        else:
            rejected.append(uri)
    return allowed, rejected


def generate_muta_portals_conf() -> str:
    """Return contents for ~/.config/xdg-desktop-portal/Muta-portals.conf."""
    return (
        "[preferred]\n"
        "default=gnome;gtk\n"
        "org.freedesktop.impl.portal.FileChooser=muta;gnome;gtk\n"
    )


def generate_muta_portal_descriptor() -> str:
    """Return contents for /usr/share/xdg-desktop-portal/portals/muta.portal."""
    return (
        "[portal]\n"
        f"DBusName={PORTAL_BUS_NAME}\n"
        f"Interfaces={PORTAL_FILECHOOSER_IFACE};\n"
        "UseIn=Muta;\n"
    )


def build_restricted_picker_bwrap_argv(
    config: PolicyConfig,
    picker_cmd: list[str],
    *,
    write: bool = False,
    boost_active: bool = False,
    wayland_display: str = "",
    home_dir: Path | None = None,
) -> list[str]:
    """Build a `bwrap` command that mounts ONLY policy-allowed dirs for the GTK4 picker."""
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return list(picker_cmd)

    wl = wayland_display.strip() or os.environ.get("WAYLAND_DISPLAY", "wayland-0")
    uid = os.getuid()
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    home = str((home_dir or Path.home()).resolve())

    argv: list[str] = [
        bwrap,
        "--die-with-parent",
        "--new-session",
        "--unshare-ipc",
        "--unshare-pid",
        "--unshare-net",
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", "/tmp",
        "--tmpfs", "/run",
        "--tmpfs", home,
        "--dir", runtime_dir,
    ]
    for sys_dir in ("/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc"):
        if os.path.exists(sys_dir):
            argv.extend(["--ro-bind", sys_dir, sys_dir])

    from .policy import mask_privilege_escalation_binaries

    mask_privilege_escalation_binaries(argv)
    argv.extend([
        "--clearenv",
        "--setenv", "HOME", home,
        "--setenv", "USER", os.environ.get("USER", "user"),
        "--setenv", "LOGNAME", os.environ.get("LOGNAME", os.environ.get("USER", "user")),
        "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin",
        "--setenv", "LANG", os.environ.get("LANG", "C.UTF-8"),
        "--setenv", "XDG_RUNTIME_DIR", runtime_dir,
        "--setenv", "WAYLAND_DISPLAY", wl,
        "--setenv", "GDK_BACKEND", "wayland",
        "--setenv", "GTK_USE_PORTAL", "0",
    ])
    for safe_var in ("LC_ALL", "XDG_DATA_DIRS", "GSK_RENDERER", "GTK_THEME"):
        val = os.environ.get(safe_var)
        if val:
            argv.extend(["--setenv", safe_var, val])

    # Mount Wayland socket + GPU DRI for GTK4 rendering
    wl_sock = Path(runtime_dir) / wl
    if wl_sock.exists():
        argv.extend(["--bind", str(wl_sock), str(wl_sock)])
    if os.path.exists("/dev/dri"):
        argv.extend(["--dev-bind", "/dev/dri", "/dev/dri"])

    # Mount the Python virtualenv / repo read-only so the picker module can import
    exe_prefix = Path(sys.prefix).resolve()
    if str(exe_prefix).startswith(home) or not str(exe_prefix).startswith("/usr"):
        argv.extend(["--ro-bind", str(exe_prefix), str(exe_prefix)])
    pkg_root = Path(__file__).resolve().parents[2]
    if pkg_root.exists() and not str(pkg_root).startswith("/usr"):
        argv.extend(["--ro-bind", str(pkg_root), str(pkg_root)])

    # Sort all directory rules shallow-to-deep and mode-ordered via shared hardened mount helper
    all_rules = list(config.directories)
    if boost_active and config.boost.sandbox_mode == "home_plus_policy":
        if not any(str(r.normalized_path()) == home for r in all_rules):
            all_rules.append(DirectoryRule(path=home, mode="rw"))

    _first_dir, home_covered = append_bwrap_directory_mounts(
        argv,
        all_rules,
        home_dir=Path(home),
        mask_sensitive=config.windows.mask_sensitive_home_dirs,
        sensitive_home_dirs=config.windows.sensitive_home_dirs,
        allow_write=write,
    )
    append_bwrap_gui_font_mounts(argv, home_dir=Path(home), home_covered=home_covered)
    if not home_covered:
        dconf_dir = Path(home) / ".config" / "dconf"
        if dconf_dir.is_dir():
            argv.extend(["--ro-bind", str(dconf_dir), str(dconf_dir)])

    argv.append("--")
    argv.extend(picker_cmd)
    return argv


# ----------------------------------------------------------------------
# Sandboxed GTK4 Restricted File Picker (invoked with `--picker`)
# ----------------------------------------------------------------------
def _run_restricted_picker_ui(
    roots: list[str],
    *,
    mode: str,
    title: str,
    multiple: bool,
    directory: bool,
    current_name: str,
    current_folder: str,
) -> int:
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gio, Gtk  # noqa: E402

    resolved_roots = [Path(r).resolve() for r in roots if Path(r).exists()]
    if not resolved_roots:
        print(json.dumps({"response": 1, "paths": []}))
        return 0

    def _is_within_roots(p: Path) -> bool:
        rp = p.resolve(strict=False)
        return any(rp == root or root in rp.parents for root in resolved_roots)

    start_dir = resolved_roots[0]
    if current_folder:
        cf = Path(current_folder).resolve(strict=False)
        if cf.is_dir() and _is_within_roots(cf):
            start_dir = cf

    result_payload: dict[str, Any] = {"response": 1, "paths": []}

    app = Gtk.Application(
        application_id=f"org.muta.AiDesktop.FileChooser.p{os.getpid()}",
        flags=Gio.ApplicationFlags.NON_UNIQUE,
    )

    def _on_activate(a: Gtk.Application) -> None:
        win = Gtk.ApplicationWindow(application=a, title=title or "Muta Restricted File Picker")
        win.set_default_size(760, 500)

        current_dir_ref: list[Path] = [start_dir]

        root_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        win.set_child(root_box)

        # Header info banner
        info_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        info_bar.set_margin_top(8)
        info_bar.set_margin_bottom(8)
        info_bar.set_margin_start(12)
        info_bar.set_margin_end(12)
        up_btn = Gtk.Button(label="Up")
        path_lbl = Gtk.Label(label=str(start_dir), xalign=0.0, hexpand=True)
        path_lbl.set_ellipsize(3)  # Pango.EllipsizeMode.END
        show_hidden_btn = Gtk.ToggleButton(label="Hidden")
        show_hidden_btn.set_tooltip_text("Show hidden dotfiles (Ctrl+H)")
        badge = Gtk.Label(label="Muta Policy-Restricted")
        badge.add_css_class("dim-label")
        info_bar.append(up_btn)
        info_bar.append(path_lbl)
        info_bar.append(show_hidden_btn)
        info_bar.append(badge)
        root_box.append(info_bar)
        root_box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        # Body: allowed roots sidebar + directory entries list
        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        paned.set_vexpand(True)
        paned.set_position(210)
        root_box.append(paned)

        sidebar_list = Gtk.ListBox()
        sidebar_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        for r in resolved_roots:
            row = Gtk.ListBoxRow()
            lbl = Gtk.Label(label=r.name or str(r), xalign=0.0)
            lbl.set_tooltip_text(str(r))
            lbl.set_margin_top(6)
            lbl.set_margin_bottom(6)
            lbl.set_margin_start(10)
            lbl.set_margin_end(10)
            row.set_child(lbl)
            row._root_path = r  # type: ignore[attr-defined]
            sidebar_list.append(row)
        side_scroll = Gtk.ScrolledWindow(child=sidebar_list)
        paned.set_start_child(side_scroll)

        file_list = Gtk.ListBox()
        file_list.set_selection_mode(
            Gtk.SelectionMode.MULTIPLE if (multiple and mode == "open") else Gtk.SelectionMode.SINGLE
        )
        file_scroll = Gtk.ScrolledWindow(child=file_list)
        paned.set_end_child(file_scroll)

        # Footer: optional save filename entry + Cancel / Confirm buttons
        root_box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        footer.set_margin_top(8)
        footer.set_margin_bottom(8)
        footer.set_margin_start(12)
        footer.set_margin_end(12)

        name_entry: Gtk.Entry | None = None
        if mode in ("save", "save_files"):
            name_entry = Gtk.Entry(hexpand=True, text=current_name or "untitled")
            name_entry.set_placeholder_text("File name")
            footer.append(name_entry)
        else:
            spacer = Gtk.Box(hexpand=True)
            footer.append(spacer)

        cancel_btn = Gtk.Button(label="Cancel")
        ok_label = "Save" if mode in ("save", "save_files") else ("Select Folder" if directory else "Open")
        ok_btn = Gtk.Button(label=ok_label)
        ok_btn.add_css_class("suggested-action")
        footer.append(cancel_btn)
        footer.append(ok_btn)
        root_box.append(footer)

        default_sens_cfg = PolicyConfig.for_profile("balanced")

        def _populate(target: Path) -> None:
            if not _is_within_roots(target) or not target.is_dir():
                return
            current_dir_ref[0] = target
            path_lbl.set_text(str(target))
            up_btn.set_sensitive(target.parent != target and _is_within_roots(target.parent))

            while True:
                child = file_list.get_first_child()
                if child is None:
                    break
                file_list.remove(child)

            try:
                entries = sorted(
                    target.iterdir(),
                    key=lambda e: (not e.is_dir(), e.name.lower()),
                )
            except OSError:
                entries = []

            show_hidden = show_hidden_btn.get_active()
            for entry in entries:
                if entry.name.startswith(".") and not show_hidden:
                    continue
                if _is_sensitive_home_subpath(entry.resolve(strict=False), default_sens_cfg):
                    continue
                if directory and not entry.is_dir():
                    continue
                row = Gtk.ListBoxRow()
                box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                box.set_margin_top(4)
                box.set_margin_bottom(4)
                box.set_margin_start(8)
                box.set_margin_end(8)
                icon_name = "folder-symbolic" if entry.is_dir() else "text-x-generic-symbolic"
                box.append(Gtk.Image.new_from_icon_name(icon_name))
                box.append(Gtk.Label(label=entry.name, xalign=0.0))
                row.set_child(box)
                row._entry_path = entry  # type: ignore[attr-defined]
                file_list.append(row)

        def _confirm() -> None:
            selected_paths: list[str] = []
            if mode in ("save", "save_files"):
                fname = (name_entry.get_text().strip() if name_entry else "") or "untitled"
                if "/" in fname or fname in (".", ".."):
                    return
                candidate = (current_dir_ref[0] / fname).resolve(strict=False)
                if _is_within_roots(candidate):
                    selected_paths.append(str(candidate))
            elif directory:
                rows = file_list.get_selected_rows()
                if rows:
                    for r in rows:
                        ep: Path = getattr(r, "_entry_path")
                        if ep.is_dir() and _is_within_roots(ep):
                            selected_paths.append(str(ep))
                else:
                    selected_paths.append(str(current_dir_ref[0]))
            else:
                for r in file_list.get_selected_rows():
                    ep = getattr(r, "_entry_path")
                    if ep.is_dir():
                        _populate(ep)
                        return
                    if _is_within_roots(ep):
                        selected_paths.append(str(ep))
            if selected_paths:
                result_payload["response"] = 0
                result_payload["paths"] = selected_paths
                win.close()

        def _on_row_activated(_lb: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
            ep: Path = getattr(row, "_entry_path")
            if ep.is_dir():
                _populate(ep)
            elif mode == "open" and not directory:
                result_payload["response"] = 0
                result_payload["paths"] = [str(ep)]
                win.close()
            elif mode in ("save", "save_files") and name_entry is not None:
                name_entry.set_text(ep.name)

        sidebar_list.connect(
            "row-selected",
            lambda _lb, r: _populate(getattr(r, "_root_path")) if r is not None else None,
        )
        file_list.connect("row-activated", _on_row_activated)
        up_btn.connect("clicked", lambda _b: _populate(current_dir_ref[0].parent))
        show_hidden_btn.connect("toggled", lambda _b: _populate(current_dir_ref[0]))
        key_ctrl = Gtk.EventControllerKey()

        def _on_key(_ctrl: Any, keyval: int, _keycode: int, state: int) -> bool:
            from gi.repository import Gdk

            if (state & Gdk.ModifierType.CONTROL_MASK) and keyval in (Gdk.KEY_h, Gdk.KEY_H):
                show_hidden_btn.set_active(not show_hidden_btn.get_active())
                return True
            return False

        key_ctrl.connect("key-pressed", _on_key)
        win.add_controller(key_ctrl)
        cancel_btn.connect("clicked", lambda _b: win.close())
        ok_btn.connect("clicked", lambda _b: _confirm())
        if name_entry is not None:
            name_entry.connect("activate", lambda _e: _confirm())

        _populate(start_dir)
        win.present()

    app.connect("activate", _on_activate)
    app.run([])
    print(json.dumps(result_payload, ensure_ascii=False))
    return 0


# ----------------------------------------------------------------------
# D-Bus Portal Backend Service (`org.freedesktop.impl.portal.desktop.muta`)
# ----------------------------------------------------------------------
class MutaFileChooserPortalService:
    """Session D-Bus service implementing `org.freedesktop.impl.portal.FileChooser`."""

    def __init__(self, policy_path: str | Path | None = None) -> None:
        self._policy_path = Path(policy_path) if policy_path else (Path.home() / ".config/muta/policy.toml")
        self._audit = AuditLogger()
        self._conn: Any = None
        self._reg_id: int = 0
        self._owner_id: int = 0
        self._active_procs: dict[str, subprocess.Popen[str]] = {}
        self._active_lock = threading.Lock()

    def start(self, connection: Any = None) -> None:
        from gi.repository import Gio

        if connection is not None:
            self._register(connection)
            return
        self._owner_id = Gio.bus_own_name(
            Gio.BusType.SESSION,
            PORTAL_BUS_NAME,
            Gio.BusNameOwnerFlags.REPLACE,
            lambda conn, _name: self._register(conn),
            None,
            None,
        )

    def stop(self) -> None:
        from gi.repository import Gio

        if self._conn is not None and self._reg_id:
            self._conn.unregister_object(self._reg_id)
            self._reg_id = 0
        if self._owner_id:
            Gio.bus_unown_name(self._owner_id)
            self._owner_id = 0

    def _register(self, conn: Any) -> None:
        from gi.repository import Gio

        self._conn = conn
        node = Gio.DBusNodeInfo.new_for_xml(PORTAL_INTROSPECTION_XML)
        self._reg_id = conn.register_object(
            PORTAL_OBJ_PATH,
            node.interfaces[0],
            self._on_method_call,
            self._on_get_property,
            None,
        )

    def _on_get_property(
        self, _conn: Any, _sender: str, _path: str, _iface: str, prop_name: str
    ) -> Any:
        from gi.repository import GLib

        if prop_name == "version":
            return GLib.Variant("u", 4)
        return None

    def _fetch_policy_and_boost(self) -> tuple[PolicyEngine, bool]:
        from gi.repository import Gio

        boost_active = False
        cfg: PolicyConfig | None = None
        if self._conn is not None:
            try:
                res = self._conn.call_sync(
                    DAEMON_BUS_NAME,
                    DAEMON_OBJ_PATH,
                    DAEMON_IFACE,
                    "GetPolicy",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    3000,
                    None,
                )
                cfg = PolicyConfig.from_dict(json.loads(res.unpack()[0]))
            except Exception:
                cfg = None
            try:
                bres = self._conn.call_sync(
                    DAEMON_BUS_NAME,
                    DAEMON_OBJ_PATH,
                    DAEMON_IFACE,
                    "GetBoostState",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    2000,
                    None,
                )
                b_active, _b_paused, _b_mode = bres.unpack()
                boost_active = bool(b_active)
            except Exception:
                boost_active = False
        if cfg is None:
            return PolicyEngine(self._policy_path), boost_active
        eng = PolicyEngine.__new__(PolicyEngine)
        eng.path = self._policy_path
        eng._lock = threading.RLock()
        eng._mtime = None
        eng._config = cfg
        eng._listeners = []
        return eng, boost_active

    def _resolve_owner(self, app_id: str, parent_window: str) -> str:
        """Resolve portal caller window ownership; fail closed to OWNER_AI on D-Bus errors (SEC-07/SEC-24)."""
        from gi.repository import Gio, GLib

        if self._conn is None:
            return "OWNER_AI"
        try:
            res = self._conn.call_sync(
                COMPOSITOR_BUS_NAME,
                COMPOSITOR_OBJ_PATH,
                COMPOSITOR_IFACE,
                "ResolvePortalOwner",
                GLib.Variant("(ss)", (app_id or "", parent_window or "")),
                None,
                Gio.DBusCallFlags.NO_AUTO_START,
                2000,
                None,
            )
            owner = str(res.unpack()[0])
            if owner in ("OWNER_USER", "OWNER_AI", "OWNER_SHARED"):
                return owner
        except Exception:
            pass
        return "OWNER_AI"

    def _proxy_to_upstream(
        self,
        method_name: str,
        handle: str,
        app_id: str,
        parent_window: str,
        title: str,
        options: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        from gi.repository import Gio, GLib

        if self._conn is None:
            return 2, {}

        # Wrap options back as a{sv} variants
        v_opts: dict[str, GLib.Variant] = {}
        for k, v in options.items():
            if isinstance(v, GLib.Variant):
                v_opts[k] = v
            elif isinstance(v, bool):
                v_opts[k] = GLib.Variant("b", v)
            elif isinstance(v, int):
                v_opts[k] = GLib.Variant("i", v)
            elif isinstance(v, str):
                v_opts[k] = GLib.Variant("s", v)
            elif isinstance(v, bytes):
                v_opts[k] = GLib.Variant("ay", v)

        last_err: Exception | None = None
        for backend in UPSTREAM_BACKENDS:
            try:
                res = self._conn.call_sync(
                    backend,
                    PORTAL_OBJ_PATH,
                    PORTAL_FILECHOOSER_IFACE,
                    method_name,
                    GLib.Variant("(osssa{sv})", (handle, app_id, parent_window, title, v_opts)),
                    None,
                    Gio.DBusCallFlags.NONE,
                    -1,
                    None,
                )
                response, results = res.unpack()
                return int(response), dict(results)
            except Exception as exc:
                last_err = exc
                continue
        if last_err is not None:
            return 2, {}
        return 1, {}

    def _handle_restricted_picker(
        self,
        method_name: str,
        handle: str,
        title: str,
        options: dict[str, Any],
        owner: str,
        policy: PolicyEngine,
        boost_active: bool,
    ) -> tuple[int, dict[str, Any]]:
        is_write = method_name in ("SaveFile", "SaveFiles")
        allowed_rules = effective_allowed_dirs(policy.config, write=is_write, boost_active=boost_active)
        roots = [str(r.normalized_path()) for r in allowed_rules if r.normalized_path().exists()]
        if not roots:
            return 1, {}

        mode = "save" if method_name == "SaveFile" else ("save_files" if method_name == "SaveFiles" else "open")
        multiple = bool(options.get("multiple", False))
        directory = bool(options.get("directory", False))
        current_name = str(options.get("current_name", "") or "")
        raw_cf = options.get("current_folder", b"")
        if isinstance(raw_cf, (bytes, bytearray)):
            current_folder = bytes(raw_cf).rstrip(b"\x00").decode("utf-8", errors="ignore")
        elif isinstance(raw_cf, list):
            current_folder = bytes(raw_cf).rstrip(b"\x00").decode("utf-8", errors="ignore")
        else:
            current_folder = str(raw_cf or "")

        picker_cmd = [
            sys.executable,
            "-m",
            "muta_daemon.file_chooser_portal",
            "--picker",
            "--mode", mode,
            "--title", title or "Muta File Picker",
            "--roots-json", json.dumps(roots),
        ]
        if multiple:
            picker_cmd.append("--multiple")
        if directory:
            picker_cmd.append("--directory")
        if current_name:
            picker_cmd.extend(["--current-name", current_name])
        if current_folder:
            picker_cmd.extend(["--current-folder", current_folder])

        argv = build_restricted_picker_bwrap_argv(
            policy.config,
            picker_cmd,
            write=is_write,
            boost_active=boost_active,
        )

        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        with self._active_lock:
            self._active_procs[handle] = proc
        try:
            stdout, _stderr = proc.communicate(timeout=600)
        except subprocess.TimeoutExpired:
            proc.kill()
            return 2, {}
        finally:
            with self._active_lock:
                self._active_procs.pop(handle, None)

        try:
            parsed = json.loads((stdout or "").strip() or "{}")
        except json.JSONDecodeError:
            return 1, {}
        if int(parsed.get("response", 1)) != 0:
            return 1, {}

        raw_uris = [local_path_to_uri(p) for p in parsed.get("paths", []) if p]
        allowed_uris, rejected_uris = filter_uris_for_owner(
            raw_uris,
            owner,
            policy,
            write=is_write,
            boost_active=boost_active,
        )
        self._audit.log(
            "file_chooser",
            method_name,
            "allow" if allowed_uris else "deny",
            actor="ai",
            detail={
                "owner": owner,
                "allowed": allowed_uris,
                "rejected": rejected_uris,
            },
        )
        if not allowed_uris:
            return 1, {}
        return 0, {"uris": allowed_uris}

    def _on_method_call(
        self,
        _conn: Any,
        _sender: str,
        _obj_path: str,
        _iface: str,
        method_name: str,
        params: Any,
        invocation: Any,
    ) -> None:
        if method_name not in ("OpenFile", "SaveFile", "SaveFiles"):
            invocation.return_dbus_error(
                "org.freedesktop.DBus.Error.UnknownMethod",
                f"Unknown method: {method_name}",
            )
            return

        handle, app_id, parent_window, title, raw_opts = params.unpack()
        options = dict(raw_opts)

        # Register Request.Close handler for cancellation
        req_reg_id = self._register_request_handle(str(handle))

        def _worker() -> None:
            from gi.repository import GLib

            try:
                owner = self._resolve_owner(str(app_id), str(parent_window))
                policy, boost_active = self._fetch_policy_and_boost()
                if owner == "OWNER_USER" or (
                    boost_active and policy.config.boost.sandbox_mode == "unrestricted"
                ):
                    response, results = self._proxy_to_upstream(
                        method_name,
                        str(handle),
                        str(app_id),
                        str(parent_window),
                        str(title),
                        options,
                    )
                else:
                    response, results = self._handle_restricted_picker(
                        method_name,
                        str(handle),
                        str(title),
                        options,
                        owner,
                        policy,
                        boost_active,
                    )

                v_results: dict[str, GLib.Variant] = {}
                for k, v in results.items():
                    if isinstance(v, GLib.Variant):
                        v_results[k] = v
                    elif isinstance(v, list):
                        v_results[k] = GLib.Variant("as", [str(x) for x in v])
                    elif isinstance(v, bool):
                        v_results[k] = GLib.Variant("b", v)
                    elif isinstance(v, str):
                        v_results[k] = GLib.Variant("s", v)
                invocation.return_value(GLib.Variant("(ua{sv})", (int(response), v_results)))
            except Exception as exc:
                invocation.return_dbus_error("org.freedesktop.portal.Error.Failed", str(exc))
            finally:
                if req_reg_id and self._conn is not None:
                    try:
                        self._conn.unregister_object(req_reg_id)
                    except Exception:
                        pass

        threading.Thread(target=_worker, daemon=True).start()

    def _register_request_handle(self, handle: str) -> int:
        from gi.repository import Gio

        if self._conn is None or not handle.startswith("/"):
            return 0
        try:
            node = Gio.DBusNodeInfo.new_for_xml(REQUEST_INTROSPECTION_XML)

            def _on_req(
                _c: Any, _s: str, _p: str, _i: str, m: str, _params: Any, inv: Any
            ) -> None:
                if m == "Close":
                    with self._active_lock:
                        proc = self._active_procs.get(handle)
                    if proc is not None and proc.poll() is None:
                        proc.terminate()
                    inv.return_value(None)

            return int(
                self._conn.register_object(handle, node.interfaces[0], _on_req, None, None)
            )
        except Exception:
            return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Muta xdg-desktop-portal FileChooser backend")
    parser.add_argument("--picker", action="store_true", help="Run sandboxed GTK4 restricted picker UI")
    parser.add_argument("--mode", choices=("open", "save", "save_files"), default="open")
    parser.add_argument("--title", default="Muta File Picker")
    parser.add_argument("--roots-json", default="[]")
    parser.add_argument("--multiple", action="store_true")
    parser.add_argument("--directory", action="store_true")
    parser.add_argument("--current-name", default="")
    parser.add_argument("--current-folder", default="")
    parser.add_argument("--policy", default="", help="Path to policy.toml")
    ns = parser.parse_args(argv)

    if ns.picker:
        roots = json.loads(ns.roots_json)
        return _run_restricted_picker_ui(
            roots,
            mode=ns.mode,
            title=ns.title,
            multiple=ns.multiple,
            directory=ns.directory,
            current_name=ns.current_name,
            current_folder=ns.current_folder,
        )

    from gi.repository import GLib

    service = MutaFileChooserPortalService(policy_path=ns.policy or None)
    service.start()
    loop = GLib.MainLoop()
    try:
        loop.run()
    except KeyboardInterrupt:
        pass
    finally:
        service.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
