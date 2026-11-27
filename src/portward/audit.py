"""Append-only JSON-lines audit log: one line per tool call."""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path


def default_audit_path() -> Path:
    override = os.environ.get("PORTWARD_STATE_DIR")
    base = Path(override) if override else Path.home() / ".local" / "state" / "portward"
    return base / "audit.jsonl"


def parse_since(text: str) -> timedelta:
    """'30m', '12h', '1d', '2w' -> timedelta."""
    match = re.fullmatch(r"(\d+)([mhdw])", text.strip())
    if not match:
        raise ValueError(f"invalid duration '{text}' (use e.g. 30m, 12h, 1d, 2w)")
    amount, unit = int(match.group(1)), match.group(2)
    return timedelta(**{{"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}[unit]: amount})


class AuditLog:
    def __init__(self, path: Path) -> None:
        self.path = path

    def record(self, entry: dict) -> None:
        line = {"ts": datetime.now(UTC).isoformat(timespec="seconds"), **entry}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, default=str) + "\n")

    def read(self, alias: str | None = None, since: timedelta | None = None) -> list[dict]:
        cutoff = datetime.now(UTC) - since if since else None
        out = []
        for entry in self._entries():
            if alias and alias not in entry.get("aliases", []):
                continue
            if cutoff and _ts(entry) < cutoff:
                continue
            out.append(entry)
        return out

    def tail(self, n: int) -> list[dict]:
        return self._entries()[-n:]

    def prune(self, days: int = 30) -> None:
        if not self.path.exists():
            return
        cutoff = datetime.now(UTC) - timedelta(days=days)
        kept = [e for e in self._entries() if _ts(e) >= cutoff]
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(e) + "\n" for e in kept), encoding="utf-8")
        tmp.replace(self.path)

    def _entries(self) -> list[dict]:
        if not self.path.exists():
            return []
        entries = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return entries


def _ts(entry: dict) -> datetime:
    try:
        return datetime.fromisoformat(entry["ts"])
    except (KeyError, TypeError, ValueError):
        return datetime.min.replace(tzinfo=UTC)
