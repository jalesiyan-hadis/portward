"""Process boundary (Runner) and lazy, supervised tunnels.

- DB: one `cloud-sql-proxy` per Cloud SQL instance, on the configured port, started on first use.
- API: one supervised `kubectl port-forward --context …` per alias, restarted with backoff when it exits.
- Temporary tunnels (OS-assigned port) live only for one call: read-only HTTP and `doctor` checks.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import socket
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from portward.config import ApiResource, EnvAlias

READY_TIMEOUT_S = 30.0
STOP_TIMEOUT_S = 3.0
BACKOFF_START_S = 0.5
BACKOFF_MAX_S = 30.0
STABLE_AFTER_S = 60.0


@dataclass(frozen=True)
class Completed:
    exit_code: int
    stdout: bytes
    stderr: bytes


class Process(Protocol):
    pid: int

    @property
    def returncode(self) -> int | None: ...

    @property
    def stderr_tail(self) -> str: ...

    async def wait(self) -> int: ...

    def terminate(self) -> None: ...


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
    """A tunnel could not be started or kept up."""


@dataclass(frozen=True)
class TemporaryTunnel:
    """A tunnel yielded by `temporary_db`: its port, and the process's stderr for diagnostics."""

    port: int
    proc: Process

    @property
    def stderr_tail(self) -> str:
        return self.proc.stderr_tail


# --- real runner ---------------------------------------------------------------------------------


class _AsyncioProcess:
    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self._proc = proc
        self.pid = proc.pid
        self._stderr: deque[str] = deque(maxlen=20)
        self._drain = asyncio.ensure_future(self._read_stderr())

    @property
    def returncode(self) -> int | None:
        return self._proc.returncode

    @property
    def stderr_tail(self) -> str:
        return "\n".join(self._stderr)

    async def _read_stderr(self) -> None:
        assert self._proc.stderr is not None
        async for line in self._proc.stderr:
            self._stderr.append(line.decode(errors="replace").rstrip())

    async def wait(self) -> int:
        code = await self._proc.wait()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._drain, 1)
        return code

    def terminate(self) -> None:
        if self._proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._proc.terminate()


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, AttributeError):
        with contextlib.suppress(ProcessLookupError):
            proc.kill()


class AsyncioRunner:
    """Real processes. Children never inherit stdin/stdout: stdout is the MCP channel."""

    async def spawn(self, argv: Sequence[str]) -> Process:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        return _AsyncioProcess(proc)

    async def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        timeout: float | None = None,
    ) -> Completed:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=dict(env) if env is not None else None,
            cwd=cwd,
            start_new_session=True,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except BaseException:
            _kill_group(proc)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), STOP_TIMEOUT_S)
            raise
        return Completed(proc.returncode if proc.returncode is not None else -1, out, err)


# --- command lines ------------------------------------------------------------------------------


def proxy_argv(instance: str, port: int) -> list[str]:
    return ["cloud-sql-proxy", "--port", str(port), instance]


def kubectl(api: ApiResource, *args: str) -> list[str]:
    """Every kubectl call is pinned to the configured context; the current context is never used."""
    return ["kubectl", "--context", api.context, "-n", api.namespace, *args]


def forward_argv(api: ApiResource, local_port: int) -> list[str]:
    return kubectl(api, "port-forward", f"svc/{api.service}", f"{local_port}:{api.port}")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# --- tunnels ------------------------------------------------------------------------------------


@dataclass
class _Tunnel:
    kind: str
    aliases: list[str]
    port: int
    argv: list[str]
    proc: Process
    reconnects: int = 0
    last_error: str | None = None
    closing: bool = False
    supervisor: asyncio.Task | None = None
    ready: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def alive(self) -> bool:
        return self.proc.returncode is None


class Tunnels:
    def __init__(self, runner: Runner) -> None:
        self.runner = runner
        self._db: dict[str, _Tunnel] = {}  # by Cloud SQL instance
        self._api: dict[str, _Tunnel] = {}  # by alias
        self._lock = asyncio.Lock()

    async def ensure_db(self, alias: EnvAlias) -> int:
        db = _need(alias, "db").db
        async with self._lock:
            t = self._db.get(db.instance)
            if t is not None and t.alive:
                if alias.name not in t.aliases:
                    t.aliases.append(alias.name)
                return t.port
            argv = proxy_argv(db.instance, db.port)
            proc = await self._start(argv, db.port)
            aliases = t.aliases if t else [alias.name]
            if alias.name not in aliases:
                aliases.append(alias.name)
            self._db[db.instance] = _Tunnel("db", aliases, db.port, argv, proc, reconnects=t.reconnects + 1 if t else 0)
            return db.port

    async def ensure_api(self, alias: EnvAlias) -> int:
        api = _need(alias, "api").api
        async with self._lock:
            t = self._api.get(alias.name)
            if t is None:
                argv = forward_argv(api, api.local_port)
                t = _Tunnel("api", [alias.name], api.local_port, argv, await self._start(argv, api.local_port))
                t.ready.set()
                t.supervisor = asyncio.ensure_future(self._supervise(t))
                self._api[alias.name] = t
                return t.port
        try:
            await asyncio.wait_for(t.ready.wait(), READY_TIMEOUT_S)
        except TimeoutError:
            raise TunnelError(f"api forward for '{alias.name}' is down: {t.last_error or 'restarting'}") from None
        return t.port

    async def restart_api(self, alias: EnvAlias) -> int:
        async with self._lock:
            t = self._api.pop(alias.name, None)
        if t is not None:
            await self._stop(t)
        return await self.ensure_api(alias)

    def temporary_db(self, alias: EnvAlias) -> contextlib.AbstractAsyncContextManager[TemporaryTunnel]:
        return self._temporary(lambda port: proxy_argv(_need(alias, "db").db.instance, port))

    @contextlib.asynccontextmanager
    async def temporary_api(self, alias: EnvAlias) -> AsyncIterator[int]:
        async with self._temporary(lambda port: forward_argv(_need(alias, "api").api, port)) as tunnel:
            yield tunnel.port

    @contextlib.asynccontextmanager
    async def _temporary(self, argv_for: Callable[[int], list[str]]) -> AsyncIterator[TemporaryTunnel]:
        """A tunnel on an OS-assigned port that lives only inside the `async with` block."""
        port = free_port()
        proc = await self._start(argv_for(port), port)
        try:
            yield TemporaryTunnel(port, proc)
        finally:
            await _terminate(proc)

    def status(self) -> list[dict]:
        return [
            {
                "kind": t.kind,
                "aliases": list(t.aliases),
                "port": t.port,
                "pid": t.proc.pid,
                "running": t.alive,
                "reconnects": t.reconnects,
                "last_error": t.last_error,
            }
            for t in [*self._db.values(), *self._api.values()]
        ]

    async def close(self) -> None:
        tunnels = [*self._db.values(), *self._api.values()]
        self._db.clear()
        self._api.clear()
        await asyncio.gather(*(self._stop(t) for t in tunnels), return_exceptions=True)

    # internals -------------------------------------------------------------------------------

    async def _start(self, argv: list[str], port: int) -> Process:
        await self._ensure_port_free(port)
        try:
            proc = await self.runner.spawn(argv)
        except FileNotFoundError:
            raise TunnelError(f"{argv[0]} not found on PATH (run `portward doctor`)") from None
        deadline = time.monotonic() + READY_TIMEOUT_S
        while True:
            if proc.returncode is not None:
                raise TunnelError(f"{argv[0]} exited with code {proc.returncode}: {proc.stderr_tail.strip()[-500:]}")
            try:
                _, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 2)
            except (OSError, TimeoutError):
                if time.monotonic() > deadline:
                    await _terminate(proc)
                    raise TunnelError(f"{argv[0]} did not listen on port {port} within {READY_TIMEOUT_S:g}s") from None
                await asyncio.sleep(0.1)
                continue
            writer.close()
            return proc

    async def _ensure_port_free(self, port: int) -> None:
        if not _port_listening(port) and _port_bindable(port):
            return
        holder = await self._port_holder(port)
        raise TunnelError(
            f"local port {port} is already in use by {holder}; stop that process or change the port in the config"
        )

    async def _port_holder(self, port: int) -> str:
        try:
            done = await self.runner.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN"], timeout=5)
            fields = done.stdout.decode(errors="replace").splitlines()[1].split()
            return f"{fields[0]} (pid {fields[1]})"
        except Exception:
            return "another process"

    async def _supervise(self, t: _Tunnel) -> None:
        delay = BACKOFF_START_S
        started = time.monotonic()
        while True:
            code = await t.proc.wait()
            t.ready.clear()
            if t.closing:
                return
            t.last_error = f"kubectl exited with code {code}: {t.proc.stderr_tail.strip()[-300:]}".strip()
            if time.monotonic() - started > STABLE_AFTER_S:
                delay = BACKOFF_START_S
            while not t.closing:
                await asyncio.sleep(delay)
                delay = min(delay * 2, BACKOFF_MAX_S)
                try:
                    t.proc = await self._start(t.argv, t.port)
                except TunnelError as e:
                    t.last_error = str(e)
                    continue
                t.reconnects += 1
                started = time.monotonic()
                t.ready.set()
                break

    async def _stop(self, t: _Tunnel) -> None:
        t.closing = True
        if t.supervisor is not None:
            t.supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t.supervisor
        await _terminate(t.proc)


def _port_listening(port: int) -> bool:
    """A connect succeeds when anything listens there, including a wildcard (0.0.0.0) listener."""
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _port_bindable(port: int) -> bool:
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # ignore TIME_WAIT leftovers
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
        return True


def _need(alias: EnvAlias, kind: str) -> EnvAlias:
    if getattr(alias, kind) is None:
        raise TunnelError(f"env '{alias.name}' has no {kind} resource")
    return alias


async def _terminate(proc: Process) -> None:
    proc.terminate()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), STOP_TIMEOUT_S)
