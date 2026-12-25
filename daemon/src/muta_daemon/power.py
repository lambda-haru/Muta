"""Power management, display power-save, and clamshell control (AIWindowManager.md §5.2).

- Acquires a systemd-logind `sleep` delay inhibitor and listens for `PrepareForSleep`
  to pause AI agents & reset seat1 cleanly before suspend.
- Toggles Clamshell mode via `systemd-logind` block lock (`sleep:handle-lid-switch:idle`)
  coordinated with `org.gnome.settings-daemon.plugins.power` lid-close actions,
  automatically restoring previous GSettings values on disable or daemon exit.
- Controls display-off without lockscreen via `org.gnome.Mutter.DisplayConfig` PowerSaveMode.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

from gi.repository import Gio, GLib

from .audit import AuditLogger

LOGIN1_BUS = "org.freedesktop.login1"
LOGIN1_PATH = "/org/freedesktop/login1"
LOGIN1_IFACE = "org.freedesktop.login1.Manager"

DISPLAY_CONFIG_BUS = "org.gnome.Mutter.DisplayConfig"
DISPLAY_CONFIG_PATH = "/org/gnome/Mutter/DisplayConfig"
DISPLAY_CONFIG_IFACE = "org.gnome.Mutter.DisplayConfig"

GSD_POWER_SCHEMA = "org.gnome.settings-daemon.plugins.power"


class PowerManager:
    """Manages logind sleep/lid inhibitors, gsd-power lid actions, and DisplayConfig PowerSaveMode."""

    def __init__(
        self,
        audit: AuditLogger,
        *,
        on_prepare_for_sleep: Callable[[bool], None] | None = None,
    ) -> None:
        self.audit = audit
        self._on_prepare_for_sleep = on_prepare_for_sleep
        self._system_bus: Gio.DBusConnection | None = None
        self._session_bus: Gio.DBusConnection | None = None
        self._sleep_delay_fd: int | None = None
        self._clamshell_block_fd: int | None = None
        self._prepare_sleep_sub_id: int = 0
        self._saved_lid_ac: str | None = None
        self._saved_lid_battery: str | None = None
        self._clamshell_enabled = False
        self._display_off = False

    def start(self, session_bus: Gio.DBusConnection | None = None) -> None:
        self._session_bus = session_bus
        try:
            self._system_bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            self._acquire_sleep_delay_lock()
            self._prepare_sleep_sub_id = self._system_bus.signal_subscribe(
                LOGIN1_BUS,
                LOGIN1_IFACE,
                "PrepareForSleep",
                LOGIN1_PATH,
                None,
                Gio.DBusSignalFlags.NONE,
                self._handle_prepare_for_sleep,
            )
        except Exception as exc:
            self.audit.log("power", "init_logind", "deny", reason=str(exc), actor="system")

    def stop(self) -> None:
        if self._clamshell_enabled:
            try:
                self.set_clamshell_mode(False)
            except Exception:
                pass
        if self._display_off:
            try:
                self.set_display_power_save(False)
            except Exception:
                pass
        self._close_fd(self._sleep_delay_fd)
        self._sleep_delay_fd = None
        self._close_fd(self._clamshell_block_fd)
        self._clamshell_block_fd = None
        if self._system_bus and self._prepare_sleep_sub_id:
            self._system_bus.signal_unsubscribe(self._prepare_sleep_sub_id)
            self._prepare_sleep_sub_id = 0

    def _close_fd(self, fd: int | None) -> None:
        if fd is not None and fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    def _inhibit(self, what: str, why: str, mode: str) -> int | None:
        if self._system_bus is None:
            return None
        try:
            res, fd_list = self._system_bus.call_with_unix_fd_list_sync(
                LOGIN1_BUS,
                LOGIN1_PATH,
                LOGIN1_IFACE,
                "Inhibit",
                GLib.Variant("(ssss)", (what, "Muta AI Desktop", why, mode)),
                GLib.VariantType("(h)"),
                Gio.DBusCallFlags.NONE,
                3000,
                None,
                None,
            )
            if fd_list is None:
                return None
            (idx,) = res.unpack()
            return fd_list.get(idx)
        except Exception as exc:
            self.audit.log("power", f"inhibit_{mode}", "deny", reason=str(exc), actor="system")
            return None

    def _acquire_sleep_delay_lock(self) -> None:
        self._close_fd(self._sleep_delay_fd)
        self._sleep_delay_fd = self._inhibit(
            "sleep", "Pause Muta AI operations before suspend", "delay"
        )

    def _handle_prepare_for_sleep(
        self, _conn: Any, _sender: str, _path: str, _iface: str, _sig: str, params: GLib.Variant
    ) -> None:
        (going_to_sleep,) = params.unpack()
        self.audit.log(
            "power",
            "prepare_for_sleep",
            "allow",
            actor="system",
            detail={"going_to_sleep": bool(going_to_sleep)},
        )
        if self._on_prepare_for_sleep:
            try:
                self._on_prepare_for_sleep(bool(going_to_sleep))
            except Exception:
                pass
        if going_to_sleep:
            # Release delay lock so the system can proceed to sleep cleanly
            self._close_fd(self._sleep_delay_fd)
            self._sleep_delay_fd = None
        else:
            # Re-acquire delay lock upon resume
            self._acquire_sleep_delay_lock()

    def set_clamshell_mode(self, enabled: bool) -> bool:
        """Enable/disable suspend prevention + lid-close clamshell mode."""
        enabled = bool(enabled)
        if enabled == self._clamshell_enabled:
            return True

        if enabled:
            self._close_fd(self._clamshell_block_fd)
            self._clamshell_block_fd = self._inhibit(
                "sleep:handle-lid-switch:idle",
                "Muta clamshell mode keeps AI desktop active with lid closed",
                "block",
            )
            self._set_gsd_lid_actions(disable=True)
            self._clamshell_enabled = True
        else:
            self._close_fd(self._clamshell_block_fd)
            self._clamshell_block_fd = None
            self._set_gsd_lid_actions(disable=False)
            self._clamshell_enabled = False

        self.audit.log(
            "power",
            "clamshell_mode",
            "allow",
            actor="user",
            detail={"enabled": self._clamshell_enabled, "inhibit_active": self._clamshell_block_fd is not None},
        )
        return True

    def _set_gsd_lid_actions(self, *, disable: bool) -> None:
        try:
            source = Gio.SettingsSchemaSource.get_default()
            if source is None or source.lookup(GSD_POWER_SCHEMA, True) is None:
                return
            gs = Gio.Settings.new(GSD_POWER_SCHEMA)
            if disable:
                if self._saved_lid_ac is None:
                    self._saved_lid_ac = gs.get_string("lid-close-ac-action")
                if self._saved_lid_battery is None:
                    self._saved_lid_battery = gs.get_string("lid-close-battery-action")
                gs.set_string("lid-close-ac-action", "nothing")
                gs.set_string("lid-close-battery-action", "nothing")
            else:
                if self._saved_lid_ac is not None:
                    gs.set_string("lid-close-ac-action", self._saved_lid_ac)
                    self._saved_lid_ac = None
                if self._saved_lid_battery is not None:
                    gs.set_string("lid-close-battery-action", self._saved_lid_battery)
                    self._saved_lid_battery = None
        except Exception as exc:
            self.audit.log("power", "gsd_lid_action", "deny", reason=str(exc), actor="system")

    def set_display_power_save(self, off: bool) -> bool:
        """Toggle screen off without locking session via org.gnome.Mutter.DisplayConfig."""
        mode = 1 if off else 0
        self._display_off = bool(off)
        bus = self._session_bus
        if bus is None:
            try:
                bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            except Exception:
                bus = None

        if bus is not None:
            try:
                bus.call_sync(
                    DISPLAY_CONFIG_BUS,
                    DISPLAY_CONFIG_PATH,
                    "org.freedesktop.DBus.Properties",
                    "Set",
                    GLib.Variant("(ssv)", (DISPLAY_CONFIG_IFACE, "PowerSaveMode", GLib.Variant("i", mode))),
                    None,
                    Gio.DBusCallFlags.NONE,
                    2000,
                    None,
                )
            except Exception as exc:
                self.audit.log("power", "display_power_save", "deny", reason=str(exc), actor="system")
                return False

        self.audit.log("power", "display_power_save", "allow", actor="user", detail={"off": self._display_off})
        return True
