"""Multi-thread chat execution orchestrator, window-lock manager & HITL ask-user coordinator.

Coordinates:
- Parallel background chat threads (default cap 3, configurable via policy.agent.max_parallel_threads)
- Serial auto-queueing while Boost Mode is active
- Per-thread runtime window locks (preserving saved window_contexts across idle threads,
  and prompting wait-vs-exclude on overlapping active runs)
- Mid-run append queue cards & immediate interrupt-and-steer
- Indefinite human-in-the-loop `desktop_ask_user` (question / manual action with automatic
  OWNER_AI -> OWNER_USER or OWNER_SHARED temporary handoff & restore)
- Event-driven wait-and-resume for `ERR_PAUSED_BY_USER` in Autonomous Mode
"""

from __future__ import annotations

import re
import secrets
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from .agent_driver import AgentDriver, AgentDriverRegistry, RunControl
from .chat_store import ChatStore
from .compositor_client import CompositorClient
from .instructions import (
    InstructionsEngine,
    resolve_autonomous_mode,
    resolve_overlay_allowed,
)
from .policy import PolicyEngine

ThreadStateKind = Literal["idle", "running", "waiting_user", "queued"]


def _now_hhmm() -> str:
    return datetime.now().strftime("%H:%M")


def thread_console_session_id(thread_id: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_.-]", "_", f"thread_{thread_id}")[:48]
    return clean or "default"


@dataclass
class QueuedPromptItem:
    id: str
    text: str
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "created_at": self.created_at,
        }


@dataclass
class PendingUserQuestion:
    question_id: str
    thread_id: str
    kind: Literal["question", "action"]
    prompt: str
    choices: list[str] = field(default_factory=list)
    allow_free_text: bool = True
    window_id: int = 0
    keep_readable: bool = False
    action_label: str = ""
    handoff_prev_owner: str = ""
    handoff_prev_readable: bool = False
    handoff_prev_boost: bool = False
    handoff_owner_epoch: int = 0
    handoff_applied: bool = False
    handoff_target_owner: str = ""
    handoff_window_title: str = ""
    handoff_privacy_wids: list[int] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    event: threading.Event = field(default_factory=threading.Event)
    response: dict[str, Any] = field(default_factory=dict)
    cancelled_by_stop: bool = False
    cli_disconnected: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "question_id": self.question_id,
            "thread_id": self.thread_id,
            "kind": self.kind,
            "prompt": self.prompt,
            "choices": list(self.choices),
            "allow_free_text": bool(self.allow_free_text),
            "window_id": int(self.window_id),
            "keep_readable": bool(self.keep_readable),
            "action_label": self.action_label,
            "handoff_applied": bool(self.handoff_applied),
            "handoff_target_owner": self.handoff_target_owner,
            "handoff_window_title": self.handoff_window_title,
            "created_at": self.created_at,
        }


@dataclass
class PendingStartRequest:
    thread_id: str
    text: str
    attached_window_ids: list[int]
    reason: Literal["boost_serial", "concurrency_limit", "window_conflict"]
    waiting_for_windows: list[int] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)


def _public_progress_items(items: list[dict[str, Any]], limit: int = 80) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for it in items[-limit:]:
        out.append({k: v for k, v in it.items() if not str(k).startswith("_")})
    return out


@dataclass
class ThreadRuntime:
    thread_id: str
    state: ThreadStateKind = "idle"
    thinking_text: str = ""
    progress_items: list[dict[str, Any]] = field(default_factory=list)
    queued_messages: list[QueuedPromptItem] = field(default_factory=list)
    pending_question: PendingUserQuestion | None = None
    locked_window_ids: list[int] = field(default_factory=list)
    unread: bool = False
    queue_reason: str = ""
    runner: AgentDriver | None = None
    run_control: RunControl | None = None
    active_gen: int = 0
    immediate_steer_upto_id: str = ""
    attached_window_ids: list[int] = field(default_factory=list)
    excluded_window_ids: set[int] = field(default_factory=set)
    auth_token: str = ""
    user_clipboard_approved: bool = False
    question_lock: threading.Lock = field(default_factory=threading.Lock)

    def to_dict(self) -> dict[str, Any]:
        return {
            "thread_id": self.thread_id,
            "state": self.state,
            "thinking_text": self.thinking_text,
            "progress_items": _public_progress_items(self.progress_items, limit=60),
            "queued_messages": [q.to_dict() for q in self.queued_messages],
            "pending_question": self.pending_question.to_dict() if self.pending_question else None,
            "locked_window_ids": list(self.locked_window_ids),
            "unread": bool(self.unread),
            "queue_reason": self.queue_reason,
        }


class ChatThreadOrchestrator:
    """Manages concurrent chat runs, window locking, mid-run steering, and HITL questions."""

    def __init__(
        self,
        *,
        policy: PolicyEngine,
        instructions: InstructionsEngine,
        chats: ChatStore,
        agents: AgentDriverRegistry,
        compositor_getter: Callable[[], CompositorClient],
        boost_state_getter: Callable[[], tuple[bool, bool]],
        desktop_blocked_getter: Callable[[], bool] | None = None,
        tool_executor_factory: Callable[[str], Callable[[str, dict[str, Any]], Any]],
        emit_chat_message: Callable[[str, str, dict[str, Any]], None],
        emit_thread_state: Callable[[str, dict[str, Any]], None],
        emit_question_requested: Callable[[str, str, dict[str, Any]], None],
        emit_question_resolved: Callable[[str, str], None],
    ) -> None:
        self._policy = policy
        self._instructions = instructions
        self._chats = chats
        self._agents = agents
        self._get_compositor = compositor_getter
        self._get_boost_state = boost_state_getter
        self._is_desktop_blocked = desktop_blocked_getter or (lambda: False)
        self._tool_executor_factory = tool_executor_factory
        self._emit_chat_message = emit_chat_message
        self._emit_thread_state = emit_thread_state
        self._emit_question_requested = emit_question_requested
        self._emit_question_resolved = emit_question_resolved

        self._lock = threading.RLock()
        self._unpause_cond = threading.Condition(self._lock)
        self._runtimes: dict[str, ThreadRuntime] = {}
        self._locked_windows: dict[int, str] = {}  # window_id -> holder thread_id
        self._token_to_thread: dict[str, str] = {}  # auth_token -> thread_id
        self._active_proxies: dict[int, str] = {}  # xdg-dbus-proxy pid -> thread_id
        self._handoff_privacy_windows: dict[int, set[str]] = {}  # window_id -> question_ids
        self._pending_starts: list[PendingStartRequest] = []
        self._pending_questions: dict[str, PendingUserQuestion] = {}

    def _get_or_create_rt_locked(self, thread_id: str) -> ThreadRuntime:
        rt = self._runtimes.get(thread_id)
        if rt is None:
            rt = ThreadRuntime(thread_id=thread_id)
            self._runtimes[thread_id] = rt
        return rt

    def _emit_state_snapshot(self, rt: ThreadRuntime) -> None:
        snap = rt.to_dict()
        try:
            self._emit_thread_state(rt.thread_id, snap)
        except Exception:
            pass

    def protected_thread_ids(self) -> set[str]:
        """Return thread IDs that must not be pruned by inactivity TTL."""
        with self._lock:
            return {
                tid
                for tid, rt in self._runtimes.items()
                if rt.state in ("running", "waiting_user", "queued") or rt.pending_question is not None
            }

    def get_all_states(self) -> dict[str, Any]:
        with self._lock:
            return {
                "threads": {tid: rt.to_dict() for tid, rt in self._runtimes.items()},
                "locked_windows": {str(wid): tid for wid, tid in self._locked_windows.items()},
                "pending_queue": [
                    {
                        "thread_id": p.thread_id,
                        "reason": p.reason,
                        "waiting_for_windows": list(p.waiting_for_windows),
                    }
                    for p in self._pending_starts
                ],
            }

    def get_thread_state(self, thread_id: str) -> dict[str, Any]:
        with self._lock:
            rt = self._runtimes.get(thread_id)
            return rt.to_dict() if rt is not None else ThreadRuntime(thread_id=thread_id).to_dict()

    def mark_thread_read(self, thread_id: str) -> None:
        with self._lock:
            rt = self._runtimes.get(thread_id)
            if rt is not None and rt.unread:
                rt.unread = False
                self._emit_state_snapshot(rt)

    def notify_window_or_boost_changed(self) -> None:
        """Wake any autonomous runners waiting for `ERR_PAUSED_BY_USER` to clear."""
        with self._unpause_cond:
            self._unpause_cond.notify_all()

    # ------------------------------------------------------------------
    # SEC-17 / SEC-18 / SEC-19: Thread Tokens, Window Locks & Privacy Gate
    # ------------------------------------------------------------------

    def _snapshot_scopes_locked(self) -> tuple[dict[int, str], dict[int, dict[str, Any]]]:
        locks = dict(self._locked_windows)
        proxies: dict[int, dict[str, Any]] = {}
        for pid, tid in self._active_proxies.items():
            rt = self._runtimes.get(tid)
            proxies[int(pid)] = {
                "thread_id": tid,
                "excluded_windows": sorted(rt.excluded_window_ids) if rt is not None else [],
            }
        return locks, proxies

    def _sync_compositor_scopes(self) -> None:
        with self._lock:
            locks, proxies = self._snapshot_scopes_locked()
        try:
            comp = self._get_compositor()
            if comp.is_available():
                comp.sync_thread_window_scopes(locks, proxies)
        except Exception:
            pass

    def _sync_compositor_privacy_windows(self) -> None:
        with self._lock:
            blocked_ids = sorted(
                wid for wid, qids in self._handoff_privacy_windows.items() if wid > 0 and qids
            )
        try:
            comp = self._get_compositor()
            if comp.is_available():
                comp.set_handoff_privacy_windows(blocked_ids)
        except Exception:
            pass

    def register_thread_proxy(self, thread_id: str, proxy_pid: int, started: bool) -> None:
        if proxy_pid <= 0:
            return
        with self._lock:
            if started:
                self._active_proxies[int(proxy_pid)] = thread_id
            else:
                self._active_proxies.pop(int(proxy_pid), None)
        self._sync_compositor_scopes()

    def resolve_thread_token(self, token: str) -> str | None:
        clean = str(token or "").strip()
        if not clean:
            return None
        with self._lock:
            tid = self._token_to_thread.get(clean)
            if not tid:
                return None
            rt = self._runtimes.get(tid)
            if rt is None or rt.auth_token != clean or rt.state not in ("running", "waiting_user"):
                return None
            return tid

    def get_active_cancel_event(self, thread_id: str | None) -> threading.Event | None:
        if not thread_id:
            return None
        with self._lock:
            rt = self._runtimes.get(thread_id)
            if rt is not None and rt.run_control is not None:
                return rt.run_control.cancel_event
            return None

    def is_user_clipboard_approved_for_thread(self, thread_id: str | None) -> bool:
        if not thread_id:
            return False
        with self._lock:
            rt = self._runtimes.get(thread_id)
            return bool(rt and rt.user_clipboard_approved)

    def set_user_clipboard_approved_for_thread(self, thread_id: str, approved: bool = True) -> None:
        if not thread_id:
            return
        with self._lock:
            rt = self._get_or_create_rt_locked(thread_id)
            rt.user_clipboard_approved = bool(approved)

    def is_window_handoff_privacy_blocked(self, window_id: int) -> bool:
        wid = int(window_id or 0)
        if wid <= 0:
            return False
        with self._lock:
            return bool(self._handoff_privacy_windows.get(wid))

    def handoff_privacy_window_ids(self) -> set[int]:
        with self._lock:
            return {wid for wid, qids in self._handoff_privacy_windows.items() if wid > 0 and qids}

    def authorize_window_access(
        self,
        thread_id: str | None,
        window_id: int,
        *,
        write: bool,
    ) -> tuple[bool, str]:
        """Enforce SEC-17 per-thread window locks/exclusions and SEC-18 handoff privacy lock."""
        wid = int(window_id or 0)
        with self._lock:
            if wid > 0 and self._handoff_privacy_windows.get(wid):
                return (
                    False,
                    f"Window {wid} is temporarily locked for private user action (handoff privacy lock)",
                )
            tid = (thread_id or "").strip()
            if not tid:
                # External IDE-launched muta-mcp (no thread token): exempt from thread locks, still subject to privacy lock
                return True, "External MCP channel"
            rt = self._runtimes.get(tid)
            if rt is not None and wid > 0 and wid in rt.excluded_window_ids:
                return False, f"Window {wid} was excluded from thread {tid}"
            if write and wid > 0:
                holder = self._locked_windows.get(wid)
                if holder and holder != tid:
                    return False, f"Window {wid} is locked by another running thread ({holder})"
            return True, "Allowed"

    def filter_visible_windows_for_thread(
        self,
        thread_id: str | None,
        windows: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        with self._lock:
            privacy_blocked = {
                wid for wid, qids in self._handoff_privacy_windows.items() if wid > 0 and qids
            }
            tid = (thread_id or "").strip()
            rt = self._runtimes.get(tid) if tid else None
            excluded = set(rt.excluded_window_ids) if rt is not None else set()
        if not privacy_blocked and not excluded:
            return list(windows)
        out: list[dict[str, Any]] = []
        for w in windows:
            wid = int(w.get("id") or 0)
            if wid in privacy_blocked or wid in excluded:
                continue
            out.append(w)
        return out

    def authorize_console_session(
        self,
        caller_thread_id: str | None,
        session_id: str,
    ) -> tuple[bool, str]:
        """Strictly isolate `thread_<tid>` PTY sessions from other chat threads (SEC-17)."""
        sid = (session_id or "default").strip() or "default"
        if not sid.startswith("thread_"):
            return True, "Shared session"
        tid = (caller_thread_id or "").strip()
        if not tid:
            # External IDE MCP or user Sidebar Console UI (not a thread-scoped AI runner)
            return True, "User/External channel"
        expected_sid = thread_console_session_id(tid)
        if sid != expected_sid:
            return (
                False,
                f"Console session '{sid}' belongs to another thread (caller allowed '{expected_sid}')",
            )
        return True, "Allowed"

    def _active_running_count_locked(self) -> int:
        return sum(1 for rt in self._runtimes.values() if rt.state in ("running", "waiting_user"))

    def _find_window_conflicts_locked(
        self, thread_id: str, window_ids: list[int]
    ) -> list[dict[str, Any]]:
        conflicts: list[dict[str, Any]] = []
        for wid in window_ids:
            holder = self._locked_windows.get(wid)
            if holder and holder != thread_id:
                holder_thread = self._chats.get_thread(holder)
                holder_title = str((holder_thread or {}).get("title") or holder)
                conflicts.append({
                    "window_id": int(wid),
                    "holder_thread_id": holder,
                    "holder_title": holder_title,
                })
        return conflicts

    def submit(
        self,
        thread_id: str | None,
        text: str,
        attached_window_ids: list[int],
        *,
        conflict_mode: Literal["ask", "wait", "exclude"] = "ask",
        already_persisted_user_msg: bool = False,
    ) -> dict[str, Any]:
        clean_text = str(text or "").strip()
        if not clean_text:
            return {"status": "empty"}

        drv_name = self._agents.active_name
        active_drv = self._agents.active()
        if thread_id:
            t_obj = self._chats.get_thread_obj(thread_id)
            if t_obj is None:
                t_obj = self._chats.ensure_active(driver=drv_name, model=active_drv.get_model())
        else:
            t_obj = self._chats.ensure_active(driver=drv_name, model=active_drv.get_model())
        tid = t_obj.id
        clean_wids = [int(w) for w in attached_window_ids if int(w) > 0]

        with self._lock:
            rt = self._get_or_create_rt_locked(tid)

            # 1. If this thread is currently waiting for a user question/action, route chat input as its answer!
            if rt.pending_question is not None:
                qid = rt.pending_question.question_id
                kind = rt.pending_question.kind
                resp_status = "completed" if kind == "action" else "answered"
                ok = self.resolve_user_question(
                    qid,
                    {"status": resp_status, "answer": clean_text, "selected_choice": ""},
                )
                return {"status": "answered_question" if ok else "idle", "thread_id": tid, "question_id": qid}

            # 2. If this thread is already running, queue message as mid-run append card
            if rt.state == "running":
                item = self._queue_message_locked(rt, clean_text)
                return {"status": "appended", "thread_id": tid, "item": item.to_dict()}

            # 3. If this thread is queued to start, append text into its pending start request
            if rt.state == "queued":
                for p in self._pending_starts:
                    if p.thread_id == tid:
                        p.text = f"{p.text}\n\n{clean_text}" if p.text else clean_text
                        break
                if not already_persisted_user_msg:
                    self._chats.append_message(
                        tid,
                        "user",
                        clean_text,
                        {"thread_id": tid},
                        driver=drv_name,
                        model=active_drv.get_model(),
                    )
                self._emit_state_snapshot(rt)
                return {"status": "queued", "thread_id": tid, "reason": rt.queue_reason}

            boost_active, _boost_paused = self._get_boost_state()
            max_parallel = max(1, int(self._policy.config.agent.max_parallel_threads or 3))

            # 4. Boost Mode enforces strict serial execution (1 thread at a time, auto-queued)
            if boost_active and self._active_running_count_locked() >= 1:
                if not already_persisted_user_msg:
                    self._chats.append_message(
                        tid,
                        "user",
                        clean_text,
                        {"thread_id": tid},
                        driver=drv_name,
                        model=active_drv.get_model(),
                    )
                self._enqueue_pending_start_locked(
                    rt,
                    PendingStartRequest(
                        thread_id=tid,
                        text=clean_text,
                        attached_window_ids=clean_wids,
                        reason="boost_serial",
                    ),
                )
                return {"status": "queued", "thread_id": tid, "reason": "boost_serial"}

            # 5. Non-Boost: check overlapping locked windows across running threads
            eff_wids = list(clean_wids)
            excluded_wids: set[int] = set()
            if not boost_active and eff_wids:
                conflicts = self._find_window_conflicts_locked(tid, eff_wids)
                if conflicts:
                    if conflict_mode == "ask":
                        return {
                            "status": "window_conflict",
                            "thread_id": tid,
                            "conflicts": conflicts,
                        }
                    if conflict_mode == "wait":
                        if not already_persisted_user_msg:
                            self._chats.append_message(
                                tid,
                                "user",
                                clean_text,
                                {"thread_id": tid},
                                driver=drv_name,
                                model=active_drv.get_model(),
                            )
                        self._enqueue_pending_start_locked(
                            rt,
                            PendingStartRequest(
                                thread_id=tid,
                                text=clean_text,
                                attached_window_ids=eff_wids,
                                reason="window_conflict",
                                waiting_for_windows=[c["window_id"] for c in conflicts],
                            ),
                        )
                        return {
                            "status": "queued",
                            "thread_id": tid,
                            "reason": "window_conflict",
                            "conflicts": conflicts,
                        }
                    if conflict_mode == "exclude":
                        excluded_wids = {int(c["window_id"]) for c in conflicts if int(c["window_id"]) > 0}
                        eff_wids = [w for w in eff_wids if w not in excluded_wids]

            # 6. Non-Boost concurrency cap
            if not boost_active and self._active_running_count_locked() >= max_parallel:
                rt.excluded_window_ids = set(excluded_wids)
                if not already_persisted_user_msg:
                    self._chats.append_message(
                        tid,
                        "user",
                        clean_text,
                        {"thread_id": tid},
                        driver=drv_name,
                        model=active_drv.get_model(),
                    )
                self._enqueue_pending_start_locked(
                    rt,
                    PendingStartRequest(
                        thread_id=tid,
                        text=clean_text,
                        attached_window_ids=eff_wids,
                        reason="concurrency_limit",
                    ),
                )
                return {"status": "queued", "thread_id": tid, "reason": "concurrency_limit"}

            # 7. Launch immediately
            self._start_thread_run_locked(
                rt,
                clean_text,
                eff_wids,
                excluded_window_ids=excluded_wids,
                already_persisted_user_msg=already_persisted_user_msg,
            )
            return {
                "status": "started",
                "thread_id": tid,
                "locked_window_ids": list(rt.locked_window_ids),
            }

    def _enqueue_pending_start_locked(self, rt: ThreadRuntime, req: PendingStartRequest) -> None:
        self._pending_starts = [p for p in self._pending_starts if p.thread_id != rt.thread_id]
        self._pending_starts.append(req)
        rt.state = "queued"
        rt.queue_reason = req.reason
        rt.thinking_text = ""
        self._emit_state_snapshot(rt)

    def _start_thread_run_locked(
        self,
        rt: ThreadRuntime,
        text: str,
        attached_window_ids: list[int],
        *,
        excluded_window_ids: set[int] | None = None,
        already_persisted_user_msg: bool = False,
    ) -> None:
        tid = rt.thread_id
        drv_name = self._agents.active_name
        active_drv = self._agents.active()
        model_id = active_drv.get_model()

        t_obj = self._chats.get_thread_obj(tid)
        if t_obj is None:
            t_obj = self._chats.ensure_active(driver=drv_name, model=model_id)
            tid = t_obj.id

        prior_messages = list(t_obj.messages)
        if already_persisted_user_msg and prior_messages and prior_messages[-1].get("role") == "user":
            # Avoid duplicating the just-persisted user prompt in history sent to API drivers
            prior_messages = prior_messages[:-1]
        backend_sid = t_obj.backend_session_id
        compacted_summary = t_obj.compacted_summary
        compacted_up_to = t_obj.compacted_up_to
        t_inst = t_obj.instructions

        if not already_persisted_user_msg:
            self._chats.append_message(
                tid,
                "user",
                text,
                {"thread_id": tid},
                driver=drv_name,
                model=model_id,
            )

        boost_active, _boost_paused = self._get_boost_state()
        autonomous_on = resolve_autonomous_mode(
            bool(self._policy.config.agent.autonomous_default), t_inst
        )
        overlay_allowed = resolve_overlay_allowed(
            bool(self._policy.config.windows.ai_overlay_default), t_inst
        )

        # Acquire runtime window locks (non-Boost) & issue fresh per-run auth token (SEC-17)
        if rt.auth_token:
            self._token_to_thread.pop(rt.auth_token, None)
        rt.auth_token = secrets.token_hex(24)
        self._token_to_thread[rt.auth_token] = tid
        if excluded_window_ids is not None:
            rt.excluded_window_ids = set(excluded_window_ids)

        rt.locked_window_ids = []
        if not boost_active:
            for wid in attached_window_ids:
                if wid not in self._locked_windows or self._locked_windows[wid] == tid:
                    self._locked_windows[wid] = tid
                    rt.locked_window_ids.append(wid)

        rt.active_gen += 1
        my_gen = rt.active_gen
        rt.state = "running"
        rt.queue_reason = ""
        rt.thinking_text = f"{active_drv.label} thinking..."
        rt.progress_items = []
        rt.attached_window_ids = list(attached_window_ids)
        rt.unread = False

        tool_exec = self._tool_executor_factory(tid)
        runner = self._agents.create_runner(drv_name, tool_executor=tool_exec)

        def _drain_queued(immediate: bool) -> list[dict[str, Any]]:
            with self._lock:
                if rt.active_gen != my_gen or not rt.queued_messages:
                    return []
                if immediate and rt.immediate_steer_upto_id:
                    target_id = rt.immediate_steer_upto_id
                    rt.immediate_steer_upto_id = ""
                    idx = next(
                        (i for i, q in enumerate(rt.queued_messages) if q.id == target_id),
                        len(rt.queued_messages) - 1,
                    )
                    drained = rt.queued_messages[: idx + 1]
                    rt.queued_messages = rt.queued_messages[idx + 1 :]
                else:
                    rt.immediate_steer_upto_id = ""
                    drained = list(rt.queued_messages)
                    rt.queued_messages.clear()

            out_dicts = [q.to_dict() for q in drained]
            for item in drained:
                self._chats.append_message(
                    tid,
                    "user",
                    item.text,
                    {"thread_id": tid, "appended_mid_run": "true"},
                    driver=drv_name,
                    model=runner.get_model(),
                )
                self._emit_chat_message(
                    "user",
                    item.text,
                    {"thread_id": tid, "appended_mid_run": "true"},
                )
            with self._lock:
                if rt.active_gen == my_gen:
                    self._emit_state_snapshot(rt)
            return out_dicts

        def _on_progress(entry: dict[str, Any]) -> None:
            with self._lock:
                if rt.active_gen != my_gen:
                    return
                self._append_progress_locked(rt, dict(entry), source="driver")

        def _on_compaction(summary: str, up_to: int) -> None:
            self._chats.set_thread_compaction(tid, summary, up_to)

        def _wait_for_unpause(wid: int, is_stopped: Callable[[], bool]) -> bool:
            while not is_stopped():
                if self._is_desktop_blocked():
                    with self._unpause_cond:
                        self._unpause_cond.wait(timeout=0.5)
                    continue
                b_active, b_paused = self._get_boost_state()
                comp = self._get_compositor()
                win_paused = False
                if comp.is_available() and wid > 0:
                    wmeta = comp.get_window_by_id(wid)
                    if wmeta is not None:
                        win_paused = bool(wmeta.get("paused", False))
                if not (b_active and b_paused) and not win_paused:
                    return True
                with self._unpause_cond:
                    self._unpause_cond.wait(timeout=0.5)
            return False

        max_cycles = max(0, int(getattr(self._policy.config.agent, "autonomous_max_cycles", 10)))
        ctrl = RunControl(
            thread_id=tid,
            auth_token=rt.auth_token,
            autonomous_mode=autonomous_on,
            autonomous_max_cycles=max_cycles,
            compacted_summary=compacted_summary,
            compacted_up_to=compacted_up_to,
            drain_queued_messages=_drain_queued,
            on_progress=_on_progress,
            on_compaction=_on_compaction,
            wait_for_unpause=_wait_for_unpause,
            on_proxy_lifecycle=lambda pid, started: self.register_thread_proxy(tid, pid, started),
        )
        rt.runner = runner
        rt.run_control = ctrl

        runner.set_session_context(
            backend_sid,
            prior_messages,
            compacted_summary=compacted_summary,
            compacted_up_to=compacted_up_to,
        )
        runner.set_prompt_context(
            self._instructions.config,
            t_inst,
            boost_active=boost_active,
            overlay_allowed=overlay_allowed,
            autonomous_mode=autonomous_on,
        )
        runner.set_run_control(ctrl)

        def _on_thread_msg(role: str, msg_text: str, meta: dict[str, Any]) -> None:
            enriched = {**meta, "thread_id": tid}
            bsid = str(enriched.get("backend_session_id") or "").strip()
            if bsid:
                self._chats.set_backend_session_id(tid, bsid)

            is_running_evt = role == "system" and enriched.get("status") == "running"
            if is_running_evt:
                with self._lock:
                    if rt.active_gen != my_gen:
                        return
                    rt.thinking_text = msg_text[:120]
                    self._emit_state_snapshot(rt)
                self._emit_chat_message(role, msg_text, enriched)
                return

            # Prefer the orchestrator's unified chronological progress_items (which merges both
            # MCP tool/progress telemetry and driver progress), falling back to driver_log if empty.
            driver_log = enriched.get("activity_log")
            with self._lock:
                if rt.active_gen != my_gen:
                    return
                if rt.progress_items:
                    merged_log = _public_progress_items(rt.progress_items, limit=120)
                elif isinstance(driver_log, list) and driver_log:
                    merged_log = [dict(x) for x in driver_log if isinstance(x, dict)]
                else:
                    merged_log = []
                # Strip a trailing note that duplicates the final assistant reply itself
                if role == "assistant" and merged_log and merged_log[-1].get("kind") == "note":
                    last_note = str(merged_log[-1].get("text") or "").strip()
                    reply_clean = msg_text.strip()
                    if last_note and (last_note == reply_clean or reply_clean.startswith(last_note)):
                        merged_log.pop()
                if merged_log:
                    enriched["activity_log"] = merged_log
                else:
                    enriched.pop("activity_log", None)
                final_log = merged_log or None

            self._chats.append_message(
                tid,
                role,
                msg_text,
                enriched,
                driver=str(enriched.get("driver") or drv_name),
                model=str(enriched.get("model") or runner.get_model()),
                activity_log=final_log,
            )

            # Finish run & release locks unless still waiting on a disconnected CLI question
            self._finish_thread_run(tid, my_gen, mark_unread=(role == "assistant"))
            self._emit_chat_message(role, msg_text, enriched)

        self._emit_state_snapshot(rt)
        self._sync_compositor_scopes()
        runner.submit(text, list(attached_window_ids), _on_thread_msg)

    def _finish_thread_run(self, thread_id: str, gen: int, *, mark_unread: bool = False) -> None:
        with self._lock:
            rt = self._runtimes.get(thread_id)
            if rt is None or rt.active_gen != gen:
                return
            # If a CLI MCP tool disconnected while leaving an unanswered question card,
            # mark it so user's future answer resumes the thread automatically!
            if rt.pending_question is not None and not rt.pending_question.event.is_set():
                rt.pending_question.cli_disconnected = True
                rt.state = "waiting_user"
                rt.runner = None
                rt.run_control = None
                self._emit_state_snapshot(rt)
                return

            if rt.auth_token:
                self._token_to_thread.pop(rt.auth_token, None)
                rt.auth_token = ""
            for pid in [p for p, t in self._active_proxies.items() if t == thread_id]:
                self._active_proxies.pop(pid, None)
            for wid in list(rt.locked_window_ids):
                if self._locked_windows.get(wid) == thread_id:
                    del self._locked_windows[wid]
            rt.locked_window_ids = []
            rt.excluded_window_ids.clear()
            rt.state = "idle"
            rt.thinking_text = ""
            rt.progress_items = []
            rt.runner = None
            rt.run_control = None
            rt.queue_reason = ""
            if mark_unread and self._chats.active_id != thread_id:
                rt.unread = True
            self._emit_state_snapshot(rt)
            self._pump_pending_starts_locked()
        self._sync_compositor_scopes()

    def _pump_pending_starts_locked(self) -> None:
        if not self._pending_starts:
            return
        boost_active, _ = self._get_boost_state()
        max_parallel = max(1, int(self._policy.config.agent.max_parallel_threads or 3))

        remaining: list[PendingStartRequest] = []
        for req in self._pending_starts:
            rt = self._runtimes.get(req.thread_id)
            if rt is None or rt.state != "queued":
                continue
            if boost_active:
                if self._active_running_count_locked() >= 1:
                    remaining.append(req)
                    continue
            else:
                if self._active_running_count_locked() >= max_parallel:
                    remaining.append(req)
                    continue
                if self._find_window_conflicts_locked(req.thread_id, req.attached_window_ids):
                    remaining.append(req)
                    continue
            self._start_thread_run_locked(
                rt,
                req.text,
                req.attached_window_ids,
                already_persisted_user_msg=True,
            )
        self._pending_starts = remaining

    # ------------------------------------------------------------------
    # Mid-run append queue & immediate steering
    # ------------------------------------------------------------------

    def _queue_message_locked(self, rt: ThreadRuntime, text: str) -> QueuedPromptItem:
        item = QueuedPromptItem(id=f"q_{uuid.uuid4().hex[:8]}", text=text.strip())
        rt.queued_messages.append(item)
        self._emit_state_snapshot(rt)
        return item

    def queue_message(self, thread_id: str, text: str) -> dict[str, Any]:
        clean = str(text or "").strip()
        if not clean:
            return {"ok": False, "error": "empty"}
        with self._lock:
            rt = self._get_or_create_rt_locked(thread_id)
            if rt.state != "running":
                return {"ok": False, "error": "thread_not_running"}
            item = self._queue_message_locked(rt, clean)
            return {"ok": True, "item": item.to_dict()}

    def cancel_queued_message(self, thread_id: str, item_id: str) -> bool:
        with self._lock:
            rt = self._runtimes.get(thread_id)
            if rt is None:
                return False
            before = len(rt.queued_messages)
            rt.queued_messages = [q for q in rt.queued_messages if q.id != item_id]
            changed = len(rt.queued_messages) != before
            if changed:
                self._emit_state_snapshot(rt)
            return changed

    def steer_thread(self, thread_id: str, item_id: str = "") -> bool:
        with self._lock:
            rt = self._runtimes.get(thread_id)
            if rt is None or rt.state != "running" or not rt.queued_messages:
                return False
            rt.immediate_steer_upto_id = item_id.strip()
            runner = rt.runner
            ctrl = rt.run_control
        if ctrl is not None:
            ctrl.steer_event.set()
        if runner is not None:
            runner.trigger_steer()
        with self._unpause_cond:
            self._unpause_cond.notify_all()
        return True

    # ------------------------------------------------------------------
    # Progress reporting (unified for driver & MCP `chat_report_progress` / tool telemetry)
    # ------------------------------------------------------------------

    _WIN_REF_RE = re.compile(r"\bwin\s*#(\d+)\b")

    def _enrich_progress_text(self, text: str) -> str:
        """Replace technical `win #<id>` tokens with readable window titles like `「Google Chrome」`."""
        if "win #" not in text:
            return text
        comp = self._get_compositor()
        if not comp.is_available():
            return self._WIN_REF_RE.sub(lambda m: f"#{m.group(1)}", text)

        def _repl(match: re.Match[str]) -> str:
            wid = int(match.group(1))
            try:
                wmeta = comp.get_window_by_id(wid)
            except Exception:
                wmeta = None
            if wmeta:
                title = str(wmeta.get("title") or wmeta.get("app_id") or "").strip()
                if title:
                    short = title if len(title) <= 28 else f"{title[:27]}…"
                    return f"「{short}」"
            return f"#{wid}"

        return self._WIN_REF_RE.sub(_repl, text)

    def _append_progress_locked(
        self,
        rt: ThreadRuntime,
        entry: dict[str, Any],
        *,
        source: str = "driver",
    ) -> None:
        raw_text = str(entry.get("text") or "").strip()
        if not raw_text:
            return
        enriched_text = self._enrich_progress_text(raw_text)[:1200]
        kind = str(entry.get("kind") or "note")
        now_ts = time.monotonic()

        if rt.progress_items:
            prev = rt.progress_items[-1]
            prev_base = str(prev.get("_base_text") or prev.get("text") or "")
            prev_kind = str(prev.get("kind") or "")
            prev_source = str(prev.get("_source") or "")
            prev_ts = float(prev.get("_ts") or 0.0)
            # Cross-layer dedup: same tool observed by both CLI stdout & muta-mcp within 3s
            if (
                kind == "tool"
                and prev_kind == "tool"
                and prev_source
                and prev_source != source
                and (now_ts - prev_ts) <= 3.0
                and (
                    prev_base == enriched_text
                    or (entry.get("tool") and prev.get("tool") and str(entry.get("tool")) == str(prev.get("tool")))
                )
            ):
                # Keep the more descriptive version without double-counting
                if len(enriched_text) > len(prev_base):
                    prev["_base_text"] = enriched_text
                    cnt = int(prev.get("_count") or 1)
                    prev["text"] = f"{enriched_text} (×{cnt})" if cnt > 1 else enriched_text
                    rt.thinking_text = prev["text"][:120]
                    self._emit_state_snapshot(rt)
                return

            # Same-source consecutive repeat collapse (e.g. polling console output N times in a row)
            if (
                prev_kind == kind
                and prev_base == enriched_text
                and str(prev.get("status") or "") == str(entry.get("status") or "")
            ):
                cnt = int(prev.get("_count") or 1) + 1
                prev["_count"] = cnt
                prev["_ts"] = now_ts
                prev["timestamp"] = entry.get("timestamp") or _now_hhmm()
                prev["text"] = f"{enriched_text} (×{cnt})"
                rt.thinking_text = prev["text"][:120]
                self._emit_state_snapshot(rt)
                return

        stored = {
            **entry,
            "kind": kind,
            "text": enriched_text,
            "timestamp": entry.get("timestamp") or _now_hhmm(),
            "_base_text": enriched_text,
            "_count": 1,
            "_source": source,
            "_ts": now_ts,
        }
        rt.progress_items.append(stored)
        if len(rt.progress_items) > 120:
            rt.progress_items = rt.progress_items[-120:]
        rt.thinking_text = enriched_text[:120]
        self._emit_state_snapshot(rt)

    def report_progress(self, thread_id: str, message: str, kind: str = "note") -> bool:
        clean = str(message or "").strip()
        if not clean:
            return False
        norm_kind = kind if kind in ("plan", "step", "note", "verify", "tool") else "note"
        with self._lock:
            tid = thread_id.strip()
            rt = self._runtimes.get(tid) if tid else None
            if rt is None and not tid:
                # Fallback when a CLI omits MUTA_THREAD_ID for its MCP child:
                # route to active_id if running, otherwise the sole running thread.
                active_tid = self._chats.active_id or ""
                cand = self._runtimes.get(active_tid) if active_tid else None
                if cand is not None and cand.state in ("running", "waiting_user"):
                    rt = cand
                else:
                    running = [r for r in self._runtimes.values() if r.state == "running"]
                    if len(running) == 1:
                        rt = running[0]
            if rt is None or rt.state not in ("running", "waiting_user"):
                return False
            self._append_progress_locked(
                rt,
                {
                    "kind": norm_kind,
                    "text": clean[:1200],
                    "timestamp": _now_hhmm(),
                },
                source="mcp",
            )
            return True

    # ------------------------------------------------------------------
    # Human-in-the-loop Ask User & Manual Action Handoff (SEC-18, FUNC-16, FUNC-18)
    # ------------------------------------------------------------------

    def _add_handoff_privacy_windows(self, q: PendingUserQuestion, wids: list[int]) -> None:
        clean = [int(w) for w in wids if int(w) > 0]
        if not clean:
            return
        with self._lock:
            q.handoff_privacy_wids = list(dict.fromkeys(clean))
            for wid in q.handoff_privacy_wids:
                self._handoff_privacy_windows.setdefault(wid, set()).add(q.question_id)
        self._sync_compositor_privacy_windows()

    def _release_handoff_privacy(self, q: PendingUserQuestion) -> None:
        if not q.handoff_privacy_wids:
            return
        changed = False
        with self._lock:
            for wid in list(q.handoff_privacy_wids):
                qids = self._handoff_privacy_windows.get(wid)
                if qids and q.question_id in qids:
                    qids.discard(q.question_id)
                    changed = True
                    if not qids:
                        self._handoff_privacy_windows.pop(wid, None)
            q.handoff_privacy_wids = []
        if changed:
            self._sync_compositor_privacy_windows()

    def _finalize_handoff_window(self, q: PendingUserQuestion, *, allow_restore: bool) -> None:
        """Always release privacy lock; restore AI/Shared ownership ONLY on completed without manual user change."""
        self._release_handoff_privacy(q)
        if not q.handoff_applied or q.window_id <= 0:
            return
        q.handoff_applied = False
        try:
            comp = self._get_compositor()
            if not comp.is_available():
                return
            cur_epoch = (
                comp.get_window_owner_epoch(q.window_id)
                if hasattr(comp, "get_window_owner_epoch")
                else q.handoff_owner_epoch
            )
            user_modified = cur_epoch != q.handoff_owner_epoch
            cur_boost_active, cur_boost_paused = self._get_boost_state()
            if q.handoff_prev_boost and not cur_boost_active:
                user_modified = True

            if not allow_restore or user_modified:
                # On cancelled, StopChat, or manual user change: keep window with USER (or user's chosen state)
                if not user_modified and q.handoff_target_owner != "OWNER_USER":
                    comp.set_window_handoff_state(q.window_id, "OWNER_USER", False, False)
                return

            restore_owner = q.handoff_prev_owner or "OWNER_AI"
            restore_paused = bool(cur_boost_paused) if (restore_owner == "OWNER_SHARED" and cur_boost_active) else False
            comp.set_window_handoff_state(
                q.window_id,
                restore_owner,
                bool(q.handoff_prev_readable) or restore_owner != "OWNER_USER",
                restore_paused,
            )
        except Exception:
            pass

    def ask_user(self, thread_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Ask the user a question or request a manual action and wait indefinitely until resolved."""
        prompt = str(payload.get("prompt") or "").strip()
        if not prompt:
            return {"status": "error", "error": "prompt is required"}
        raw_kind = str(payload.get("kind") or "question").strip().lower()
        kind: Literal["question", "action"] = "action" if raw_kind == "action" else "question"
        raw_choices = payload.get("choices")
        choices = [str(c).strip() for c in raw_choices if str(c).strip()] if isinstance(raw_choices, list) else []
        allow_free_text = bool(payload.get("allow_free_text", True))
        window_id = int(payload.get("window_id") or 0)
        keep_readable = bool(payload.get("keep_readable", False))
        action_label = str(payload.get("action_label") or "").strip()

        tid = thread_id.strip() or (self._chats.active_id or "")
        if not tid:
            tid = self._chats.ensure_active(
                driver=self._agents.active_name, model=self._agents.active().get_model()
            ).id

        # SEC-17: Validate caller thread has write access before handing off a window
        if kind == "action" and window_id > 0:
            ok_access, deny_reason = self.authorize_window_access(tid, window_id, write=True)
            if not ok_access:
                return {"status": "error", "error": f"ERR_PERMISSION_DENIED: {deny_reason}"}

        with self._lock:
            rt_for_lock = self._get_or_create_rt_locked(tid)
            q_lock = rt_for_lock.question_lock
            expected_gen = rt_for_lock.active_gen
            ctrl_ref = rt_for_lock.run_control

        # FUNC-16: Serialize concurrent ask_user calls on the same thread so pending_question is never clobbered
        with q_lock:
            with self._lock:
                cur_rt = self._get_or_create_rt_locked(tid)
                if (expected_gen > 0 and cur_rt.active_gen != expected_gen) or (
                    ctrl_ref is not None and ctrl_ref.cancel_event.is_set()
                ):
                    return {
                        "status": "cancelled",
                        "answer": "",
                        "selected_choice": "",
                        "reason": "stopped_by_user",
                    }

            qid = f"ask_{uuid.uuid4().hex[:10]}"
            q = PendingUserQuestion(
                question_id=qid,
                thread_id=tid,
                kind=kind,
                prompt=prompt,
                choices=choices[:12],
                allow_free_text=allow_free_text,
                window_id=window_id,
                keep_readable=keep_readable,
                action_label=action_label,
            )

            # SEC-18: Automatic temporary ownership handoff for BOTH OWNER_AI and OWNER_SHARED (including Boost!)
            if kind == "action" and window_id > 0:
                comp = self._get_compositor()
                if comp.is_available():
                    win_meta = comp.get_window_by_id(window_id) if hasattr(comp, "get_window_by_id") else None
                    all_wins: list[dict[str, Any]] | None = None
                    if win_meta is None and hasattr(comp, "list_windows"):
                        all_wins = comp.list_windows()
                        win_meta = next(
                            (
                                w
                                for w in all_wins
                                if int(w.get("id", w.get("window_id", -1))) == window_id
                            ),
                            None,
                        )
                    if win_meta is not None:
                        q.handoff_window_title = str(
                            win_meta.get("title") or win_meta.get("app_id") or f"#{window_id}"
                        )
                        cur_owner = str(win_meta.get("owner") or "")
                        cur_readable = bool(win_meta.get("readable", False))
                        boost_active, _ = self._get_boost_state()
                        if cur_owner in ("OWNER_AI", "OWNER_SHARED"):
                            target_owner = "OWNER_SHARED" if keep_readable else "OWNER_USER"
                            target_readable = bool(keep_readable)
                            target_paused = bool(keep_readable)
                            if not keep_readable:
                                priv_wids = [window_id]
                                if bool(win_meta.get("is_xwayland", False)) and hasattr(comp, "list_windows"):
                                    if all_wins is None:
                                        all_wins = comp.list_windows()
                                    for xw in all_wins:
                                        if bool(xw.get("is_xwayland", False)):
                                            xid = int(xw.get("id") or xw.get("window_id") or 0)
                                            if xid > 0:
                                                priv_wids.append(xid)
                                self._add_handoff_privacy_windows(q, priv_wids)
                            owner_epoch = (
                                comp.get_window_owner_epoch(window_id)
                                if hasattr(comp, "get_window_owner_epoch")
                                else 0
                            )
                            if comp.set_window_handoff_state(
                                window_id, target_owner, target_readable, target_paused
                            ):
                                q.handoff_prev_owner = cur_owner
                                q.handoff_prev_readable = cur_readable
                                q.handoff_prev_boost = boost_active
                                q.handoff_owner_epoch = owner_epoch
                                q.handoff_target_owner = target_owner
                                q.handoff_applied = True
                            elif not keep_readable:
                                self._release_handoff_privacy(q)
                elif not keep_readable:
                    # Headless test fallback: still enforce Layer 3 privacy blocklist
                    self._add_handoff_privacy_windows(q, [window_id])

            with self._lock:
                rt = self._get_or_create_rt_locked(tid)
                my_gen = rt.active_gen
                rt.pending_question = q
                rt.state = "waiting_user"
                rt.thinking_text = "ユーザーの応答待ち..."
                rt.progress_items.append({
                    "kind": "question",
                    "text": prompt[:400],
                    "timestamp": _now_hhmm(),
                })
                self._pending_questions[qid] = q
                q_dict = q.to_dict()
                self._emit_state_snapshot(rt)

            try:
                self._emit_question_requested(qid, tid, q_dict)
            except Exception:
                pass

            # Wait indefinitely until resolved by user or stopped
            while not q.event.wait(timeout=0.5):
                with self._lock:
                    cur_rt = self._runtimes.get(tid)
                    if q.cancelled_by_stop or (cur_rt is not None and my_gen > 0 and cur_rt.active_gen != my_gen):
                        self._pending_questions.pop(qid, None)
                        self._finalize_handoff_window(q, allow_restore=False)
                        return {
                            "status": "cancelled",
                            "answer": "",
                            "selected_choice": "",
                            "reason": "stopped_by_user",
                        }

            return dict(q.response)

    def resolve_user_question(self, question_id: str, response: dict[str, Any]) -> bool:
        with self._lock:
            q = self._pending_questions.pop(question_id, None)
            if q is None:
                return False
            tid = q.thread_id
            rt = self._runtimes.get(tid)

            raw_status = str(response.get("status") or "answered").strip().lower()
            if raw_status not in ("answered", "completed", "cancelled"):
                raw_status = "answered"
            answer_txt = str(response.get("answer") or "").strip()
            selected_choice = str(response.get("selected_choice") or "").strip()

            q.response = {
                "status": raw_status,
                "answer": answer_txt or selected_choice,
                "selected_choice": selected_choice,
            }

            was_cli_disconnected = q.cli_disconnected and not q.cancelled_by_stop
            attached_wids = list(rt.attached_window_ids) if rt is not None else []
            if rt is not None and rt.pending_question is q:
                rt.pending_question = None
                if not was_cli_disconnected:
                    rt.state = "running"
                    rt.thinking_text = "応答を受け取りました。作業を再開します..."
                else:
                    # Release any lingering locks before auto-resuming via submit()
                    for wid in list(rt.locked_window_ids):
                        if self._locked_windows.get(wid) == tid:
                            del self._locked_windows[wid]
                    rt.locked_window_ids = []
                    rt.excluded_window_ids.clear()
                    if rt.auth_token:
                        self._token_to_thread.pop(rt.auth_token, None)
                        rt.auth_token = ""
                    rt.state = "idle"
                    rt.thinking_text = ""
                rt.progress_items.append({
                    "kind": "note",
                    "text": (
                        "ユーザーが見送りました"
                        if raw_status == "cancelled"
                        else f"ユーザー応答: {(answer_txt or selected_choice or '完了')[:120]}"
                    ),
                    "timestamp": _now_hhmm(),
                })
                self._emit_state_snapshot(rt)

        # SEC-18: Restore ownership ONLY when action completed (never on cancelled!)
        allow_restore = raw_status == "completed" or (q.kind == "action" and raw_status == "answered")
        self._finalize_handoff_window(q, allow_restore=allow_restore)

        # Record Q&A summary in thread history for full auditability
        q_summary_card = {
            "question_id": q.question_id,
            "kind": q.kind,
            "prompt": q.prompt,
            "status": q.response["status"],
            "answer": q.response["answer"],
            "selected_choice": q.response["selected_choice"],
        }
        disp_text = (
            f"❓ {q.prompt}\n→ "
            + (
                "キャンセル（見送り）"
                if q.response["status"] == "cancelled"
                else (q.response["answer"] or "操作完了")
            )
        )
        self._chats.append_message(
            tid,
            "system",
            disp_text,
            {"thread_id": tid, "kind": "user_question_resolved"},
            question_card=q_summary_card,
        )
        self._emit_chat_message(
            "system",
            disp_text,
            {"thread_id": tid, "kind": "user_question_resolved", "question_card": q_summary_card},
        )

        try:
            self._emit_question_resolved(question_id, tid)
        except Exception:
            pass

        q.event.set()

        # FUNC-18: If a CLI/MCP caller had timed out before user responded, auto-resume cleanly without re-asking
        if was_cli_disconnected:
            self._sync_compositor_scopes()
            resume_msg = (
                f"[SYSTEM: User responded to your previous desktop_ask_user request ({q.question_id})]\n"
                f"Original prompt: {q.prompt}\n"
                f"Resolution status: {q.response['status']}\n"
                f"User response: {q.response['answer'] or '(completed)'}\n"
                "IMPORTANT: This request is ALREADY resolved. Do NOT call desktop_ask_user again for this same step; "
                "continue the task directly based on the resolution above (if status is 'cancelled', skip that action)."
            )
            self.submit(tid, resume_msg, attached_wids, conflict_mode="wait")

        return True

    # ------------------------------------------------------------------
    # Stopping, Purging & Shutdown (FUNC-14, FUNC-19)
    # ------------------------------------------------------------------

    def stop_thread(self, thread_id: str) -> bool:
        with self._lock:
            self._pending_starts = [p for p in self._pending_starts if p.thread_id != thread_id]
            rt = self._runtimes.get(thread_id)
            if rt is None:
                return False
            was_active = rt.state != "idle" or rt.pending_question is not None or bool(rt.queued_messages)
            rt.active_gen += 1
            runner = rt.runner
            ctrl = rt.run_control
            q = rt.pending_question
            if q is not None:
                q.cancelled_by_stop = True
                q.cli_disconnected = False
                q.response = {"status": "cancelled", "answer": "", "selected_choice": "", "reason": "stopped"}
                self._pending_questions.pop(q.question_id, None)
                q.event.set()
            if rt.auth_token:
                self._token_to_thread.pop(rt.auth_token, None)
                rt.auth_token = ""
            for pid in [p for p, t in self._active_proxies.items() if t == thread_id]:
                self._active_proxies.pop(pid, None)
            rt.pending_question = None
            rt.queued_messages.clear()
            rt.immediate_steer_upto_id = ""
            for wid in list(rt.locked_window_ids):
                if self._locked_windows.get(wid) == thread_id:
                    del self._locked_windows[wid]
            rt.locked_window_ids = []
            rt.excluded_window_ids.clear()
            rt.state = "idle"
            rt.thinking_text = ""
            rt.progress_items = []
            rt.queue_reason = ""
            rt.runner = None
            rt.run_control = None
            self._emit_state_snapshot(rt)
            self._pump_pending_starts_locked()

        if ctrl is not None:
            ctrl.cancel_event.set()
            ctrl.steer_event.set()
        if q is not None:
            # SEC-18: On StopChat, release privacy lock and keep window as OWNER_USER (never restore to AI!)
            self._finalize_handoff_window(q, allow_restore=False)
        self._sync_compositor_scopes()

        if runner is not None:
            try:
                runner.stop()
            except Exception:
                pass
        with self._unpause_cond:
            self._unpause_cond.notify_all()
        if q is not None:
            try:
                self._emit_question_resolved(q.question_id, thread_id)
            except Exception:
                pass
        return was_active

    def purge_thread(self, thread_id: str) -> None:
        """Stop and permanently discard runtime state for a deleted or TTL-expired thread (FUNC-19)."""
        tid = (thread_id or "").strip()
        if not tid:
            return
        self.stop_thread(tid)
        with self._lock:
            self._pending_starts = [p for p in self._pending_starts if p.thread_id != tid]
            rt = self._runtimes.pop(tid, None)
            if rt is not None and rt.auth_token:
                self._token_to_thread.pop(rt.auth_token, None)
            for tok, owner_tid in list(self._token_to_thread.items()):
                if owner_tid == tid:
                    self._token_to_thread.pop(tok, None)
            for wid, holder in list(self._locked_windows.items()):
                if holder == tid:
                    self._locked_windows.pop(wid, None)
            for pid, owner_tid in list(self._active_proxies.items()):
                if owner_tid == tid:
                    self._active_proxies.pop(pid, None)
        self._sync_compositor_scopes()

    def stop_all(self) -> int:
        with self._lock:
            tids = list({
                *self._runtimes.keys(),
                *(p.thread_id for p in self._pending_starts),
            })
        stopped = 0
        for tid in tids:
            if self.stop_thread(tid):
                stopped += 1
        return stopped
