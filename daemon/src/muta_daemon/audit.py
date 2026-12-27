"""Append-only structured JSONL audit log (~/.local/state/muta/audit.jsonl)."""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .policy import append_private_line


def default_audit_path() -> Path:
    state_home = os.environ.get("XDG_STATE_HOME")
    base = Path(state_home) if state_home else Path.home() / ".local" / "state"
    return base / "muta" / "audit.jsonl"


class AuditLogger:
    """Thread-safe append-only JSONL audit logger."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_audit_path()
        self._lock = threading.Lock()

    def log(
        self,
        category: str,
        action: str,
        decision: str,
        *,
        reason: str = "",
        actor: str = "ai",
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "category": category,
            "action": action,
            "decision": decision,
            "reason": reason,
            "actor": actor,
            "detail": detail or {},
        }
        line = json.dumps(entry, ensure_ascii=False)
        with self._lock:
            append_private_line(self.path, line + "\n")
        return entry

    def tail(self, limit: int = 50) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        with self._lock:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        result: list[dict[str, Any]] = []
        for raw in lines[-limit:]:
            try:
                result.append(json.loads(raw))
            except json.JSONDecodeError:
                continue
        return result
