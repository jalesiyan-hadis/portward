"""Process boundary (Runner) and lazy, supervised tunnels, each on an OS-assigned local port.

- DB: one `cloud-sql-proxy` per Cloud SQL instance, started on first use.
- API: one supervised `kubectl port-forward --context …` per alias, restarted with backoff when it exits.
- Both close after `idle_timeout_s` without a call holding them (not when handed out by `forward`).
- Temporary tunnels live only for one call: read-only HTTP and `doctor` checks.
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
START_ATTEMPTS = 3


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
    key: str  # the Cloud SQL instance (db) or the alias (api)
    aliases: list[str]
    port: int
    argv_for: Callable[[int], list[str]]
    proc: Process
    reconnects: int = 0
    last_error: str | None = None
    closing: bool = False
    forwarded: bool = False  # its port was handed out by `forward`, so the idle timeout never closes it
    users: int = 0  # tool calls holding it right now
    supervisor: asyncio.Task | None = None
    reaper: asyncio.Task | None = None
    ready: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def alive(self) -> bool:
        return self.proc.returncode is None


class _PortTaken(Exception):
    """Another process bound the chosen port before our child did."""


class Tunnels:
    """This server's tunnels, each on an OS-assigned port, so several servers (sessions) never compete.

    A tool call holds a tunnel through `use_db` / `use_api`. Once no call holds it for `idle_timeout_s`,
    the tunnel is closed and the next call reopens it. Tunnels handed out by `forward` stay open.
    """

    def __init__(self, runner: Runner, *, idle_timeout_s: float = 0) -> None:
        self.runner = runner
        self.idle_timeout_s = idle_timeout_s
        self._db: dict[str, _Tunnel] = {}  # by Cloud SQL instance
        self._api: dict[str, _Tunnel] = {}  # by alias
        self._lock = asyncio.Lock()
        self._reapers: set[asyncio.Task] = set()
        self._closed = False

    @contextlib.asynccontextmanager
    async def use_db(self, alias: EnvAlias) -> AsyncIterator[int]:
        """The local port of the alias's Cloud SQL proxy, kept open while the block runs."""
        t = await self._hold_db(alias)
        try:
            yield t.port
        finally:
            self._release(t)

    @contextlib.asynccontextmanager
    async def use_api(self, alias: EnvAlias) -> AsyncIterator[int]:
        """The local port of the alias's supervised port-forward, kept open while the block runs."""
        t = await self._hold_api(alias)
        try:
            yield t.port
        finally:
            self._release(t)

    async def forward(self, alias: EnvAlias, target: str) -> int:
        """A port for the caller to use directly; that tunnel is exempt from the idle timeout."""
        t = await (self._hold_db(alias, forwarded=True) if target == "db" else self._hold_api(alias, forwarded=True))
        self._release(t)
        return t.port

    async def restart_api(self, alias: EnvAlias) -> None:
        """Restart the alias's forward (after a rollout) on the same port when it is still free."""
        async with self._lock:
            t = self._api.get(alias.name)
            if t is None:
                return
            await self._halt(t)
            try:
                proc, port = await self._start(t.argv_for, prefer=t.port)
            except BaseException:  # failed or cancelled: drop it, so the next call starts a fresh forward
                self._api.pop(alias.name, None)
                if t.reaper is not None:
                    t.reaper.cancel()
                raise
            t.proc, t.closing = proc, False
            self._move(t, port)
            t.ready.set()
            t.supervisor = asyncio.ensure_future(self._supervise(t))
            self._arm(t)  # a lease released while it was halted could not start the idle timer

    def temporary_db(self, alias: EnvAlias) -> contextlib.AbstractAsyncContextManager[TemporaryTunnel]:
        return self._temporary(lambda port: proxy_argv(_need(alias, "db").db.instance, port))

    @contextlib.asynccontextmanager
    async def temporary_api(self, alias: EnvAlias) -> AsyncIterator[int]:
        async with self._temporary(lambda port: forward_argv(_need(alias, "api").api, port)) as tunnel:
            yield tunnel.port

    @contextlib.asynccontextmanager
    async def _temporary(self, argv_for: Callable[[int], list[str]]) -> AsyncIterator[TemporaryTunnel]:
        """A tunnel that lives only inside the `async with` block."""
        proc, port = await self._start(argv_for)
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
                "in_use": t.users,
                "forwarded": t.forwarded,
                "reconnects": t.reconnects,
                "last_error": t.last_error,
            }
            for t in [*self._db.values(), *self._api.values()]
        ]

    async def close(self) -> None:
        self._closed = True
        tunnels = [*self._db.values(), *self._api.values()]
        self._db.clear()
        self._api.clear()
        await asyncio.gather(*(self._stop(t) for t in tunnels), *self._reapers, return_exceptions=True)

    # internals -------------------------------------------------------------------------------

    async def _hold_db(self, alias: EnvAlias, *, forwarded: bool = False) -> _Tunnel:
        db = _need(alias, "db").db

        def argv_for(port: int) -> list[str]:
            return proxy_argv(db.instance, port)

        async with self._lock:
            self._check_open()
            t = self._db.get(db.instance)
            if t is None:
                proc, port = await self._start(argv_for)
                self._check_open(proc)
                t = self._db[db.instance] = _Tunnel("db", db.instance, [], port, argv_for, proc)
            elif not t.alive:
                t.proc, port = await self._start(argv_for, prefer=t.port)
                t.reconnects += 1
                self._move(t, port)
            if alias.name not in t.aliases:
                t.aliases.append(alias.name)
            self._hold(t, forwarded)
            return t

    async def _hold_api(self, alias: EnvAlias, *, forwarded: bool = False) -> _Tunnel:
        api = _need(alias, "api").api

        def argv_for(port: int) -> list[str]:
            return forward_argv(api, port)

        async with self._lock:
            self._check_open()
            t = self._api.get(alias.name)
            if t is None:
                proc, port = await self._start(argv_for)
                self._check_open(proc)
                t = self._api[alias.name] = _Tunnel("api", alias.name, [alias.name], port, argv_for, proc)
                t.ready.set()
                t.supervisor = asyncio.ensure_future(self._supervise(t))
            self._hold(t, forwarded)
        try:
            await asyncio.wait_for(t.ready.wait(), READY_TIMEOUT_S)
        except BaseException as e:  # a timeout, or the tool call was cancelled: give the lease back either way
            self._release(t)
            if isinstance(e, TimeoutError):
                raise TunnelError(f"api forward for '{alias.name}' is down: {t.last_error or 'restarting'}") from None
            raise
        return t

    def _check_open(self, started: Process | None = None) -> None:
        """Refuse new tunnels once `close()` ran; a process started meanwhile is stopped, not registered."""
        if self._closed:
            if started is not None:
                started.terminate()
            raise TunnelError("portward is shutting down")

    def _hold(self, t: _Tunnel, forwarded: bool) -> None:
        t.users += 1
        t.forwarded |= forwarded
        if t.reaper is not None:
            t.reaper.cancel()
            t.reaper = None

    def _release(self, t: _Tunnel) -> None:
        t.users -= 1
        self._arm(t)

    def _arm(self, t: _Tunnel) -> None:
        """Start the idle timer of an unused tunnel."""
        if t.users == 0 and not t.forwarded and not t.closing and t.reaper is None and self.idle_timeout_s > 0:
            t.reaper = asyncio.ensure_future(self._reap(t))
            self._reapers.add(t.reaper)
            t.reaper.add_done_callback(self._reapers.discard)

    async def _reap(self, t: _Tunnel) -> None:
        await asyncio.sleep(self.idle_timeout_s)
        async with self._lock:
            t.reaper = None
            registry = self._db if t.kind == "db" else self._api
            if t.users or t.forwarded or registry.get(t.key) is not t:
                return
            del registry[t.key]
        await self._stop(t)

    def _move(self, t: _Tunnel, port: int) -> None:
        if port != t.port:
            t.last_error = f"restarted on port {port} because port {t.port} was taken"
            t.port = port

    async def _start(self, argv_for: Callable[[int], list[str]], prefer: int | None = None) -> tuple[Process, int]:
        """Start a tunnel on `prefer` when it is free, else on an OS-assigned port.

        Picking a free port and binding it are two steps, so another process (another session) can take the
        port in between. That start is retried on a fresh port; any other failure is final.
        """
        for _ in range(START_ATTEMPTS):
            port = prefer if prefer is not None and _port_free(prefer) else free_port()
            prefer = None
            try:
                return await self._spawn_ready(argv_for(port), port), port
            except _PortTaken:
                continue
        raise TunnelError(f"{argv_for(0)[0]} could not bind a free local port in {START_ATTEMPTS} attempts")

    async def _spawn_ready(self, argv: list[str], port: int) -> Process:
        try:
            proc = await self.runner.spawn(argv)
        except FileNotFoundError:
            raise TunnelError(f"{argv[0]} not found on PATH (run `portward doctor`)") from None
        try:
            return await self._wait_ready(proc, argv, port)
        except BaseException:  # not ready, or the caller was cancelled: never leave an untracked child behind
            proc.terminate()
            raise

    async def _wait_ready(self, proc: Process, argv: list[str], port: int) -> Process:
        deadline = time.monotonic() + READY_TIMEOUT_S
        while True:
            if proc.returncode is not None:
                if _port_listening(port):
                    raise _PortTaken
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
            if proc.returncode is not None:  # what answered was another process on the port; report via the top
                continue
            return proc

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
                    t.proc, port = await self._start(t.argv_for, prefer=t.port)
                except TunnelError as e:
                    t.last_error = str(e)
                    continue
                t.reconnects += 1
                self._move(t, port)
                started = time.monotonic()
                t.ready.set()
                break

    async def _halt(self, t: _Tunnel) -> None:
        """Stop the process and its supervisor; the tunnel object (and its leases) stays."""
        t.closing = True
        t.ready.clear()
        if t.supervisor is not None:
            t.supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t.supervisor
            t.supervisor = None
        await _terminate(t.proc)

    async def _stop(self, t: _Tunnel) -> None:
        if t.reaper is not None and t.reaper is not asyncio.current_task():
            t.reaper.cancel()
        await self._halt(t)


def _port_free(port: int) -> bool:
    return not _port_listening(port) and _port_bindable(port)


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
