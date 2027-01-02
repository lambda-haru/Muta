"""Native GTK4 + libadwaita settings window (`muta-settings`) for Muta AI Desktop.

Runs as a single-instance standalone Wayland application (`org.muta.AiDesktop.Settings`),
communicating with `muta-daemon` over Session D-Bus and synced in real time via `PolicyChanged`.
"""

from __future__ import annotations

import copy
import json
import sys
import threading
import uuid
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from .agent_driver import OPENAI_COMPAT_PRESETS  # noqa: E402
from .i18n import ResolvedLang, resolve_lang, tr  # noqa: E402
from .instructions import (  # noqa: E402
    MAX_TOTAL_INSTRUCTIONS_BYTES,
    WARN_TOTAL_INSTRUCTIONS_BYTES,
    InstructionsConfig,
    compose_prompt,
    driver_kind_for,
    get_builtin_system_prompt,
)

DAEMON_BUS = "org.muta.AiDesktop.Daemon"
DAEMON_PATH = "/org/muta/AiDesktop/Daemon"
DAEMON_IFACE = "org.muta.AiDesktop.Daemon"
APP_ID = "org.muta.AiDesktop.Settings"

_CATEGORIES: tuple[tuple[str, str, str], ...] = (
    ("general", "nav.general", "preferences-system-symbolic"),
    ("platform", "nav.platform", "applications-science-symbolic"),
    ("instructions", "nav.instructions", "document-edit-symbolic"),
    ("policy", "nav.policy", "security-high-symbolic"),
    ("handover", "nav.handover", "folder-visiting-symbolic"),
    ("apps", "nav.apps", "application-x-executable-symbolic"),
)


def _format_bytes_compact(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    return f"{num_bytes / 1024.0:.1f} KB"


class _DaemonRpc:
    """Thin Session D-Bus client for muta-settings."""

    def __init__(self) -> None:
        self._conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self._sub_id: int = 0
        self._inst_sub_id: int = 0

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

    def subscribe_instructions_changed(self, callback: Any) -> None:
        self._inst_sub_id = self._conn.signal_subscribe(
            DAEMON_BUS,
            DAEMON_IFACE,
            "InstructionsChanged",
            DAEMON_PATH,
            None,
            Gio.DBusSignalFlags.NONE,
            lambda _c, _s, _p, _i, _sig, params: callback(json.loads(params.unpack()[0])),
        )

    def close(self) -> None:
        if self._sub_id:
            self._conn.signal_unsubscribe(self._sub_id)
            self._sub_id = 0
        if self._inst_sub_id:
            self._conn.signal_unsubscribe(self._inst_sub_id)
            self._inst_sub_id = 0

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

    def get_instructions(self) -> dict[str, Any]:
        (raw,) = self.call("GetInstructions")
        return json.loads(raw)

    def update_instructions(self, instructions: dict[str, Any]) -> bool:
        (ok,) = self.call(
            "UpdateInstructions",
            GLib.Variant("(s)", (json.dumps(instructions, ensure_ascii=False),)),
        )
        return bool(ok)

    def preview_instructions(self, boost_active: bool = False, thread_id: str = "") -> dict[str, Any]:
        (raw,) = self.call("PreviewInstructions", GLib.Variant("(bs)", (boost_active, thread_id)))
        return json.loads(raw)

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

    def get_provider_key_status(self, provider: str) -> bool:
        (ok,) = self.call("GetProviderApiKeyStatus", GLib.Variant("(s)", (provider,)))
        return bool(ok)

    def set_provider_key(self, provider: str, key: str) -> bool:
        (ok,) = self.call("SetProviderApiKey", GLib.Variant("(ss)", (provider, key)))
        return bool(ok)

    def test_agent_connection(self, driver_name: str) -> dict[str, Any]:
        (raw,) = self.call(
            "TestAgentConnection",
            GLib.Variant("(s)", (driver_name,)),
            timeout_ms=20000,
        )
        return json.loads(raw)


class MutaSettingsWindow(Adw.ApplicationWindow):
    """6-category Adwaita Settings window with progressive disclosure and live ja/en i18n."""

    def __init__(self, app: Adw.Application, initial_page: str = "general") -> None:
        super().__init__(application=app, default_width=880, default_height=660)
        self.set_size_request(620, 480)

        self._rpc = _DaemonRpc()
        self._policy: dict[str, Any] = {}
        self._instructions: dict[str, Any] = InstructionsConfig().to_dict()
        self._models_info: dict[str, Any] = {"driver": "agy", "current_model": "", "models": [], "drivers": []}
        self._provider_keys_configured: dict[str, bool] = {
            "gemini": False,
            "anthropic": False,
            "openai_compat": False,
        }
        self._last_test_status: dict[str, tuple[bool, str]] = {}
        self._daemon_online = True
        self._active_page = initial_page if any(c[0] == initial_page for c in _CATEGORIES) else "general"
        self._lang: ResolvedLang = "en"
        self._suppress_external_until = 0
        self._suppress_inst_external_until = 0
        self._rebuilding = False
        self._dialog_open = False
        self._preview_boost = False
        self._preview_meta_lbl: Gtk.Label | None = None
        self._preview_warn_lbl: Gtk.Label | None = None
        self._preview_buffer: Gtk.TextBuffer | None = None
        self._override_buffer: Gtk.TextBuffer | None = None
        self._override_size_lbl: Gtk.Label | None = None
        self._override_row_widget: Gtk.Widget | None = None

        self._toast_overlay = Adw.ToastOverlay()
        self.set_content(self._toast_overlay)

        self._load_initial_state()
        self._rpc.subscribe_policy_changed(self._on_external_policy_changed)
        self._rpc.subscribe_instructions_changed(self._on_external_instructions_changed)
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
                self._instructions = self._rpc.get_instructions()
            except Exception:
                self._instructions = InstructionsConfig().to_dict()
            try:
                self._models_info = self._rpc.list_agent_models(refresh=False)
            except Exception:
                pass
            for prov in ("gemini", "anthropic", "openai_compat"):
                try:
                    self._provider_keys_configured[prov] = self._rpc.get_provider_key_status(prov)
                except Exception:
                    self._provider_keys_configured[prov] = False
        else:
            self._instructions = InstructionsConfig().to_dict()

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
        if not self._dialog_open:
            GLib.idle_add(self._rebuild_ui)

    def _on_external_instructions_changed(self, new_inst: dict[str, Any]) -> None:
        if self._suppress_inst_external_until > 0:
            self._suppress_inst_external_until -= 1
            return
        self._instructions = new_inst
        if not self._dialog_open:
            GLib.idle_add(self._rebuild_ui)

    def _save_instructions(self, *, rebuild: bool = False, toast: bool = False) -> bool:
        if not self._daemon_online or self._rebuilding:
            return False
        payload = {
            "system_prompt_mode": str(self._instructions.get("system_prompt_mode") or "append"),
            "system_prompt_override": str(self._instructions.get("system_prompt_override") or ""),
            "rules": list(self._instructions.get("rules") or []),
        }
        try:
            validated = InstructionsConfig.from_dict(payload, strict=True)
            self._suppress_inst_external_until += 1
            self._rpc.update_instructions(payload)
            self._instructions.update(validated.to_dict())
            if toast:
                self._show_toast(self._t("status.saved"))
            if rebuild:
                self._rebuild_ui()
            else:
                self._refresh_instructions_preview()
            return True
        except Exception as exc:
            self._suppress_inst_external_until = max(0, self._suppress_inst_external_until - 1)
            self._show_toast(str(exc))
            return False

    def _copy_to_clipboard(self, text: str) -> None:
        display = Gdk.Display.get_default()
        if display is not None:
            display.get_clipboard().set(text)
            self._show_toast(self._t("status.copied"))

    def _active_driver_kind(self) -> str:
        drv = str(
            self._policy.get("agent", {}).get("driver")
            or self._models_info.get("driver")
            or self._instructions.get("driver_name")
            or "agy"
        )
        return driver_kind_for(drv)

    def _save_policy(self, *, rebuild: bool = False, toast: bool = False) -> None:
        if not self._daemon_online or self._rebuilding:
            return
        try:
            self._suppress_external_until += 1
            self._rpc.update_policy(self._policy)
            if self._preview_buffer is not None:
                self._refresh_instructions_preview()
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
            self._stack.add_named(self._build_instructions_page(), "instructions")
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
    # Page 2: AI Platform & Models (CLI Agents vs API / Local LLM + Contextual Auth)
    # ------------------------------------------------------------------
    def _build_platform_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage()
        agent_cfg = self._policy.setdefault("agent", {})
        active_driver = str(self._models_info.get("driver") or agent_cfg.get("driver") or "agy")
        drivers = self._models_info.get("drivers") or [
            {"name": "agy", "label": "Antigravity (agy)", "category": "cli", "available": True, "hint": ""},
            {"name": "codex", "label": "Codex CLI", "category": "cli", "available": False, "hint": ""},
            {"name": "claude", "label": "Claude Code", "category": "cli", "available": False, "hint": ""},
            {"name": "gemini-api", "label": "Gemini API", "category": "api", "available": False, "hint": ""},
            {"name": "claude-api", "label": "Claude API (Anthropic)", "category": "api", "available": False, "hint": ""},
            {"name": "openai-compat", "label": "OpenAI-Compatible / Local LLM", "category": "api", "available": True, "hint": ""},
            {"name": "mock", "label": "Mock (Offline)", "category": "mock", "available": True, "hint": ""},
        ]

        cli_drivers = [d for d in drivers if d.get("category") == "cli" or d.get("name") in ("agy", "codex", "claude")]
        api_drivers = [d for d in drivers if d not in cli_drivers]

        first_radio: Gtk.CheckButton | None = None

        def _add_driver_row(group: Adw.PreferencesGroup, drv: dict[str, Any]) -> None:
            nonlocal first_radio
            dname = str(drv["name"])
            dlabel = str(drv.get("label") or dname)
            avail = bool(drv.get("available"))
            hint = str(drv.get("hint") or "")
            row = Adw.ActionRow(title=dlabel)
            if dname == "claude":
                row.set_subtitle(self._t("plat.claude_cli.note"))
            elif dname == "openai-compat":
                cur_url = str(agent_cfg.get("openai_base_url") or drv.get("base_url") or "http://127.0.0.1:8080/v1")
                row.set_subtitle(cur_url)
            elif not avail and hint:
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
            group.add(row)

        # Group 1: CLI Agents
        grp_cli = Adw.PreferencesGroup(
            title=self._t("plat.group.cli"),
            description=self._t("plat.group.cli.desc"),
        )
        for drv in cli_drivers:
            _add_driver_row(grp_cli, drv)
        page.add(grp_cli)

        # Group 2: API / Local LLM
        grp_api = Adw.PreferencesGroup(
            title=self._t("plat.group.api"),
            description=self._t("plat.group.api.desc"),
        )
        for drv in api_drivers:
            _add_driver_row(grp_api, drv)
        page.add(grp_api)

        # Group 3: Contextual Connection & Authentication for selected API driver
        if active_driver in ("gemini-api", "claude-api", "openai-compat"):
            grp_conn = Adw.PreferencesGroup(
                title=self._t("plat.group.conn"),
                description=self._t("plat.group.conn.desc"),
            )

            def _make_single_api_key_row(provider: str, title_key: str, *, optional: bool = False) -> Adw.PasswordEntryRow:
                configured = bool(self._provider_keys_configured.get(provider, False))
                key_row = Adw.PasswordEntryRow(title=self._t(title_key))
                badge_text = (
                    self._t("plat.key.saved_badge")
                    if configured
                    else (self._t("plat.key.optional_badge") if optional else self._t("plat.key.unset_badge"))
                )
                status_badge = Gtk.Label(label=badge_text)
                status_badge.add_css_class("caption")
                status_badge.add_css_class("success" if configured else "dim-label")
                status_badge.set_valign(Gtk.Align.CENTER)
                key_row.add_suffix(status_badge)

                save_btn = Gtk.Button(label=self._t("plat.gemini_key.save"))
                save_btn.set_valign(Gtk.Align.CENTER)
                save_btn.add_css_class("suggested-action")

                def _save_key(_b: Gtk.Button) -> None:
                    val = key_row.get_text().strip()
                    if not val or not self._daemon_online:
                        return
                    try:
                        self._rpc.set_provider_key(provider, val)
                        key_row.set_text("")
                        self._provider_keys_configured[provider] = True
                        self._models_info = self._rpc.list_agent_models(refresh=True)
                        self._show_toast(self._t("status.saved"))
                        self._rebuild_ui()
                    except Exception as exc:
                        self._show_toast(str(exc))

                save_btn.connect("clicked", _save_key)
                key_row.add_suffix(save_btn)

                if configured:
                    clear_btn = Gtk.Button(label=self._t("plat.gemini_key.clear"))
                    clear_btn.set_valign(Gtk.Align.CENTER)
                    clear_btn.add_css_class("destructive-action")

                    def _clear_key(_b: Gtk.Button) -> None:
                        if not self._daemon_online:
                            return
                        try:
                            self._rpc.set_provider_key(provider, "")
                            self._provider_keys_configured[provider] = False
                            self._models_info = self._rpc.list_agent_models(refresh=False)
                            self._rebuild_ui()
                        except Exception as exc:
                            self._show_toast(str(exc))

                    clear_btn.connect("clicked", _clear_key)
                    key_row.add_suffix(clear_btn)
                return key_row

            if active_driver == "gemini-api":
                grp_conn.add(_make_single_api_key_row("gemini", "plat.gemini_key.title"))

            elif active_driver == "claude-api":
                url_row = Adw.EntryRow(title=self._t("plat.base_url.title"))
                url_row.set_text(str(agent_cfg.get("claude_base_url") or "https://api.anthropic.com"))
                save_url_btn = Gtk.Button(label=self._t("plat.base_url.save"))
                save_url_btn.set_valign(Gtk.Align.CENTER)

                def _save_claude_url(_w: Any) -> None:
                    val = url_row.get_text().strip() or "https://api.anthropic.com"
                    self._policy.setdefault("agent", {})["claude_base_url"] = val
                    self._save_policy(toast=True)
                    if self._daemon_online:
                        try:
                            self._models_info = self._rpc.list_agent_models(refresh=True)
                            self._rebuild_ui()
                        except Exception:
                            pass

                save_url_btn.connect("clicked", _save_claude_url)
                url_row.connect("entry-activated", _save_claude_url)
                url_row.add_suffix(save_url_btn)
                grp_conn.add(url_row)
                grp_conn.add(_make_single_api_key_row("anthropic", "plat.anthropic_key.title"))

            elif active_driver == "openai-compat":
                cur_url = str(agent_cfg.get("openai_base_url") or "http://127.0.0.1:8080/v1").strip()
                preset_opts: list[tuple[str, str]] = [
                    (url, label) for _pid, label, url in OPENAI_COMPAT_PRESETS
                ] + [("__custom__", self._t("plat.preset.custom"))]
                selected_preset = cur_url if any(u == cur_url for u, _ in preset_opts) else "__custom__"

                def _on_preset(val: str) -> None:
                    if val == "__custom__":
                        return
                    self._policy.setdefault("agent", {})["openai_base_url"] = val
                    self._save_policy(toast=True)
                    if self._daemon_online:
                        try:
                            self._models_info = self._rpc.list_agent_models(refresh=True)
                            self._rebuild_ui()
                        except Exception:
                            self._rebuild_ui()

                grp_conn.add(
                    self._make_combo_row(
                        self._t("plat.preset.title"),
                        preset_opts,
                        selected_preset,
                        _on_preset,
                    )
                )

                url_row = Adw.EntryRow(title=self._t("plat.base_url.title"))
                url_row.set_text(cur_url)
                save_url_btn = Gtk.Button(label=self._t("plat.base_url.save"))
                save_url_btn.set_valign(Gtk.Align.CENTER)

                def _save_openai_url(_w: Any) -> None:
                    val = url_row.get_text().strip() or "http://127.0.0.1:8080/v1"
                    self._policy.setdefault("agent", {})["openai_base_url"] = val
                    self._save_policy(toast=True)
                    if self._daemon_online:
                        try:
                            self._models_info = self._rpc.list_agent_models(refresh=True)
                            self._rebuild_ui()
                        except Exception:
                            self._rebuild_ui()

                save_url_btn.connect("clicked", _save_openai_url)
                url_row.connect("entry-activated", _save_openai_url)
                url_row.add_suffix(save_url_btn)
                grp_conn.add(url_row)

                grp_conn.add(_make_single_api_key_row("openai_compat", "plat.openai_key.title", optional=True))

                manual_row = Adw.EntryRow(title=self._t("plat.model.manual"))
                manual_row.set_text(str(self._models_info.get("current_model") or ""))
                apply_model_btn = Gtk.Button(label=self._t("plat.model.apply"))
                apply_model_btn.set_valign(Gtk.Align.CENTER)

                def _apply_manual_model(_w: Any) -> None:
                    mid = manual_row.get_text().strip()
                    if not self._daemon_online:
                        return
                    try:
                        self._suppress_external_until += 1
                        self._rpc.set_agent_model(mid)
                        self._models_info = self._rpc.list_agent_models(refresh=False)
                        self._policy.setdefault("agent", {})["model"] = mid
                        self._show_toast(self._t("status.saved"))
                        self._rebuild_ui()
                    except Exception as exc:
                        self._show_toast(str(exc))

                apply_model_btn.connect("clicked", _apply_manual_model)
                manual_row.connect("entry-activated", _apply_manual_model)
                manual_row.add_suffix(apply_model_btn)
                grp_conn.add(manual_row)

            # Connection Test row
            test_row = Adw.ActionRow(title=self._t("plat.test.title"))
            prev_test = self._last_test_status.get(active_driver)
            if prev_test is not None:
                ok_flag, msg_txt = prev_test
                test_row.set_subtitle(msg_txt)
                test_row.add_css_class("success" if ok_flag else "error")

            test_btn = Gtk.Button(label=self._t("plat.test.btn"))
            test_btn.set_valign(Gtk.Align.CENTER)

            def _run_test(_b: Gtk.Button, drv_name: str = active_driver) -> None:
                if not self._daemon_online:
                    return
                test_btn.set_sensitive(False)
                test_row.set_subtitle(self._t("plat.test.running"))

                def _worker() -> None:
                    try:
                        res = self._rpc.test_agent_connection(drv_name)
                        ok = bool(res.get("ok"))
                        msg = str(res.get("message") or ("OK" if ok else "Failed"))
                        info = self._rpc.list_agent_models(refresh=False) if ok else None
                        GLib.idle_add(self._apply_connection_test_result, drv_name, ok, msg, info)
                    except Exception as exc:
                        GLib.idle_add(self._apply_connection_test_result, drv_name, False, str(exc), None)

                threading.Thread(target=_worker, daemon=True).start()

            test_btn.connect("clicked", _run_test)
            test_row.add_suffix(test_btn)
            grp_conn.add(test_row)
            page.add(grp_conn)

        # Group 4: Default model & execution timeout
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

        def _set_timeout(val: int) -> None:
            self._policy.setdefault("agent", {})["timeout_sec"] = val
            self._save_policy()

        grp_model.add(
            self._make_spin_row(
                self._t("plat.timeout.title"),
                int(agent_cfg.get("timeout_sec", 0)),
                0,
                7200,
                30,
                _set_timeout,
                subtitle=self._t("plat.timeout.sub"),
            )
        )
        page.add(grp_model)

        # Group 5: Autonomous Task Mode, Parallelism & History TTL
        grp_auto = Adw.PreferencesGroup(title=self._t("plat.group.autonomy"))

        def _set_autonomous_default(val: bool) -> None:
            self._policy.setdefault("agent", {})["autonomous_default"] = bool(val)
            self._save_policy()

        grp_auto.add(
            self._make_switch_row(
                self._t("plat.autonomous.title"),
                bool(agent_cfg.get("autonomous_default", False)),
                _set_autonomous_default,
                subtitle=self._t("plat.autonomous.sub"),
            )
        )

        def _set_max_cycles(val: int) -> None:
            self._policy.setdefault("agent", {})["autonomous_max_cycles"] = max(0, min(100, int(val)))
            self._save_policy()

        grp_auto.add(
            self._make_spin_row(
                self._t("plat.max_cycles.title"),
                int(agent_cfg.get("autonomous_max_cycles", 10)),
                0,
                100,
                1,
                _set_max_cycles,
                subtitle=self._t("plat.max_cycles.sub"),
            )
        )

        def _set_max_parallel(val: int) -> None:
            self._policy.setdefault("agent", {})["max_parallel_threads"] = max(1, min(10, int(val)))
            self._save_policy()

        grp_auto.add(
            self._make_spin_row(
                self._t("plat.max_parallel.title"),
                int(agent_cfg.get("max_parallel_threads", 3)),
                1,
                10,
                1,
                _set_max_parallel,
                subtitle=self._t("plat.max_parallel.sub"),
            )
        )

        def _set_history_ttl(val: int) -> None:
            self._policy.setdefault("agent", {})["history_ttl_days"] = max(0, min(3650, int(val)))
            self._save_policy()

        grp_auto.add(
            self._make_spin_row(
                self._t("plat.history_ttl.title"),
                int(agent_cfg.get("history_ttl_days", 30)),
                0,
                3650,
                1,
                _set_history_ttl,
                subtitle=self._t("plat.history_ttl.sub"),
            )
        )
        page.add(grp_auto)
        return page

    def _apply_connection_test_result(
        self, driver_name: str, ok: bool, message: str, info: dict[str, Any] | None
    ) -> bool:
        self._last_test_status[driver_name] = (ok, message)
        if info is not None:
            self._models_info = info
        self._show_toast(message)
        self._rebuild_ui()
        return False

    def _apply_refreshed_models(self, info: dict[str, Any]) -> bool:
        self._models_info = info
        self._rebuild_ui()
        return False

    # ------------------------------------------------------------------
    # Page 3: Custom Instructions
    # ------------------------------------------------------------------
    def _build_instructions_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage()
        rules: list[dict[str, Any]] = list(self._instructions.get("rules") or [])
        self._instructions["rules"] = rules
        mode = str(self._instructions.get("system_prompt_mode") or "append")
        override_text = str(self._instructions.get("system_prompt_override") or "")

        # --- Group 1: Named Custom Instruction Rules ---
        grp_rules = Adw.PreferencesGroup(
            title=self._t("inst.group.rules"),
            description=self._t("inst.group.rules.desc"),
        )
        add_btn = Gtk.Button()
        add_btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        add_btn_box.append(Gtk.Image.new_from_icon_name("list-add-symbolic"))
        add_btn_box.append(Gtk.Label(label=self._t("inst.rules.add")))
        add_btn.set_child(add_btn_box)
        add_btn.add_css_class("suggested-action")
        add_btn.set_valign(Gtk.Align.CENTER)
        add_btn.set_sensitive(self._daemon_online)
        add_btn.connect("clicked", lambda _b: self._open_rule_dialog(None))
        grp_rules.set_header_suffix(add_btn)

        if not rules:
            empty_row = Adw.ActionRow(
                title=self._t("inst.rules.empty"),
                subtitle=self._t("inst.rules.empty.sub"),
            )
            empty_row.add_prefix(Gtk.Image.new_from_icon_name("document-edit-symbolic"))
            grp_rules.add(empty_row)
        else:
            for idx, rule in enumerate(rules):
                r_name = str(rule.get("name") or "Untitled")
                r_content = str(rule.get("content") or "")
                r_scope = str(rule.get("scope") or "always")
                r_enabled = bool(rule.get("enabled", True))

                preview_line = " ".join(r_content.strip().split())
                if len(preview_line) > 74:
                    preview_line = preview_line[:73] + "…"
                size_str = _format_bytes_compact(len(r_content.encode("utf-8")))
                sub_text = f"{preview_line} ({size_str})" if preview_line else f"({size_str})"

                row = Adw.ActionRow(
                    title=GLib.markup_escape_text(r_name),
                    subtitle=GLib.markup_escape_text(sub_text),
                )

                if r_scope == "boost":
                    boost_lbl = Gtk.Label(label=self._t("inst.badge.boost"))
                    boost_lbl.set_valign(Gtk.Align.CENTER)
                    boost_lbl.add_css_class("caption")
                    boost_lbl.add_css_class("warning")
                    row.add_suffix(boost_lbl)

                sw = Gtk.Switch(active=r_enabled)
                sw.set_valign(Gtk.Align.CENTER)
                sw.set_sensitive(self._daemon_online)

                def _on_toggle(switch: Gtk.Switch, _pspec: Any, i: int = idx) -> None:
                    if self._rebuilding:
                        return
                    rules[i]["enabled"] = bool(switch.get_active())
                    self._save_instructions(rebuild=False)

                sw.connect("notify::active", _on_toggle)
                row.add_suffix(sw)

                up_btn = Gtk.Button(icon_name="go-up-symbolic", tooltip_text=self._t("btn.move_up"))
                up_btn.set_valign(Gtk.Align.CENTER)
                up_btn.add_css_class("flat")
                up_btn.set_sensitive(self._daemon_online and idx > 0)

                def _move_up(_b: Gtk.Button, i: int = idx) -> None:
                    if i > 0:
                        rules[i - 1], rules[i] = rules[i], rules[i - 1]
                        self._save_instructions(rebuild=True)

                up_btn.connect("clicked", _move_up)
                row.add_suffix(up_btn)

                dn_btn = Gtk.Button(icon_name="go-down-symbolic", tooltip_text=self._t("btn.move_down"))
                dn_btn.set_valign(Gtk.Align.CENTER)
                dn_btn.add_css_class("flat")
                dn_btn.set_sensitive(self._daemon_online and idx < len(rules) - 1)

                def _move_down(_b: Gtk.Button, i: int = idx) -> None:
                    if i + 1 < len(rules):
                        rules[i + 1], rules[i] = rules[i], rules[i + 1]
                        self._save_instructions(rebuild=True)

                dn_btn.connect("clicked", _move_down)
                row.add_suffix(dn_btn)

                edit_btn = Gtk.Button(icon_name="document-edit-symbolic", tooltip_text=self._t("btn.edit"))
                edit_btn.set_valign(Gtk.Align.CENTER)
                edit_btn.add_css_class("flat")
                edit_btn.set_sensitive(self._daemon_online)
                edit_btn.connect("clicked", lambda _b, i=idx: self._open_rule_dialog(i))
                row.add_suffix(edit_btn)

                del_btn = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text=self._t("btn.remove"))
                del_btn.set_valign(Gtk.Align.CENTER)
                del_btn.add_css_class("flat")
                del_btn.set_sensitive(self._daemon_online)

                def _delete_rule(_b: Gtk.Button, i: int = idx) -> None:
                    rules.pop(i)
                    self._save_instructions(rebuild=True, toast=True)

                del_btn.connect("clicked", _delete_rule)
                row.add_suffix(del_btn)
                grp_rules.add(row)

        page.add(grp_rules)

        # --- Group 2: Effective Prompt Preview ---
        grp_preview = Adw.PreferencesGroup(
            title=self._t("inst.group.preview"),
            description=self._t("inst.group.preview.desc"),
        )
        hdr_controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        hdr_controls.set_valign(Gtk.Align.CENTER)

        toggle_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        toggle_box.add_css_class("linked")
        btn_normal = Gtk.ToggleButton(label=self._t("inst.preview.normal"))
        btn_boost = Gtk.ToggleButton(label=self._t("inst.preview.boost"), group=btn_normal)
        btn_normal.set_active(not self._preview_boost)
        btn_boost.set_active(self._preview_boost)

        def _on_boost_toggle(btn: Gtk.ToggleButton) -> None:
            if self._rebuilding:
                return
            self._preview_boost = bool(btn.get_active())
            self._refresh_instructions_preview()

        btn_boost.connect("toggled", _on_boost_toggle)
        toggle_box.append(btn_normal)
        toggle_box.append(btn_boost)
        hdr_controls.append(toggle_box)

        copy_prev_btn = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text=self._t("btn.copy"))
        copy_prev_btn.add_css_class("flat")

        def _copy_preview(_b: Gtk.Button) -> None:
            if self._preview_buffer is None:
                return
            s, e = self._preview_buffer.get_bounds()
            self._copy_to_clipboard(self._preview_buffer.get_text(s, e, True))

        copy_prev_btn.connect("clicked", _copy_preview)
        hdr_controls.append(copy_prev_btn)
        grp_preview.set_header_suffix(hdr_controls)

        preview_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        preview_box.set_margin_top(10)
        preview_box.set_margin_bottom(10)
        preview_box.set_margin_start(12)
        preview_box.set_margin_end(12)

        self._preview_meta_lbl = Gtk.Label(xalign=0.0, wrap=True)
        self._preview_meta_lbl.add_css_class("caption")
        self._preview_meta_lbl.add_css_class("dim-label")
        preview_box.append(self._preview_meta_lbl)

        self._preview_warn_lbl = Gtk.Label(label=self._t("inst.warn.large"), xalign=0.0, wrap=True)
        self._preview_warn_lbl.add_css_class("caption")
        self._preview_warn_lbl.add_css_class("warning")
        self._preview_warn_lbl.set_visible(False)
        preview_box.append(self._preview_warn_lbl)

        prev_tv = Gtk.TextView(editable=False, cursor_visible=False, monospace=True)
        prev_tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        prev_tv.set_top_margin(8)
        prev_tv.set_bottom_margin(8)
        prev_tv.set_left_margin(10)
        prev_tv.set_right_margin(10)
        self._preview_buffer = prev_tv.get_buffer()

        prev_sw = Gtk.ScrolledWindow(child=prev_tv)
        prev_sw.set_min_content_height(180)
        prev_sw.set_max_content_height(260)
        prev_sw.set_propagate_natural_height(True)
        prev_sw.set_has_frame(True)
        preview_box.append(prev_sw)

        prev_row = Adw.ActionRow()
        prev_row.set_activatable(False)
        prev_row.set_child(preview_box)
        grp_preview.add(prev_row)
        page.add(grp_preview)

        # --- Group 3: Advanced Built-in System Prompt Controls ---
        grp_adv = Adw.PreferencesGroup(title=self._t("inst.group.advanced"))
        adv_exp = Adw.ExpanderRow(
            title=self._t("inst.adv.title"),
            subtitle=self._t("inst.adv.sub"),
        )
        adv_exp.set_expanded(mode != "append")

        def _set_mode(new_mode: str) -> None:
            self._instructions["system_prompt_mode"] = new_mode
            if self._override_row_widget is not None:
                self._override_row_widget.set_visible(new_mode == "replace")
            self._save_instructions(rebuild=False)

        mode_row = self._make_combo_row(
            self._t("inst.mode.title"),
            [
                ("append", self._t("inst.mode.append")),
                ("replace", self._t("inst.mode.replace")),
                ("disable", self._t("inst.mode.disable")),
            ],
            mode,
            _set_mode,
        )
        adv_exp.add_row(mode_row)

        builtin_row = Adw.ActionRow(
            title=self._t("inst.builtin.title"),
            subtitle=self._t("inst.builtin.sub"),
        )
        copy_builtin_btn = Gtk.Button(label=self._t("btn.copy"))
        copy_builtin_btn.set_valign(Gtk.Align.CENTER)
        copy_builtin_btn.connect(
            "clicked",
            lambda _b: self._copy_to_clipboard(get_builtin_system_prompt(self._active_driver_kind())),  # type: ignore[arg-type]
        )
        view_builtin_btn = Gtk.Button(label=self._t("inst.builtin.view"))
        view_builtin_btn.set_valign(Gtk.Align.CENTER)
        view_builtin_btn.connect("clicked", lambda _b: self._open_builtin_prompt_dialog())
        builtin_row.add_suffix(copy_builtin_btn)
        builtin_row.add_suffix(view_builtin_btn)
        adv_exp.add_row(builtin_row)

        # Base replacement editor (shown when mode == "replace")
        ov_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        ov_box.set_margin_top(10)
        ov_box.set_margin_bottom(10)
        ov_box.set_margin_start(12)
        ov_box.set_margin_end(12)

        ov_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        ov_title = Gtk.Label(label=self._t("inst.override.title"), xalign=0.0, hexpand=True)
        ov_title.add_css_class("heading")
        self._override_size_lbl = Gtk.Label(label=_format_bytes_compact(len(override_text.encode("utf-8"))))
        self._override_size_lbl.add_css_class("caption")
        self._override_size_lbl.add_css_class("dim-label")
        ov_hdr.append(ov_title)
        ov_hdr.append(self._override_size_lbl)
        ov_box.append(ov_hdr)

        ov_tv = Gtk.TextView()
        ov_tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        ov_tv.set_top_margin(8)
        ov_tv.set_bottom_margin(8)
        ov_tv.set_left_margin(10)
        ov_tv.set_right_margin(10)
        self._override_buffer = ov_tv.get_buffer()
        self._override_buffer.set_text(override_text)

        def _on_override_changed(buf: Gtk.TextBuffer) -> None:
            if self._override_size_lbl is None:
                return
            s, e = buf.get_bounds()
            txt = buf.get_text(s, e, True)
            self._override_size_lbl.set_label(_format_bytes_compact(len(txt.encode("utf-8"))))

        self._override_buffer.connect("changed", _on_override_changed)

        ov_sw = Gtk.ScrolledWindow(child=ov_tv)
        ov_sw.set_min_content_height(150)
        ov_sw.set_max_content_height(240)
        ov_sw.set_propagate_natural_height(True)
        ov_sw.set_has_frame(True)
        ov_box.append(ov_sw)

        ov_btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        ov_btns.set_halign(Gtk.Align.END)

        load_builtin_btn = Gtk.Button(label=self._t("inst.builtin.load_to_override"))

        def _load_builtin(_b: Gtk.Button) -> None:
            if self._override_buffer is None:
                return
            self._override_buffer.set_text(get_builtin_system_prompt(self._active_driver_kind()))  # type: ignore[arg-type]
            self._show_toast(self._t("inst.override.loaded"))

        load_builtin_btn.connect("clicked", _load_builtin)

        save_ov_btn = Gtk.Button(label=self._t("inst.override.save"))
        save_ov_btn.add_css_class("suggested-action")
        save_ov_btn.set_sensitive(self._daemon_online)

        def _save_override(_b: Gtk.Button) -> None:
            if self._override_buffer is None:
                return
            s, e = self._override_buffer.get_bounds()
            prev = self._instructions.get("system_prompt_override", "")
            self._instructions["system_prompt_override"] = self._override_buffer.get_text(s, e, True)
            if not self._save_instructions(rebuild=False, toast=True):
                self._instructions["system_prompt_override"] = prev

        save_ov_btn.connect("clicked", _save_override)
        ov_btns.append(load_builtin_btn)
        ov_btns.append(save_ov_btn)
        ov_box.append(ov_btns)

        ov_row = Adw.ActionRow()
        ov_row.set_activatable(False)
        ov_row.set_child(ov_box)
        ov_row.set_visible(mode == "replace")
        self._override_row_widget = ov_row
        adv_exp.add_row(ov_row)

        grp_adv.add(adv_exp)
        page.add(grp_adv)

        self._refresh_instructions_preview()
        return page

    def _refresh_instructions_preview(self) -> None:
        if self._preview_buffer is None or self._preview_meta_lbl is None:
            return
        cfg = InstructionsConfig.from_dict(self._instructions, strict=False)
        kind = self._active_driver_kind()
        composed = compose_prompt(
            cfg,
            attached_window_ids=[],
            driver_kind=kind,  # type: ignore[arg-type]
            boost_active=self._preview_boost,
        )
        self._preview_buffer.set_text(composed.system_prompt)
        total_cfg_bytes = cfg.total_bytes()
        meta_tpl = self._t("inst.preview.meta")
        self._preview_meta_lbl.set_label(
            meta_tpl.format(
                kind=kind.upper(),
                rules=len(composed.active_rule_ids),
                chars=len(composed.system_prompt),
                bytes=_format_bytes_compact(total_cfg_bytes),
            )
        )
        if self._preview_warn_lbl is not None:
            self._preview_warn_lbl.set_visible(total_cfg_bytes >= WARN_TOTAL_INSTRUCTIONS_BYTES)

    def _open_rule_dialog(self, rule_index: int | None) -> None:
        rules: list[dict[str, Any]] = list(self._instructions.get("rules") or [])
        editing = rule_index is not None and 0 <= rule_index < len(rules)
        existing = rules[rule_index] if editing else {}

        dialog = Adw.Dialog(
            title=self._t("inst.dialog.edit_title") if editing else self._t("inst.dialog.add_title"),
            content_width=560,
            content_height=500,
        )
        self._dialog_open = True
        dialog.connect("closed", lambda _d: setattr(self, "_dialog_open", False))

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_show_start_title_buttons(False)
        header.set_show_end_title_buttons(False)

        cancel_btn = Gtk.Button(label=self._t("btn.cancel"))
        cancel_btn.connect("clicked", lambda _b: dialog.close())
        header.pack_start(cancel_btn)

        save_btn = Gtk.Button(label=self._t("btn.save"))
        save_btn.add_css_class("suggested-action")
        header.pack_end(save_btn)
        toolbar.add_top_bar(header)

        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        content_box.set_margin_top(14)
        content_box.set_margin_bottom(14)
        content_box.set_margin_start(16)
        content_box.set_margin_end(16)

        grp = Adw.PreferencesGroup()
        name_row = Adw.EntryRow(title=self._t("inst.dialog.name"))
        name_row.set_text(str(existing.get("name") or ""))
        grp.add(name_row)

        scope_vals = ["always", "boost"]
        scope_row = Adw.ComboRow(title=self._t("inst.dialog.scope"))
        scope_row.set_model(
            Gtk.StringList.new([self._t("inst.scope.always"), self._t("inst.scope.boost")])
        )
        cur_scope = str(existing.get("scope") or "always")
        scope_row.set_selected(scope_vals.index(cur_scope) if cur_scope in scope_vals else 0)
        grp.add(scope_row)

        enabled_row = Adw.SwitchRow(
            title=self._t("inst.dialog.enabled"),
            active=bool(existing.get("enabled", True)),
        )
        grp.add(enabled_row)
        content_box.append(grp)

        editor_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        content_lbl = Gtk.Label(label=self._t("inst.dialog.content"), xalign=0.0, hexpand=True)
        content_lbl.add_css_class("heading")
        size_lbl = Gtk.Label(label="0 B")
        size_lbl.add_css_class("caption")
        size_lbl.add_css_class("dim-label")
        editor_hdr.append(content_lbl)
        editor_hdr.append(size_lbl)
        content_box.append(editor_hdr)

        tv = Gtk.TextView()
        tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        tv.set_top_margin(8)
        tv.set_bottom_margin(8)
        tv.set_left_margin(10)
        tv.set_right_margin(10)
        buf = tv.get_buffer()
        buf.set_text(str(existing.get("content") or ""))

        err_lbl = Gtk.Label(xalign=0.0, wrap=True)
        err_lbl.add_css_class("caption")
        err_lbl.add_css_class("error")
        err_lbl.set_visible(False)

        def _update_size(*_args: Any) -> None:
            s, e = buf.get_bounds()
            txt = buf.get_text(s, e, True)
            size_lbl.set_label(f"{len(txt)} chars · {_format_bytes_compact(len(txt.encode('utf-8')))}")
            err_lbl.set_visible(False)

        buf.connect("changed", _update_size)
        _update_size()

        sw = Gtk.ScrolledWindow(child=tv)
        sw.set_vexpand(True)
        sw.set_min_content_height(200)
        sw.set_has_frame(True)
        content_box.append(sw)
        content_box.append(err_lbl)

        def _on_save(_b: Gtk.Button) -> None:
            name_val = " ".join(name_row.get_text().split())
            if not name_val:
                err_lbl.set_label(self._t("inst.err.empty_name"))
                err_lbl.set_visible(True)
                return
            s, e = buf.get_bounds()
            content_val = buf.get_text(s, e, True)
            scope_val = scope_vals[scope_row.get_selected()]
            new_rule = {
                "id": str(existing.get("id") or f"rule_{uuid.uuid4().hex[:10]}"),
                "name": name_val,
                "content": content_val,
                "enabled": bool(enabled_row.get_active()),
                "scope": scope_val,
            }
            candidate_rules = copy.deepcopy(rules)
            if editing and rule_index is not None:
                candidate_rules[rule_index] = new_rule
            else:
                candidate_rules.append(new_rule)
            candidate_payload = {
                "system_prompt_mode": str(self._instructions.get("system_prompt_mode") or "append"),
                "system_prompt_override": str(self._instructions.get("system_prompt_override") or ""),
                "rules": candidate_rules,
            }
            try:
                checked = InstructionsConfig.from_dict(candidate_payload, strict=True)
            except ValueError:
                err_lbl.set_label(self._t("inst.err.too_large"))
                err_lbl.set_visible(True)
                return
            if checked.total_bytes() > MAX_TOTAL_INSTRUCTIONS_BYTES:
                err_lbl.set_label(self._t("inst.err.too_large"))
                err_lbl.set_visible(True)
                return
            self._instructions["rules"] = candidate_rules
            self._dialog_open = False
            dialog.close()
            self._save_instructions(rebuild=True, toast=True)

        save_btn.connect("clicked", _on_save)

        scroll_root = Gtk.ScrolledWindow(child=content_box)
        toolbar.set_content(scroll_root)
        dialog.set_child(toolbar)
        dialog.present(self)

    def _open_builtin_prompt_dialog(self) -> None:
        kind = self._active_driver_kind()
        builtin_text = get_builtin_system_prompt(kind)  # type: ignore[arg-type]

        dialog = Adw.Dialog(
            title=f"{self._t('inst.builtin.dialog_title')} ({kind.upper()})",
            content_width=600,
            content_height=480,
        )
        self._dialog_open = True
        dialog.connect("closed", lambda _d: setattr(self, "_dialog_open", False))

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_show_start_title_buttons(False)
        header.set_show_end_title_buttons(False)

        close_btn = Gtk.Button(label=self._t("btn.close"))
        close_btn.connect("clicked", lambda _b: dialog.close())
        header.pack_start(close_btn)

        copy_btn = Gtk.Button(label=self._t("btn.copy"))
        copy_btn.add_css_class("suggested-action")
        copy_btn.connect("clicked", lambda _b: self._copy_to_clipboard(builtin_text))
        header.pack_end(copy_btn)
        toolbar.add_top_bar(header)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(12)
        box.set_margin_bottom(12)
        box.set_margin_start(14)
        box.set_margin_end(14)

        tv = Gtk.TextView(editable=False, cursor_visible=False, monospace=True)
        tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        tv.set_top_margin(8)
        tv.set_bottom_margin(8)
        tv.set_left_margin(10)
        tv.set_right_margin(10)
        tv.get_buffer().set_text(builtin_text)

        sw = Gtk.ScrolledWindow(child=tv)
        sw.set_vexpand(True)
        sw.set_has_frame(True)
        box.append(sw)

        use_btn = Gtk.Button(label=self._t("inst.builtin.load_to_override"))
        use_btn.set_halign(Gtk.Align.END)

        def _load_into_replace(_b: Gtk.Button) -> None:
            self._instructions["system_prompt_mode"] = "replace"
            self._instructions["system_prompt_override"] = builtin_text
            self._dialog_open = False
            dialog.close()
            self._save_instructions(rebuild=True, toast=True)

        use_btn.connect("clicked", _load_into_replace)
        box.append(use_btn)

        toolbar.set_content(box)
        dialog.set_child(toolbar)
        dialog.present(self)

    # ------------------------------------------------------------------
    # Page 4: Permissions & Policy (with native folder chooser & progressive disclosure)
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
        grp_core.add(
            self._make_switch_row(
                self._t("pol.overlay_default.title"),
                bool(windows.get("ai_overlay_default", True)),
                lambda v: (windows.__setitem__("ai_overlay_default", v), self._save_policy()),
                subtitle=self._t("pol.overlay_default.sub"),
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

        # Console, Network & Clipboard
        grp_io = Adw.PreferencesGroup(title=self._t("pol.group.io"))
        grp_io.add(
            self._make_combo_row(
                self._t("pol.cmd_default.title"),
                self._decision_options(),
                str(console.get("default_command", "allow")),
                lambda v: (console.__setitem__("default_command", v), self._save_policy()),
                subtitle=self._t("pol.cmd_default.sub"),
            )
        )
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

        # Boost Mode sandbox policy
        boost = self._policy.setdefault("boost", {})
        grp_boost = Adw.PreferencesGroup(
            title=self._t("boost.group.title"),
            description=self._t("boost.group.desc"),
        )
        grp_boost.add(
            self._make_combo_row(
                self._t("boost.sandbox.title"),
                [
                    ("follow_policy", self._t("boost.sandbox.follow")),
                    ("home_plus_policy", self._t("boost.sandbox.home")),
                    ("unrestricted", self._t("boost.sandbox.unrestricted")),
                ],
                str(boost.get("sandbox_mode", "follow_policy")),
                lambda v: (boost.__setitem__("sandbox_mode", v), self._save_policy()),
                subtitle=self._t("boost.sandbox.sub"),
            )
        )
        page.add(grp_boost)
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
