"""Unified error codes and exceptions for Muta."""

from __future__ import annotations

ERR_PERMISSION_DENIED = "ERR_PERMISSION_DENIED"
ERR_PAUSED_BY_USER = "ERR_PAUSED_BY_USER"
ERR_STALE_SNAPSHOT = "ERR_STALE_SNAPSHOT"
ERR_SEAT_GRABBED = "ERR_SEAT_GRABBED"
ERR_APPROVAL_REQUIRED = "ERR_APPROVAL_REQUIRED"
ERR_NOT_FOUND = "ERR_NOT_FOUND"
ERR_INVALID_ARGUMENT = "ERR_INVALID_ARGUMENT"
ERR_BACKEND_UNAVAILABLE = "ERR_BACKEND_UNAVAILABLE"


class MutaError(Exception):
    """Base structured error with a protocol-level error code."""

    def __init__(self, code: str, message: str, detail: dict | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.detail = detail or {}

    def to_dict(self) -> dict:
        return {
            "error_code": self.code,
            "message": self.message,
            "detail": self.detail,
        }
