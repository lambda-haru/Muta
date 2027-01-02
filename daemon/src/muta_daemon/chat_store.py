"""Persistent chat thread history store (`~/.local/state/muta/chats.json`).

Stores full conversation histories without per-thread message caps, per-thread
backend session IDs (e.g. `agy --conversation <id>`, `claude --resume`,
`codex exec resume`), LLM compaction summaries, pin protection, and inactivity
TTL pruning (`last_used_at`).
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .instructions import ChatThreadInstructions
from .policy import write_private_text


def default_chat_store_path() -> Path:
    state_home = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state_home) / "muta" / "chats.json"


def _format_hhmm(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time())
    return dt.strftime("%H:%M")


def _derive_title(text: str) -> str:
    single = " ".join(text.strip().split())
    if not single:
        return "新しいチャット"
    return single if len(single) <= 42 else f"{single[:41]}…"


_VALID_WINDOW_OWNERS = {"OWNER_AI", "OWNER_SHARED", "OWNER_USER"}


def _normalize_window_contexts(items: Any) -> list[dict[str, Any]]:
    """Sanitize and deduplicate persisted window-context entries."""
    if not isinstance(items, list):
        return []
    by_id: dict[int, dict[str, Any]] = {}
    order: list[int] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        try:
            wid = int(raw.get("window_id") or 0)
        except (TypeError, ValueError):
            continue
        if wid <= 0:
            continue
        owner = str(raw.get("owner") or "OWNER_USER").strip()
        if owner not in _VALID_WINDOW_OWNERS:
            owner = "OWNER_USER"
        readable = bool(raw.get("readable", False))
        if owner == "OWNER_USER" and not readable:
            continue
        entry = {
            "window_id": wid,
            "owner": owner,
            "readable": readable or owner != "OWNER_USER",
            "app_id": str(raw.get("app_id") or "")[:160],
            "title": str(raw.get("title") or "")[:200],
            "login_session": str(raw.get("login_session") or "")[:120],
        }
        if wid not in by_id:
            order.append(wid)
        by_id[wid] = entry
    return [by_id[wid] for wid in order]


def _normalize_activity_log(items: Any) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        entry: dict[str, Any] = {
            "kind": str(raw.get("kind") or "note")[:40],
            "text": str(raw.get("text") or "")[:2000],
            "timestamp": str(raw.get("timestamp") or _format_hhmm())[:16],
        }
        if raw.get("tool"):
            entry["tool"] = str(raw["tool"])[:80]
        if raw.get("detail"):
            entry["detail"] = str(raw["detail"])[:1000]
        if raw.get("status"):
            entry["status"] = str(raw["status"])[:32]
        out.append(entry)
    return out


@dataclass
class ChatThread:
    id: str
    title: str = "新しいチャット"
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    last_used_at: float = field(default_factory=time.time)
    pinned: bool = False
    driver: str = "agy"
    model: str = ""
    backend_session_id: str = ""
    compacted_summary: str = ""
    compacted_up_to: int = 0
    messages: list[dict[str, Any]] = field(default_factory=list)
    window_contexts: list[dict[str, Any]] = field(default_factory=list)
    instructions: ChatThreadInstructions = field(default_factory=ChatThreadInstructions)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_used_at": self.last_used_at,
            "pinned": bool(self.pinned),
            "driver": self.driver,
            "model": self.model,
            "backend_session_id": self.backend_session_id,
            "compacted_summary": self.compacted_summary,
            "compacted_up_to": int(self.compacted_up_to),
            "messages": list(self.messages),
            "window_contexts": list(self.window_contexts),
            "instructions": self.instructions.to_dict(),
        }

    def to_summary(
        self,
        *,
        ttl_days: int = 30,
        now: float | None = None,
        is_protected: bool = False,
    ) -> dict[str, Any]:
        last_preview = ""
        for m in reversed(self.messages):
            if m.get("role") in ("assistant", "user") and m.get("text"):
                single = " ".join(str(m["text"]).strip().split())
                last_preview = single if len(single) <= 56 else f"{single[:55]}…"
                break
        dt = datetime.fromtimestamp(self.updated_at)
        ref_now = now if now is not None else time.time()
        expires_in_days: int | None = None
        if ttl_days > 0 and not self.pinned and not is_protected:
            remaining_sec = (self.last_used_at + ttl_days * 86400.0) - ref_now
            expires_in_days = max(0, int(math.ceil(remaining_sec / 86400.0)))
        return {
            "id": self.id,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_used_at": self.last_used_at,
            "updated_label": dt.strftime("%m/%d %H:%M"),
            "pinned": bool(self.pinned),
            "expires_in_days": expires_in_days,
            "driver": self.driver,
            "model": self.model,
            "has_backend_session": bool(self.backend_session_id),
            "message_count": len(self.messages),
            "window_count": len(self.window_contexts),
            "window_contexts": list(self.window_contexts),
            "has_custom_instructions": self.instructions.has_customizations(),
            "instructions": self.instructions.to_dict(),
            "preview": last_preview,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ChatThread:
        created = float(data.get("created_at") or time.time())
        updated = float(data.get("updated_at") or created)
        last_used = float(data.get("last_used_at") or updated)
        return cls(
            id=str(data.get("id") or f"chat_{uuid.uuid4().hex[:10]}"),
            title=str(data.get("title") or "新しいチャット"),
            created_at=created,
            updated_at=updated,
            last_used_at=last_used,
            pinned=bool(data.get("pinned", False)),
            driver=str(data.get("driver") or "agy"),
            model=str(data.get("model") or ""),
            backend_session_id=str(data.get("backend_session_id") or ""),
            compacted_summary=str(data.get("compacted_summary") or ""),
            compacted_up_to=max(0, int(data.get("compacted_up_to") or 0)),
            messages=list(data.get("messages") or []),
            window_contexts=_normalize_window_contexts(data.get("window_contexts")),
            instructions=ChatThreadInstructions.from_dict(data.get("instructions"), strict=False),
        )


class ChatStore:
    """Thread-safe JSON-backed full chat history manager with inactivity TTL pruning."""

    def __init__(self, path: Path | None = None, max_threads: int | None = None) -> None:
        self.path = path or default_chat_store_path()
        # Optional legacy count cap; None (default) relies on inactivity TTL pruning.
        self.max_threads = max_threads
        self._lock = threading.RLock()
        self._threads: dict[str, ChatThread] = {}
        self._global_windows: list[dict[str, Any]] = []
        self._active_id: str | None = None
        self._load()

    def _load(self) -> None:
        with self._lock:
            if not self.path.is_file():
                return
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                for item in raw.get("threads", []):
                    t = ChatThread.from_dict(item)
                    self._threads[t.id] = t
                self._global_windows = _normalize_window_contexts(raw.get("global_windows"))
                aid = raw.get("active_id")
                if aid and aid in self._threads:
                    self._active_id = str(aid)
                elif self._threads:
                    self._active_id = self._newest_thread_id_locked()
            except Exception:
                self._threads = {}
                self._global_windows = []
                self._active_id = None

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Optional explicit max_threads limit (only applied when caller configured one)
        if self.max_threads is not None and len(self._threads) > self.max_threads:
            ordered = sorted(self._threads.values(), key=lambda t: t.updated_at, reverse=True)
            keep_ids = {t.id for t in ordered[: self.max_threads]}
            for t in self._threads.values():
                if t.pinned:
                    keep_ids.add(t.id)
            if self._active_id:
                keep_ids.add(self._active_id)
            self._threads = {k: v for k, v in self._threads.items() if k in keep_ids}

        payload = {
            "active_id": self._active_id,
            "global_windows": list(self._global_windows),
            "threads": [
                t.to_dict()
                for t in sorted(self._threads.values(), key=lambda t: t.updated_at, reverse=True)
            ],
        }
        write_private_text(self.path, json.dumps(payload, ensure_ascii=False, indent=2))

    def _newest_thread_id_locked(self) -> str | None:
        if not self._threads:
            return None
        return max(self._threads.values(), key=lambda t: t.updated_at).id

    @property
    def active_id(self) -> str | None:
        with self._lock:
            return self._active_id

    def ensure_active(self, driver: str = "agy", model: str = "") -> ChatThread:
        with self._lock:
            if self._active_id and self._active_id in self._threads:
                return self._threads[self._active_id]
            return self.create_thread(driver=driver, model=model)

    def create_thread(self, driver: str = "agy", model: str = "") -> ChatThread:
        with self._lock:
            # Reuse completely empty unpinned active thread to avoid spamming blank rows
            if self._active_id and self._active_id in self._threads:
                cur = self._threads[self._active_id]
                if (
                    not cur.messages
                    and not cur.backend_session_id
                    and not cur.window_contexts
                    and not cur.instructions.has_customizations()
                    and not cur.pinned
                ):
                    now = time.time()
                    cur.driver = driver
                    cur.model = model
                    cur.updated_at = now
                    cur.last_used_at = now
                    self._save_locked()
                    return cur
            now = time.time()
            tid = f"chat_{uuid.uuid4().hex[:10]}"
            thread = ChatThread(
                id=tid,
                title="新しいチャット",
                created_at=now,
                updated_at=now,
                last_used_at=now,
                driver=driver,
                model=model,
            )
            self._threads[tid] = thread
            self._active_id = tid
            self._save_locked()
            return thread

    def list_threads(
        self,
        *,
        ttl_days: int = 30,
        protected_ids: set[str] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            prot = protected_ids or set()
            ref_now = now if now is not None else time.time()
            ordered = sorted(
                self._threads.values(),
                key=lambda t: (1 if t.pinned else 0, t.updated_at),
                reverse=True,
            )
            return {
                "active_id": self._active_id or "",
                "threads": [
                    t.to_summary(ttl_days=ttl_days, now=ref_now, is_protected=(t.id in prot))
                    for t in ordered
                ],
            }

    def get_thread(self, thread_id: str | None = None, *, touch: bool = False) -> dict[str, Any] | None:
        with self._lock:
            tid = thread_id or self._active_id
            if not tid or tid not in self._threads:
                return None
            t = self._threads[tid]
            if touch:
                t.last_used_at = time.time()
                self._save_locked()
            return t.to_dict()

    def get_thread_obj(self, thread_id: str | None = None) -> ChatThread | None:
        with self._lock:
            tid = thread_id or self._active_id
            if not tid:
                return None
            return self._threads.get(tid)

    def get_thread_messages_page(
        self,
        thread_id: str | None = None,
        *,
        before_index: int | None = None,
        limit: int = 50,
    ) -> dict[str, Any] | None:
        """Return a paginated slice of messages ending at `before_index` (or end of thread)."""
        with self._lock:
            tid = thread_id or self._active_id
            if not tid or tid not in self._threads:
                return None
            t = self._threads[tid]
            total = len(t.messages)
            eff_limit = max(1, min(int(limit or 50), 500))
            end = total if before_index is None or before_index < 0 else min(int(before_index), total)
            start = max(0, end - eff_limit)
            return {
                "thread_id": tid,
                "messages": list(t.messages[start:end]),
                "start_index": start,
                "end_index": end,
                "total_count": total,
                "has_more": start > 0,
            }

    def select_thread(self, thread_id: str) -> dict[str, Any]:
        with self._lock:
            if thread_id not in self._threads:
                raise KeyError(f"Chat thread not found: {thread_id}")
            self._active_id = thread_id
            self._threads[thread_id].last_used_at = time.time()
            self._save_locked()
            return self._threads[thread_id].to_dict()

    def touch_thread(self, thread_id: str) -> bool:
        with self._lock:
            t = self._threads.get(thread_id)
            if t is None:
                return False
            t.last_used_at = time.time()
            self._save_locked()
            return True

    def delete_thread(self, thread_id: str) -> bool:
        with self._lock:
            if thread_id not in self._threads:
                return False
            del self._threads[thread_id]
            if self._active_id == thread_id:
                self._active_id = self._newest_thread_id_locked()
            self._save_locked()
            return True

    def set_thread_pinned(self, thread_id: str, pinned: bool) -> bool:
        with self._lock:
            tid = thread_id or self._active_id
            if not tid or tid not in self._threads:
                return False
            t = self._threads[tid]
            t.pinned = bool(pinned)
            t.last_used_at = time.time()
            self._save_locked()
            return True

    def set_thread_compaction(self, thread_id: str, summary: str, up_to: int) -> bool:
        with self._lock:
            t = self._threads.get(thread_id)
            if t is None:
                return False
            t.compacted_summary = str(summary or "")
            t.compacted_up_to = max(0, min(int(up_to), len(t.messages)))
            self._save_locked()
            return True

    def prune_expired_threads(
        self,
        ttl_days: int,
        *,
        protected_ids: set[str] | None = None,
        now: float | None = None,
    ) -> list[str]:
        """Delete unpinned, unprotected threads idle longer than `ttl_days` days."""
        if ttl_days <= 0:
            return []
        cutoff = (now if now is not None else time.time()) - (float(ttl_days) * 86400.0)
        prot = protected_ids or set()
        deleted: list[str] = []
        with self._lock:
            for tid, t in list(self._threads.items()):
                if t.pinned or tid in prot:
                    continue
                if t.last_used_at <= cutoff:
                    del self._threads[tid]
                    deleted.append(tid)
            if deleted:
                if self._active_id and self._active_id not in self._threads:
                    self._active_id = self._newest_thread_id_locked()
                self._save_locked()
        return deleted

    def set_thread_windows(self, thread_id: str, windows: list[dict[str, Any]]) -> bool:
        with self._lock:
            tid = thread_id or self._active_id
            if not tid or tid not in self._threads:
                return False
            t = self._threads[tid]
            t.window_contexts = _normalize_window_contexts(windows)
            self._save_locked()
            return True

    def set_thread_instructions(
        self,
        thread_id: str,
        instructions: ChatThreadInstructions | dict[str, Any],
    ) -> dict[str, Any] | None:
        with self._lock:
            tid = thread_id or self._active_id
            if not tid or tid not in self._threads:
                return None
            parsed = (
                instructions
                if isinstance(instructions, ChatThreadInstructions)
                else ChatThreadInstructions.from_dict(instructions, strict=True)
            )
            t = self._threads[tid]
            t.instructions = parsed
            t.last_used_at = time.time()
            self._save_locked()
            return t.instructions.to_dict()

    def get_global_windows(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._global_windows)

    def set_global_windows(self, windows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        with self._lock:
            self._global_windows = _normalize_window_contexts(windows)
            self._save_locked()
            return list(self._global_windows)

    def append_message(
        self,
        thread_id: str,
        role: str,
        text: str,
        meta: dict[str, Any] | None = None,
        *,
        driver: str | None = None,
        model: str | None = None,
        activity_log: list[dict[str, Any]] | None = None,
        question_card: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            t = self._threads.get(thread_id)
            if t is None:
                t = self.create_thread(driver=driver or "agy", model=model or "")
            now = time.time()
            clean_meta: dict[str, str] = {}
            for k, v in (meta or {}).items():
                if k in ("activity_log", "question_card"):
                    continue
                clean_meta[str(k)] = str(v)
            msg: dict[str, Any] = {
                "id": f"msg_{uuid.uuid4().hex[:10]}",
                "role": role,
                "text": text,
                "timestamp": _format_hhmm(now),
                "meta": clean_meta,
            }
            norm_log = _normalize_activity_log(
                activity_log if activity_log is not None else (meta or {}).get("activity_log")
            )
            if norm_log:
                msg["activity_log"] = norm_log
            qcard = question_card if question_card is not None else (meta or {}).get("question_card")
            if isinstance(qcard, dict) and qcard:
                msg["question_card"] = dict(qcard)

            t.messages.append(msg)
            if role == "user" and (t.title == "新しいチャット" or not t.title):
                t.title = _derive_title(text)
            if driver:
                t.driver = driver
            if model is not None:
                t.model = model
            t.updated_at = now
            t.last_used_at = now
            self._save_locked()
            return msg

    def set_backend_session_id(self, thread_id: str, session_id: str) -> None:
        if not session_id:
            return
        with self._lock:
            t = self._threads.get(thread_id)
            if t is None:
                return
            if t.backend_session_id != session_id:
                t.backend_session_id = session_id
                self._save_locked()
