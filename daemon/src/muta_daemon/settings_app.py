"""Native GTK4 + libadwaita settings window (`muta-settings`) for Muta AI Desktop.

Runs as a single-instance standalone Wayland application (`org.muta.AiDesktop.Settings`),
communicating with `muta-daemon` over Session D-Bus and synced in real time via `PolicyChanged`.
"""

from __future__ import annotations

import copy
import json
import sys
import threading
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from .i18n import ResolvedLang, resolve_lang, tr  # noqa: E402

DAEMON_BUS = "org.muta.AiDesktop.Daemon"
DAEMON_PATH = "/org/muta/AiDesktop/Daemon"
DAEMON_IFACE = "org.muta.AiDesktop.Daemon"
APP_ID = "org.muta.AiDesktop.Settings"

_CATEGORIES: tuple[tuple[str, str, str], ...] = (
    ("general", "nav.general", "preferences-system-symbolic"),
    ("platform", "nav.platform", "applications-science-symbolic"),
    ("policy", "nav.policy", "security-high-symbolic"),
    ("handover", "nav.handover", "folder-visiting-symbolic"),
    ("apps", "nav.apps", "application-x-executable-symbolic"),
)


class _DaemonRpc:
    """Thin Session D-Bus client for muta-settings."""

    def __init__(self) -> None:
        self._conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self._sub_id: int = 0

    def subscribe_policy_changed(self, callback: Any) -> None:
        self._sub_id = self._conn.signal_subscribe(
            DAEMON_BUS,
            DAEMON_IFACE,
            "PolicyChanged",
            DAEMON_PATH,
            None,
            Gio.DBusSignalFlags.NONE,
            lambda _c, _s, _p, _i, _sig, params: callback(json.loads(params.unpack()[0])),
        )

    def close(self) -> None:
        if self._sub_id:
            self._conn.signal_unsubscribe(self._sub_id)
            self._sub_id = 0

    def call(self, method: str, params: GLib.Variant | None = None, timeout_ms: int = 15000) -> tuple[Any, ...]:
        res = self._conn.call_sync(
            DAEMON_BUS,
            DAEMON_PATH,
            DAEMON_IFACE,
            method,
            params,
            None,
            Gio.DBusCallFlags.NONE,
            timeout_ms,
            None,
        )
        return res.unpack() if res is not None else ()

    def get_policy(self) -> dict[str, Any]:
        (raw,) = self.call("GetPolicy")
        return json.loads(raw)

    def update_policy(self, policy: dict[str, Any]) -> bool:
        (ok,) = self.call("UpdatePolicy", GLib.Variant("(s)", (json.dumps(policy, ensure_ascii=False),)))
        return bool(ok)

    def set_profile(self, profile: str) -> bool:
        (ok,) = self.call("SetPolicyProfile", GLib.Variant("(s)", (profile,)))
        return bool(ok)

    def list_agent_models(self, refresh: bool = False) -> dict[str, Any]:
        (raw,) = self.call("ListAgentModels", GLib.Variant("(b)", (refresh,)), timeout_ms=20000)
        return json.loads(raw)

    def set_agent_driver(self, name: str) -> bool:
        (ok,) = self.call("SetAgentDriver", GLib.Variant("(s)", (name,)))
        return bool(ok)

    def set_agent_model(self, model_id: str) -> bool:
        (ok,) = self.call("SetAgentModel", GLib.Variant("(s)", (model_id,)))
        return bool(ok)

    def get_gemini_key_status(self) -> bool:
        (ok,) = self.call("GetGeminiApiKeyStatus")
        return bool(ok)

    def set_gemini_key(self, key: str) -> bool:
        (ok,) = self.call("SetGeminiApiKey", GLib.Variant("(s)", (key,)))
        return bool(ok)


class MutaSettingsWindow(Adw.ApplicationWindow):
    """5-category Adwaita Settings window with progressive disclosure and live ja/en i18n."""

    def __init__(self, app: Adw.Application, initial_page: str = "general") -> None:
        super().__init__(application=app, default_width=880, default_height=660)
        self.set_size_request(620, 480)

        self._rpc = _DaemonRpc()
        self._policy: dict[str, Any] = {}
        self._models_info: dict[str, Any] = {"driver": "agy", "current_model": "", "models": [], "drivers": []}
        self._gemini_key_configured = False
        self._daemon_online = True
        self._active_page = initial_page if any(c[0] == initial_page for c in _CATEGORIES) else "general"
        self._lang: ResolvedLang = "en"
        self._suppress_external_until = 0
        self._rebuilding = False

        self._toast_overlay = Adw.ToastOverlay()
        self.set_content(self._toast_overlay)

        self._load_initial_state()
        self._rpc.subscribe_policy_changed(self._on_external_policy_changed)
        self._rebuild_ui()
        self.connect("close-request", self._on_close)

    def _on_close(self, _win: Any) -> bool:
        self._rpc.close()
        return False

    def _t(self, key: str) -> str:
        return tr(self._lang, key)

    def _show_toast(self, message: str) -> None:
        self._toast_overlay.add_toast(Adw.Toast(title=message, timeout=2))

    def _load_initial_state(self) -> None:
        try:
            self._policy = self._rpc.get_policy()
            self._daemon_online = True
        except Exception:
            self._daemon_online = False
            from .policy import PolicyConfig

            self._policy = PolicyConfig.for_profile("balanced").to_dict()

        self._lang = resolve_lang(self._policy.get("ui", {}).get("language", "auto"))

        if self._daemon_online:
            try:
                self._models_info = self._rpc.list_agent_models(refresh=False)
            except Exception:
                pass
            try:
                self._gemini_key_configured = self._rpc.get_gemini_key_status()
            except Exception:
                self._gemini_key_configured = False

    def select_page(self, page_id: str) -> None:
        if any(c[0] == page_id for c in _CATEGORIES):
            self._active_page = page_id
            if hasattr(self, "_stack"):
                self._stack.set_visible_child_name(page_id)
                self._sync_nav_selection()

    def _on_external_policy_changed(self, new_policy: dict[str, Any]) -> None:
        if self._suppress_external_until > 0:
            self._suppress_external_until -= 1
            return
        self._policy = new_policy
        new_lang = resolve_lang(new_policy.get("ui", {}).get("language", "auto"))
        self._lang = new_lang
        GLib.idle_add(self._rebuild_ui)

    def _save_policy(self, *, rebuild: bool = False, toast: bool = False) -> None:
        if not self._daemon_online or self._rebuilding:
            return
        try:
            self._suppress_external_until += 1
            self._rpc.update_policy(self._policy)
            if toast:
                self._show_toast(self._t("status.saved"))
            if rebuild:
                self._rebuild_ui()
        except Exception as exc:
            self._suppress_external_until = max(0, self._suppress_external_until - 1)
            self._show_toast(str(exc))

    def _rebuild_ui(self) -> bool:
        self._rebuilding = True
        try:
            self.set_title(self._t("app.title"))

            split = Adw.NavigationSplitView()
            split.set_min_sidebar_width(210)
            split.set_max_sidebar_width(260)

            # Left navigation sidebar
            nav_toolbar = Adw.ToolbarView()
            nav_header = Adw.HeaderBar()
            nav_header.set_show_end_title_buttons(False)
            nav_toolbar.add_top_bar(nav_header)

            self._nav_list = Gtk.ListBox()
            self._nav_list.add_css_class("navigation-sidebar")
            self._nav_rows: dict[str, Gtk.ListBoxRow] = {}
            for page_id, label_key, icon_name in _CATEGORIES:
                row = Gtk.ListBoxRow()
                box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
                box.set_margin_top(8)
                box.set_margin_bottom(8)
                box.set_margin_start(8)
                box.set_margin_end(8)
                box.append(Gtk.Image.new_from_icon_name(icon_name))
                lbl = Gtk.Label(label=self._t(label_key), xalign=0.0)
                box.append(lbl)
                row.set_child(box)
                row._page_id = page_id  # type: ignore[attr-defined]
                self._nav_list.append(row)
                self._nav_rows[page_id] = row

            self._nav_list.connect("row-selected", self._on_nav_row_selected)
            nav_scroll = Gtk.ScrolledWindow(child=self._nav_list)
            nav_toolbar.set_content(nav_scroll)
            sidebar_page = Adw.NavigationPage(title=self._t("app.title"), child=nav_toolbar)
            split.set_sidebar(sidebar_page)

            # Right content area
            content_toolbar = Adw.ToolbarView()
            content_header = Adw.HeaderBar()
            self._content_title = Adw.WindowTitle(title=self._t(self._page_label_key(self._active_page)))
            content_header.set_title_widget(self._content_title)
            content_toolbar.add_top_bar(content_header)

            if not self._daemon_online:
                banner = Adw.Banner(title=self._t("status.daemon_offline"), revealed=True)
                content_toolbar.add_top_bar(banner)

            self._stack = Gtk.Stack()
            self._stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
            self._stack.set_transition_duration(120)

            self._stack.add_named(self._build_general_page(), "general")
            self._stack.add_named(self._build_platform_page(), "platform")
            self._stack.add_named(self._build_policy_page(), "policy")
            self._stack.add_named(self._build_handover_page(), "handover")
            self._stack.add_named(self._build_apps_page(), "apps")

            self._stack.set_visible_child_name(self._active_page)
            content_toolbar.set_content(self._stack)
            content_page = Adw.NavigationPage(title=self._t("app.title"), child=content_toolbar)
            split.set_content(content_page)

            self._toast_overlay.set_child(split)
            self._sync_nav_selection()
        finally:
            self._rebuilding = False
        return False

    def _page_label_key(self, page_id: str) -> str:
        for pid, key, _ in _CATEGORIES:
            if pid == page_id:
                return key
        return "nav.general"

    def _sync_nav_selection(self) -> None:
        row = self._nav_rows.get(self._active_page)
        if row is not None and self._nav_list.get_selected_row() is not row:
            self._nav_list.select_row(row)
        if hasattr(self, "_content_title"):
            self._content_title.set_title(self._t(self._page_label_key(self._active_page)))

    def _on_nav_row_selected(self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        if row is None or self._rebuilding:
            return
        pid = getattr(row, "_page_id", "general")
        self._active_page = pid
        self._stack.set_visible_child_name(pid)
        self._content_title.set_title(self._t(self._page_label_key(pid)))

    # ------------------------------------------------------------------
    # Helpers for ComboRow / SwitchRow / SpinRow
    # ------------------------------------------------------------------
    def _make_combo_row(
        self,
        title: str,
        options: list[tuple[str, str]],
        current_value: str,
        on_change: Any,
        *,
        subtitle: str = "",
    ) -> Adw.ComboRow:
        row = Adw.ComboRow(title=title)
        if subtitle:
            row.set_subtitle(subtitle)
        model = Gtk.StringList.new([lbl for _, lbl in options])
        row.set_model(model)
        vals = [v for v, _ in options]
        try:
            row.set_selected(vals.index(current_value))
        except ValueError:
            row.set_selected(0)

        def _changed(r: Adw.ComboRow, _pspec: Any) -> None:
            if self._rebuilding:
                return
            idx = r.get_selected()
            if 0 <= idx < len(vals):
                on_change(vals[idx])

        row.connect("notify::selected", _changed)
        return row

    def _make_switch_row(
        self,
        title: str,
        active: bool,
        on_change: Any,
        *,
        subtitle: str = "",
    ) -> Adw.SwitchRow:
        row = Adw.SwitchRow(title=title, active=active)
        if subtitle:
            row.set_subtitle(subtitle)

        def _toggled(r: Adw.SwitchRow, _pspec: Any) -> None:
            if self._rebuilding:
                return
            on_change(bool(r.get_active()))

        row.connect("notify::active", _toggled)
        return row

    def _make_spin_row(
        self,
        title: str,
        value: int,
        lower: int,
        upper: int,
        step: int,
        on_change: Any,
        *,
        subtitle: str = "",
    ) -> Adw.SpinRow:
        adj = Gtk.Adjustment(value=value, lower=lower, upper=upper, step_increment=step, page_increment=step * 5)
        row = Adw.SpinRow(title=title, adjustment=adj, climb_rate=1.0, digits=0)
        if subtitle:
            row.set_subtitle(subtitle)

        def _changed(r: Adw.SpinRow, _pspec: Any) -> None:
            if self._rebuilding:
                return
            on_change(int(r.get_value()))

        row.connect("notify::value", _changed)
        return row

    def _decision_options(self) -> list[tuple[str, str]]:
        return [
            ("allow", self._t("dec.allow")),
            ("ask", self._t("dec.ask")),
            ("deny", self._t("dec.deny")),
        ]

    # ------------------------------------------------------------------
    # Page 1: General (Language, Font Size, Sidebar Width & Mode)
    # ------------------------------------------------------------------
    def _build_general_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage()
        ui = self._policy.setdefault("ui", {})

        grp_lang = Adw.PreferencesGroup(title=self._t("gen.group.lang"))

        def _set_lang(val: str) -> None:
            self._policy.setdefault("ui", {})["language"] = val
            self._lang = resolve_lang(val)
            self._save_policy(rebuild=True)

        grp_lang.add(
            self._make_combo_row(
                self._t("gen.lang.title"),
                [
                    ("auto", self._t("gen.lang.auto")),
                    ("ja", self._t("gen.lang.ja")),
                    ("en", self._t("gen.lang.en")),
                ],
                str(ui.get("language", "auto")),
                _set_lang,
                subtitle=self._t("gen.lang.sub"),
            )
        )

        def _set_font(val: int) -> None:
            self._policy.setdefault("ui", {})["font_size"] = val
            self._save_policy()

        grp_lang.add(
            self._make_spin_row(
                self._t("gen.font_size.title"),
                int(ui.get("font_size", 12)),
                10,
                20,
                1,
                _set_font,
                subtitle=self._t("gen.font_size.sub"),
            )
        )
        page.add(grp_lang)

        grp_sb = Adw.PreferencesGroup(title=self._t("gen.group.sidebar"))

        def _set_sb_mode(val: str) -> None:
            self._policy.setdefault("ui", {})["sidebar_mode"] = val
            self._save_policy()

        grp_sb.add(
            self._make_combo_row(
                self._t("gen.sidebar_mode.title"),
                [
                    ("overlay", self._t("gen.sidebar_mode.overlay")),
                    ("push", self._t("gen.sidebar_mode.push")),
                ],
                str(ui.get("sidebar_mode", "overlay")),
                _set_sb_mode,
                subtitle=self._t("gen.sidebar_mode.sub"),
            )
        )

        def _set_sb_width(val: int) -> None:
            self._policy.setdefault("ui", {})["sidebar_width"] = val
            self._save_policy()

        grp_sb.add(
            self._make_spin_row(
                self._t("gen.sidebar_width.title"),
                int(ui.get("sidebar_width", 380)),
                280,
                720,
                10,
                _set_sb_width,
                subtitle=self._t("gen.sidebar_width.sub"),
            )
        )

        def _set_pin(val: bool) -> None:
            self._policy.setdefault("ui", {})["overlay_pinned"] = val
            self._save_policy()

        grp_sb.add(
            self._make_switch_row(
                self._t("gen.overlay_pinned.title"),
                bool(ui.get("overlay_pinned", False)),
                _set_pin,
                subtitle=self._t("gen.overlay_pinned.sub"),
            )
        )
        page.add(grp_sb)
        return page

    # ------------------------------------------------------------------
    # Page 2: AI Platform & Models (moved out of Sidebar Chat picker)
    # ------------------------------------------------------------------
    def _build_platform_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage()
        active_driver = str(self._models_info.get("driver") or self._policy.get("agent", {}).get("driver") or "agy")
        drivers = self._models_info.get("drivers") or [
            {"name": "agy", "label": "Antigravity (agy)", "available": True, "hint": ""},
            {"name": "codex", "label": "Codex CLI", "available": False, "hint": ""},
            {"name": "claude", "label": "Claude Code", "available": False, "hint": ""},
            {"name": "gemini-api", "label": "Gemini API", "available": False, "hint": ""},
            {"name": "mock", "label": "Mock (Offline)", "available": True, "hint": ""},
        ]

        grp_drv = Adw.PreferencesGroup(
            title=self._t("plat.group.active"),
            description=self._t("plat.group.active.desc"),
        )
        first_radio: Gtk.CheckButton | None = None
        for drv in drivers:
            dname = str(drv["name"])
            dlabel = str(drv.get("label") or dname)
            avail = bool(drv.get("available"))
            hint = str(drv.get("hint") or "")
            row = Adw.ActionRow(title=dlabel)
            if not avail and hint:
                row.set_subtitle(hint)

            radio = Gtk.CheckButton()
            if first_radio is None:
                first_radio = radio
            else:
                radio.set_group(first_radio)
            radio.set_active(dname == active_driver)

            def _on_select(btn: Gtk.CheckButton, name: str = dname) -> None:
                if self._rebuilding or not btn.get_active() or not self._daemon_online:
                    return
                try:
                    self._suppress_external_until += 1
                    self._rpc.set_agent_driver(name)
                    self._models_info = self._rpc.list_agent_models(refresh=False)
                    self._policy.setdefault("agent", {})["driver"] = name
                    self._policy["agent"]["model"] = self._models_info.get("current_model", "")
                    self._rebuild_ui()
                except Exception as exc:
                    self._show_toast(str(exc))

            radio.connect("toggled", _on_select)
            row.add_prefix(radio)
            row.set_activatable_widget(radio)

            badge = Gtk.Label(label=self._t("plat.ready") if avail else self._t("plat.unavailable"))
            badge.add_css_class("caption")
            badge.add_css_class("success" if avail else "dim-label")
            row.add_suffix(badge)
            grp_drv.add(row)
        page.add(grp_drv)

        # Default model for the selected platform
        grp_model = Adw.PreferencesGroup(title=self._t("plat.group.model"))
        models = self._models_info.get("models") or [{"id": "", "label": "Auto (Default)"}]
        cur_model = str(self._models_info.get("current_model") or "")
        model_opts = [(str(m["id"]), str(m["label"])) for m in models]

        def _set_model(mid: str) -> None:
            if not self._daemon_online:
                return
            try:
                self._suppress_external_until += 1
                self._rpc.set_agent_model(mid)
                self._models_info["current_model"] = mid
                self._policy.setdefault("agent", {})["model"] = mid
            except Exception as exc:
                self._show_toast(str(exc))

        model_row = self._make_combo_row(self._t("plat.model.title"), model_opts, cur_model, _set_model)
        refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text=self._t("plat.model.refresh"))
        refresh_btn.set_valign(Gtk.Align.CENTER)
        refresh_btn.add_css_class("flat")

        def _refresh_models(_btn: Gtk.Button) -> None:
            if not self._daemon_online:
                return
            refresh_btn.set_sensitive(False)

            def _worker() -> None:
                try:
                    info = self._rpc.list_agent_models(refresh=True)
                    GLib.idle_add(self._apply_refreshed_models, info)
                except Exception:
                    GLib.idle_add(refresh_btn.set_sensitive, True)

            threading.Thread(target=_worker, daemon=True).start()

        refresh_btn.connect("clicked", _refresh_models)
        model_row.add_suffix(refresh_btn)
        grp_model.add(model_row)
        page.add(grp_model)

        # Progressive Disclosure: Advanced (Gemini API Key & Timeout)
        grp_adv = Adw.PreferencesGroup()
        exp = Adw.ExpanderRow(title=self._t("plat.adv.title"), subtitle=self._t("plat.adv.sub"))

        key_row = Adw.PasswordEntryRow(title=self._t("plat.gemini_key.title"))
        key_status = Gtk.Label(
            label=self._t("plat.gemini_key.saved") if self._gemini_key_configured else self._t("plat.gemini_key.unset")
        )
        key_status.add_css_class("caption")
        key_status.add_css_class("success" if self._gemini_key_configured else "dim-label")

        save_key_btn = Gtk.Button(label=self._t("plat.gemini_key.save"))
        save_key_btn.set_valign(Gtk.Align.CENTER)
        save_key_btn.add_css_class("suggested-action")

        def _save_key(_b: Gtk.Button) -> None:
            val = key_row.get_text().strip()
            if not val or not self._daemon_online:
                return
            try:
                self._rpc.set_gemini_key(val)
                key_row.set_text("")
                self._gemini_key_configured = True
                self._models_info = self._rpc.list_agent_models(refresh=False)
                self._show_toast(self._t("status.saved"))
                self._rebuild_ui()
            except Exception as exc:
                self._show_toast(str(exc))

        save_key_btn.connect("clicked", _save_key)
        key_row.add_suffix(save_key_btn)
        if self._gemini_key_configured:
            clear_btn = Gtk.Button(label=self._t("plat.gemini_key.clear"))
            clear_btn.set_valign(Gtk.Align.CENTER)
            clear_btn.add_css_class("destructive-action")

            def _clear_key(_b: Gtk.Button) -> None:
                if not self._daemon_online:
                    return
                self._rpc.set_gemini_key("")
                self._gemini_key_configured = False
                self._models_info = self._rpc.list_agent_models(refresh=False)
                self._rebuild_ui()

            clear_btn.connect("clicked", _clear_key)
            key_row.add_suffix(clear_btn)

        status_row = Adw.ActionRow(title=self._t("plat.gemini_key.title"))
        status_row.add_suffix(key_status)
        exp.add_row(status_row)
        exp.add_row(key_row)

        def _set_timeout(val: int) -> None:
            self._policy.setdefault("agent", {})["timeout_sec"] = val
            self._save_policy()

        exp.add_row(
            self._make_spin_row(
                self._t("plat.timeout.title"),
                int(self._policy.get("agent", {}).get("timeout_sec", 0)),
                0,
                7200,
                30,
                _set_timeout,
                subtitle=self._t("plat.timeout.sub"),
            )
        )
        grp_adv.add(exp)
        page.add(grp_adv)
        return page

    def _apply_refreshed_models(self, info: dict[str, Any]) -> bool:
        self._models_info = info
        self._rebuild_ui()
        return False

    # ------------------------------------------------------------------
    # Page 3: Permissions & Policy (with native folder chooser & progressive disclosure)
    # ------------------------------------------------------------------
    def _build_policy_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage()
        windows = self._policy.setdefault("windows", {})
        console = self._policy.setdefault("console", {})
        gui = self._policy.setdefault("gui", {})

        grp_core = Adw.PreferencesGroup(title=self._t("pol.group.preset"))

        def _set_profile(val: str) -> None:
            if not self._daemon_online:
                return
            try:
                self._suppress_external_until += 1
                self._rpc.set_profile(val)
                self._policy = self._rpc.get_policy()
                self._rebuild_ui()
                self._show_toast(self._t("status.saved"))
            except Exception as exc:
                self._show_toast(str(exc))

        grp_core.add(
            self._make_combo_row(
                self._t("pol.profile.title"),
                [
                    ("strict", self._t("pol.profile.strict")),
                    ("balanced", self._t("pol.profile.balanced")),
                    ("autonomous", self._t("pol.profile.autonomous")),
                ],
                str(self._policy.get("profile", "balanced")),
                _set_profile,
                subtitle=self._t("pol.profile.sub"),
            )
        )

        def _set_scope(val: str) -> None:
            windows["ai_read_scope"] = val
            self._save_policy()

        grp_core.add(
            self._make_combo_row(
                self._t("pol.read_scope.title"),
                [
                    ("flagged_only", self._t("pol.read_scope.flagged")),
                    ("all_windows", self._t("pol.read_scope.all")),
                ],
                str(windows.get("ai_read_scope", "flagged_only")),
                _set_scope,
                subtitle=self._t("pol.read_scope.sub"),
            )
        )
        page.add(grp_core)

        # Allowed Console Directories with native Gtk.FileDialog
        grp_dirs = Adw.PreferencesGroup(
            title=self._t("pol.group.dirs"),
            description=self._t("pol.group.dirs.desc"),
        )
        add_dir_btn = Gtk.Button(label=self._t("pol.dirs.add"))
        add_dir_btn.set_valign(Gtk.Align.CENTER)
        add_dir_btn.add_css_class("suggested-action")
        add_dir_btn.connect("clicked", self._on_add_directory_clicked)
        grp_dirs.set_header_suffix(add_dir_btn)

        dirs = self._policy.setdefault("directories", [])
        if not dirs:
            grp_dirs.add(Adw.ActionRow(title=self._t("pol.dirs.empty")))
        else:
            mode_opts = [("rw", self._t("dir.rw")), ("ro", self._t("dir.ro")), ("deny", self._t("dir.deny"))]
            mode_vals = [v for v, _ in mode_opts]
            for idx, d in enumerate(dirs):
                row = Adw.ActionRow(title=str(d.get("path", "")))
                dd = Gtk.DropDown.new_from_strings([lbl for _, lbl in mode_opts])
                dd.set_valign(Gtk.Align.CENTER)
                cur_m = str(d.get("mode", "ro"))
                dd.set_selected(mode_vals.index(cur_m) if cur_m in mode_vals else 1)

                def _mode_changed(dropdown: Gtk.DropDown, _pspec: Any, i: int = idx) -> None:
                    if self._rebuilding:
                        return
                    sel = dropdown.get_selected()
                    if 0 <= sel < len(mode_vals):
                        self._policy["directories"][i]["mode"] = mode_vals[sel]
                        self._save_policy()

                dd.connect("notify::selected", _mode_changed)
                row.add_suffix(dd)

                rm_btn = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text=self._t("btn.remove"))
                rm_btn.set_valign(Gtk.Align.CENTER)
                rm_btn.add_css_class("flat")

                def _remove(_b: Gtk.Button, i: int = idx) -> None:
                    self._policy["directories"].pop(i)
                    self._save_policy(rebuild=True)

                rm_btn.connect("clicked", _remove)
                row.add_suffix(rm_btn)
                grp_dirs.add(row)
        page.add(grp_dirs)

        # Network & Clipboard
        grp_io = Adw.PreferencesGroup(title=self._t("pol.group.io"))
        grp_io.add(
            self._make_combo_row(
                self._t("pol.net.title"),
                self._decision_options(),
                str(console.get("network", "allow")),
                lambda v: (console.__setitem__("network", v), self._save_policy()),
            )
        )
        grp_io.add(
            self._make_combo_row(
                self._t("pol.clip_r.title"),
                self._decision_options(),
                str(gui.get("clipboard_read", "allow")),
                lambda v: (gui.__setitem__("clipboard_read", v), self._save_policy()),
            )
        )
        grp_io.add(
            self._make_combo_row(
                self._t("pol.clip_w.title"),
                self._decision_options(),
                str(gui.get("clipboard_write", "allow")),
                lambda v: (gui.__setitem__("clipboard_write", v), self._save_policy()),
            )
        )
        page.add(grp_io)

        # Progressive Disclosure: Advanced Rules (Commands & GUI Input)
        grp_adv = Adw.PreferencesGroup()
        exp = Adw.ExpanderRow(title=self._t("pol.adv.title"), subtitle=self._t("pol.adv.sub"))
        exp.add_row(
            self._make_combo_row(
                self._t("pol.cmd_default.title"),
                self._decision_options(),
                str(console.get("default_command", "allow")),
                lambda v: (console.__setitem__("default_command", v), self._save_policy()),
            )
        )
        exp.add_row(
            self._make_spin_row(
                self._t("pol.cmd_timeout.title"),
                int(console.get("default_timeout_ms", 30000)),
                1000,
                600000,
                5000,
                lambda v: (console.__setitem__("default_timeout_ms", v), self._save_policy()),
            )
        )
        exp.add_row(
            self._make_combo_row(
                self._t("pol.gui_default.title"),
                self._decision_options(),
                str(gui.get("default_input", "allow")),
                lambda v: (gui.__setitem__("default_input", v), self._save_policy()),
            )
        )
        exp.add_row(
            self._make_combo_row(
                self._t("pol.shortcut_dec.title"),
                self._decision_options(),
                str(gui.get("sensitive_shortcut_decision", "ask")),
                lambda v: (gui.__setitem__("sensitive_shortcut_decision", v), self._save_policy()),
            )
        )

        # Command rules editor inside Advanced expander
        cmd_rules = console.setdefault("command_rules", [])
        for idx, rule in enumerate(cmd_rules):
            rrow = Adw.ActionRow(
                title=str(rule.get("pattern", "")),
                subtitle=f"[{rule.get('decision', 'ask')}] {rule.get('reason', '')}".strip(),
            )
            rm_btn = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text=self._t("btn.remove"))
            rm_btn.set_valign(Gtk.Align.CENTER)
            rm_btn.add_css_class("flat")

            def _rm_cmd(_b: Gtk.Button, i: int = idx) -> None:
                cmd_rules.pop(i)
                self._save_policy(rebuild=True)

            rm_btn.connect("clicked", _rm_cmd)
            rrow.add_suffix(rm_btn)
            exp.add_row(rrow)

        add_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        add_box.set_margin_top(6)
        add_box.set_margin_bottom(6)
        add_box.set_margin_start(12)
        add_box.set_margin_end(12)
        pat_entry = Gtk.Entry(placeholder_text=self._t("pol.cmd_rules.pattern"), hexpand=True)
        dec_vals = ["ask", "deny", "allow"]
        dec_dd = Gtk.DropDown.new_from_strings([self._t(f"dec.{d}") for d in dec_vals])
        dec_dd.set_valign(Gtk.Align.CENTER)
        add_cmd_btn = Gtk.Button(label=self._t("btn.add"))
        add_cmd_btn.set_valign(Gtk.Align.CENTER)

        def _add_cmd(_b: Gtk.Button) -> None:
            pat = pat_entry.get_text().strip()
            if not pat:
                return
            dec = dec_vals[dec_dd.get_selected()]
            cmd_rules.append({"pattern": pat, "decision": dec, "reason": ""})
            self._save_policy(rebuild=True)

        add_cmd_btn.connect("clicked", _add_cmd)
        add_box.append(pat_entry)
        add_box.append(dec_dd)
        add_box.append(add_cmd_btn)
        add_wrap = Adw.ActionRow()
        add_wrap.set_child(add_box)
        exp.add_row(add_wrap)

        grp_adv.add(exp)
        page.add(grp_adv)
        return page

    def _on_add_directory_clicked(self, _btn: Gtk.Button) -> None:
        dialog = Gtk.FileDialog()
        dialog.select_folder(self, None, self._on_folder_selected)

    def _on_folder_selected(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
        try:
            folder = dialog.select_folder_finish(result)
            if folder is None:
                return
            path = folder.get_path()
            if not path:
                return
            dirs = self._policy.setdefault("directories", [])
            if not any(d.get("path") == path for d in dirs):
                dirs.append({"path": path, "mode": "rw"})
                self._save_policy(rebuild=True, toast=True)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Page 4: Handover & Sandbox
    # ------------------------------------------------------------------
    def _build_handover_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage()
        w = self._policy.setdefault("windows", {})

        grp = Adw.PreferencesGroup(
            title=self._t("ho.group.modes"),
            description=self._t("ho.group.modes.desc"),
        )
        ho_opts = [
            ("ask", self._t("ho.mode.ask")),
            ("sandbox_clone", self._t("ho.mode.sandbox")),
            ("direct", self._t("ho.mode.direct")),
        ]
        grp.add(
            self._make_combo_row(
                self._t("ho.nautilus.title"),
                ho_opts,
                str(w.get("nautilus_handover_mode", "ask")),
                lambda v: (w.__setitem__("nautilus_handover_mode", v), self._save_policy()),
            )
        )
        grp.add(
            self._make_combo_row(
                self._t("ho.terminal.title"),
                ho_opts,
                str(w.get("terminal_handover_mode", "ask")),
                lambda v: (w.__setitem__("terminal_handover_mode", v), self._save_policy()),
            )
        )
        grp.add(
            self._make_combo_row(
                self._t("ho.dir_mode.title"),
                [("rw", self._t("ho.dir_mode.rw")), ("ro", self._t("ho.dir_mode.ro"))],
                str(w.get("sandbox_default_dir_mode", "rw")),
                lambda v: (w.__setitem__("sandbox_default_dir_mode", v), self._save_policy()),
            )
        )
        grp.add(
            self._make_switch_row(
                self._t("ho.shared.title"),
                bool(w.get("apply_handover_to_shared", True)),
                lambda v: (w.__setitem__("apply_handover_to_shared", v), self._save_policy()),
            )
        )
        grp.add(
            self._make_switch_row(
                self._t("ho.warn_confirm.title"),
                bool(w.get("warn_high_privilege_confirm", True)),
                lambda v: (w.__setitem__("warn_high_privilege_confirm", v), self._save_policy()),
            )
        )
        grp.add(
            self._make_switch_row(
                self._t("ho.warn_badge.title"),
                bool(w.get("warn_high_privilege_badge", True)),
                lambda v: (w.__setitem__("warn_high_privilege_badge", v), self._save_policy()),
            )
        )
        grp.add(
            self._make_combo_row(
                self._t("ho.inherit.title"),
                [
                    ("sandboxed_only", self._t("ho.inherit.sandboxed")),
                    ("all_ai_spawned", self._t("ho.inherit.all")),
                    ("off", self._t("ho.inherit.off")),
                ],
                str(w.get("inherit_ai_spawned_windows", "sandboxed_only")),
                lambda v: (w.__setitem__("inherit_ai_spawned_windows", v), self._save_policy()),
            )
        )
        page.add(grp)

        # Progressive Disclosure: Sensitive $HOME Directory Masking
        grp_mask = Adw.PreferencesGroup()
        exp = Adw.ExpanderRow(title=self._t("ho.adv.mask.title"), subtitle=self._t("ho.adv.mask.sub"))
        exp.add_row(
            self._make_switch_row(
                self._t("ho.mask.enable"),
                bool(w.get("mask_sensitive_home_dirs", True)),
                lambda v: (w.__setitem__("mask_sensitive_home_dirs", v), self._save_policy()),
            )
        )
        self._populate_string_list_expander(
            exp,
            w.setdefault("sensitive_home_dirs", []),
            self._t("ho.mask.add_hint"),
        )
        grp_mask.add(exp)
        page.add(grp_mask)
        return page

    # ------------------------------------------------------------------
    # Page 5: Apps & Security (all per-app rules under progressive disclosure)
    # ------------------------------------------------------------------
    def _build_apps_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage()
        w = self._policy.setdefault("windows", {})
        gui = self._policy.setdefault("gui", {})

        grp_sh = Adw.PreferencesGroup(title=self._t("apps.group.shared"))
        grp_sh.add(
            self._make_spin_row(
                self._t("apps.auto_resume.title"),
                int(w.get("shared_auto_resume_sec", 0)),
                0,
                600,
                5,
                lambda v: (w.__setitem__("shared_auto_resume_sec", v), self._save_policy()),
                subtitle=self._t("apps.auto_resume.sub"),
            )
        )
        page.add(grp_sh)

        grp_rules = Adw.PreferencesGroup(description=self._t("apps.protected_note"))

        exp_read = Adw.ExpanderRow(title=self._t("apps.read_rules.title"), subtitle=self._t("apps.read_rules.sub"))
        self._populate_app_rule_expander(exp_read, w.setdefault("app_read_rules", []))
        grp_rules.add(exp_read)

        exp_inp = Adw.ExpanderRow(title=self._t("apps.input_rules.title"), subtitle=self._t("apps.input_rules.sub"))
        self._populate_app_rule_expander(exp_inp, gui.setdefault("app_input_rules", []))
        grp_rules.add(exp_inp)

        exp_hp = Adw.ExpanderRow(title=self._t("apps.hp.title"), subtitle=self._t("apps.hp.sub"))
        self._populate_string_list_expander(exp_hp, w.setdefault("high_privilege_apps", []), self._t("apps.pattern_hint"))
        grp_rules.add(exp_hp)

        exp_pass = Adw.ExpanderRow(title=self._t("apps.pass.title"), subtitle=self._t("apps.pass.sub"))
        self._populate_string_list_expander(
            exp_pass, w.setdefault("shared_passthrough_apps", []), self._t("apps.pattern_hint")
        )
        grp_rules.add(exp_pass)

        page.add(grp_rules)
        return page

    def _populate_string_list_expander(self, exp: Adw.ExpanderRow, items: list[str], placeholder: str) -> None:
        for idx, val in enumerate(items):
            row = Adw.ActionRow(title=str(val))
            rm_btn = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text=self._t("btn.remove"))
            rm_btn.set_valign(Gtk.Align.CENTER)
            rm_btn.add_css_class("flat")

            def _rm(_b: Gtk.Button, i: int = idx) -> None:
                items.pop(i)
                self._save_policy(rebuild=True)

            rm_btn.connect("clicked", _rm)
            row.add_suffix(rm_btn)
            exp.add_row(row)

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(12)
        box.set_margin_end(12)
        entry = Gtk.Entry(placeholder_text=placeholder, hexpand=True)
        add_btn = Gtk.Button(label=self._t("btn.add"))
        add_btn.set_valign(Gtk.Align.CENTER)

        def _add(_b: Gtk.Button) -> None:
            v = entry.get_text().strip()
            if not v or v in items:
                return
            items.append(v)
            self._save_policy(rebuild=True)

        add_btn.connect("clicked", _add)
        entry.connect("activate", lambda _e: _add(add_btn))
        box.append(entry)
        box.append(add_btn)
        wrap = Adw.ActionRow()
        wrap.set_child(box)
        exp.add_row(wrap)

    def _populate_app_rule_expander(self, exp: Adw.ExpanderRow, rules: list[dict[str, Any]]) -> None:
        for idx, rule in enumerate(rules):
            row = Adw.ActionRow(
                title=str(rule.get("app_id_pattern", "")),
                subtitle=f"[{rule.get('decision', 'deny')}] {rule.get('reason', '')}".strip(),
            )
            rm_btn = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text=self._t("btn.remove"))
            rm_btn.set_valign(Gtk.Align.CENTER)
            rm_btn.add_css_class("flat")

            def _rm(_b: Gtk.Button, i: int = idx) -> None:
                rules.pop(i)
                self._save_policy(rebuild=True)

            rm_btn.connect("clicked", _rm)
            row.add_suffix(rm_btn)
            exp.add_row(row)

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(12)
        box.set_margin_end(12)
        pat_entry = Gtk.Entry(placeholder_text=self._t("apps.pattern_hint"), hexpand=True)
        dec_vals = ["deny", "ask", "allow"]
        dec_dd = Gtk.DropDown.new_from_strings([self._t(f"dec.{d}") for d in dec_vals])
        dec_dd.set_valign(Gtk.Align.CENTER)
        add_btn = Gtk.Button(label=self._t("btn.add"))
        add_btn.set_valign(Gtk.Align.CENTER)

        def _add(_b: Gtk.Button) -> None:
            pat = pat_entry.get_text().strip()
            if not pat:
                return
            dec = dec_vals[dec_dd.get_selected()]
            rules.append({"app_id_pattern": pat, "decision": dec, "reason": ""})
            self._save_policy(rebuild=True)

        add_btn.connect("clicked", _add)
        box.append(pat_entry)
        box.append(dec_dd)
        box.append(add_btn)
        wrap = Adw.ActionRow()
        wrap.set_child(box)
        exp.add_row(wrap)


class MutaSettingsApp(Adw.Application):
    """Single-instance Adw.Application for Muta Settings."""

    def __init__(self) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE,
        )
        self._win: MutaSettingsWindow | None = None
        self._initial_page = "general"

    def do_command_line(self, command_line: Gio.ApplicationCommandLine) -> int:
        argv = command_line.get_arguments()
        for i, arg in enumerate(argv):
            if arg == "--page" and i + 1 < len(argv):
                self._initial_page = argv[i + 1].strip()
        self.activate()
        return 0

    def do_activate(self) -> None:
        if self._win is None:
            self._win = MutaSettingsWindow(self, initial_page=self._initial_page)
        else:
            self._win.select_page(self._initial_page)
        self._win.present()


def main(argv: list[str] | None = None) -> int:
    app = MutaSettingsApp()
    return app.run(argv if argv is not None else sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
