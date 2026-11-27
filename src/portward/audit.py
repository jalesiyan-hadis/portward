"""Append-only JSON-lines audit log."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path


def default_audit_path() -> Path:
    raise NotImplementedError


class AuditLog:
    def __init__(self, path: Path) -> None:
        self.path = path

    def record(self, entry: dict) -> None:
        raise NotImplementedError

    def read(self, alias: str | None = None, since: timedelta | None = None) -> list[dict]:
        raise NotImplementedError

    def prune(self, days: int = 30) -> None:
        raise NotImplementedError
