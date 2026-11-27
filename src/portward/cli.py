"""Command line: serve, init, doctor, log."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: Any = None,
    connect_db: Callable[..., Any] | None = None,
) -> int:
    raise NotImplementedError
