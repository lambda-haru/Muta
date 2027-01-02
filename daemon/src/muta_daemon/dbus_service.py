"""Layer 3 D-Bus service (`org.muta.AiDesktop.Daemon`) built on Gio.DBus + GLib MainLoop."""

from __future__ import annotations

import base64
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Literal

from gi.repository import Gio, GLib

from .a11y import A11yService
from .agent_driver import (
    AgentDriverRegistry,
    has_provider_api_key,
    normalize_api_provider,
    set_provider_api_key,
)
from .audit import AuditLogger
from .capture import CaptureService, FallbackMockCaptureBackend, RawFrame
from .chat_store import ChatStore
from .compositor_client import COMPOSITOR_BUS_NAME, COMPOSITOR_IFACE, COMPOSITOR_OBJ_PATH, CompositorClient
from .console import ConsoleManager
from .errors import (
    ERR_APPROVAL_REQUIRED,
    ERR_BACKEND_UNAVAILABLE,
    ERR_INVALID_ARGUMENT,
    ERR_PAUSED_BY_USER,
    ERR_PERMISSION_DENIED,
    MutaError,
)
from .instructions import (
    ChatThreadInstructions,
    InstructionsEngine,
    compose_prompt,
    driver_kind_for,
    get_builtin_system_prompt,
    resolve_autonomous_mode,
    resolve_overlay_allowed,
)
from .overlay import InMemoryOverlayStore, normalize_overlay_items
from .policy import PolicyEngine, format_shortcut_keys, is_hard_protected_app
from .power import PowerManager
from .sandbox_app import SandboxAppManager
from .text_edit import apply_window_text_edits, slice_and_number_text, verify_pasted_text
from .thread_orchestrator import ChatThreadOrchestrator, thread_console_session_id
from .watchdog import AgentWatchdog

DAEMON_BUS_NAME = "org.muta.AiDesktop.Daemon"
DAEMON_OBJ_PATH = "/org/muta/AiDesktop/Daemon"
DAEMON_IFACE = "org.muta.AiDesktop.Daemon"

DAEMON_INTROSPECTION_XML = f"""
<node>
  <interface name='{DAEMON_IFACE}'>
    <!-- Flexible Policy Management -->
    <method name='GetPolicy'>
      <arg type='s' name='policy_json' direction='out'/>
    </method>
    <method name='UpdatePolicy'>
      <arg type='s' name='policy_json' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='SetPolicyProfile'>
      <arg type='s' name='profile' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='EvaluatePermission'>
      <arg type='s' name='action' direction='in'/>
      <arg type='a{{sv}}' name='context' direction='in'/>
      <arg type='s' name='decision' direction='out'/>
      <arg type='s' name='reason' direction='out'/>
    </method>
    <method name='LogGuiAudit'>
      <arg type='s' name='action' direction='in'/>
      <arg type='t' name='window_id' direction='in'/>
      <arg type='s' name='decision' direction='in'/>
      <arg type='s' name='detail_json' direction='in'/>
    </method>
    <method name='GetAllowedDirs'>
      <arg type='a(ss)' name='dirs' direction='out'/>
    </method>
    <method name='SetAllowedDirs'>
      <arg type='a(ss)' name='dirs' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>

    <!-- AT-SPI2 Accessibility -->
    <method name='GetA11ySnapshot'>
      <arg type='t' name='window_id' direction='in'/>
      <arg type='a{{sv}}' name='opts' direction='in'/>
      <arg type='s' name='snapshot_id' direction='out'/>
      <arg type='s' name='tree_json' direction='out'/>
      <arg type='b' name='truncated' direction='out'/>
    </method>
    <method name='ReadA11yText'>
      <arg type='t' name='window_id' direction='in'/>
      <arg type='a{{sv}}' name='opts' direction='in'/>
      <arg type='s' name='result_json' direction='out'/>
    </method>
    <method name='InvokeA11yAction'>
      <arg type='t' name='window_id' direction='in'/>
      <arg type='s' name='snapshot_id' direction='in'/>
      <arg type='s' name='ref_id' direction='in'/>
      <arg type='s' name='action' direction='in'/>
      <arg type='s' name='value' direction='in'/>
      <arg type='b' name='handled' direction='out'/>
    </method>
    <method name='GetA11yRefBounds'>
      <arg type='t' name='window_id' direction='in'/>
      <arg type='s' name='snapshot_id' direction='in'/>
      <arg type='s' name='ref_id' direction='in'/>
      <arg type='i' name='x' direction='out'/>
      <arg type='i' name='y' direction='out'/>
      <arg type='i' name='width' direction='out'/>
      <arg type='i' name='height' direction='out'/>
    </method>
    <method name='ListA11yWindows'>
      <arg type='s' name='windows_json' direction='out'/>
    </method>

    <!-- Capture / Zoom / SoM -->
    <method name='CaptureWindowPng'>
      <arg type='t' name='window_id' direction='in'/>
      <arg type='b' name='overlay_som' direction='in'/>
      <arg type='a{{sv}}' name='crop' direction='in'/>
      <arg type='s' name='result_json' direction='out'/>
    </method>

    <!-- Transparent Window Overlays -->
    <method name='SetWindowOverlay'>
      <arg type='t' name='window_id' direction='in'/>
      <arg type='s' name='mode' direction='in'/>
      <arg type='s' name='items_json' direction='in'/>
      <arg type='i' name='ttl_ms' direction='in'/>
      <arg type='s' name='result_json' direction='out'/>
    </method>
    <method name='ClearWindowOverlay'>
      <arg type='t' name='window_id' direction='in'/>
      <arg type='as' name='item_ids' direction='in'/>
      <arg type='s' name='result_json' direction='out'/>
    </method>
    <method name='ListWindowOverlays'>
      <arg type='t' name='window_id' direction='in'/>
      <arg type='s' name='result_json' direction='out'/>
    </method>

    <!-- Dedicated Console (bwrap + PTY) -->
    <method name='ConsoleExec'>
      <arg type='s' name='session_id' direction='in'/>
      <arg type='s' name='command' direction='in'/>
      <arg type='u' name='timeout_ms' direction='in'/>
      <arg type='i' name='exit_code' direction='out'/>
      <arg type='s' name='stdout' direction='out'/>
      <arg type='s' name='stderr' direction='out'/>
      <arg type='s' name='cwd' direction='out'/>
      <arg type='b' name='timed_out' direction='out'/>
    </method>
    <method name='ConsoleSendInput'>
      <arg type='s' name='session_id' direction='in'/>
      <arg type='s' name='data' direction='in'/>
    </method>
    <method name='ConsoleReadBuffer'>
      <arg type='s' name='session_id' direction='in'/>
      <arg type='u' name='since_seq' direction='in'/>
      <arg type='u' name='next_seq' direction='out'/>
      <arg type='s' name='text' direction='out'/>
    </method>
    <method name='ConsoleListSessions'>
      <arg type='s' name='sessions_json' direction='out'/>
    </method>
    <method name='ConsoleOpenExternalTerminal'>
      <arg type='s' name='session_id' direction='in'/>
      <arg type='s' name='wayland_display' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>

    <!-- Sandboxed GUI Handover & Process-Tree Ownership Tracking -->
    <method name='DetectWindowDirectory'>
      <arg type='t' name='window_id' direction='in'/>
      <arg type='i' name='pid' direction='in'/>
      <arg type='s' name='app_id' direction='in'/>
      <arg type='s' name='title' direction='in'/>
      <arg type='s' name='info_json' direction='out'/>
    </method>
    <method name='LaunchSandboxedApp'>
      <arg type='s' name='kind' direction='in'/>
      <arg type='s' name='target_dir' direction='in'/>
      <arg type='s' name='dir_mode' direction='in'/>
      <arg type='s' name='target_owner' direction='in'/>
      <arg type='t' name='original_window_id' direction='in'/>
      <arg type='s' name='wayland_display' direction='in'/>
      <arg type='s' name='source_app_id' direction='in'/>
      <arg type='s' name='instance_json' direction='out'/>
    </method>
    <method name='CheckSandboxBusy'>
      <arg type='s' name='sandbox_id' direction='in'/>
      <arg type='s' name='busy_json' direction='out'/>
    </method>
    <method name='CloseSandbox'>
      <arg type='s' name='sandbox_id' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='MatchWindowPid'>
      <arg type='i' name='pid' direction='in'/>
      <arg type='ai' name='ai_window_pids' direction='in'/>
      <arg type='s' name='match_json' direction='out'/>
    </method>
    <method name='ListSandboxes'>
      <arg type='s' name='sandboxes_json' direction='out'/>
    </method>

    <!-- Agent / Chat / Approval / Audit -->
    <method name='SubmitChat'>
      <arg type='s' name='text' direction='in'/>
      <arg type='at' name='attached_window_ids' direction='in'/>
    </method>
    <method name='SubmitChatToThread'>
      <arg type='s' name='thread_id' direction='in'/>
      <arg type='s' name='text' direction='in'/>
      <arg type='at' name='attached_window_ids' direction='in'/>
      <arg type='s' name='conflict_mode' direction='in'/>
      <arg type='s' name='result_json' direction='out'/>
    </method>
    <method name='QueueChatMessage'>
      <arg type='s' name='thread_id' direction='in'/>
      <arg type='s' name='text' direction='in'/>
      <arg type='s' name='result_json' direction='out'/>
    </method>
    <method name='CancelQueuedMessage'>
      <arg type='s' name='thread_id' direction='in'/>
      <arg type='s' name='item_id' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='SteerChatThread'>
      <arg type='s' name='thread_id' direction='in'/>
      <arg type='s' name='item_id' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='StopChatThread'>
      <arg type='s' name='thread_id' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='StopAllChats'>
      <arg type='u' name='stopped_count' direction='out'/>
    </method>
    <method name='GetThreadRuntimeStates'>
      <arg type='s' name='states_json' direction='out'/>
    </method>
    <method name='SetChatPinned'>
      <arg type='s' name='thread_id' direction='in'/>
      <arg type='b' name='pinned' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='GetChatThreadMessages'>
      <arg type='s' name='thread_id' direction='in'/>
      <arg type='i' name='before_index' direction='in'/>
      <arg type='u' name='limit' direction='in'/>
      <arg type='s' name='page_json' direction='out'/>
    </method>
    <method name='PruneExpiredChatThreads'>
      <arg type='as' name='deleted_ids' direction='out'/>
    </method>
    <method name='AskUser'>
      <arg type='s' name='thread_id' direction='in'/>
      <arg type='s' name='payload_json' direction='in'/>
      <arg type='s' name='response_json' direction='out'/>
    </method>
    <method name='ResolveUserQuestion'>
      <arg type='s' name='question_id' direction='in'/>
      <arg type='s' name='response_json' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='ReportAgentProgress'>
      <arg type='s' name='thread_id' direction='in'/>
      <arg type='s' name='message' direction='in'/>
      <arg type='s' name='kind' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='SetAgentDriver'>
      <arg type='s' name='driver_name' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='GetAgentDriver'>
      <arg type='s' name='driver_name' direction='out'/>
      <arg type='as' name='available' direction='out'/>
    </method>
    <method name='ListAgentModels'>
      <arg type='b' name='refresh' direction='in'/>
      <arg type='s' name='info_json' direction='out'/>
    </method>
    <method name='SetAgentModel'>
      <arg type='s' name='model_id' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='StopChat'/>
    <method name='ResetChatSession'/>
    <method name='ListChatThreads'>
      <arg type='s' name='threads_json' direction='out'/>
    </method>
    <method name='GetChatThread'>
      <arg type='s' name='thread_id' direction='in'/>
      <arg type='s' name='thread_json' direction='out'/>
    </method>
    <method name='CreateChatThread'>
      <arg type='s' name='thread_json' direction='out'/>
    </method>
    <method name='SelectChatThread'>
      <arg type='s' name='thread_id' direction='in'/>
      <arg type='s' name='thread_json' direction='out'/>
    </method>
    <method name='DeleteChatThread'>
      <arg type='s' name='thread_id' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='SetChatWindows'>
      <arg type='s' name='thread_id' direction='in'/>
      <arg type='s' name='windows_json' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='SetChatInstructions'>
      <arg type='s' name='thread_id' direction='in'/>
      <arg type='s' name='instructions_json' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='GetInstructions'>
      <arg type='s' name='instructions_json' direction='out'/>
    </method>
    <method name='UpdateInstructions'>
      <arg type='s' name='instructions_json' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='PreviewInstructions'>
      <arg type='b' name='boost_active' direction='in'/>
      <arg type='s' name='thread_id' direction='in'/>
      <arg type='s' name='preview_json' direction='out'/>
    </method>
    <method name='GetGlobalWindows'>
      <arg type='s' name='windows_json' direction='out'/>
    </method>
    <method name='SetGlobalWindows'>
      <arg type='s' name='windows_json' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='OpenSettings'>
      <arg type='s' name='page' direction='in'/>
      <arg type='s' name='wayland_display' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='GetGeminiApiKeyStatus'>
      <arg type='b' name='configured' direction='out'/>
    </method>
    <method name='SetGeminiApiKey'>
      <arg type='s' name='api_key' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='GetProviderApiKeyStatus'>
      <arg type='s' name='provider' direction='in'/>
      <arg type='b' name='configured' direction='out'/>
    </method>
    <method name='SetProviderApiKey'>
      <arg type='s' name='provider' direction='in'/>
      <arg type='s' name='api_key' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='TestAgentConnection'>
      <arg type='s' name='driver_name' direction='in'/>
      <arg type='s' name='result_json' direction='out'/>
    </method>
    <method name='RequestApproval'>
      <arg type='s' name='category' direction='in'/>
      <arg type='s' name='summary' direction='in'/>
      <arg type='a{{sv}}' name='detail' direction='in'/>
      <arg type='u' name='timeout_ms' direction='in'/>
      <arg type='b' name='approved' direction='out'/>
      <arg type='s' name='options_json' direction='out'/>
    </method>
    <method name='ResolveApproval'>
      <arg type='s' name='req_id' direction='in'/>
      <arg type='b' name='approved' direction='in'/>
      <arg type='s' name='options_json' direction='in'/>
    </method>
    <method name='GetAuditTail'>
      <arg type='u' name='limit' direction='in'/>
      <arg type='s' name='entries_json' direction='out'/>
    </method>

    <!-- Power & Watchdog (Step 4 hooks) -->
    <method name='SetClamshellMode'>
      <arg type='b' name='enabled' direction='in'/>
    </method>
    <method name='SetDisplayPowerSave'>
      <arg type='b' name='off' direction='in'/>
    </method>
    <method name='GetPowerState'>
      <arg type='b' name='clamshell' direction='out'/>
      <arg type='b' name='display_off' direction='out'/>
    </method>
    <method name='GetBoostState'>
      <arg type='b' name='active' direction='out'/>
      <arg type='b' name='paused' direction='out'/>
      <arg type='s' name='sandbox_mode' direction='out'/>
    </method>
    <method name='SetBoostState'>
      <arg type='b' name='active' direction='in'/>
      <arg type='b' name='paused' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='SetSessionLocked'>
      <arg type='b' name='locked' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='GetSessionState'>
      <arg type='b' name='session_locked' direction='out'/>
      <arg type='b' name='headless_fallback_active' direction='out'/>
    </method>
    <method name='LaunchApp'>
      <arg type='s' name='app_id' direction='in'/>
      <arg type='s' name='command' direction='in'/>
      <arg type='s' name='working_dir' direction='in'/>
      <arg type='s' name='wayland_display' direction='in'/>
      <arg type='s' name='result_json' direction='out'/>
    </method>
    <method name='RegisterAgent'>
      <arg type='s' name='agent_name' direction='in'/>
      <arg type='s' name='lease_id' direction='out'/>
    </method>
    <method name='Heartbeat'>
      <arg type='s' name='lease_id' direction='in'/>
    </method>
    <method name='BindConnectionToken'>
      <arg type='s' name='thread_token' direction='in'/>
      <arg type='b' name='ok' direction='out'/>
    </method>
    <method name='AccessUserClipboard'>
      <arg type='s' name='action' direction='in'/>
      <arg type='s' name='text' direction='in'/>
      <arg type='s' name='thread_token' direction='in'/>
      <arg type='s' name='result_json' direction='out'/>
    </method>
    <method name='WindowHostClipboardAction'>
      <arg type='t' name='window_id' direction='in'/>
      <arg type='s' name='action' direction='in'/>
      <arg type='s' name='text' direction='in'/>
      <arg type='b' name='select_all' direction='in'/>
      <arg type='s' name='thread_token' direction='in'/>
      <arg type='s' name='result_json' direction='out'/>
    </method>

    <signal name='PolicyChanged'>
      <arg type='s' name='policy_json'/>
    </signal>
    <signal name='InstructionsChanged'>
      <arg type='s' name='instructions_json'/>
    </signal>
    <signal name='ChatMessagePosted'>
      <arg type='s' name='role'/>
      <arg type='s' name='text'/>
      <arg type='s' name='meta_json'/>
    </signal>
    <signal name='ThreadStateChanged'>
      <arg type='s' name='thread_id'/>
      <arg type='s' name='state_json'/>
    </signal>
    <signal name='UserQuestionRequested'>
      <arg type='s' name='question_id'/>
      <arg type='s' name='thread_id'/>
      <arg type='s' name='payload_json'/>
    </signal>
    <signal name='UserQuestionResolved'>
      <arg type='s' name='question_id'/>
      <arg type='s' name='thread_id'/>
    </signal>
    <signal name='BoostStateChanged'>
      <arg type='b' name='active'/>
      <arg type='b' name='paused'/>
      <arg type='s' name='sandbox_mode'/>
    </signal>
    <signal name='PowerStateChanged'>
      <arg type='b' name='clamshell'/>
      <arg type='b' name='display_off'/>
    </signal>
  </interface>
</node>
"""


class PendingApproval:
    def __init__(self, req_id: str) -> None:
        self.req_id = req_id
        self.event = threading.Event()
        self.approved = False
        self.options: dict[str, Any] = {}


class _AutoCaptureBackend:
    """Uses Layer 1/2 Mutter memfd capture when Compositor is available, else fallback mock (headless tests only)."""

    def __init__(
        self,
        compositor_getter: Any,
        fallback: FallbackMockCaptureBackend,
        headless_allowed_getter: Any = None,
        session_locked_getter: Any = None,
    ) -> None:
        self._get_compositor = compositor_getter
        self._fallback = fallback
        self._headless_allowed = headless_allowed_getter
        self._session_locked = session_locked_getter

    def capture(self, window_id: int, crop: dict | None = None) -> RawFrame:
        if self._session_locked is not None and self._session_locked():
            raise MutaError(
                ERR_PAUSED_BY_USER,
                "ERR_PAUSED_BY_USER: Desktop session is locked",
            )
        comp: CompositorClient = self._get_compositor()
        if comp.is_available():
            try:
                return comp.capture_window_memfd(window_id, crop=crop)
            except MutaError as exc:
                if exc.code != ERR_BACKEND_UNAVAILABLE:
                    raise
                return self._fallback.capture(window_id, crop=crop)
        if self._headless_allowed is not None and not self._headless_allowed():
            raise MutaError(
                ERR_BACKEND_UNAVAILABLE,
                "ERR_BACKEND_UNAVAILABLE: Window capture backend unavailable (session locked or compositor offline)",
            )
        return self._fallback.capture(window_id, crop=crop)


_TRUSTED_UI_BUS_NAMES: tuple[str, ...] = (
    COMPOSITOR_BUS_NAME,
    "org.gnome.Shell",
    "org.muta.AiDesktop.Settings",
    DAEMON_BUS_NAME,
)

# Management/privileged D-Bus methods restricted to verified GNOME Shell / muta-settings callers (SEC-10).
_PRIVILEGED_DBUS_METHODS: frozenset[str] = frozenset({
    "UpdatePolicy",
    "SetPolicyProfile",
    "SetAllowedDirs",
    "ResolveApproval",
    "SetBoostState",
    "SetSessionLocked",
    "SetGeminiApiKey",
    "SetProviderApiKey",
    "OpenSettings",
    "SetAgentDriver",
    "SetAgentModel",
    "TestAgentConnection",
    "SetClamshellMode",
    "SetDisplayPowerSave",
    "ConsoleOpenExternalTerminal",
    "LaunchSandboxedApp",
    "CloseSandbox",
    "SubmitChat",
    "SubmitChatToThread",
    "QueueChatMessage",
    "CancelQueuedMessage",
    "SteerChatThread",
    "StopChat",
    "StopChatThread",
    "StopAllChats",
    "GetThreadRuntimeStates",
    "ResetChatSession",
    "CreateChatThread",
    "SelectChatThread",
    "DeleteChatThread",
    "SetChatPinned",
    "GetChatThreadMessages",
    "PruneExpiredChatThreads",
    "ResolveUserQuestion",
    "SetChatWindows",
    "SetChatInstructions",
    "GetInstructions",
    "UpdateInstructions",
    "PreviewInstructions",
    "SetGlobalWindows",
})

_XKB_KEY_MAP: dict[str, int] = {
    "return": 0xFF0D, "enter": 0xFF0D, "tab": 0xFF09, "escape": 0xFF1B, "esc": 0xFF1B,
    "backspace": 0xFF08, "delete": 0xFFFF, "space": 0x0020,
    "up": 0xFF52, "down": 0xFF54, "left": 0xFF51, "right": 0xFF53,
    "home": 0xFF50, "end": 0xFF57, "page_up": 0xFF55, "page_down": 0xFF56,
    "control_l": 0xFFE3, "control_r": 0xFFE4, "ctrl": 0xFFE3, "control": 0xFFE3,
    "shift_l": 0xFFE1, "shift_r": 0xFFE2, "shift": 0xFFE1,
    "alt_l": 0xFFE9, "alt_r": 0xFFEA, "alt": 0xFFE9,
    "super_l": 0xFFEB, "super_r": 0xFFEC, "super": 0xFFEB, "meta_l": 0xFFE7,
    "f1": 0xFFBE, "f2": 0xFFBF, "f3": 0xFFC0, "f4": 0xFFC1,
    "f5": 0xFFC2, "f6": 0xFFC3, "f7": 0xFFC4, "f8": 0xFFC5,
    "f9": 0xFFC6, "f10": 0xFFC7, "f11": 0xFFC8, "f12": 0xFFC9,
}


def _resolve_xkb_keyval(key: Any) -> int:
    if isinstance(key, int):
        return key
    s = str(key or "").strip()
    if not s:
        return 0
    low = s.lower()
    if low in _XKB_KEY_MAP:
        return _XKB_KEY_MAP[low]
    if low.startswith("0x"):
        try:
            return int(low, 16)
        except ValueError:
            pass
    if len(s) == 1:
        return ord(s)
    return ord(s[0])


class MutaDaemonService:
    """Core Layer 3 daemon object exposed over Session D-Bus."""

    def __init__(
        self,
        *,
        policy: PolicyEngine | None = None,
        instructions: InstructionsEngine | None = None,
        audit: AuditLogger | None = None,
        chat_store_path: Path | None = None,
        use_bwrap: bool = True,
        enforce_dbus_caller_auth: bool = True,
        allow_headless_fallback: bool = False,
    ) -> None:
        self.policy = policy or PolicyEngine()
        self.instructions = instructions or InstructionsEngine(
            path=self.policy.path.parent / "instructions.toml"
        )
        self.audit = audit or AuditLogger()
        self.chats = ChatStore(path=chat_store_path)
        self.console = ConsoleManager(self.policy, self.audit, use_bwrap=use_bwrap)
        self.a11y = A11yService()
        self.sandbox_apps = SandboxAppManager(
            self.policy,
            self.audit,
            a11y=self.a11y,
            on_mounts_changed=self.console.refresh_sandbox_mounts,
        )
        self._boost_active = False
        self._boost_paused = False
        self._session_locked = False
        self._compositor_ever_seen = False
        self._allow_headless_fallback = bool(allow_headless_fallback)
        self._enforce_dbus_caller_auth = enforce_dbus_caller_auth
        self.console.set_extra_dirs_provider(self._console_extra_dirs)
        self.console.set_use_bwrap_provider(self._console_use_bwrap)
        self.console.set_path_approval_callback(self._approve_console_path)
        self.console.set_command_approval_callback(self._approve_console_command)
        self.console.set_network_approval_callback(self._approve_console_network)
        self.agents = AgentDriverRegistry(use_bwrap=use_bwrap)
        self.compositor = CompositorClient()
        self.capture = CaptureService(
            _AutoCaptureBackend(
                lambda: self.compositor,
                FallbackMockCaptureBackend(),
                headless_allowed_getter=self._is_headless_fallback_active,
                session_locked_getter=lambda: self._session_locked,
            )
        )
        self.overlays = InMemoryOverlayStore()
        self.power = PowerManager(self.audit, on_prepare_for_sleep=self._on_prepare_for_sleep)
        self.watchdog = AgentWatchdog(self.audit, self.compositor)

        self._conn: Gio.DBusConnection | None = None
        self._reg_id: int = 0
        self._owner_id: int = 0
        self._signal_sub_ids: list[int] = []
        self._ttl_timer_id: int = 0
        self._pending_approvals: dict[str, PendingApproval] = {}
        self._approval_lock = threading.Lock()
        self._seat1_lock = threading.RLock()
        self._sender_pid_cache: dict[str, int] = {}
        self._sender_thread_bindings: dict[str, tuple[str, str]] = {}
        self._sender_cache_lock = threading.Lock()

        self.orchestrator = ChatThreadOrchestrator(
            policy=self.policy,
            instructions=self.instructions,
            chats=self.chats,
            agents=self.agents,
            compositor_getter=lambda: self.compositor,
            boost_state_getter=lambda: (self._boost_active, self._boost_paused),
            desktop_blocked_getter=self._is_desktop_gui_blocked,
            tool_executor_factory=lambda tid: (
                lambda tool_name, tool_args, _tid=tid: self._execute_agent_tool(
                    tool_name, tool_args, thread_id=_tid
                )
            ),
            emit_chat_message=self._emit_chat_message,
            emit_thread_state=self._emit_thread_state_changed,
            emit_question_requested=self._emit_user_question_requested,
            emit_question_resolved=self._emit_user_question_resolved,
        )

        self.policy.add_listener(self._emit_policy_changed)
        self.policy.add_listener(self._sync_agent_from_policy)
        self.instructions.add_listener(self._emit_instructions_changed)
        # Apply any persisted agent driver/model/base_url/timeout from policy.toml
        self._sync_agent_from_policy(self.policy.config)
        # Wire native Muta tool executor for all direct API drivers
        for api_name in ("gemini-api", "claude-api", "openai-compat"):
            drv = self.agents.get(api_name)
            if drv is not None and hasattr(drv, "set_tool_executor"):
                drv.set_tool_executor(self._execute_agent_tool)
        # Initial inactivity TTL cleanup on startup
        self._prune_expired_chats()

    def _console_extra_dirs(self) -> list[tuple[str, str]]:
        mounts = list(self.sandbox_apps.active_mounts())
        if self._boost_active and self.policy.config.boost.sandbox_mode == "home_plus_policy":
            mounts.append((str(Path.home().resolve()), "rw"))
        return mounts

    def _console_use_bwrap(self) -> bool:
        if self._boost_active and self.policy.config.boost.sandbox_mode == "unrestricted":
            return False
        return True

    def _compositor_live(self) -> bool:
        avail = self.compositor.is_available()
        if avail:
            self._compositor_ever_seen = True
        return bool(avail and not self._session_locked)

    def _is_headless_fallback_active(self) -> bool:
        return bool(
            self._allow_headless_fallback
            and not self._session_locked
            and not self._compositor_ever_seen
        )

    def _is_desktop_gui_blocked(self) -> bool:
        if self._session_locked:
            return True
        if self._compositor_live():
            return False
        return not self._is_headless_fallback_active()

    def set_session_locked(self, locked: bool, *, source: str = "compositor") -> None:
        prev = self._session_locked
        self._session_locked = bool(locked)
        if source == "compositor":
            self._compositor_ever_seen = True
        if prev != self._session_locked:
            self.audit.log(
                "session",
                "lock_changed",
                "allow",
                actor="system",
                detail={"locked": self._session_locked, "source": source},
            )
        self.orchestrator.notify_window_or_boost_changed()

    def _require_compositor_or_headless(self, *, action_label: str, window_id: int = 0) -> bool:
        """Return True if live Compositor is ready; False if explicit headless test mode; else fail-close (SEC-14)."""
        if self._compositor_live():
            return True
        if self._session_locked or self._compositor_ever_seen:
            self.audit.log(
                "gui",
                action_label,
                "deny",
                detail={"window_id": window_id, "reason": "session_locked"},
            )
            raise MutaError(
                ERR_PAUSED_BY_USER,
                "ERR_PAUSED_BY_USER: Desktop session is locked or compositor is unavailable",
            )
        if not self._allow_headless_fallback:
            self.audit.log(
                "gui",
                action_label,
                "deny",
                detail={"window_id": window_id, "reason": "compositor_unavailable"},
            )
            raise MutaError(
                ERR_BACKEND_UNAVAILABLE,
                "ERR_BACKEND_UNAVAILABLE: Compositor service is unavailable",
            )
        return False

    def _collect_excluded_a11y_windows(self, target_window_id: int = 0) -> list[dict[str, Any]]:
        """Collect all non-readable, denied, or protected windows so AT-SPI2 never falls back to them (SEC-09/SEC-13/SEC-18)."""
        if not self._compositor_live():
            return []
        excluded: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        privacy_ids = self.orchestrator.handoff_privacy_window_ids()
        for w in self.compositor.list_excluded_windows():
            wid = int(w.get("id") or 0)
            if wid > 0 and wid == target_window_id and wid not in privacy_ids:
                continue
            if wid > 0:
                seen_ids.add(wid)
            raw_geom = w.get("geometry")
            geom = [int(v) for v in raw_geom] if isinstance(raw_geom, (list, tuple)) and len(raw_geom) == 4 else None
            excluded.append({
                "id": wid,
                "pid": int(w.get("pid") or 0),
                "title": str(w.get("title") or ""),
                "app_id": str(w.get("app_id") or ""),
                "geometry": geom,
            })
        for w in self.compositor.list_windows():
            wid = int(w.get("id") or 0)
            if (wid > 0 and wid == target_window_id and wid not in privacy_ids) or (wid > 0 and wid in seen_ids):
                continue
            app_id = str(w.get("app_id") or "")
            owner = str(w.get("owner") or "OWNER_USER")
            readable = bool(w.get("readable", False))
            if (
                (wid > 0 and wid in privacy_ids)
                or is_hard_protected_app(app_id)
                or (
                    self.policy.evaluate(
                        "window.read",
                        {"app_id": app_id, "owner": owner, "readable": readable},
                    ).decision
                    == "deny"
                )
            ):
                raw_geom = w.get("geometry")
                geom = (
                    [int(v) for v in raw_geom]
                    if isinstance(raw_geom, (list, tuple)) and len(raw_geom) == 4
                    else None
                )
                excluded.append({
                    "id": wid,
                    "pid": int(w.get("pid") or 0),
                    "title": str(w.get("title") or ""),
                    "app_id": app_id,
                    "geometry": geom,
                })
        return excluded

    def _get_sender_pid(self, sender: str) -> int:
        if not sender or self._conn is None:
            return 0
        with self._sender_cache_lock:
            cached = self._sender_pid_cache.get(sender)
        if cached is not None:
            return cached
        pid = 0
        try:
            res = self._conn.call_sync(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus",
                "GetConnectionUnixProcessID",
                GLib.Variant("(s)", (sender,)),
                GLib.VariantType("(u)"),
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
            if res is not None:
                pid = int(res.unpack()[0])
        except Exception:
            pid = 0
        if pid > 0:
            with self._sender_cache_lock:
                self._sender_pid_cache[sender] = pid
        return pid

    def _resolve_caller_thread(self, sender: str, explicit_token: Any = None) -> str | None:
        """Resolve verified thread_id for a D-Bus caller via xdg-dbus-proxy PID or MUTA_THREAD_TOKEN (SEC-17)."""
        proxy_tid: str | None = None
        peer_pid = self._get_sender_pid(sender)
        if peer_pid > 0:
            with self.orchestrator._lock:
                proxy_tid = self.orchestrator._active_proxies.get(peer_pid)

        tok = str(explicit_token or "").strip()
        if tok:
            tok_tid = self.orchestrator.resolve_thread_token(tok)
            if tok_tid is None:
                self.audit.log(
                    "dbus_auth",
                    "thread_token",
                    "deny",
                    detail={"sender": sender, "reason": "invalid_or_expired_token"},
                )
                raise MutaError(
                    ERR_PERMISSION_DENIED,
                    "ERR_PERMISSION_DENIED: Invalid or expired MUTA_THREAD_TOKEN",
                )
            if proxy_tid and tok_tid != proxy_tid:
                self.audit.log(
                    "dbus_auth",
                    "thread_token",
                    "deny",
                    detail={"sender": sender, "reason": "proxy_token_mismatch"},
                )
                raise MutaError(
                    ERR_PERMISSION_DENIED,
                    "ERR_PERMISSION_DENIED: MUTA_THREAD_TOKEN does not match sandbox proxy",
                )
            return tok_tid

        if proxy_tid:
            return proxy_tid

        if sender:
            with self._sender_cache_lock:
                bound = self._sender_thread_bindings.get(sender)
            if bound is not None:
                b_tid, b_tok = bound
                resolved = self.orchestrator.resolve_thread_token(b_tok)
                if resolved == b_tid:
                    return b_tid
                # Token expired after thread finished; fail-close stale bound connection
                self.audit.log(
                    "dbus_auth",
                    "bound_thread_token",
                    "deny",
                    detail={"sender": sender, "reason": "expired_bound_token"},
                )
                raise MutaError(
                    ERR_PERMISSION_DENIED,
                    "ERR_PERMISSION_DENIED: Bound thread token has expired",
                )
        return None

    def _ensure_window_access(
        self,
        thread_id: str | None,
        window_id: int,
        *,
        write: bool,
        action_label: str,
    ) -> None:
        ok, reason = self.orchestrator.authorize_window_access(thread_id, window_id, write=write)
        if not ok:
            self.audit.log(
                "gui",
                action_label,
                "deny",
                detail={"window_id": window_id, "thread_id": thread_id or "", "reason": reason},
            )
            raise MutaError(ERR_PERMISSION_DENIED, f"ERR_PERMISSION_DENIED: {reason}")

    def _ensure_console_access(self, thread_id: str | None, session_id: str, *, action_label: str) -> None:
        ok, reason = self.orchestrator.authorize_console_session(thread_id, session_id)
        if not ok:
            self.audit.log(
                "console",
                action_label,
                "deny",
                detail={"session_id": session_id, "thread_id": thread_id or "", "reason": reason},
            )
            raise MutaError(ERR_PERMISSION_DENIED, f"ERR_PERMISSION_DENIED: {reason}")

    def _filter_console_sessions(self, thread_id: str | None) -> list[dict[str, Any]]:
        sessions = self.console.list_sessions()
        tid = (thread_id or "").strip()
        if not tid:
            return sessions
        allowed_sid = thread_console_session_id(tid)
        return [
            s
            for s in sessions
            if not str(s.get("session_id") or "").startswith("thread_")
            or str(s.get("session_id") or "") == allowed_sid
        ]

    def _cancel_all_pending_approvals(self) -> None:
        with self._approval_lock:
            items = list(self._pending_approvals.values())
            self._pending_approvals.clear()
        for pending in items:
            pending.approved = False
            pending.options = {"cancelled": "true"}
            pending.event.set()

    def _ensure_user_clipboard_approved(
        self,
        *,
        mode: str,
        summary: str,
        thread_id: str | None = None,
        window_id: int = 0,
    ) -> None:
        """Enforce explicit user approval ('今回のみ許可' / 'このスレッド中は許可') before any seat0 St.Clipboard access (SEC-19)."""
        pol_act = "gui.clipboard_write" if mode in ("write", "set", "paste") else "gui.clipboard_read"
        ev = self.policy.evaluate(pol_act, {})
        if ev.decision == "deny":
            self.audit.log("gui", "user_clipboard", "deny", detail={"mode": mode, "reason": ev.reason})
            raise MutaError(ERR_PERMISSION_DENIED, f"ERR_PERMISSION_DENIED: {ev.reason}")

        if thread_id and self.orchestrator.is_user_clipboard_approved_for_thread(thread_id):
            return

        if not self._compositor_live():
            self.audit.log("gui", "user_clipboard", "ask", detail={"mode": mode, "reason": "compositor_offline"})
            raise MutaError(
                ERR_APPROVAL_REQUIRED,
                "ERR_APPROVAL_REQUIRED: Accessing user clipboard requires interactive user approval",
            )

        cancel_ev = self.orchestrator.get_active_cancel_event(thread_id)
        approved, opts = self._call_approval_sync(
            "gui.user_clipboard",
            summary,
            {
                "mode": mode,
                "window_id": str(window_id) if window_id > 0 else "",
                "allow_thread_option": "true",
                "has_thread": "true" if thread_id else "false",
            },
            timeout_ms=60000,
            cancel_event=cancel_ev,
        )
        if not approved:
            self.audit.log(
                "gui",
                "user_clipboard",
                "deny",
                detail={"mode": mode, "window_id": window_id, "reason": "User denied"},
            )
            raise MutaError(
                ERR_PERMISSION_DENIED,
                "ERR_PERMISSION_DENIED: User denied access to user clipboard",
            )
        if thread_id and str(opts.get("scope") or "").strip().lower() == "thread":
            self.orchestrator.set_user_clipboard_approved_for_thread(thread_id, True)

    def _handle_access_user_clipboard(
        self,
        action: str,
        text: str = "",
        *,
        thread_id: str | None = None,
    ) -> dict[str, Any]:
        norm = (action or "read").strip().lower()
        is_write = norm in ("write", "set")
        self._require_compositor_or_headless(
            action_label="user_clipboard.write" if is_write else "user_clipboard.read"
        )
        summary = (
            "ユーザーのクリップボード (seat0) への書き込みを許可しますか？"
            if is_write
            else "ユーザーのクリップボード (seat0) の読み取りを許可しますか？"
        )
        self._ensure_user_clipboard_approved(
            mode="write" if is_write else "read",
            summary=summary,
            thread_id=thread_id,
        )
        if is_write:
            if self._compositor_live():
                self.compositor.set_user_clipboard(text)
            self.audit.log(
                "gui",
                "user_clipboard.write",
                "allow",
                detail={"bytes": len(text.encode("utf-8")), "thread_id": thread_id or ""},
            )
            return {"ok": True, "scope": "user", "bytes": len(text.encode("utf-8"))}

        val = self.compositor.get_user_clipboard() if self._compositor_live() else ""
        self.audit.log(
            "gui",
            "user_clipboard.read",
            "allow",
            detail={"bytes": len(val.encode("utf-8")), "thread_id": thread_id or ""},
        )
        return {"text": val, "scope": "user"}

    def _handle_window_host_clipboard(
        self,
        window_id: int,
        action: str,
        text: str = "",
        select_all: bool = False,
        *,
        thread_id: str | None = None,
    ) -> dict[str, Any]:
        wid = int(window_id)
        norm = (action or "copy").strip().lower()
        is_paste = norm in ("paste", "commit", "write")
        comp_avail = self._require_compositor_or_headless(
            action_label=f"xwayland_clipboard.{norm}", window_id=wid
        )
        self._ensure_window_access(thread_id, wid, write=True, action_label=f"xwayland_clipboard.{norm}")
        win_meta = self.compositor.get_window_by_id(wid) if comp_avail else None
        if comp_avail and win_meta is None:
            raise MutaError(ERR_PERMISSION_DENIED, f"Window {wid} is not accessible to AI")
        app_id = str(win_meta.get("app_id") or "") if win_meta else ""
        win_title = str(win_meta.get("title") or app_id or f"#{wid}") if win_meta else f"#{wid}"
        owner = str(win_meta.get("owner") or "OWNER_AI") if win_meta else "OWNER_AI"
        readable = bool(win_meta.get("readable", True)) if win_meta else True

        if not is_paste:
            self._enforce_window_read_policy(
                wid, app_id, owner, readable, action_label="xwayland_clipboard.copy"
            )
        self._check_agent_input_target(wid, action_label=f"xwayland_clipboard.{norm}", thread_id=thread_id)

        summary = (
            f"X11ウィンドウ「{win_title[:36]}」への貼り付けのため、一時的なクリップボード退避・復元を許可しますか？"
            if is_paste
            else f"X11ウィンドウ「{win_title[:36]}」からのテキスト取得のため、一時的なクリップボード退避・復元を許可しますか？"
        )
        self._ensure_user_clipboard_approved(
            mode="paste" if is_paste else "copy",
            summary=summary,
            thread_id=thread_id,
            window_id=wid,
        )

        with self._seat1_lock:
            self._ensure_window_access(thread_id, wid, write=True, action_label=f"xwayland_clipboard.{norm}")
            if is_paste:
                self.compositor.commit_text_host_clipboard(wid, text)
                self.audit.log(
                    "gui",
                    "xwayland_clipboard.paste",
                    "allow",
                    detail={"window_id": wid, "chars": len(text), "thread_id": thread_id or ""},
                )
                return {"ok": True}
            copied = self.compositor.copy_text_from_window_host_clipboard(wid, select_all=select_all)
            self.audit.log(
                "gui",
                "xwayland_clipboard.copy",
                "allow",
                detail={"window_id": wid, "select_all": select_all, "chars": len(copied), "thread_id": thread_id or ""},
            )
            return {"text": copied}

    def _commit_window_text_for_agent(self, wid: int, text: str, *, thread_id: str | None = None) -> None:
        try:
            with self._seat1_lock:
                self.compositor.commit_text(wid, text)
        except MutaError as exc:
            if exc.code != ERR_APPROVAL_REQUIRED:
                raise
            self._handle_window_host_clipboard(wid, "paste", text, False, thread_id=thread_id)

    def _copy_window_text_for_agent(
        self, wid: int, *, select_all: bool = False, thread_id: str | None = None
    ) -> str:
        try:
            with self._seat1_lock:
                return self.compositor.copy_text_from_window(wid, select_all=select_all)
        except MutaError as exc:
            if exc.code != ERR_APPROVAL_REQUIRED:
                raise
            res = self._handle_window_host_clipboard(wid, "copy", "", select_all, thread_id=thread_id)
            return str(res.get("text") or "")

    def _effective_overlay_allowed(self, thread_id: str | None = None) -> bool:
        default_allowed = bool(self.policy.config.windows.ai_overlay_default)
        tdict = self.chats.get_thread(thread_id)
        if tdict is None:
            return default_allowed
        tinst = ChatThreadInstructions.from_dict(tdict.get("instructions"), strict=False)
        return resolve_overlay_allowed(default_allowed, tinst)

    def _validate_overlay_image_path(self, target: Path) -> None:
        """Enforce filesystem sandbox & sensitive-$HOME masking when loading an overlay image from disk."""
        resolved = target.resolve(strict=False)
        cfg = self.policy.config
        home_resolved = Path.home().resolve()

        # Always protect Muta's own secrets directory even in unrestricted Boost mode
        muta_secrets = (home_resolved / ".config" / "muta" / "secrets").resolve(strict=False)
        if resolved == muta_secrets or muta_secrets in resolved.parents:
            raise MutaError(ERR_PERMISSION_DENIED, f"Access to protected path '{resolved}' is denied")

        if self._boost_active and cfg.boost.sandbox_mode == "unrestricted":
            return

        if cfg.windows.mask_sensitive_home_dirs:
            for rel in cfg.windows.sensitive_home_dirs:
                rel_clean = rel.strip().lstrip("/")
                if not rel_clean:
                    continue
                sp = (home_resolved / rel_clean).resolve(strict=False)
                if resolved == sp or sp in resolved.parents:
                    raise MutaError(
                        ERR_PERMISSION_DENIED,
                        f"Access to masked sensitive path '{resolved}' is denied",
                    )

        ev = self.policy.evaluate("console.path", {"path": str(resolved), "write": False})
        if ev.decision == "deny":
            raise MutaError(ERR_PERMISSION_DENIED, ev.reason)
        if ev.decision == "allow":
            return

        for extra_dir, _mode in self._console_extra_dirs():
            ep = Path(os.path.expanduser(extra_dir)).resolve(strict=False)
            if resolved == ep or ep in resolved.parents:
                return

        raise MutaError(
            ERR_PERMISSION_DENIED,
            f"Image path '{resolved}' is outside allowed directories; use image_base64/svg or an allowed folder",
        )

    def _enforce_overlay_permission(
        self,
        window_id: int,
        *,
        require_enabled: bool,
        action_label: str,
        thread_id: str | None = None,
    ) -> dict[str, Any]:
        """Validate window visibility, hard-protected apps, and overlay toggle."""
        comp_avail = self._require_compositor_or_headless(
            action_label=action_label, window_id=window_id
        )
        if window_id > 0:
            self._ensure_window_access(
                thread_id,
                window_id,
                write=require_enabled or action_label in ("overlay.remove", "overlay.clear"),
                action_label=action_label,
            )
        win_meta = self.compositor.get_window_by_id(window_id) if (comp_avail and window_id > 0) else None
        if comp_avail and window_id > 0 and win_meta is None:
            self.audit.log("gui", action_label, "deny", detail={"window_id": window_id, "reason": "window_not_readable"})
            raise MutaError(ERR_PERMISSION_DENIED, f"Window {window_id} is not visible to AI")

        app_id = str(win_meta.get("app_id") or "") if win_meta else ""
        owner = str(win_meta.get("owner") or "OWNER_AI") if win_meta else "OWNER_AI"
        readable = bool(win_meta.get("readable", True)) if win_meta else True

        if require_enabled:
            overlay_enabled = self._effective_overlay_allowed(thread_id)
            ev = self.policy.evaluate(
                "gui.overlay",
                {
                    "app_id": app_id,
                    "owner": owner,
                    "readable": readable,
                    "overlay_enabled": overlay_enabled,
                },
            )
            if ev.decision == "deny":
                self.audit.log(
                    "gui",
                    action_label,
                    "deny",
                    detail={"window_id": window_id, "app_id": app_id, "reason": ev.reason},
                )
                raise MutaError(ERR_PERMISSION_DENIED, ev.reason)
            if ev.decision == "ask":
                ok_appr, _ = self._request_approval_sync(
                    "gui.overlay",
                    f"Allow AI to draw transparent overlay on '{app_id or window_id}'?",
                    {"window_id": window_id, "app_id": app_id, "reason": ev.reason},
                )
                if not ok_appr:
                    self.audit.log(
                        "gui",
                        action_label,
                        "deny",
                        detail={"window_id": window_id, "app_id": app_id, "reason": "User denied"},
                    )
                    raise MutaError(ERR_PERMISSION_DENIED, "User denied window overlay")
        elif window_id > 0:
            ev = self.policy.evaluate(
                "window.read",
                {"app_id": app_id, "owner": owner, "readable": readable},
            )
            if ev.decision == "deny":
                self.audit.log(
                    "gui",
                    action_label,
                    "deny",
                    detail={"window_id": window_id, "app_id": app_id, "reason": ev.reason},
                )
                raise MutaError(ERR_PERMISSION_DENIED, ev.reason)

        return {"app_id": app_id, "owner": owner, "readable": readable}

    def _handle_set_window_overlay(
        self,
        window_id: int,
        mode: str,
        raw_items: Any,
        *,
        ttl_ms: int | None = None,
        thread_id: str | None = None,
    ) -> dict[str, Any]:
        wid = int(window_id)
        if wid <= 0:
            raise MutaError(ERR_INVALID_ARGUMENT, "window_id must be a positive integer for set/add")
        norm_mode = str(mode or "set").strip().lower()
        if norm_mode == "upsert":
            norm_mode = "add"
        if norm_mode not in ("set", "add"):
            raise MutaError(ERR_INVALID_ARGUMENT, f"Invalid overlay mode '{mode}' (expected 'set' or 'add')")

        meta = self._enforce_overlay_permission(
            wid, require_enabled=True, action_label=f"overlay.{norm_mode}", thread_id=thread_id
        )
        default_ttl = int(ttl_ms) if (ttl_ms is not None and int(ttl_ms) > 0) else None
        normalized = normalize_overlay_items(
            raw_items,
            default_ttl_ms=default_ttl,
            path_validator=self._validate_overlay_image_path,
        )

        if self.compositor.is_available():
            res = self.compositor.set_window_overlay(wid, norm_mode, json.dumps(normalized, ensure_ascii=False))
        else:
            res = self.overlays.set_items(wid, normalized, mode=norm_mode)

        self.audit.log(
            "gui",
            f"overlay.{norm_mode}",
            "allow",
            detail={
                "window_id": wid,
                "app_id": meta["app_id"],
                "item_count": len(normalized),
                "types": sorted({str(it.get("type")) for it in normalized}),
            },
        )
        return res

    def _handle_clear_window_overlay(
        self,
        window_id: int,
        item_ids: list[str] | None = None,
        *,
        thread_id: str | None = None,
    ) -> dict[str, Any]:
        wid = int(window_id)
        if wid < 0:
            raise MutaError(ERR_INVALID_ARGUMENT, "window_id must be >= 0")
        clean_ids = [str(x).strip() for x in (item_ids or []) if str(x).strip()]

        # SEC-17: If a thread calls ClearWindowOverlay(0), clear only windows writable by that thread
        if wid == 0 and thread_id:
            if self.compositor.is_available():
                cleared_wins = 0
                cleared_items = 0
                for w in self.compositor.list_windows():
                    cand_wid = int(w.get("id") or 0)
                    if cand_wid <= 0:
                        continue
                    ok_w, _ = self.orchestrator.authorize_window_access(thread_id, cand_wid, write=True)
                    if not ok_w:
                        continue
                    sub = self.compositor.clear_window_overlay(cand_wid, clean_ids)
                    sub_cleared = int(sub.get("cleared_items") or 0)
                    if sub_cleared > 0:
                        cleared_wins += 1
                        cleared_items += sub_cleared
                res: dict[str, Any] = {
                    "ok": True,
                    "window_id": 0,
                    "cleared_windows": cleared_wins,
                    "cleared_items": cleared_items,
                    "remaining_count": 0,
                }
            else:
                res = self.overlays.clear(0, clean_ids)
            self.audit.log(
                "gui",
                "overlay.remove" if clean_ids else "overlay.clear",
                "allow",
                detail={"window_id": 0, "thread_id": thread_id, "item_ids": clean_ids},
            )
            return res

        meta = self._enforce_overlay_permission(
            wid,
            require_enabled=False,
            action_label="overlay.remove" if clean_ids else "overlay.clear",
            thread_id=thread_id,
        )
        if self.compositor.is_available():
            res = self.compositor.clear_window_overlay(wid, clean_ids)
        else:
            res = self.overlays.clear(wid, clean_ids)
        self.audit.log(
            "gui",
            "overlay.remove" if clean_ids else "overlay.clear",
            "allow",
            detail={"window_id": wid, "app_id": meta["app_id"], "item_ids": clean_ids},
        )
        return res

    def _handle_list_window_overlays(
        self, window_id: int = 0, *, thread_id: str | None = None
    ) -> dict[str, Any]:
        wid = int(window_id)
        if wid < 0:
            raise MutaError(ERR_INVALID_ARGUMENT, "window_id must be >= 0")
        if wid > 0:
            self._enforce_overlay_permission(
                wid, require_enabled=False, action_label="overlay.list", thread_id=thread_id
            )
        if self.compositor.is_available():
            res = self.compositor.list_window_overlays(wid)
        else:
            res = self.overlays.list_overlays(wid)
        if wid == 0 and isinstance(res.get("windows"), list):
            filtered_wins = []
            for entry in res["windows"]:
                ewid = int(entry.get("window_id") or 0)
                ok_r, _ = self.orchestrator.authorize_window_access(thread_id, ewid, write=False)
                if ok_r:
                    filtered_wins.append(entry)
            res["windows"] = filtered_wins
        res["overlay_allowed"] = self._effective_overlay_allowed(thread_id)
        return res

    def _call_approval_sync(
        self,
        category: str,
        summary: str,
        detail: dict[str, Any],
        *,
        timeout_ms: int = 60000,
        cancel_event: threading.Event | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        if cancel_event is not None:
            try:
                return self._request_approval_sync(
                    category,
                    summary,
                    detail,
                    timeout_ms=timeout_ms,
                    cancel_event=cancel_event,
                )
            except TypeError:
                pass
        return self._request_approval_sync(category, summary, detail, timeout_ms=timeout_ms)

    def _request_approval_sync(
        self,
        category: str,
        summary: str,
        detail: dict[str, Any],
        timeout_ms: int = 60000,
        *,
        cancel_event: threading.Event | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        req_id = f"req_{uuid.uuid4().hex[:10]}"
        pending = PendingApproval(req_id)
        with self._approval_lock:
            self._pending_approvals[req_id] = pending
        self.audit.log("approval", "requested", "ask", detail={"req_id": req_id, "category": category, "summary": summary})
        if self.compositor.is_available():
            self.compositor.show_approval_request(req_id, category, summary, detail)
        wait_sec = max(1.0, (timeout_ms or 60000) / 1000.0)
        deadline = time.monotonic() + wait_sec
        while True:
            if cancel_event is not None and cancel_event.is_set():
                break
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            if pending.event.wait(timeout=min(rem, 0.2)):
                break
        with self._approval_lock:
            self._pending_approvals.pop(req_id, None)
        if cancel_event is not None and cancel_event.is_set() and not pending.event.is_set():
            return False, {"cancelled": "true"}
        return pending.approved, pending.options

    def _approve_console_path(
        self, host_path: str, needs_write: bool, command: str
    ) -> tuple[bool, str, bool]:
        if not self.compositor.is_available():
            return False, "ro", False
        mode_hint = "rw" if needs_write else "ro"
        summary = f"Allow console access ({mode_hint.upper()}) to {host_path}?"
        detail = {
            "path": host_path,
            "requested_mode": mode_hint,
            "command": command[:240],
        }
        approved, opts = self._request_approval_sync("console.path", summary, detail, timeout_ms=60000)
        granted_mode = str(opts.get("mode") or mode_hint).lower()
        if granted_mode not in ("ro", "rw"):
            granted_mode = mode_hint
        persist = str(opts.get("persist", "")).lower() in ("1", "true", "yes")
        return approved, granted_mode, persist

    def _approve_console_command(self, command: str, reason: str) -> bool | None:
        if not self.compositor.is_available():
            return None
        approved, _opts = self._request_approval_sync(
            "console.exec",
            f"Run command: {command} ({reason})",
            {"command": command, "reason": reason},
            timeout_ms=60000,
        )
        return approved

    def _approve_console_network(self, command: str) -> tuple[bool, bool]:
        if not self.compositor.is_available():
            return False, False
        approved, opts = self._request_approval_sync(
            "console.network",
            f"Allow console network access for: {command[:120]}",
            {"command": command[:240]},
            timeout_ms=60000,
        )
        persist = str(opts.get("persist", "")).lower() in ("1", "true", "yes")
        return approved, persist

    def _verify_trusted_ui_caller(self, sender: str, method: str) -> None:
        """Enforce D-Bus caller authentication for privileged management methods (SEC-10)."""
        if not self._enforce_dbus_caller_auth:
            return
        if not sender or self._conn is None:
            self.audit.log("dbus_auth", method, "deny", actor="unknown", detail={"reason": "missing_sender"})
            raise MutaError(
                ERR_PERMISSION_DENIED,
                f"ERR_PERMISSION_DENIED: D-Bus method '{method}' requires a verified Muta UI caller",
            )

        # 1. Check whether sender owns a trusted Muta UI / Shell bus name
        for well_known in _TRUSTED_UI_BUS_NAMES:
            try:
                res = self._conn.call_sync(
                    "org.freedesktop.DBus",
                    "/org/freedesktop/DBus",
                    "org.freedesktop.DBus",
                    "GetNameOwner",
                    GLib.Variant("(s)", (well_known,)),
                    GLib.VariantType("(s)"),
                    Gio.DBusCallFlags.NONE,
                    1000,
                    None,
                )
                if res is not None and str(res.unpack()[0]) == sender:
                    return
            except Exception:
                continue

        # 2. Fallback: verify peer PID & executable (/proc/<pid>/cmdline & /exe) belong to
        #    this user's gnome-shell, muta-settings, or the daemon itself (never a sandboxed agent).
        try:
            pid_res = self._conn.call_sync(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus",
                "GetConnectionUnixProcessID",
                GLib.Variant("(s)", (sender,)),
                GLib.VariantType("(u)"),
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
            peer_pid = int(pid_res.unpack()[0])
            if peer_pid == os.getpid():
                return

            uid_res = self._conn.call_sync(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus",
                "GetConnectionUnixUser",
                GLib.Variant("(s)", (sender,)),
                GLib.VariantType("(u)"),
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
            if int(uid_res.unpack()[0]) != os.getuid():
                raise PermissionError("UID mismatch")

            proc_dir = Path(f"/proc/{peer_pid}")
            env_bytes = b""
            try:
                env_bytes = (proc_dir / "environ").read_bytes()
            except OSError:
                pass
            if b"MUTA_SANDBOXED_AGENT=" in env_bytes:
                raise PermissionError("Sandboxed agent caller")

            exe_path = os.path.realpath(str(proc_dir / "exe"))
            exe_name = Path(exe_path).name
            cmdline_parts = [
                p.decode("utf-8", errors="replace")
                for p in (proc_dir / "cmdline").read_bytes().split(b"\x00")
                if p
            ]
            if exe_name == "gnome-shell":
                return
            if any(
                Path(arg).name == "muta-settings" or arg == "muta_daemon.settings_app"
                for arg in cmdline_parts
            ):
                return
        except Exception:
            pass

        self.audit.log("dbus_auth", method, "deny", actor="unknown", detail={"sender": sender})
        raise MutaError(
            ERR_PERMISSION_DENIED,
            f"ERR_PERMISSION_DENIED: D-Bus method '{method}' is restricted to Muta Shell / Settings UI",
        )

    def _emit_boost_state_changed(self) -> None:
        if self._conn is None:
            return
        try:
            self._conn.emit_signal(
                None,
                DAEMON_OBJ_PATH,
                DAEMON_IFACE,
                "BoostStateChanged",
                GLib.Variant(
                    "(bbs)",
                    (self._boost_active, self._boost_paused, self.policy.config.boost.sandbox_mode),
                ),
            )
        except Exception:
            pass

    def _emit_power_state_changed(self) -> None:
        if self._conn is None:
            return
        try:
            self._conn.emit_signal(
                None,
                DAEMON_OBJ_PATH,
                DAEMON_IFACE,
                "PowerStateChanged",
                GLib.Variant("(bb)", (self.power._clamshell_enabled, self.power._display_off)),
            )
        except Exception:
            pass

    def _launch_app_for_boost(
        self,
        app_id: str,
        command: str,
        working_dir: str,
        wayland_display: str,
    ) -> dict[str, Any]:
        if not self._boost_active:
            raise MutaError("ERR_PERMISSION_DENIED", "desktop_launch_app requires Boost mode")
        if self._boost_paused:
            raise MutaError("ERR_PAUSED_BY_USER", "Boost mode is currently paused by user intervention")
        if app_id and is_hard_protected_app(app_id):
            raise MutaError("ERR_PERMISSION_DENIED", f"Protected app cannot be launched by AI: {app_id}")

        cmd_argv: list[str] = []
        resolved_app = app_id.strip()
        if resolved_app:
            try:
                desktop_id = resolved_app if resolved_app.endswith(".desktop") else f"{resolved_app}.desktop"
                app_info = Gio.DesktopAppInfo.new(desktop_id)
                if app_info is not None:
                    cmdline = app_info.get_commandline() or ""
                    import shlex

                    parts = [p for p in shlex.split(cmdline) if not re.match(r"^%[a-zA-Z]$", p)]
                    if parts:
                        cmd_argv = parts
            except Exception:
                pass
            if not cmd_argv:
                found = shutil.which(resolved_app)
                if found:
                    cmd_argv = [found]
        if not cmd_argv and command.strip():
            import shlex

            cmd_argv = shlex.split(command.strip())
        if not cmd_argv:
            raise MutaError("ERR_INVALID_ARGUMENT", "Specify a valid app_id or command to launch")
        if any(is_hard_protected_app(tok) for tok in cmd_argv):
            raise MutaError("ERR_PERMISSION_DENIED", "Protected app cannot be launched by AI")

        sbx_mode = self.policy.config.boost.sandbox_mode
        cwd = os.path.expanduser(working_dir.strip()) if working_dir.strip() else ""
        if cwd and not Path(cwd).is_dir():
            cwd = ""

        # Build the exact same host desktop environment as user-opened applications
        # (including live WAYLAND_DISPLAY / DISPLAY / XAUTHORITY / IME env vars)
        # so AI-launched windows behave identically to user-opened Shared/User windows
        # (full fcitx5/IBus/Wayland IME, themes, portals, seamless reclaim to User).
        env = os.environ.copy()
        try:
            res_env = subprocess.run(
                ["systemctl", "--user", "show-environment"],
                capture_output=True,
                text=True,
                timeout=2,
            )
            if res_env.returncode == 0:
                for line in res_env.stdout.splitlines():
                    if "=" in line:
                        k, v = line.split("=", 1)
                        if k and k not in ("LD_PRELOAD", "LD_LIBRARY_PATH", "GI_TYPELIB_PATH", "GSETTINGS_BACKEND"):
                            env[k] = v
        except Exception:
            pass
        for var in ("LD_PRELOAD", "LD_LIBRARY_PATH", "GI_TYPELIB_PATH", "GSETTINGS_BACKEND"):
            env.pop(var, None)
        wl = wayland_display.strip() or env.get("WAYLAND_DISPLAY", "")
        if wl:
            env["WAYLAND_DISPLAY"] = wl

        # Under Boost follow_policy / home_plus_policy, high-privilege apps (Nautilus & terminals)
        # are launched inside bwrap via SandboxAppManager so they respect the active Boost sandbox
        # policy (and remain tracked in `ListSandboxes` / `MatchWindowPid`). All other GUI apps
        # (and everything under `unrestricted`) launch natively on the host desktop session.
        from .sandbox_app import _host_dbus_has_owner, classify_high_privilege_app

        exe_name = Path(cmd_argv[0]).name.lower() if cmd_argv else ""
        _, app_kind = classify_high_privilege_app(resolved_app or exe_name, self.policy.config)
        if sbx_mode != "unrestricted" and app_kind in ("nautilus", "terminal"):
            if sbx_mode == "home_plus_policy":
                sbx_dir = cwd or str(Path.home().resolve())
                sbx_dir_mode: Literal["rw", "ro"] = "rw"
                inc_home = True
            else:
                inc_home = False
                if cwd:
                    ev = self.policy.evaluate("console.path", {"path": cwd, "write": False})
                    if ev.decision != "allow":
                        raise MutaError(
                            "ERR_PERMISSION_DENIED",
                            f"Working directory '{cwd}' is not allowed under boost.sandbox_mode=follow_policy",
                        )
                    sbx_dir = cwd
                    ev_w = self.policy.evaluate("console.path", {"path": cwd, "write": True})
                    sbx_dir_mode = "rw" if ev_w.decision == "allow" else "ro"
                else:
                    first_allowed = next(
                        (d for d in self.policy.config.directories if d.mode in ("rw", "ro")),
                        None,
                    )
                    if first_allowed is not None:
                        sbx_dir = str(first_allowed.normalized_path())
                        sbx_dir_mode = "rw" if first_allowed.mode == "rw" else "ro"
                    else:
                        sbx_dir = "/tmp"
                        sbx_dir_mode = "rw"

            inst = self.sandbox_apps.launch_sandboxed_app(
                kind=app_kind,
                target_dir=sbx_dir,
                dir_mode=sbx_dir_mode,
                target_owner="OWNER_SHARED",
                original_window_id=0,
                wayland_display=wl,
                source_app_id=resolved_app or exe_name,
                include_policy_dirs=True,
                include_home_rw=inc_home,
            )
            self.audit.log(
                "boost",
                "launch_app",
                "allow",
                detail={
                    "argv": cmd_argv,
                    "pid": inst["bwrap_pid"],
                    "sandbox_mode": sbx_mode,
                    "sandbox_id": inst["sandbox_id"],
                    "target_dir": inst["target_dir"],
                    "launch_mode": "sandboxed_high_privilege",
                },
            )
            return {
                "ok": True,
                "pid": inst["bwrap_pid"],
                "argv": cmd_argv,
                "sandbox_mode": sbx_mode,
                "sandbox_id": inst["sandbox_id"],
                "target_dir": inst["target_dir"],
                "launch_mode": "sandboxed_high_privilege",
            }

        # Ensure XMODIFIERS matches the live IME daemon (e.g. fcitx5 started after systemd --user)
        if _host_dbus_has_owner("org.fcitx.Fcitx5"):
            env["XMODIFIERS"] = "@im=fcitx"

        # Ensure single-instance apps (Ptyxis, Nautilus) open a fresh visible window
        launch_argv = list(cmd_argv)
        if exe_name == "ptyxis" or "ptyxis" in resolved_app.lower():
            if "--new-window" not in launch_argv:
                launch_argv.append("--new-window")
            if cwd and "-d" not in launch_argv and "--working-directory" not in launch_argv:
                launch_argv.extend(["-d", cwd])
        elif exe_name == "nautilus" or "nautilus" in resolved_app.lower():
            if "--new-window" not in launch_argv:
                launch_argv.append("--new-window")
            if cwd and len(launch_argv) == 2:
                launch_argv.append(cwd)

        proc = subprocess.Popen(
            launch_argv,
            cwd=cwd or str(Path.home()),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.audit.log(
            "boost",
            "launch_app",
            "allow",
            detail={"argv": launch_argv, "pid": proc.pid, "sandbox_mode": sbx_mode, "launch_mode": "native_desktop"},
        )
        return {
            "ok": True,
            "pid": proc.pid,
            "argv": launch_argv,
            "sandbox_mode": sbx_mode,
            "launch_mode": "native_desktop",
        }

    def _sync_agent_from_policy(self, cfg: Any) -> None:
        try:
            openai_drv = self.agents.get("openai-compat")
            if openai_drv is not None and hasattr(openai_drv, "set_base_url"):
                url = str(getattr(cfg.agent, "openai_base_url", "") or "").strip()
                if url:
                    openai_drv.set_base_url(url)
            claude_drv = self.agents.get("claude-api")
            if claude_drv is not None and hasattr(claude_drv, "set_base_url"):
                url = str(getattr(cfg.agent, "claude_base_url", "") or "").strip()
                if url:
                    claude_drv.set_base_url(url)

            drv_name = (cfg.agent.driver or "").strip()
            if drv_name and drv_name in self.agents._drivers and drv_name != self.agents.active_name:
                self.agents.set_active(drv_name)
            model_id = (cfg.agent.model or "").strip()
            if model_id != self.agents.active().get_model() and (drv_name or model_id):
                self.agents.active().set_model(model_id)
            timeout_sec = int(getattr(cfg.agent, "timeout_sec", 0) or 0)
            if timeout_sec > 0:
                os.environ["MUTA_AGENT_TIMEOUT_SEC"] = str(timeout_sec)
            else:
                os.environ.pop("MUTA_AGENT_TIMEOUT_SEC", None)
        except Exception:
            pass

    def _launch_settings_window(self, page: str = "", wayland_display: str = "") -> bool:
        venv_bin = Path(sys.executable).parent / "muta-settings"
        if venv_bin.exists():
            cmd = [str(venv_bin)]
        else:
            found = shutil.which("muta-settings")
            cmd = [found] if found else [sys.executable, "-m", "muta_daemon.settings_app"]
        if page:
            cmd.extend(["--page", page])

        env = os.environ.copy()
        for var in ("LD_PRELOAD", "LD_LIBRARY_PATH", "GI_TYPELIB_PATH", "GSETTINGS_BACKEND"):
            env.pop(var, None)
        if wayland_display:
            env["WAYLAND_DISPLAY"] = wayland_display
            env["GDK_BACKEND"] = "wayland"

        subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.audit.log("settings", "open", "allow", actor="user", detail={"page": page})
        return True

    def _enforce_window_read_policy(
        self, window_id: int, app_id: str, owner: str, readable: bool, *, action_label: str
    ) -> None:
        ev = self.policy.evaluate(
            "window.read",
            {"app_id": app_id, "owner": owner, "readable": readable},
        )
        if ev.decision == "deny":
            self.audit.log(
                "gui",
                action_label,
                "deny",
                detail={"window_id": window_id, "app_id": app_id, "reason": ev.reason},
            )
            raise MutaError(ERR_PERMISSION_DENIED, f"ERR_PERMISSION_DENIED: {ev.reason}")
        if ev.decision == "ask":
            if not self.compositor.is_available():
                self.audit.log(
                    "gui",
                    action_label,
                    "ask",
                    detail={"window_id": window_id, "app_id": app_id, "reason": ev.reason},
                )
                raise MutaError(ERR_PERMISSION_DENIED, f"ERR_APPROVAL_REQUIRED: {ev.reason}")
            approved, _ = self._request_approval_sync(
                "window.read",
                f"Allow AI to read window '{app_id or window_id}'? ({ev.reason})",
                {"window_id": window_id, "app_id": app_id, "reason": ev.reason},
            )
            if not approved:
                self.audit.log(
                    "gui",
                    action_label,
                    "deny",
                    detail={"window_id": window_id, "app_id": app_id, "reason": "User denied"},
                )
                raise MutaError(ERR_PERMISSION_DENIED, "ERR_PERMISSION_DENIED: User denied window read")

    def _enforce_gui_input_policy(
        self,
        window_id: int,
        app_id: str,
        *,
        owner: str = "OWNER_AI",
        paused: bool = False,
        action_label: str,
        keys: list[Any] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        ctx: dict[str, Any] = {"app_id": app_id, "owner": owner, "paused": paused}
        if keys:
            sc = format_shortcut_keys(keys)
            ctx["keys"] = sc
            ctx["shortcut"] = sc
        ev = self.policy.evaluate("gui.input", ctx)
        if ev.decision == "deny":
            self.audit.log(
                "gui",
                action_label,
                "deny",
                detail={"window_id": window_id, "app_id": app_id, "reason": ev.reason, **ctx},
            )
            raise MutaError(ev.error_code or ERR_PERMISSION_DENIED, f"{ev.error_code or ERR_PERMISSION_DENIED}: {ev.reason}")
        if ev.decision == "ask":
            if not self.compositor.is_available():
                self.audit.log(
                    "gui",
                    action_label,
                    "ask",
                    detail={"window_id": window_id, "app_id": app_id, "reason": ev.reason, **ctx},
                )
                raise MutaError(ERR_PERMISSION_DENIED, f"ERR_APPROVAL_REQUIRED: {ev.reason}")
            summary = (
                f"Allow shortcut {ctx['shortcut']} on {app_id or window_id}?"
                if "shortcut" in ctx
                else f"Allow AI GUI input ({action_label}) on {app_id or window_id}?"
            )
            approved, _ = self._call_approval_sync(
                "gui.input",
                summary,
                {"window_id": window_id, "app_id": app_id, "reason": ev.reason, **ctx},
                cancel_event=cancel_event,
            )
            if not approved:
                self.audit.log(
                    "gui",
                    action_label,
                    "deny",
                    detail={"window_id": window_id, "app_id": app_id, "reason": "User denied", **ctx},
                )
                raise MutaError(ERR_PERMISSION_DENIED, "ERR_PERMISSION_DENIED: User denied GUI input")

    def _check_agent_input_target(
        self,
        wid: int,
        *,
        action_label: str,
        keys: list[Any] | None = None,
        thread_id: str | None = None,
    ) -> dict[str, Any] | None:
        comp_avail = self._require_compositor_or_headless(action_label=action_label, window_id=wid)
        self._ensure_window_access(thread_id, wid, write=True, action_label=action_label)
        win_meta: dict[str, Any] | None = None
        app_id = ""
        owner = "OWNER_AI"
        paused = False
        if comp_avail:
            win_meta = self.compositor.get_window_by_id(wid)
            owner = str(win_meta.get("owner") or "OWNER_USER") if win_meta else "OWNER_USER"
            paused = bool(win_meta.get("paused", False)) if win_meta else False
            app_id = str(win_meta.get("app_id") or "") if win_meta else ""
        cancel_ev = self.orchestrator.get_active_cancel_event(thread_id)
        self._enforce_gui_input_policy(
            wid,
            app_id,
            owner=owner,
            paused=paused,
            action_label=action_label,
            keys=keys,
            cancel_event=cancel_ev,
        )
        return win_meta

    @staticmethod
    def _redact_protected_rects(
        png_bytes: bytes,
        protected_rects: list[dict[str, int]],
        output_format: str = "jpeg",
    ) -> tuple[str, str]:
        """Blackout protected window rectangles and encode image as base64."""
        from PIL import Image, ImageDraw

        img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
        if protected_rects:
            draw = ImageDraw.Draw(img)
            w_img, h_img = img.size
            for r in protected_rects:
                x0 = max(0, int(r.get("x", 0)))
                y0 = max(0, int(r.get("y", 0)))
                x1 = min(w_img, x0 + max(0, int(r.get("width", 0))))
                y1 = min(h_img, y0 + max(0, int(r.get("height", 0))))
                if x1 > x0 and y1 > y0:
                    draw.rectangle([x0, y0, x1, y1], fill=(0, 0, 0))
        buf = io.BytesIO()
        if str(output_format).strip().lower() == "png":
            img.save(buf, format="PNG")
            mime = "image/png"
        else:
            img.save(buf, format="JPEG", quality=82, optimize=True)
            mime = "image/jpeg"
        return base64.b64encode(buf.getvalue()).decode("ascii"), mime

    _SEAT1_MUTATING_TOOLS: frozenset[str] = frozenset({
        "desktop_click_ref",
        "desktop_pointer_action",
        "desktop_type_text",
        "desktop_key_event",
        "desktop_batch_actions",
        "desktop_clipboard",
        "desktop_edit_window_text",
        "desktop_global_shortcut",
    })

    def _execute_agent_tool(self, name: str, args: dict[str, Any], *, thread_id: str = "") -> Any:
        """Direct in-process tool execution for API-based drivers with fine-grained seat1 locking (FUNC-15)."""
        return self._execute_agent_tool_inner(name, args, thread_id=thread_id)

    def _execute_agent_tool_inner(self, name: str, args: dict[str, Any], *, thread_id: str = "") -> Any:
        tid_opt = thread_id or None
        cancel_ev = self.orchestrator.get_active_cancel_event(tid_opt)
        try:
            if name == "desktop_get_status":
                cfg = self.policy.config
                return {
                    "boost": {
                        "active": bool(self._boost_active),
                        "paused": bool(self._boost_paused),
                        "sandbox_mode": str(cfg.boost.sandbox_mode),
                    },
                    "policy": {
                        "profile": str(cfg.profile),
                        "ai_read_scope": str(cfg.windows.ai_read_scope),
                        "ai_overlay_default": bool(cfg.windows.ai_overlay_default),
                        "window_overlay_allowed": self._effective_overlay_allowed(tid_opt),
                        "console_network": str(cfg.console.network),
                        "console_default_command": str(cfg.console.default_command),
                        "gui_default_input": str(cfg.gui.default_input),
                    },
                    "allowed_dirs": [
                        {"path": p, "mode": m} for p, m in self.policy.get_allowed_dirs()
                    ],
                    "active_sandboxes": self.sandbox_apps.list_instances(),
                    "console_sessions": self._filter_console_sessions(tid_opt),
                }

            if name == "desktop_list_windows":
                comp_avail = self._require_compositor_or_headless(action_label="list_windows")
                if comp_avail:
                    wins = [
                        w
                        for w in self.compositor.list_windows()
                        if not is_hard_protected_app(str(w.get("app_id") or ""))
                        and self.policy.evaluate(
                            "window.read",
                            {
                                "app_id": str(w.get("app_id") or ""),
                                "owner": str(w.get("owner") or "OWNER_USER"),
                                "readable": bool(w.get("readable", False)),
                            },
                        ).decision != "deny"
                    ]
                else:
                    wins = self._filtered_a11y_windows()
                wins = self.orchestrator.filter_visible_windows_for_thread(tid_opt, wins)
                if self.sandbox_apps.list_instances():
                    for w in wins:
                        wpid = int(w.get("pid") or 0)
                        if wpid > 0:
                            m = self.sandbox_apps.match_pid(wpid)
                            if m.get("matched") and m.get("source") == "sandbox":
                                sbx = m["sandbox"]
                                w["sandbox_dir"] = sbx["target_dir"]
                                w["sandbox_mode"] = sbx["dir_mode"]
                                w["sandbox_id"] = sbx["sandbox_id"]
                                w["console_mounted"] = True
                return wins

            if name == "desktop_get_a11y_tree":
                wid = int(args["window_id"])
                comp_avail = self._require_compositor_or_headless(
                    action_label="get_a11y_tree", window_id=wid
                )
                self._ensure_window_access(tid_opt, wid, write=False, action_label="get_a11y_tree")
                win_meta = self.compositor.get_window_by_id(wid) if comp_avail else None
                if comp_avail and win_meta is None:
                    raise MutaError(ERR_PERMISSION_DENIED, "window not readable")
                app_id = str(win_meta.get("app_id") or "") if win_meta else ""
                owner = str(win_meta.get("owner") or "OWNER_AI") if win_meta else "OWNER_AI"
                readable = bool(win_meta.get("readable", True)) if win_meta else True
                self._enforce_window_read_policy(wid, app_id, owner, readable, action_label="get_a11y_tree")
                geom = win_meta.get("geometry") if win_meta else None
                excluded_wins = self._collect_excluded_a11y_windows(wid) if comp_avail else None
                _, tree_json, _ = self.a11y.get_snapshot(
                    wid,
                    pid=int(win_meta["pid"]) if win_meta and win_meta.get("pid") else None,
                    title=str(win_meta["title"]) if win_meta and win_meta.get("title") else None,
                    app_id=app_id or None,
                    geometry=[int(v) for v in geom] if isinstance(geom, (list, tuple)) and len(geom) == 4 else None,
                    excluded_windows=excluded_wins,
                    diff_from=str(args["diff_from"]) if args.get("diff_from") else None,
                    max_depth=int(args.get("max_depth", 12)),
                    max_nodes=int(args.get("max_nodes", 250)),
                )
                self.audit.log("gui", "get_a11y_tree", "allow", detail={"window_id": wid, "app_id": app_id})
                return json.loads(tree_json)

            if name == "desktop_read_window_text":
                wid = int(args["window_id"])
                comp_avail = self._require_compositor_or_headless(
                    action_label="read_a11y_text", window_id=wid
                )
                self._ensure_window_access(tid_opt, wid, write=False, action_label="read_a11y_text")
                win_meta = self.compositor.get_window_by_id(wid) if comp_avail else None
                if comp_avail and win_meta is None:
                    raise MutaError(ERR_PERMISSION_DENIED, "window not readable")
                app_id = str(win_meta.get("app_id") or "") if win_meta else ""
                owner = str(win_meta.get("owner") or "OWNER_AI") if win_meta else "OWNER_AI"
                readable = bool(win_meta.get("readable", True)) if win_meta else True
                self._enforce_window_read_policy(wid, app_id, owner, readable, action_label="read_a11y_text")
                geom = win_meta.get("geometry") if win_meta else None
                excluded_wins = self._collect_excluded_a11y_windows(wid) if comp_avail else None
                res = self.a11y.read_window_text(
                    wid,
                    pid=int(win_meta["pid"]) if win_meta and win_meta.get("pid") else None,
                    title=str(win_meta["title"]) if win_meta and win_meta.get("title") else None,
                    app_id=app_id or None,
                    geometry=[int(v) for v in geom] if isinstance(geom, (list, tuple)) and len(geom) == 4 else None,
                    excluded_windows=excluded_wins,
                    snapshot_id=str(args["snapshot_id"]) if args.get("snapshot_id") else None,
                    ref_id=str(args["ref"]) if args.get("ref") else None,
                    max_chars=int(args.get("max_chars", 32000)),
                )
                line_numbers = bool(args.get("line_numbers", False))
                start_line = int(args["start_line"]) if args.get("start_line") is not None else None
                end_line = int(args["end_line"]) if args.get("end_line") is not None else None
                if line_numbers or start_line is not None or end_line is not None:
                    sliced = slice_and_number_text(
                        str(res.get("text") or ""),
                        line_numbers=line_numbers,
                        start_line=start_line,
                        end_line=end_line,
                    )
                    res = {
                        **res,
                        "text": sliced["text"],
                        "char_count": len(sliced["text"]),
                        "total_lines": sliced["total_lines"],
                        "start_line": sliced["start_line"],
                        "end_line": sliced["end_line"],
                        "line_numbers": sliced["line_numbers"],
                    }
                self.audit.log(
                    "gui",
                    "read_a11y_text",
                    "allow",
                    detail={"window_id": wid, "app_id": app_id, "char_count": int(res.get("char_count", 0))},
                )
                return res

            if name in ("desktop_capture_window", "desktop_zoom_region"):
                wid = int(args["window_id"])
                comp_avail = self._require_compositor_or_headless(action_label=name, window_id=wid)
                self._ensure_window_access(tid_opt, wid, write=False, action_label=name)
                win_meta = self.compositor.get_window_by_id(wid) if comp_avail else None
                if comp_avail and win_meta is None:
                    raise MutaError(ERR_PERMISSION_DENIED, "window not readable")
                app_id = str(win_meta.get("app_id") or "") if win_meta else ""
                owner = str(win_meta.get("owner") or "OWNER_AI") if win_meta else "OWNER_AI"
                readable = bool(win_meta.get("readable", True)) if win_meta else True
                self._enforce_window_read_policy(wid, app_id, owner, readable, action_label=name)
                logical_size = None
                geom = win_meta.get("geometry") if win_meta else None
                if isinstance(geom, (list, tuple)) and len(geom) == 4 and int(geom[2]) > 0 and int(geom[3]) > 0:
                    logical_size = (int(geom[2]), int(geom[3]))
                if name == "desktop_zoom_region":
                    crop = {
                        "x": int(args["x"]),
                        "y": int(args["y"]),
                        "width": int(args["width"]),
                        "height": int(args["height"]),
                        "format": "png",
                    }
                    payload = self.capture.capture_png_b64(
                        wid, crop=crop, overlay_som=False, logical_size=logical_size
                    )
                else:
                    overlay_som = bool(args.get("overlay_som", False))
                    fmt = str(args.get("format") or "jpeg").strip().lower()
                    if fmt not in ("jpeg", "png"):
                        fmt = "jpeg"
                    snap = self.a11y.get_latest_snapshot(wid) if overlay_som else None
                    payload = self.capture.capture_png_b64(
                        wid,
                        crop={"format": fmt},
                        overlay_som=overlay_som,
                        snapshot=snap,
                        logical_size=logical_size,
                    )
                self.audit.log("gui", name, "allow", detail={"window_id": wid, "app_id": app_id})
                return payload

            if name == "desktop_capture_screen":
                self._require_compositor_or_headless(action_label="capture_screen")
                if not self._boost_active:
                    raise MutaError(ERR_PERMISSION_DENIED, "desktop_capture_screen requires Boost mode")
                if self._boost_paused:
                    raise MutaError(ERR_PAUSED_BY_USER, "Boost mode is paused by user intervention")
                monitor_idx = int(args.get("monitor_index", -1))
                fmt = str(args.get("format") or "jpeg").strip().lower()
                if fmt not in ("jpeg", "png"):
                    fmt = "jpeg"
                png_bytes, rects = self.compositor.capture_screen(monitor_idx)
                b64, mime = self._redact_protected_rects(png_bytes, rects, output_format=fmt)
                self.audit.log(
                    "gui",
                    "capture_screen",
                    "allow",
                    detail={"monitor_index": monitor_idx, "redacted_rects": len(rects)},
                )
                return {
                    "mime_type": mime,
                    "data_base64": b64,
                    "redacted_rects": len(rects),
                }

            if name == "desktop_click_ref":
                wid = int(args["window_id"])
                sid = str(args["snapshot_id"])
                ref = str(args["ref"])
                act = str(args.get("action") or "click")
                btn = int(args.get("button", 1))
                self._check_agent_input_target(wid, action_label=f"click_ref.{act}", thread_id=tid_opt)
                if btn == 1 or act != "click":
                    handled = self.a11y.invoke_action(wid, sid, ref, act, "")
                    if handled:
                        self.audit.log("gui", f"click_ref.{act}", "allow", detail={"window_id": wid, "ref": ref})
                        return {"handled": True, "method": "atspi", "action": act}
                    if act != "click":
                        return {"handled": False, "method": "atspi_action_failed", "action": act}
                x, y, w, h = self.a11y.get_ref_bounds(wid, sid, ref)
                cx, cy = x + w / 2.0, y + h / 2.0
                with self._seat1_lock:
                    self.compositor.inject_pointer_click(wid, cx, cy, button=btn, count=1)
                self.audit.log("gui", "click_ref.pointer", "allow", detail={"window_id": wid, "ref": ref, "button": btn})
                return {"handled": True, "method": "seat1_pointer_fallback", "x": cx, "y": cy, "button": btn}

            if name == "desktop_pointer_action":
                wid = int(args["window_id"])
                act = str(args.get("action", "click"))
                x, y = float(args["x"]), float(args["y"])
                btn = int(args.get("button", 1))
                self._check_agent_input_target(wid, action_label=f"pointer.{act}", thread_id=tid_opt)
                with self._seat1_lock:
                    if act == "move":
                        self.compositor.inject_pointer_move(wid, x, y)
                    elif act == "click":
                        self.compositor.inject_pointer_click(wid, x, y, button=btn, count=1)
                    elif act == "double_click":
                        self.compositor.inject_pointer_click(wid, x, y, button=btn, count=2)
                    elif act == "drag":
                        if "to_x" not in args or "to_y" not in args:
                            raise MutaError(ERR_INVALID_ARGUMENT, "drag requires to_x and to_y")
                        self.compositor.inject_pointer_drag(
                            wid, x, y, float(args["to_x"]), float(args["to_y"]), button=btn
                        )
                    elif act == "scroll":
                        dx = float(args.get("dx", args.get("scroll_dx", 0.0)))
                        dy = float(args.get("dy", args.get("scroll_dy", 0.0)))
                        self.compositor.inject_pointer_scroll_at(wid, x, y, dx=dx, dy=dy)
                    else:
                        raise MutaError(ERR_INVALID_ARGUMENT, f"Unknown pointer action: {act}")
                self.audit.log("gui", f"pointer.{act}", "allow", detail={"window_id": wid, "x": x, "y": y})
                return {"ok": True}

            if name == "desktop_type_text":
                wid = int(args["window_id"])
                txt = str(args["text"])
                sid = str(args.get("snapshot_id") or "").strip()
                ref = str(args.get("ref") or "").strip()
                self._check_agent_input_target(wid, action_label="type_text", thread_id=tid_opt)
                if sid and ref:
                    focused = self.a11y.invoke_action(wid, sid, ref, "click", "")
                    if not focused:
                        bx, by, bw, bh = self.a11y.get_ref_bounds(wid, sid, ref)
                        if bw > 0 and bh > 0:
                            with self._seat1_lock:
                                self.compositor.inject_pointer_click(wid, bx + bw / 2.0, by + bh / 2.0, button=1, count=1)
                    time.sleep(0.03)
                self._commit_window_text_for_agent(wid, txt, thread_id=tid_opt)
                self.audit.log("gui", "type_text", "allow", detail={"window_id": wid, "length": len(txt), "ref": ref or None})
                return {"ok": True}

            if name == "desktop_key_event":
                wid = int(args["window_id"])
                keys = list(args.get("keys") or [])
                self._check_agent_input_target(wid, action_label="key_event", keys=keys, thread_id=tid_opt)
                kvs = [_resolve_xkb_keyval(k) for k in keys]
                with self._seat1_lock:
                    for kv in kvs:
                        self.compositor._call("InjectKeyEvent", GLib.Variant("(tub)", (wid, kv, True)))
                    for kv in reversed(kvs):
                        self.compositor._call("InjectKeyEvent", GLib.Variant("(tub)", (wid, kv, False)))
                self.audit.log("gui", "key_event", "allow", detail={"window_id": wid, "keys": [str(k) for k in keys]})
                return {"ok": True}

            if name == "desktop_batch_actions":
                wid = int(args["window_id"])
                steps = list(args.get("actions") or [])
                if len(steps) > 50:
                    raise MutaError(ERR_INVALID_ARGUMENT, "actions must contain at most 50 steps")
                self._check_agent_input_target(wid, action_label="batch_actions", thread_id=tid_opt)
                results: list[dict[str, Any]] = []
                for idx, step in enumerate(steps):
                    if cancel_ev is not None and cancel_ev.is_set():
                        return {
                            "ok": False,
                            "cancelled": True,
                            "executed": len(results),
                            "results": results,
                        }
                    if not isinstance(step, dict):
                        continue
                    op = str(step.get("type") or "").strip().lower()
                    if op == "sleep_ms":
                        # FUNC-14 / FUNC-15: Sleep WITHOUT holding _seat1_lock and abort immediately on cancel_ev
                        ms = min(max(int(step.get("ms", 0)), 0), 5000)
                        if cancel_ev is not None:
                            if cancel_ev.wait(timeout=ms / 1000.0):
                                return {
                                    "ok": False,
                                    "cancelled": True,
                                    "executed": len(results),
                                    "results": results,
                                }
                        else:
                            time.sleep(ms / 1000.0)
                        self._check_agent_input_target(wid, action_label="batch_actions", thread_id=tid_opt)
                        results.append({"index": idx, "type": op, "ms": ms})
                    elif op == "key":
                        keys = list(step.get("keys") or [])
                        self._check_agent_input_target(
                            wid, action_label="batch.key", keys=keys, thread_id=tid_opt
                        )
                        kvs = [_resolve_xkb_keyval(k) for k in keys]
                        with self._seat1_lock:
                            for kv in kvs:
                                self.compositor._call("InjectKeyEvent", GLib.Variant("(tub)", (wid, kv, True)))
                            for kv in reversed(kvs):
                                self.compositor._call("InjectKeyEvent", GLib.Variant("(tub)", (wid, kv, False)))
                        results.append({"index": idx, "type": op, "keys": [str(k) for k in keys]})
                    elif op in ("type_text", "type"):
                        txt = str(step.get("text", ""))
                        self._commit_window_text_for_agent(wid, txt, thread_id=tid_opt)
                        next_step = steps[idx + 1] if idx + 1 < len(steps) else None
                        if isinstance(next_step, dict) and str(next_step.get("type") or "").strip().lower() == "key":
                            time.sleep(0.04)
                        results.append({"index": idx, "type": "type", "length": len(txt)})
                    elif op == "click_ref":
                        sid = str(step.get("snapshot_id") or "")
                        ref = str(step.get("ref") or "")
                        btn = int(step.get("button", 1))
                        act = str(step.get("action") or "click")
                        if not sid or not ref:
                            return {"error": "click_ref step requires snapshot_id and ref", "executed": len(results)}
                        handled = False
                        method = "atspi"
                        if btn == 1 or act != "click":
                            handled = self.a11y.invoke_action(wid, sid, ref, act, "")
                        if not handled and act == "click":
                            bx, by, bw, bh = self.a11y.get_ref_bounds(wid, sid, ref)
                            if bw > 0 and bh > 0:
                                with self._seat1_lock:
                                    self.compositor.inject_pointer_click(
                                        wid, bx + bw / 2.0, by + bh / 2.0, button=btn, count=1
                                    )
                                handled = True
                                method = "seat1_pointer_fallback"
                        results.append({"index": idx, "type": op, "ref": ref, "handled": handled, "method": method})
                    elif op in ("click", "double_click", "move", "drag", "scroll"):
                        x, y = float(step.get("x", 0)), float(step.get("y", 0))
                        btn = int(step.get("button", 1))
                        with self._seat1_lock:
                            if op == "move":
                                self.compositor.inject_pointer_move(wid, x, y)
                            elif op == "click":
                                self.compositor.inject_pointer_click(wid, x, y, button=btn, count=1)
                            elif op == "double_click":
                                self.compositor.inject_pointer_click(wid, x, y, button=btn, count=2)
                            elif op == "drag":
                                if "to_x" not in step or "to_y" not in step:
                                    return {"error": "drag step requires to_x and to_y", "executed": len(results)}
                                self.compositor.inject_pointer_drag(
                                    wid, x, y, float(step["to_x"]), float(step["to_y"]), button=btn
                                )
                            elif op == "scroll":
                                dx = float(step.get("dx", step.get("scroll_dx", 0)))
                                dy = float(step.get("dy", step.get("scroll_dy", 0)))
                                self.compositor.inject_pointer_scroll_at(wid, x, y, dx=dx, dy=dy)
                        results.append({"index": idx, "type": op})
                    else:
                        return {"error": f"Unknown batch action: {op}", "executed": len(results)}
                self.audit.log("gui", "batch_actions", "allow", detail={"window_id": wid, "executed": len(results)})
                return {"ok": True, "executed": len(results), "results": results}

            if name == "desktop_clipboard":
                mode = str(args.get("mode") or args.get("action") or "read").strip().lower()
                scope = str(args.get("scope") or "ai").strip().lower()
                if scope == "user" and mode != "copy_from_window":
                    return self._handle_access_user_clipboard(
                        mode, str(args.get("text") or ""), thread_id=tid_opt
                    )
                act = "gui.clipboard_write" if mode in ("write", "set") else "gui.clipboard_read"
                ev = self.policy.evaluate(act, {})
                if ev.decision == "deny":
                    self.audit.log("gui", act, "deny", detail={"reason": ev.reason})
                    raise MutaError(ERR_PERMISSION_DENIED, ev.reason)
                if ev.decision == "ask":
                    approved, _ = self._call_approval_sync(
                        act, f"Allow AI {act}?", {"mode": mode}, cancel_event=cancel_ev
                    )
                    if not approved:
                        self.audit.log("gui", act, "deny", detail={"reason": "User denied"})
                        raise MutaError(ERR_PERMISSION_DENIED, "User denied clipboard access")
                if mode in ("write", "set"):
                    self._require_compositor_or_headless(action_label="clipboard.write")
                    txt = str(args.get("text") or "")
                    with self._seat1_lock:
                        self.compositor.set_clipboard("text/plain;charset=utf-8", txt.encode("utf-8"))
                    self.audit.log("gui", act, "allow", detail={"bytes": len(txt.encode("utf-8"))})
                    return {"ok": True, "scope": "ai"}
                if mode == "copy_from_window":
                    if "window_id" not in args or args["window_id"] is None:
                        raise MutaError(ERR_INVALID_ARGUMENT, "copy_from_window requires window_id")
                    wid = int(args["window_id"])
                    select_all = bool(args.get("select_all", False))
                    comp_avail = self._require_compositor_or_headless(
                        action_label="copy_from_window", window_id=wid
                    )
                    self._ensure_window_access(tid_opt, wid, write=True, action_label="copy_from_window")
                    win_meta = self.compositor.get_window_by_id(wid) if comp_avail else None
                    if comp_avail and win_meta is None:
                        raise MutaError(ERR_PERMISSION_DENIED, "window not readable")
                    app_id = str(win_meta.get("app_id") or "") if win_meta else ""
                    owner = str(win_meta.get("owner") or "OWNER_AI") if win_meta else "OWNER_AI"
                    readable = bool(win_meta.get("readable", True)) if win_meta else True
                    self._enforce_window_read_policy(wid, app_id, owner, readable, action_label="copy_from_window")
                    self._check_agent_input_target(wid, action_label="copy_from_window", thread_id=tid_opt)
                    copied = self._copy_window_text_for_agent(
                        wid, select_all=select_all, thread_id=tid_opt
                    )
                    line_numbers = bool(args.get("line_numbers", False))
                    start_line = int(args["start_line"]) if args.get("start_line") is not None else None
                    end_line = int(args["end_line"]) if args.get("end_line") is not None else None
                    sliced = slice_and_number_text(
                        copied,
                        line_numbers=line_numbers,
                        start_line=start_line,
                        end_line=end_line,
                    )
                    self.audit.log(
                        "gui",
                        "clipboard.copy_from_window",
                        "allow",
                        detail={"window_id": wid, "select_all": select_all, "chars": len(copied)},
                    )
                    out_clip: dict[str, Any] = {
                        "window_id": wid,
                        "select_all": select_all,
                        "text": sliced["text"],
                        "char_count": len(sliced["text"]),
                        "total_lines": sliced["total_lines"],
                    }
                    if line_numbers or start_line is not None or end_line is not None:
                        out_clip["start_line"] = sliced["start_line"]
                        out_clip["end_line"] = sliced["end_line"]
                        out_clip["line_numbers"] = sliced["line_numbers"]
                    return out_clip
                self._require_compositor_or_headless(action_label="clipboard.read")
                with self._seat1_lock:
                    data = self.compositor.get_clipboard("text/plain;charset=utf-8")
                self.audit.log("gui", act, "allow", detail={"bytes": len(data)})
                return {"text": data.decode("utf-8", errors="replace"), "scope": "ai"}

            if name == "desktop_edit_window_text":
                wid = int(args["window_id"])
                edits = args.get("edits")
                full_text = args.get("full_text")
                allow_empty = bool(args.get("allow_empty", False))
                verify = bool(args.get("verify", True))
                save = bool(args.get("save", False))

                comp_avail = self._require_compositor_or_headless(
                    action_label="edit_window_text", window_id=wid
                )
                self._ensure_window_access(tid_opt, wid, write=True, action_label="edit_window_text")
                for clip_act in ("gui.clipboard_read", "gui.clipboard_write"):
                    ev = self.policy.evaluate(clip_act, {})
                    if ev.decision == "deny":
                        self.audit.log("gui", clip_act, "deny", detail={"reason": ev.reason})
                        raise MutaError(ERR_PERMISSION_DENIED, ev.reason)
                    if ev.decision == "ask":
                        approved, _ = self._call_approval_sync(
                            clip_act,
                            f"Allow AI {clip_act} for desktop_edit_window_text?",
                            {"window_id": wid},
                            cancel_event=cancel_ev,
                        )
                        if not approved:
                            self.audit.log("gui", clip_act, "deny", detail={"reason": "User denied"})
                            raise MutaError(ERR_PERMISSION_DENIED, f"User denied {clip_act}")

                win_meta = self.compositor.get_window_by_id(wid) if comp_avail else None
                if comp_avail and win_meta is None:
                    raise MutaError(ERR_PERMISSION_DENIED, "window not readable")
                app_id = str(win_meta.get("app_id") or "") if win_meta else ""
                owner = str(win_meta.get("owner") or "OWNER_AI") if win_meta else "OWNER_AI"
                readable = bool(win_meta.get("readable", True)) if win_meta else True
                self._enforce_window_read_policy(wid, app_id, owner, readable, action_label="edit_window_text")
                self._check_agent_input_target(wid, action_label="edit_window_text", thread_id=tid_opt)
                if save:
                    self._check_agent_input_target(
                        wid, action_label="edit_window_text.save", keys=["Control_L", "s"], thread_id=tid_opt
                    )

                original = self._copy_window_text_for_agent(wid, select_all=True, thread_id=tid_opt)
                try:
                    patch = apply_window_text_edits(
                        original,
                        edits=edits if isinstance(edits, list) else None,
                        full_text=str(full_text) if full_text is not None else None,
                        allow_empty=allow_empty,
                    )
                except ValueError as exc:
                    raise MutaError(ERR_INVALID_ARGUMENT, str(exc)) from exc

                verify_res: dict[str, Any] = {"verified": True}
                saved_flag = False
                if patch["changed"]:
                    ctrl_kv = _resolve_xkb_keyval("Control_L")
                    a_kv = _resolve_xkb_keyval("a")
                    with self._seat1_lock:
                        self.compositor._call("InjectKeyEvent", GLib.Variant("(tub)", (wid, ctrl_kv, True)))
                        self.compositor._call("InjectKeyEvent", GLib.Variant("(tub)", (wid, a_kv, True)))
                        self.compositor._call("InjectKeyEvent", GLib.Variant("(tub)", (wid, a_kv, False)))
                        self.compositor._call("InjectKeyEvent", GLib.Variant("(tub)", (wid, ctrl_kv, False)))
                    time.sleep(0.04)

                    new_doc = str(patch["new_text"])
                    if new_doc == "":
                        bs_kv = _resolve_xkb_keyval("BackSpace")
                        with self._seat1_lock:
                            self.compositor._call("InjectKeyEvent", GLib.Variant("(tub)", (wid, bs_kv, True)))
                            self.compositor._call("InjectKeyEvent", GLib.Variant("(tub)", (wid, bs_kv, False)))
                    else:
                        self._commit_window_text_for_agent(wid, new_doc, thread_id=tid_opt)
                    time.sleep(0.06)

                    if verify:
                        actual = self._copy_window_text_for_agent(wid, select_all=True, thread_id=tid_opt)
                        verify_res = verify_pasted_text(new_doc, actual, original)

                if save and (not verify or verify_res.get("verified", True)):
                    ctrl_kv = _resolve_xkb_keyval("Control_L")
                    s_kv = _resolve_xkb_keyval("s")
                    with self._seat1_lock:
                        self.compositor._call("InjectKeyEvent", GLib.Variant("(tub)", (wid, ctrl_kv, True)))
                        self.compositor._call("InjectKeyEvent", GLib.Variant("(tub)", (wid, s_kv, True)))
                        self.compositor._call("InjectKeyEvent", GLib.Variant("(tub)", (wid, s_kv, False)))
                        self.compositor._call("InjectKeyEvent", GLib.Variant("(tub)", (wid, ctrl_kv, False)))
                    saved_flag = True

                self.audit.log(
                    "gui",
                    "edit_window_text",
                    "allow",
                    detail={
                        "window_id": wid,
                        "applied_edits": patch["applied_edits"],
                        "changed": patch["changed"],
                        "verified": verify_res.get("verified", True),
                        "saved": saved_flag,
                    },
                )
                return {
                    "ok": bool(verify_res.get("verified", True)) if verify else True,
                    "window_id": wid,
                    "changed": patch["changed"],
                    "applied_edits": patch["applied_edits"],
                    "lines_before": patch["lines_before"],
                    "lines_after": patch["lines_after"],
                    "added_lines": patch["added_lines"],
                    "removed_lines": patch["removed_lines"],
                    "diff_preview": patch["diff_preview"],
                    "saved": saved_flag,
                    **(verify_res if verify else {}),
                }

            if name == "console_exec":
                default_sid = thread_console_session_id(thread_id) if thread_id else "default"
                sid = str(args.get("session_id") or default_sid)
                self._ensure_console_access(tid_opt, sid, action_label="exec")
                timeout_ms = int(args.get("timeout_ms") or 0) or None
                res = self.console.exec(sid, str(args["command"]), timeout_ms=timeout_ms, cancel_event=cancel_ev)
                return {
                    "exit_code": res.exit_code,
                    "stdout": res.stdout,
                    "stderr": res.stderr,
                    "cwd": res.cwd,
                    "timed_out": res.timed_out,
                    "session_id": sid,
                }

            if name == "console_interactive":
                raw_input = args.get("input_text") if "input_text" in args else args.get("input")
                mode = str(args.get("mode") or ("send" if raw_input else "read")).strip().lower()
                default_sid = thread_console_session_id(thread_id) if thread_id else "default"
                sid = str(args.get("session_id") or default_sid)
                if mode == "list":
                    return {"sessions": self._filter_console_sessions(tid_opt)}
                self._ensure_console_access(tid_opt, sid, action_label=f"interactive.{mode}")
                if mode == "send":
                    self.console.send_input(sid, str(raw_input or ""))
                    return {"ok": True}
                next_seq, text_out = self.console.read_buffer(sid, int(args.get("since_seq", 0)))
                return {"next_seq": next_seq, "text": text_out}

            if name == "desktop_window_overlay":
                wid = int(args.get("window_id") or 0)
                act = str(args.get("action") or "set").strip().lower()
                if act in ("set", "add", "upsert"):
                    raw_items = args.get("items")
                    if raw_items is None:
                        raw_items = []
                    ttl_raw = args.get("ttl_ms")
                    ttl_val = int(ttl_raw) if ttl_raw is not None else None
                    return self._handle_set_window_overlay(
                        wid, act, raw_items, ttl_ms=ttl_val, thread_id=tid_opt
                    )
                if act == "remove":
                    ids = [str(x) for x in (args.get("item_ids") or [])]
                    if not ids:
                        raise MutaError(ERR_INVALID_ARGUMENT, "remove requires non-empty item_ids")
                    return self._handle_clear_window_overlay(wid, ids, thread_id=tid_opt)
                if act == "clear":
                    return self._handle_clear_window_overlay(wid, [], thread_id=tid_opt)
                if act == "list":
                    return self._handle_list_window_overlays(wid, thread_id=tid_opt)
                raise MutaError(
                    ERR_INVALID_ARGUMENT,
                    f"Unknown desktop_window_overlay action {act!r} (expected set, add, remove, clear, or list)",
                )

            if name == "desktop_ask_user":
                return self.orchestrator.ask_user(thread_id, args)

            if name == "chat_report_progress":
                ok = self.orchestrator.report_progress(
                    thread_id,
                    str(args.get("message") or ""),
                    str(args.get("kind") or "note"),
                )
                return {"ok": ok}

            if name == "desktop_request_approval":
                category = str(args.get("category") or "").strip()
                summary = str(args.get("summary") or "").strip()
                if not category or not summary:
                    raise MutaError(ERR_INVALID_ARGUMENT, "desktop_request_approval requires category and summary")
                raw_detail = args.get("detail") if "detail" in args else args.get("detail_json")
                detail: dict[str, Any] = {}
                if isinstance(raw_detail, dict):
                    detail = raw_detail
                elif isinstance(raw_detail, str) and raw_detail.strip():
                    try:
                        parsed_detail = json.loads(raw_detail)
                        detail = parsed_detail if isinstance(parsed_detail, dict) else {"note": raw_detail}
                    except Exception:
                        detail = {"note": raw_detail}
                timeout_ms = int(args.get("timeout_ms") or 60000)
                approved, opts = self._call_approval_sync(
                    category, summary, detail, timeout_ms=timeout_ms, cancel_event=cancel_ev
                )
                return {"approved": bool(approved), "options": opts}

            if name == "desktop_launch_app":
                return self._launch_app_for_boost(
                    app_id=str(args.get("app_id") or ""),
                    command=str(args.get("command") or ""),
                    working_dir=str(args.get("working_dir") or ""),
                    wayland_display="",
                )

            if name == "desktop_window_manage":
                wid = int(args.get("window_id") or 0)
                self._require_compositor_or_headless(action_label="window_manage", window_id=wid)
                if wid > 0:
                    self._ensure_window_access(tid_opt, wid, write=True, action_label="window_manage")
                if not self._boost_active:
                    raise MutaError(ERR_PERMISSION_DENIED, "desktop_window_manage requires Boost mode")
                if self._boost_paused:
                    raise MutaError(ERR_PAUSED_BY_USER, "Boost mode is paused by user intervention")
                act = str(args.get("action") or "")
                vparams: dict[str, GLib.Variant] = {}
                for k in ("x", "y", "width", "height", "workspace_index"):
                    if k in args and args[k] is not None:
                        vparams[k] = GLib.Variant("x", int(args[k]))
                (ok,) = self.compositor._call("ManageWindow", GLib.Variant("(tsa{sv})", (wid, act, vparams)))
                self.audit.log("boost", f"window_manage.{act}", "allow", detail={"window_id": wid})
                return {"ok": bool(ok)}

            if name == "desktop_global_shortcut":
                self._require_compositor_or_headless(action_label="global_shortcut")
                keys = [str(k) for k in (args.get("keys") or [])]
                shortcut_str = format_shortcut_keys(keys)
                ev = self.policy.evaluate("gui.shortcut", {"shortcut": shortcut_str})
                if ev.decision == "deny":
                    self.audit.log("gui", "global_shortcut", "deny", detail={"shortcut": shortcut_str, "reason": ev.reason})
                    raise MutaError(ERR_PERMISSION_DENIED, ev.reason)
                if ev.decision == "ask":
                    ok_appr, _ = self._call_approval_sync(
                        "gui.shortcut",
                        f"Allow global shortcut {shortcut_str}?",
                        {"shortcut": shortcut_str},
                        cancel_event=cancel_ev,
                    )
                    if not ok_appr:
                        self.audit.log("gui", "global_shortcut", "deny", detail={"shortcut": shortcut_str, "reason": "User denied"})
                        raise MutaError(ERR_PERMISSION_DENIED, "User denied shortcut")
                with self._seat1_lock:
                    (ok,) = self.compositor._call("TriggerGlobalShortcut", GLib.Variant("(as)", (keys,)))
                self.audit.log("gui", "global_shortcut", "allow", detail={"shortcut": shortcut_str})
                return {"ok": bool(ok)}

            return {"error": f"Unknown tool: {name}"}
        except MutaError as exc:
            return {"error_code": exc.code, "error": exc.message}

    def _filtered_a11y_windows(self, *, thread_id: str | None = None) -> list[dict[str, Any]]:
        """List AT-SPI2 windows filtered by hard-protected apps, read policy, privacy locks, and compositor visibility."""
        comp_avail = self._require_compositor_or_headless(action_label="list_a11y_windows")
        raw = self.a11y.list_atspi_windows()
        privacy_ids = self.orchestrator.handoff_privacy_window_ids()
        comp_pids: set[int] | None = None
        if comp_avail:
            comp_wins = self.compositor.list_windows()
            comp_pids = {int(w.get("pid") or 0) for w in comp_wins if int(w.get("pid") or 0) > 0}
        out: list[dict[str, Any]] = []
        for w in raw:
            wid = int(w.get("id") or 0)
            if wid > 0 and wid in privacy_ids:
                continue
            app_id = str(w.get("app_id") or "")
            if is_hard_protected_app(app_id):
                continue
            ev = self.policy.evaluate(
                "window.read",
                {"app_id": app_id, "owner": "OWNER_USER", "readable": True},
            )
            if ev.decision == "deny":
                continue
            if comp_pids is not None:
                wpid = int(w.get("pid") or 0)
                if wpid <= 0 or wpid not in comp_pids:
                    continue
            out.append(w)
        return self.orchestrator.filter_visible_windows_for_thread(thread_id, out)

    def _on_prepare_for_sleep(self, going_to_sleep: bool) -> None:
        if going_to_sleep:
            self._cancel_all_pending_approvals()
            self.orchestrator.stop_all()
            self.agents.active().stop()
            try:
                self.compositor.emergency_reset_seat()
            except Exception:
                pass

    def _prune_expired_chats(self) -> list[str]:
        ttl_days = int(getattr(self.policy.config.agent, "history_ttl_days", 30) or 0)
        if ttl_days <= 0:
            return []
        protected = self.orchestrator.protected_thread_ids()
        deleted = self.chats.prune_expired_threads(ttl_days, protected_ids=protected)
        for dtid in deleted:
            self.orchestrator.purge_thread(dtid)
            self.console.close_session(thread_console_session_id(dtid), ignore_missing=True)
        if deleted:
            self.audit.log(
                "chat",
                "ttl_prune",
                "allow",
                actor="system",
                detail={"ttl_days": ttl_days, "deleted_count": len(deleted), "deleted_ids": deleted},
            )
        return deleted

    def _on_ttl_timer(self) -> bool:
        try:
            self._prune_expired_chats()
        except Exception:
            pass
        return True

    def start(self, connection: Gio.DBusConnection | None = None) -> None:
        if not self._ttl_timer_id:
            try:
                self._ttl_timer_id = GLib.timeout_add_seconds(1800, self._on_ttl_timer)
            except Exception:
                self._ttl_timer_id = 0
        if connection is not None:
            self._register_on_connection(connection)
            return

        self._owner_id = Gio.bus_own_name(
            Gio.BusType.SESSION,
            DAEMON_BUS_NAME,
            Gio.BusNameOwnerFlags.REPLACE,
            self._on_bus_acquired,
            self._on_name_acquired,
            self._on_name_lost,
        )

    def stop(self) -> None:
        if self._ttl_timer_id:
            try:
                GLib.source_remove(self._ttl_timer_id)
            except Exception:
                pass
            self._ttl_timer_id = 0
        self.orchestrator.stop_all()
        self.agents.shutdown()
        self.power.stop()
        self.watchdog.stop()
        self.sandbox_apps.close_all()
        self.console.close_all()
        if self._conn is not None:
            for sub_id in self._signal_sub_ids:
                self._conn.signal_unsubscribe(sub_id)
            self._signal_sub_ids.clear()
            if self._reg_id:
                self._conn.unregister_object(self._reg_id)
                self._reg_id = 0
        if self._owner_id:
            Gio.bus_unown_name(self._owner_id)
            self._owner_id = 0

    def _on_bus_acquired(self, conn: Gio.DBusConnection, _name: str) -> None:
        self._register_on_connection(conn)

    def _on_name_acquired(self, _conn: Gio.DBusConnection, name: str) -> None:
        self.audit.log("daemon", "start", "allow", actor="system", detail={"bus_name": name})

    def _on_name_lost(self, _conn: Gio.DBusConnection, name: str) -> None:
        self.audit.log("daemon", "name_lost", "deny", actor="system", detail={"bus_name": name})

    def _register_on_connection(self, conn: Gio.DBusConnection) -> None:
        self._conn = conn
        self.compositor = CompositorClient(conn)
        self.power.start(conn)
        self.watchdog.start(conn, self.compositor)
        node_info = Gio.DBusNodeInfo.new_for_xml(DAEMON_INTROSPECTION_XML)
        self._reg_id = conn.register_object(
            DAEMON_OBJ_PATH,
            node_info.interfaces[0],
            self._handle_method_call,
            None,
            None,
        )
        # Subscribe to Layer 2 Compositor approval & window-state signals
        if self.compositor.is_available():
            self._compositor_ever_seen = True
        try:
            ss_res = conn.call_sync(
                "org.gnome.ScreenSaver",
                "/org/gnome/ScreenSaver",
                "org.gnome.ScreenSaver",
                "GetActive",
                None,
                GLib.VariantType("(b)"),
                Gio.DBusCallFlags.NO_AUTO_START,
                300,
                None,
            )
            if ss_res is not None and bool(ss_res.unpack()[0]):
                self._session_locked = True
        except Exception:
            pass

        self._signal_sub_ids.append(
            conn.signal_subscribe(
                "org.gnome.ScreenSaver",
                "org.gnome.ScreenSaver",
                "ActiveChanged",
                "/org/gnome/ScreenSaver",
                None,
                Gio.DBusSignalFlags.NONE,
                lambda _c, _s, _p, _i, _sig, params: self.set_session_locked(
                    bool(params.unpack()[0]), source="screensaver"
                ),
            )
        )
        self._signal_sub_ids.append(
            conn.signal_subscribe(
                "org.freedesktop.DBus",
                "org.freedesktop.DBus",
                "NameOwnerChanged",
                "/org/freedesktop/DBus",
                None,
                Gio.DBusSignalFlags.NONE,
                self._on_bus_name_owner_changed,
            )
        )
        self._signal_sub_ids.append(
            conn.signal_subscribe(
                COMPOSITOR_BUS_NAME,
                COMPOSITOR_IFACE,
                "ApprovalResolved",
                COMPOSITOR_OBJ_PATH,
                None,
                Gio.DBusSignalFlags.NONE,
                self._on_compositor_approval_resolved,
            )
        )
        self._signal_sub_ids.append(
            conn.signal_subscribe(
                COMPOSITOR_BUS_NAME,
                COMPOSITOR_IFACE,
                "WindowStateChanged",
                COMPOSITOR_OBJ_PATH,
                None,
                Gio.DBusSignalFlags.NONE,
                lambda *_a: self.orchestrator.notify_window_or_boost_changed(),
            )
        )
        self._signal_sub_ids.append(
            conn.signal_subscribe(
                COMPOSITOR_BUS_NAME,
                COMPOSITOR_IFACE,
                "EmergencyStopTriggered",
                COMPOSITOR_OBJ_PATH,
                None,
                Gio.DBusSignalFlags.NONE,
                self._on_compositor_emergency_stop,
            )
        )

    def _emit_policy_changed(self, cfg: Any) -> None:
        if self._boost_active:
            try:
                self.console.refresh_sandbox_mounts()
            except Exception:
                pass
            self._emit_boost_state_changed()
        if self._conn is None:
            return
        payload = json.dumps(cfg.to_dict(), ensure_ascii=False)
        try:
            self._conn.emit_signal(
                None,
                DAEMON_OBJ_PATH,
                DAEMON_IFACE,
                "PolicyChanged",
                GLib.Variant("(s)", (payload,)),
            )
        except Exception:
            pass

    def _instructions_payload_dict(self, cfg: Any | None = None) -> dict[str, Any]:
        active_cfg = cfg if cfg is not None else self.instructions.config
        drv_name = self.agents.active_name
        drv_kind = driver_kind_for(drv_name)
        return {
            **active_cfg.to_dict(),
            "driver_name": drv_name,
            "driver_kind": drv_kind,
            "builtin_system_prompt": get_builtin_system_prompt(drv_kind),
            "builtin_cli_system_prompt": get_builtin_system_prompt("cli"),
            "builtin_api_system_prompt": get_builtin_system_prompt("api"),
        }

    def _emit_instructions_changed(self, cfg: Any) -> None:
        if self._conn is None:
            return
        payload = json.dumps(self._instructions_payload_dict(cfg), ensure_ascii=False)
        try:
            self._conn.emit_signal(
                None,
                DAEMON_OBJ_PATH,
                DAEMON_IFACE,
                "InstructionsChanged",
                GLib.Variant("(s)", (payload,)),
            )
        except Exception:
            pass

    def _emit_chat_message(self, role: str, text: str, meta: dict[str, Any]) -> None:
        if self._conn is not None:
            try:
                self._conn.emit_signal(
                    None,
                    DAEMON_OBJ_PATH,
                    DAEMON_IFACE,
                    "ChatMessagePosted",
                    GLib.Variant("(sss)", (role, text, json.dumps(meta, ensure_ascii=False))),
                )
            except Exception:
                pass

    def _emit_thread_state_changed(self, thread_id: str, state: dict[str, Any]) -> None:
        if self._conn is not None:
            try:
                self._conn.emit_signal(
                    None,
                    DAEMON_OBJ_PATH,
                    DAEMON_IFACE,
                    "ThreadStateChanged",
                    GLib.Variant("(ss)", (str(thread_id), json.dumps(state, ensure_ascii=False))),
                )
            except Exception:
                pass

    def _emit_user_question_requested(self, question_id: str, thread_id: str, payload: dict[str, Any]) -> None:
        if self._conn is not None:
            try:
                self._conn.emit_signal(
                    None,
                    DAEMON_OBJ_PATH,
                    DAEMON_IFACE,
                    "UserQuestionRequested",
                    GLib.Variant(
                        "(sss)",
                        (str(question_id), str(thread_id), json.dumps(payload, ensure_ascii=False)),
                    ),
                )
            except Exception:
                pass

    def _emit_user_question_resolved(self, question_id: str, thread_id: str) -> None:
        if self._conn is not None:
            try:
                self._conn.emit_signal(
                    None,
                    DAEMON_OBJ_PATH,
                    DAEMON_IFACE,
                    "UserQuestionResolved",
                    GLib.Variant("(ss)", (str(question_id), str(thread_id))),
                )
            except Exception:
                pass

    def _on_compositor_chat_submitted(
        self, _conn: Any, _sender: str, _path: str, _iface: str, _sig: str, params: GLib.Variant
    ) -> None:
        text, attached_ids = params.unpack()
        drv = self.agents.active()
        thread = self.chats.ensure_active(driver=self.agents.active_name, model=drv.get_model())
        drv.set_prompt_context(
            self.instructions.config,
            thread.instructions,
            boost_active=self._boost_active,
            overlay_allowed=resolve_overlay_allowed(
                self.policy.config.windows.ai_overlay_default, thread.instructions
            ),
        )
        drv.submit(str(text), [int(x) for x in attached_ids], self._emit_chat_message)

    def _on_bus_name_owner_changed(
        self, _conn: Any, _sender: str, _path: str, _iface: str, _sig: str, params: GLib.Variant
    ) -> None:
        name, old_owner, new_owner = params.unpack()
        if old_owner and not new_owner:
            with self._sender_cache_lock:
                self._sender_pid_cache.pop(str(old_owner), None)
                self._sender_thread_bindings.pop(str(old_owner), None)
        if name == COMPOSITOR_BUS_NAME:
            if new_owner:
                self._compositor_ever_seen = True
            self.orchestrator.notify_window_or_boost_changed()

    def _on_compositor_emergency_stop(self, *_args: Any) -> None:
        self._cancel_all_pending_approvals()
        self.orchestrator.stop_all()
        self.agents.active().stop()

    def _on_compositor_approval_resolved(
        self, _conn: Any, _sender: str, _path: str, _iface: str, _sig: str, params: GLib.Variant
    ) -> None:
        req_id, approved, options = params.unpack()
        self._resolve_approval(str(req_id), bool(approved), dict(options))

    def _resolve_approval(self, req_id: str, approved: bool, options: dict[str, Any]) -> None:
        # Pop atomically so duplicate RPC + signal deliveries only resolve and log once (FUNC-11)
        with self._approval_lock:
            pending = self._pending_approvals.pop(req_id, None)
        if pending is None:
            return
        pending.approved = approved
        pending.options = options
        pending.event.set()
        self.audit.log(
            "approval",
            "resolved",
            "allow" if approved else "deny",
            actor="user",
            detail={"req_id": req_id, "options": options},
        )

    def _handle_method_call(
        self,
        _conn: Gio.DBusConnection,
        sender: str,
        _obj_path: str,
        _iface_name: str,
        method_name: str,
        params: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        # Dispatch potentially blocking calls on worker threads so GLib MainLoop stays responsive (FUNC-13)
        blocking_methods = {
            "ConsoleExec",
            "ConsoleSendInput",
            "RequestApproval",
            "AskUser",
            "GetA11ySnapshot",
            "ReadA11yText",
            "InvokeA11yAction",
            "CaptureWindowPng",
            "SetWindowOverlay",
            "ClearWindowOverlay",
            "ListWindowOverlays",
            "AccessUserClipboard",
            "WindowHostClipboardAction",
            "ListAgentModels",
            "TestAgentConnection",
            "DetectWindowDirectory",
        }
        if method_name in blocking_methods:
            threading.Thread(
                target=self._invoke_and_reply,
                args=(method_name, params, sender, invocation),
                daemon=True,
            ).start()
        else:
            self._invoke_and_reply(method_name, params, sender, invocation)

    def _invoke_and_reply(
        self,
        method_name: str,
        params: GLib.Variant,
        sender: str,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        try:
            result = self._dispatch(method_name, params.unpack() if params else (), sender)
            invocation.return_value(result)
        except MutaError as exc:
            invocation.return_dbus_error(f"org.muta.AiDesktop.Error.{exc.code}", exc.message)
        except Exception as exc:
            invocation.return_dbus_error("org.muta.AiDesktop.Error.INTERNAL", str(exc))

    def _dispatch(self, method: str, args: tuple[Any, ...], sender: str) -> GLib.Variant | None:
        if method in _PRIVILEGED_DBUS_METHODS:
            self._verify_trusted_ui_caller(sender, method)

        if method == "GetPolicy":
            return GLib.Variant("(s)", (json.dumps(self.policy.config.to_dict(), ensure_ascii=False),))

        if method == "UpdatePolicy":
            data = json.loads(args[0])
            self.policy.update_from_dict(data)
            self.audit.log("policy", "update", "allow", actor="user")
            return GLib.Variant("(b)", (True,))

        if method == "SetPolicyProfile":
            self.policy.set_profile(args[0])
            self.audit.log("policy", "set_profile", "allow", actor="user", detail={"profile": args[0]})
            return GLib.Variant("(b)", (True,))

        if method == "EvaluatePermission":
            action, ctx = args[0], dict(args[1])
            caller_tid = self._resolve_caller_thread(sender, ctx.pop("thread_token", None))
            if "window_id" in ctx and int(ctx.get("window_id") or 0) > 0:
                wid_eval = int(ctx["window_id"])
                is_write_eval = action in ("gui.input",)
                ok_w, reason_w = self.orchestrator.authorize_window_access(
                    caller_tid, wid_eval, write=is_write_eval
                )
                if not ok_w:
                    return GLib.Variant("(ss)", ("deny", reason_w))
            if action == "gui.overlay" and "overlay_enabled" not in ctx:
                ctx["overlay_enabled"] = self._effective_overlay_allowed(caller_tid)
            ev = self.policy.evaluate(action, ctx)
            return GLib.Variant("(ss)", (ev.decision, ev.reason))

        if method == "LogGuiAudit":
            action, window_id, decision, detail_json = str(args[0]), int(args[1]), str(args[2]), str(args[3])
            try:
                detail = json.loads(detail_json) if detail_json else {}
            except Exception:
                detail = {"raw": detail_json[:200]}
            if not isinstance(detail, dict):
                detail = {"value": detail}
            detail["window_id"] = window_id
            norm_dec = decision if decision in ("allow", "ask", "deny") else "allow"
            self.audit.log("gui", action, norm_dec, detail=detail)  # type: ignore[arg-type]
            return None

        if method == "GetAllowedDirs":
            dirs = self.policy.get_allowed_dirs()
            return GLib.Variant("(a(ss))", (dirs,))

        if method == "SetAllowedDirs":
            dirs = [(str(p), str(m)) for p, m in args[0]]
            self.policy.set_allowed_dirs(dirs)  # type: ignore[arg-type]
            self.audit.log("policy", "set_allowed_dirs", "allow", actor="user", detail={"dirs": dirs})
            return GLib.Variant("(b)", (True,))

        if method == "GetA11ySnapshot":
            window_id = int(args[0])
            opts = dict(args[1])
            caller_tid = self._resolve_caller_thread(sender, opts.pop("thread_token", None))
            comp_avail = self._require_compositor_or_headless(
                action_label="get_a11y_snapshot", window_id=window_id
            )
            self._ensure_window_access(
                caller_tid, window_id, write=False, action_label="get_a11y_snapshot"
            )
            geometry: list[int] | None = None
            excluded_wins: list[dict[str, Any]] | None = None
            if comp_avail:
                win_meta = self.compositor.get_window_by_id(window_id)
                if win_meta is None:
                    self.audit.log("gui", "get_a11y_snapshot", "deny", detail={"window_id": window_id, "reason": "not_readable"})
                    raise MutaError(
                        ERR_PERMISSION_DENIED,
                        f"Window {window_id} is not readable by AI (OWNER_USER and not flagged readable)",
                    )
                # SEC-13: Never allow caller-supplied opts["pid"|"title"|"app_id"] to override compositor metadata
                pid = int(win_meta["pid"]) if win_meta.get("pid") else None
                title = str(win_meta["title"]) if win_meta.get("title") is not None else None
                app_id = str(win_meta["app_id"]) if win_meta.get("app_id") is not None else None
                owner = str(win_meta.get("owner") or "OWNER_USER")
                readable = bool(win_meta.get("readable", False))
                raw_geom = win_meta.get("geometry")
                if isinstance(raw_geom, (list, tuple)) and len(raw_geom) == 4:
                    geometry = [int(v) for v in raw_geom]
                excluded_wins = self._collect_excluded_a11y_windows(window_id)
            else:
                pid = int(opts["pid"]) if "pid" in opts else None
                title = str(opts["title"]) if "title" in opts else None
                app_id = str(opts["app_id"]) if "app_id" in opts else None
                owner = "OWNER_AI"
                readable = True
            self._enforce_window_read_policy(
                window_id, app_id or "", owner, readable, action_label="get_a11y_snapshot"
            )
            snap_id, tree_json, truncated = self.a11y.get_snapshot(
                window_id,
                pid=pid,
                title=title,
                app_id=app_id,
                geometry=geometry,
                excluded_windows=excluded_wins,
                diff_from=str(opts["diff_from"]) if opts.get("diff_from") else None,
                max_depth=int(opts.get("max_depth", 12)),
                max_nodes=int(opts.get("max_nodes", 250)),
            )
            self.audit.log("gui", "get_a11y_snapshot", "allow", detail={"window_id": window_id, "app_id": app_id or ""})
            return GLib.Variant("(ssb)", (snap_id, tree_json, truncated))

        if method == "ReadA11yText":
            window_id = int(args[0])
            opts = dict(args[1])
            caller_tid = self._resolve_caller_thread(sender, opts.pop("thread_token", None))
            comp_avail = self._require_compositor_or_headless(
                action_label="read_a11y_text", window_id=window_id
            )
            self._ensure_window_access(
                caller_tid, window_id, write=False, action_label="read_a11y_text"
            )
            geometry: list[int] | None = None
            excluded_wins: list[dict[str, Any]] | None = None
            if comp_avail:
                win_meta = self.compositor.get_window_by_id(window_id)
                if win_meta is None:
                    self.audit.log("gui", "read_a11y_text", "deny", detail={"window_id": window_id, "reason": "not_readable"})
                    raise MutaError(
                        ERR_PERMISSION_DENIED,
                        f"Window {window_id} is not readable by AI (OWNER_USER and not flagged readable)",
                    )
                # SEC-13: Never allow caller-supplied opts["pid"|"title"|"app_id"] to override compositor metadata
                pid = int(win_meta["pid"]) if win_meta.get("pid") else None
                title = str(win_meta["title"]) if win_meta.get("title") is not None else None
                app_id = str(win_meta["app_id"]) if win_meta.get("app_id") is not None else None
                owner = str(win_meta.get("owner") or "OWNER_USER")
                readable = bool(win_meta.get("readable", False))
                raw_geom = win_meta.get("geometry")
                if isinstance(raw_geom, (list, tuple)) and len(raw_geom) == 4:
                    geometry = [int(v) for v in raw_geom]
                excluded_wins = self._collect_excluded_a11y_windows(window_id)
            else:
                pid = int(opts["pid"]) if "pid" in opts else None
                title = str(opts["title"]) if "title" in opts else None
                app_id = str(opts["app_id"]) if "app_id" in opts else None
                owner = "OWNER_AI"
                readable = True
            self._enforce_window_read_policy(
                window_id, app_id or "", owner, readable, action_label="read_a11y_text"
            )
            res = self.a11y.read_window_text(
                window_id,
                pid=pid,
                title=title,
                app_id=app_id,
                geometry=geometry,
                excluded_windows=excluded_wins,
                snapshot_id=str(opts["snapshot_id"]) if opts.get("snapshot_id") else None,
                ref_id=str(opts["ref_id"]) if opts.get("ref_id") else None,
                max_chars=int(opts.get("max_chars", 32000)),
            )
            self.audit.log(
                "gui",
                "read_a11y_text",
                "allow",
                detail={
                    "window_id": window_id,
                    "app_id": app_id or "",
                    "char_count": int(res.get("char_count", 0)),
                },
            )
            return GLib.Variant("(s)", (json.dumps(res, ensure_ascii=False),))

        if method == "InvokeA11yAction":
            window_id, snap_id, ref_id, action, value = args
            wid = int(window_id)
            caller_tid = self._resolve_caller_thread(sender)
            comp_avail = self._require_compositor_or_headless(
                action_label=f"a11y.{action}", window_id=wid
            )
            self._ensure_window_access(caller_tid, wid, write=True, action_label=f"a11y.{action}")
            app_id = ""
            owner = "OWNER_AI"
            paused = False
            if comp_avail:
                win_meta = self.compositor.get_window_by_id(wid)
                owner = str(win_meta.get("owner", "OWNER_USER")) if win_meta else "OWNER_USER"
                paused = bool(win_meta.get("paused", False)) if win_meta else False
                app_id = str(win_meta.get("app_id") or "") if win_meta else ""
                if owner == "OWNER_USER":
                    self.audit.log("gui", f"a11y.{action}", "deny", detail={"window_id": wid, "reason": "OWNER_USER"})
                    raise MutaError(
                        ERR_PERMISSION_DENIED,
                        "ERR_PERMISSION_DENIED: AT-SPI2 action blocked on OWNER_USER window",
                    )
                if owner == "OWNER_SHARED" and paused:
                    raise MutaError(
                        ERR_PAUSED_BY_USER,
                        "ERR_PAUSED_BY_USER: OWNER_SHARED window is paused by user intervention",
                    )
            self._enforce_gui_input_policy(
                wid, app_id, owner=owner, paused=paused, action_label=f"a11y.{action}"
            )
            handled = self.a11y.invoke_action(wid, str(snap_id), str(ref_id), str(action), str(value))
            self.audit.log(
                "gui",
                f"a11y.{action}",
                "allow",
                detail={"window_id": wid, "ref": str(ref_id), "app_id": app_id, "handled": handled},
            )
            return GLib.Variant("(b)", (handled,))

        if method == "GetA11yRefBounds":
            window_id, snap_id, ref_id = args
            caller_tid = self._resolve_caller_thread(sender)
            self._require_compositor_or_headless(
                action_label="get_a11y_ref_bounds", window_id=int(window_id)
            )
            self._ensure_window_access(
                caller_tid, int(window_id), write=False, action_label="get_a11y_ref_bounds"
            )
            bounds = self.a11y.get_ref_bounds(int(window_id), str(snap_id), str(ref_id))
            return GLib.Variant("(iiii)", (int(bounds[0]), int(bounds[1]), int(bounds[2]), int(bounds[3])))

        if method == "ListA11yWindows":
            caller_tid = self._resolve_caller_thread(sender)
            wins = self._filtered_a11y_windows(thread_id=caller_tid)
            return GLib.Variant("(s)", (json.dumps(wins, ensure_ascii=False),))

        if method == "CaptureWindowPng":
            window_id = int(args[0])
            overlay_som = bool(args[1])
            raw_crop = dict(args[2])
            caller_tid = self._resolve_caller_thread(sender, raw_crop.pop("thread_token", None))
            crop = raw_crop or None
            comp_avail = self._require_compositor_or_headless(
                action_label="capture_window", window_id=window_id
            )
            self._ensure_window_access(
                caller_tid, window_id, write=False, action_label="capture_window"
            )
            logical_size: tuple[int, int] | None = None
            app_id = ""
            if comp_avail:
                win_meta = self.compositor.get_window_by_id(window_id)
                if win_meta is None:
                    self.audit.log("gui", "capture_window", "deny", detail={"window_id": window_id, "reason": "not_readable"})
                    raise MutaError(
                        ERR_PERMISSION_DENIED,
                        f"Window {window_id} is not readable by AI",
                    )
                app_id = str(win_meta.get("app_id") or "")
                self._enforce_window_read_policy(
                    window_id,
                    app_id,
                    str(win_meta.get("owner") or "OWNER_USER"),
                    bool(win_meta.get("readable", False)),
                    action_label="capture_window",
                )
                raw_geom = win_meta.get("geometry")
                if isinstance(raw_geom, (list, tuple)) and len(raw_geom) == 4 and int(raw_geom[2]) > 0 and int(raw_geom[3]) > 0:
                    logical_size = (int(raw_geom[2]), int(raw_geom[3]))
            else:
                self._enforce_window_read_policy(
                    window_id, "", "OWNER_AI", True, action_label="capture_window"
                )
            snap = self.a11y.get_latest_snapshot(window_id) if overlay_som else None
            payload = self.capture.capture_png_b64(
                window_id,
                crop=crop,
                overlay_som=overlay_som,
                snapshot=snap,
                logical_size=logical_size,
            )
            self.audit.log(
                "gui",
                "capture_window",
                "allow",
                detail={"window_id": window_id, "app_id": app_id, "overlay_som": overlay_som, "cropped": bool(crop)},
            )
            return GLib.Variant("(s)", (json.dumps(payload, ensure_ascii=False),))

        if method == "SetWindowOverlay":
            caller_tid = self._resolve_caller_thread(sender)
            wid = int(args[0])
            mode = str(args[1] or "set")
            raw_json = str(args[2] or "[]")
            ttl_ms = int(args[3])
            try:
                parsed_items = json.loads(raw_json)
            except json.JSONDecodeError as exc:
                raise MutaError(ERR_INVALID_ARGUMENT, f"Invalid items_json: {exc}") from exc
            res = self._handle_set_window_overlay(
                wid,
                mode,
                parsed_items,
                ttl_ms=ttl_ms if ttl_ms > 0 else None,
                thread_id=caller_tid,
            )
            return GLib.Variant("(s)", (json.dumps(res, ensure_ascii=False),))

        if method == "ClearWindowOverlay":
            caller_tid = self._resolve_caller_thread(sender)
            wid = int(args[0])
            item_ids = [str(x) for x in (args[1] or [])]
            res = self._handle_clear_window_overlay(wid, item_ids, thread_id=caller_tid)
            return GLib.Variant("(s)", (json.dumps(res, ensure_ascii=False),))

        if method == "ListWindowOverlays":
            caller_tid = self._resolve_caller_thread(sender)
            wid = int(args[0])
            res = self._handle_list_window_overlays(wid, thread_id=caller_tid)
            return GLib.Variant("(s)", (json.dumps(res, ensure_ascii=False),))

        if method == "ConsoleExec":
            caller_tid = self._resolve_caller_thread(sender)
            session_id, command, timeout_ms = str(args[0]), str(args[1]), int(args[2])
            self._ensure_console_access(caller_tid, session_id, action_label="exec")
            cancel_ev = self.orchestrator.get_active_cancel_event(caller_tid)
            res = self.console.exec(
                session_id, command, timeout_ms=timeout_ms, cancel_event=cancel_ev
            )
            return GLib.Variant(
                "(isssb)",
                (res.exit_code, res.stdout, res.stderr, res.cwd, res.timed_out),
            )

        if method == "ConsoleSendInput":
            caller_tid = self._resolve_caller_thread(sender)
            session_id = str(args[0])
            self._ensure_console_access(caller_tid, session_id, action_label="send_input")
            self.console.send_input(session_id, str(args[1]))
            return None

        if method == "ConsoleReadBuffer":
            caller_tid = self._resolve_caller_thread(sender)
            session_id = str(args[0])
            self._ensure_console_access(caller_tid, session_id, action_label="read_buffer")
            next_seq, text = self.console.read_buffer(session_id, int(args[1]))
            return GLib.Variant("(us)", (next_seq, text))

        if method == "ConsoleListSessions":
            caller_tid = self._resolve_caller_thread(sender)
            return GLib.Variant(
                "(s)",
                (json.dumps(self._filter_console_sessions(caller_tid), ensure_ascii=False),),
            )

        if method == "ConsoleOpenExternalTerminal":
            ok = self.console.open_external_terminal(str(args[0]), wayland_display=str(args[1]))
            return GLib.Variant("(b)", (ok,))

        if method == "DetectWindowDirectory":
            window_id, pid, app_id, title = int(args[0]), int(args[1]), str(args[2]), str(args[3])
            info = self.sandbox_apps.detect_directory(
                window_id=window_id, pid=pid, app_id=app_id, title=title
            )
            return GLib.Variant("(s)", (json.dumps(info, ensure_ascii=False),))

        if method == "LaunchSandboxedApp":
            kind, target_dir, dir_mode, target_owner, orig_wid, wl_disp = (
                str(args[0]),
                str(args[1]),
                str(args[2]),
                str(args[3]),
                int(args[4]),
                str(args[5]),
            )
            source_app_id = str(args[6]) if len(args) > 6 else ""
            mode_val = "ro" if dir_mode == "ro" else "rw"
            inc_policy = self._boost_active and self.policy.config.boost.sandbox_mode != "unrestricted"
            inc_home = self._boost_active and self.policy.config.boost.sandbox_mode == "home_plus_policy"
            inst = self.sandbox_apps.launch_sandboxed_app(
                kind=kind,
                target_dir=target_dir,
                dir_mode=mode_val,
                target_owner=target_owner,
                original_window_id=orig_wid,
                wayland_display=wl_disp,
                source_app_id=source_app_id,
                include_policy_dirs=inc_policy,
                include_home_rw=inc_home,
            )
            return GLib.Variant("(s)", (json.dumps(inst, ensure_ascii=False),))

        if method == "CheckSandboxBusy":
            busy = self.sandbox_apps.check_busy(str(args[0]))
            return GLib.Variant("(s)", (json.dumps(busy, ensure_ascii=False),))

        if method == "CloseSandbox":
            ok = self.sandbox_apps.close_sandbox(str(args[0]))
            return GLib.Variant("(b)", (ok,))

        if method == "MatchWindowPid":
            pid = int(args[0])
            ai_pids = [int(p) for p in args[1]]
            res = self.sandbox_apps.match_pid(pid, ai_window_pids=ai_pids)
            return GLib.Variant("(s)", (json.dumps(res, ensure_ascii=False),))

        if method == "ListSandboxes":
            return GLib.Variant("(s)", (json.dumps(self.sandbox_apps.list_instances(), ensure_ascii=False),))

        if method == "SubmitChat":
            text, attached = str(args[0]), [int(x) for x in args[1]]
            self.orchestrator.submit(None, text, attached, conflict_mode="exclude")
            return None

        if method == "SubmitChatToThread":
            tid = str(args[0]).strip() or None
            text = str(args[1])
            attached = [int(x) for x in args[2]]
            cmode_raw = str(args[3] or "ask").strip().lower()
            cmode: Literal["ask", "wait", "exclude"] = (
                cmode_raw if cmode_raw in ("ask", "wait", "exclude") else "ask"  # type: ignore[assignment]
            )
            res = self.orchestrator.submit(tid, text, attached, conflict_mode=cmode)
            return GLib.Variant("(s)", (json.dumps(res, ensure_ascii=False),))

        if method == "QueueChatMessage":
            tid, text = str(args[0]).strip(), str(args[1])
            res = self.orchestrator.queue_message(tid, text)
            return GLib.Variant("(s)", (json.dumps(res, ensure_ascii=False),))

        if method == "CancelQueuedMessage":
            tid, item_id = str(args[0]).strip(), str(args[1]).strip()
            ok = self.orchestrator.cancel_queued_message(tid, item_id)
            return GLib.Variant("(b)", (ok,))

        if method == "SteerChatThread":
            tid, item_id = str(args[0]).strip(), str(args[1]).strip()
            ok = self.orchestrator.steer_thread(tid, item_id)
            return GLib.Variant("(b)", (ok,))

        if method == "StopChatThread":
            tid = str(args[0]).strip()
            ok = self.orchestrator.stop_thread(tid)
            return GLib.Variant("(b)", (ok,))

        if method == "StopAllChats":
            self._cancel_all_pending_approvals()
            cnt = self.orchestrator.stop_all()
            self.agents.active().stop()
            return GLib.Variant("(u)", (int(cnt),))

        if method == "GetThreadRuntimeStates":
            return GLib.Variant("(s)", (json.dumps(self.orchestrator.get_all_states(), ensure_ascii=False),))

        if method == "SetChatPinned":
            tid, pinned = str(args[0]).strip(), bool(args[1])
            ok = self.chats.set_thread_pinned(tid, pinned)
            return GLib.Variant("(b)", (ok,))

        if method == "GetChatThreadMessages":
            tid = str(args[0]).strip() or None
            before_idx = int(args[1])
            limit = int(args[2]) or 50
            page = self.chats.get_thread_messages_page(
                tid,
                before_index=before_idx if before_idx >= 0 else None,
                limit=limit,
            )
            if page is None:
                page = {
                    "thread_id": tid or "",
                    "messages": [],
                    "start_index": 0,
                    "end_index": 0,
                    "total_count": 0,
                    "has_more": False,
                }
            return GLib.Variant("(s)", (json.dumps(page, ensure_ascii=False),))

        if method == "PruneExpiredChatThreads":
            deleted = self._prune_expired_chats()
            return GLib.Variant("(as)", (deleted,))

        if method == "AskUser":
            tid = str(args[0]).strip()
            raw_payload = str(args[1] or "{}")
            try:
                parsed = json.loads(raw_payload)
                if not isinstance(parsed, dict):
                    parsed = {"prompt": raw_payload}
            except Exception:
                parsed = {"prompt": raw_payload}
            caller_tid = self._resolve_caller_thread(sender, parsed.pop("_thread_token", None))
            eff_tid = caller_tid or tid
            res = self.orchestrator.ask_user(eff_tid, parsed)
            return GLib.Variant("(s)", (json.dumps(res, ensure_ascii=False),))

        if method == "ResolveUserQuestion":
            qid = str(args[0]).strip()
            raw_resp = str(args[1] or "{}")
            try:
                parsed = json.loads(raw_resp)
                if not isinstance(parsed, dict):
                    parsed = {"status": "answered", "answer": raw_resp}
            except Exception:
                parsed = {"status": "answered", "answer": raw_resp}
            ok = self.orchestrator.resolve_user_question(qid, parsed)
            return GLib.Variant("(b)", (ok,))

        if method == "ReportAgentProgress":
            tid, msg, kind = str(args[0]).strip(), str(args[1]), str(args[2] or "note")
            caller_tid = self._resolve_caller_thread(sender)
            ok = self.orchestrator.report_progress(caller_tid or tid, msg, kind)
            return GLib.Variant("(b)", (ok,))

        if method == "SetAgentDriver":
            drv_name = str(args[0])
            self.agents.set_active(drv_name)
            d = self.policy.config.to_dict()
            d["agent"]["driver"] = drv_name
            d["agent"]["model"] = self.agents.active().get_model()
            self.policy.update_from_dict(d)
            self._emit_instructions_changed(self.instructions.config)
            return GLib.Variant("(b)", (True,))

        if method == "GetAgentDriver":
            return GLib.Variant("(sas)", (self.agents.active_name, self.agents.list_drivers()))

        if method == "ListAgentModels":
            refresh = bool(args[0])
            drv = self.agents.active()
            payload = {
                "driver": self.agents.active_name,
                "current_model": drv.get_model(),
                "models": drv.list_models(refresh=refresh),
                "drivers": self.agents.driver_metadata(),
            }
            return GLib.Variant("(s)", (json.dumps(payload, ensure_ascii=False),))

        if method == "SetAgentModel":
            mid = str(args[0])
            self.agents.active().set_model(mid)
            d = self.policy.config.to_dict()
            d["agent"]["driver"] = self.agents.active_name
            d["agent"]["model"] = mid
            self.policy.update_from_dict(d)
            return GLib.Variant("(b)", (True,))

        if method == "StopChat":
            aid = self.chats.active_id
            if aid:
                self.orchestrator.stop_thread(aid)
            self.agents.active().stop()
            return None

        if method == "ResetChatSession":
            aid = self.chats.active_id
            if aid:
                self.orchestrator.stop_thread(aid)
            drv = self.agents.active()
            self.chats.create_thread(driver=self.agents.active_name, model=drv.get_model())
            return None

        if method == "ListChatThreads":
            ttl_days = int(getattr(self.policy.config.agent, "history_ttl_days", 30) or 0)
            prot = self.orchestrator.protected_thread_ids()
            listing = self.chats.list_threads(ttl_days=ttl_days, protected_ids=prot)
            all_rt = self.orchestrator.get_all_states().get("threads", {})
            for item in listing.get("threads", []):
                rt = all_rt.get(item["id"])
                item["runtime_state"] = rt["state"] if rt else "idle"
                item["unread"] = bool(rt["unread"]) if rt else False
                item["has_pending_question"] = bool(rt and rt.get("pending_question"))
                item["queued_count"] = len(rt.get("queued_messages") or []) if rt else 0
            return GLib.Variant("(s)", (json.dumps(listing, ensure_ascii=False),))

        if method == "GetChatThread":
            tid = str(args[0]).strip() or None
            thread_dict = self.chats.get_thread(tid, touch=True)
            if thread_dict is None:
                drv = self.agents.active()
                thread_dict = self.chats.ensure_active(
                    driver=self.agents.active_name, model=drv.get_model()
                ).to_dict()
            self.orchestrator.mark_thread_read(str(thread_dict["id"]))
            thread_dict["runtime"] = self.orchestrator.get_thread_state(str(thread_dict["id"]))
            return GLib.Variant("(s)", (json.dumps(thread_dict, ensure_ascii=False),))

        if method == "CreateChatThread":
            drv = self.agents.active()
            thread = self.chats.create_thread(driver=self.agents.active_name, model=drv.get_model())
            tdict = thread.to_dict()
            tdict["runtime"] = self.orchestrator.get_thread_state(thread.id)
            return GLib.Variant("(s)", (json.dumps(tdict, ensure_ascii=False),))

        if method == "SelectChatThread":
            tid = str(args[0]).strip()
            thread_dict = self.chats.select_thread(tid)
            self.orchestrator.mark_thread_read(tid)
            thread_dict["runtime"] = self.orchestrator.get_thread_state(tid)
            return GLib.Variant("(s)", (json.dumps(thread_dict, ensure_ascii=False),))

        if method == "DeleteChatThread":
            tid = str(args[0]).strip()
            self.orchestrator.purge_thread(tid)
            self.console.close_session(thread_console_session_id(tid), ignore_missing=True)
            ok = self.chats.delete_thread(tid)
            return GLib.Variant("(b)", (ok,))

        if method == "SetChatWindows":
            tid = str(args[0]).strip()
            raw_wins = str(args[1] or "[]")
            parsed = json.loads(raw_wins)
            if not isinstance(parsed, list):
                raise MutaError(ERR_INVALID_ARGUMENT, "windows_json must be a JSON array")
            ok = self.chats.set_thread_windows(tid, parsed)
            return GLib.Variant("(b)", (ok,))

        if method == "SetChatInstructions":
            tid = str(args[0]).strip()
            raw_inst = str(args[1] or "{}")
            try:
                parsed = json.loads(raw_inst)
                saved = self.chats.set_thread_instructions(tid, parsed)
            except (json.JSONDecodeError, ValueError) as exc:
                raise MutaError(ERR_INVALID_ARGUMENT, f"Invalid thread instructions: {exc}") from exc
            if saved is None:
                return GLib.Variant("(b)", (False,))
            self.audit.log(
                "instructions",
                "set_thread",
                "allow",
                actor="user",
                detail={
                    "thread_id": tid,
                    "disable_global": bool(saved.get("disable_global")),
                    "override_count": len(saved.get("rule_overrides") or {}),
                    "has_custom_text": bool(str(saved.get("custom_text") or "").strip()),
                    "allow_overlay": saved.get("allow_overlay"),
                },
            )
            return GLib.Variant("(b)", (True,))

        if method == "GetInstructions":
            payload = self._instructions_payload_dict()
            return GLib.Variant("(s)", (json.dumps(payload, ensure_ascii=False),))

        if method == "UpdateInstructions":
            raw_json = str(args[0] or "{}")
            try:
                parsed = json.loads(raw_json)
                cfg = self.instructions.update_from_dict(parsed)
            except (json.JSONDecodeError, ValueError) as exc:
                raise MutaError(ERR_INVALID_ARGUMENT, f"Invalid instructions config: {exc}") from exc
            self.audit.log(
                "instructions",
                "update",
                "allow",
                actor="user",
                detail={
                    "system_prompt_mode": cfg.system_prompt_mode,
                    "rule_count": len(cfg.rules),
                    "enabled_count": sum(1 for r in cfg.rules if r.enabled),
                    "total_bytes": cfg.total_bytes(),
                },
            )
            return GLib.Variant("(b)", (True,))

        if method == "PreviewInstructions":
            boost_flag = bool(args[0])
            tid = str(args[1] or "").strip()
            thread_inst: ChatThreadInstructions | None = None
            attached_ids: list[int] = []
            if tid:
                tdict = self.chats.get_thread(tid)
                if tdict is not None:
                    thread_inst = ChatThreadInstructions.from_dict(tdict.get("instructions"), strict=False)
                    attached_ids = [
                        int(w["window_id"])
                        for w in (tdict.get("window_contexts") or [])
                        if isinstance(w, dict) and w.get("window_id")
                    ]
            composed = compose_prompt(
                self.instructions.config,
                attached_window_ids=attached_ids,
                driver_kind=driver_kind_for(self.agents.active_name),
                thread_instructions=thread_inst,
                boost_active=boost_flag,
                overlay_allowed=resolve_overlay_allowed(
                    self.policy.config.windows.ai_overlay_default, thread_inst
                ),
                autonomous_mode=resolve_autonomous_mode(
                    bool(self.policy.config.agent.autonomous_default), thread_inst
                ),
            )
            return GLib.Variant("(s)", (json.dumps(composed.to_preview_dict(), ensure_ascii=False),))

        if method == "GetGlobalWindows":
            return GLib.Variant("(s)", (json.dumps(self.chats.get_global_windows(), ensure_ascii=False),))

        if method == "SetGlobalWindows":
            raw_wins = str(args[0] or "[]")
            parsed = json.loads(raw_wins)
            if not isinstance(parsed, list):
                raise MutaError(ERR_INVALID_ARGUMENT, "windows_json must be a JSON array")
            self.chats.set_global_windows(parsed)
            return GLib.Variant("(b)", (True,))

        if method == "OpenSettings":
            ok = self._launch_settings_window(str(args[0]).strip(), str(args[1]).strip())
            return GLib.Variant("(b)", (ok,))

        if method == "GetGeminiApiKeyStatus":
            return GLib.Variant("(b)", (has_provider_api_key("gemini"),))

        if method == "SetGeminiApiKey":
            key_val = str(args[0]).strip()
            set_provider_api_key("gemini", key_val)
            self.agents.invalidate_model_cache("gemini-api")
            self.audit.log("settings", "set_provider_api_key", "allow", actor="user", detail={"provider": "gemini", "cleared": not bool(key_val)})
            return GLib.Variant("(b)", (True,))

        if method == "GetProviderApiKeyStatus":
            provider = normalize_api_provider(str(args[0]))
            return GLib.Variant("(b)", (has_provider_api_key(provider),))

        if method == "SetProviderApiKey":
            provider = normalize_api_provider(str(args[0]))
            key_val = str(args[1]).strip()
            set_provider_api_key(provider, key_val)
            for target_drv in {
                "gemini": ("gemini-api",),
                "anthropic": ("claude-api", "claude"),
                "openai_compat": ("openai-compat",),
            }.get(provider, ()):
                self.agents.invalidate_model_cache(target_drv)
            self.audit.log(
                "settings",
                "set_provider_api_key",
                "allow",
                actor="user",
                detail={"provider": provider, "cleared": not bool(key_val)},
            )
            return GLib.Variant("(b)", (True,))

        if method == "TestAgentConnection":
            drv_name = str(args[0]).strip()
            drv = self.agents.get(drv_name) if drv_name else self.agents.active()
            if drv is None:
                res = {"ok": False, "models_count": 0, "message": f"Unknown driver: {drv_name}"}
            else:
                res = drv.test_connection()
            return GLib.Variant("(s)", (json.dumps(res, ensure_ascii=False),))

        if method == "RequestApproval":
            category, summary, detail, timeout_ms = str(args[0]), str(args[1]), dict(args[2]), int(args[3])
            caller_tid = self._resolve_caller_thread(sender, detail.pop("thread_token", None))
            cancel_ev = self.orchestrator.get_active_cancel_event(caller_tid)
            approved, opts = self._request_approval_sync(
                category, summary, detail, timeout_ms=timeout_ms, cancel_event=cancel_ev
            )
            return GLib.Variant("(bs)", (approved, json.dumps(opts, ensure_ascii=False)))

        if method == "ResolveApproval":
            req_id, approved, opts_json = str(args[0]), bool(args[1]), str(args[2])
            opts = json.loads(opts_json) if opts_json else {}
            self._resolve_approval(req_id, approved, opts)
            return None

        if method == "GetAuditTail":
            entries = self.audit.tail(limit=int(args[0]))
            return GLib.Variant("(s)", (json.dumps(entries, ensure_ascii=False),))

        if method == "SetClamshellMode":
            self.power.set_clamshell_mode(bool(args[0]))
            self._emit_power_state_changed()
            return None

        if method == "SetDisplayPowerSave":
            self.power.set_display_power_save(bool(args[0]))
            self._emit_power_state_changed()
            return None

        if method == "GetPowerState":
            return GLib.Variant("(bb)", (self.power._clamshell_enabled, self.power._display_off))

        if method == "GetBoostState":
            return GLib.Variant(
                "(bbs)",
                (self._boost_active, self._boost_paused, self.policy.config.boost.sandbox_mode),
            )

        if method == "SetBoostState":
            active, paused = bool(args[0]), bool(args[1])
            self._compositor_ever_seen = True
            self._boost_active = active
            self._boost_paused = paused if active else False
            self.console.refresh_sandbox_mounts()
            self.orchestrator.notify_window_or_boost_changed()
            self.audit.log(
                "boost",
                "set_state",
                "allow",
                actor="user",
                detail={
                    "active": self._boost_active,
                    "paused": self._boost_paused,
                    "sandbox_mode": self.policy.config.boost.sandbox_mode,
                },
            )
            self._emit_boost_state_changed()
            return GLib.Variant("(b)", (True,))

        if method == "SetSessionLocked":
            self.set_session_locked(bool(args[0]), source="compositor")
            return GLib.Variant("(b)", (True,))

        if method == "GetSessionState":
            return GLib.Variant(
                "(bb)",
                (bool(self._session_locked), self._is_headless_fallback_active()),
            )

        if method == "LaunchApp":
            res = self._launch_app_for_boost(
                str(args[0]), str(args[1]), str(args[2]), str(args[3])
            )
            return GLib.Variant("(s)", (json.dumps(res, ensure_ascii=False),))

        if method == "RegisterAgent":
            lease_id = self.watchdog.register(str(args[0]), sender)
            return GLib.Variant("(s)", (lease_id,))

        if method == "Heartbeat":
            self.watchdog.heartbeat(str(args[0]))
            return None

        if method == "BindConnectionToken":
            tok = str(args[0] or "").strip()
            tid = self._resolve_caller_thread(sender, tok)
            if not tid:
                raise MutaError(ERR_PERMISSION_DENIED, "ERR_PERMISSION_DENIED: Invalid thread token")
            if sender:
                with self._sender_cache_lock:
                    self._sender_thread_bindings[sender] = (tid, tok)
            return GLib.Variant("(b)", (True,))

        if method == "AccessUserClipboard":
            act, text_val, tok = str(args[0] or "read"), str(args[1] or ""), str(args[2] or "")
            caller_tid = self._resolve_caller_thread(sender, tok or None)
            res = self._handle_access_user_clipboard(act, text_val, thread_id=caller_tid)
            return GLib.Variant("(s)", (json.dumps(res, ensure_ascii=False),))

        if method == "WindowHostClipboardAction":
            wid, act, text_val, sel_all, tok = (
                int(args[0]),
                str(args[1] or "copy"),
                str(args[2] or ""),
                bool(args[3]),
                str(args[4] or ""),
            )
            caller_tid = self._resolve_caller_thread(sender, tok or None)
            res = self._handle_window_host_clipboard(
                wid, act, text_val, sel_all, thread_id=caller_tid
            )
            return GLib.Variant("(s)", (json.dumps(res, ensure_ascii=False),))

        raise ValueError(f"Unknown D-Bus method: {method}")
