"""Persistent chat thread history store (`~/.local/state/muta/chats.json`).

Stores multiple named conversations with full message history and per-thread
backend session IDs (e.g. `agy --conversation <id>`) so users can switch back
to any previous chat and seamlessly continue the exact conversation context.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any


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


@dataclass
class ChatThread:
    id: str
    title: str = "新しいチャット"
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    driver: str = "agy"
    model: str = ""
    backend_session_id: str = ""
    messages: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "driver": self.driver,
            "model": self.model,
            "backend_session_id": self.backend_session_id,
            "messages": list(self.messages),
        }

    def to_summary(self) -> dict[str, Any]:
        last_preview = ""
        for m in reversed(self.messages):
            if m.get("role") in ("assistant", "user") and m.get("text"):
                single = " ".join(str(m["text"]).strip().split())
                last_preview = single if len(single) <= 56 else f"{single[:55]}…"
                break
        dt = datetime.fromtimestamp(self.updated_at)
        return {
            "id": self.id,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "updated_label": dt.strftime("%m/%d %H:%M"),
            "driver": self.driver,
            "model": self.model,
            "has_backend_session": bool(self.backend_session_id),
            "message_count": len(self.messages),
            "preview": last_preview,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ChatThread:
        return cls(
            id=str(data.get("id") or f"chat_{uuid.uuid4().hex[:10]}"),
            title=str(data.get("title") or "新しいチャット"),
            created_at=float(data.get("created_at") or time.time()),
            updated_at=float(data.get("updated_at") or time.time()),
            driver=str(data.get("driver") or "agy"),
            model=str(data.get("model") or ""),
            backend_session_id=str(data.get("backend_session_id") or ""),
            messages=list(data.get("messages") or []),
        )


class ChatStore:
    """Thread-safe JSON-backed chat history manager."""

    def __init__(self, path: Path | None = None, max_threads: int = 80) -> None:
        self.path = path or default_chat_store_path()
        self.max_threads = max_threads
        self._lock = threading.RLock()
        self._threads: dict[str, ChatThread] = {}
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
                aid = raw.get("active_id")
                if aid and aid in self._threads:
                    self._active_id = str(aid)
                elif self._threads:
                    self._active_id = self._newest_thread_id_locked()
            except Exception:
                self._threads = {}
                self._active_id = None

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Prune oldest non-active threads if over limit
        if len(self._threads) > self.max_threads:
            ordered = sorted(self._threads.values(), key=lambda t: t.updated_at, reverse=True)
            keep_ids = {t.id for t in ordered[: self.max_threads]}
            if self._active_id:
                keep_ids.add(self._active_id)
            self._threads = {k: v for k, v in self._threads.items() if k in keep_ids}

        payload = {
            "active_id": self._active_id,
            "threads": [
                t.to_dict()
                for t in sorted(self._threads.values(), key=lambda t: t.updated_at, reverse=True)
            ],
        }
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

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
            # If the current active thread is already completely empty, reuse it to avoid clutter
            if self._active_id and self._active_id in self._threads:
                cur = self._threads[self._active_id]
                if not cur.messages and not cur.backend_session_id:
                    cur.driver = driver
                    cur.model = model
                    cur.updated_at = time.time()
                    self._save_locked()
                    return cur
            now = time.time()
            tid = f"chat_{uuid.uuid4().hex[:10]}"
            thread = ChatThread(
                id=tid,
                title="新しいチャット",
                created_at=now,
                updated_at=now,
                driver=driver,
                model=model,
            )
            self._threads[tid] = thread
            self._active_id = tid
            self._save_locked()
            return thread

    def list_threads(self) -> dict[str, Any]:
        with self._lock:
            ordered = sorted(self._threads.values(), key=lambda t: t.updated_at, reverse=True)
            return {
                "active_id": self._active_id or "",
                "threads": [t.to_summary() for t in ordered],
            }

    def get_thread(self, thread_id: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            tid = thread_id or self._active_id
            if not tid or tid not in self._threads:
                return None
            return self._threads[tid].to_dict()

    def select_thread(self, thread_id: str) -> dict[str, Any]:
        with self._lock:
            if thread_id not in self._threads:
                raise KeyError(f"Chat thread not found: {thread_id}")
            self._active_id = thread_id
            self._save_locked()
            return self._threads[thread_id].to_dict()

    def delete_thread(self, thread_id: str) -> bool:
        with self._lock:
            if thread_id not in self._threads:
                return False
            del self._threads[thread_id]
            if self._active_id == thread_id:
                self._active_id = self._newest_thread_id_locked()
            self._save_locked()
            return True

    def append_message(
        self,
        thread_id: str,
        role: str,
        text: str,
        meta: dict[str, Any] | None = None,
        *,
        driver: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            t = self._threads.get(thread_id)
            if t is None:
                t = self.create_thread(driver=driver or "agy", model=model or "")
            now = time.time()
            msg = {
                "role": role,
                "text": text,
                "timestamp": _format_hhmm(now),
                "meta": {k: str(v) for k, v in (meta or {}).items()},
            }
            t.messages.append(msg)
            if len(t.messages) > 200:
                t.messages = t.messages[-200:]
            if role == "user" and (t.title == "新しいチャット" or not t.title):
                t.title = _derive_title(text)
            if driver:
                t.driver = driver
            if model is not None:
                t.model = model
            t.updated_at = now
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
