"""Process boundary (Runner) and lazy, supervised tunnels."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from portward.config import EnvAlias


@dataclass(frozen=True)
class Completed:
    exit_code: int
    stdout: bytes
    stderr: bytes


class Process(Protocol):
    pid: int

    async def wait(self) -> int: ...

    def terminate(self) -> None: ...

    @property
    def stderr_tail(self) -> str: ...


class Runner(Protocol):
    async def spawn(self, argv: Sequence[str]) -> Process: ...

    async def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        timeout: float | None = None,
    ) -> Completed: ...


class TunnelError(RuntimeError):
    """A tunnel could not be started."""


class AsyncioRunner:
    async def spawn(self, argv: Sequence[str]) -> Process:
        raise NotImplementedError

    async def run(self, argv, *, env=None, cwd=None, timeout=None) -> Completed:
        raise NotImplementedError


class Tunnels:
    def __init__(self, runner: Runner) -> None:
        self.runner = runner

    async def ensure_db(self, alias: EnvAlias) -> int:
        raise NotImplementedError

    async def ensure_api(self, alias: EnvAlias) -> int:
        raise NotImplementedError

    async def restart_api(self, alias: EnvAlias) -> int:
        raise NotImplementedError

    def status(self) -> list[dict]:
        raise NotImplementedError

    async def close(self) -> None:
        return None
