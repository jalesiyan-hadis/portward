"""Test stand-ins for the two boundaries portward does not own: OS processes and MySQL.

Spawned fakes bind their local port for real, as cloud-sql-proxy and kubectl port-forward do,
so port probing, readiness waits and HTTP calls run against genuine sockets.
"""

from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from portward.tunnels import Completed

# Minimal MySQL protocol-10 greeting: length(3) + seq(1) + protocol 10 + version string.
MYSQL_GREETING = b"\x0b\x00\x00\x00\x0a8.0.31\x00\x01\x00\x00"

_pids = itertools.count(40000)


@dataclass
class RunCall:
    argv: list[str]
    env: dict[str, str] | None
    cwd: str | None


class FakeProcess:
    def __init__(
        self, argv: Sequence[str], server: asyncio.Server | None, exit_code: int | None = None, stderr: str = ""
    ) -> None:
        self.argv = list(argv)
        self.pid = next(_pids)
        self._server = server
        self._exited = asyncio.Event()
        self.returncode: int | None = None
        self._stderr = stderr
        if exit_code is not None:
            self._finish(exit_code)

    @property
    def running(self) -> bool:
        return self.returncode is None

    @property
    def stderr_tail(self) -> str:
        return self._stderr

    async def wait(self) -> int:
        await self._exited.wait()
        assert self.returncode is not None
        return self.returncode

    def terminate(self) -> None:
        if self.running:
            self._finish(-15)

    def crash(self, stderr: str = "error: lost connection to pod") -> None:
        self._stderr = stderr
        self._finish(1)

    def _finish(self, code: int) -> None:
        if self._server is not None:
            self._server.close()
        self.returncode = code
        self._exited.set()


RouteResult = tuple[int, Any] | tuple[int, Any, Mapping[str, str]]


class FakeRunner:
    """Records every command and replays scripted results.

    - `script(tokens, result)` scripts `run()` for any argv containing all `tokens`; `result` is a
      Completed, a (exit, stdout) tuple, or an async callable `(RunCall) -> Completed`.
    - `routes[(METHOD, path)]` answers HTTP through any fake port-forward; a value may be a
      callable returning the response so tests can change answers over time.
    - `missing` lists binaries that are "not on PATH".
    """

    def __init__(self) -> None:
        self.runs: list[RunCall] = []
        self.spawned: list[FakeProcess] = []
        self.commands: list[list[str]] = []
        self.scripts: list[tuple[list[str], Any]] = []
        self.routes: dict[tuple[str, str], RouteResult | Callable[[], RouteResult]] = {}
        self.http_requests: list[tuple[str, str, bytes]] = []
        self.missing: set[str] = set()
        self.proxy_greets = True
        self.mute_proxies = 0  # the first N spawned proxies accept connections but never greet
        self.proxy_stderr = ""  # stderr every spawned proxy reports
        self.steal_ports = 0  # the next N spawned proxies find their port just taken by another process
        self.thieves: list[asyncio.Server] = []

    def script(self, tokens: Sequence[str], result: Any) -> None:
        self.scripts.insert(0, (list(tokens), result))

    # Runner protocol -------------------------------------------------------------------------
    async def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        timeout: float | None = None,
    ) -> Completed:
        argv = list(argv)
        self.commands.append(argv)
        call = RunCall(argv, dict(env) if env is not None else None, cwd)
        self.runs.append(call)
        if argv[0] in self.missing:
            raise FileNotFoundError(argv[0])
        handler = next((r for toks, r in self.scripts if all(t in argv for t in toks)), None)
        if handler is None:
            return Completed(1, b"", f"fake: no script for {argv}".encode())

        async def produce() -> Completed:
            if callable(handler):
                return await handler(call)
            if isinstance(handler, Completed):
                return handler
            code, out = handler
            return Completed(code, out.encode() if isinstance(out, str) else out, b"")

        if timeout is None:
            return await produce()
        return await asyncio.wait_for(produce(), timeout)

    async def spawn(self, argv: Sequence[str]) -> FakeProcess:
        argv = list(argv)
        self.commands.append(argv)
        if argv[0] in self.missing:
            raise FileNotFoundError(argv[0])
        if argv[0] == "cloud-sql-proxy":
            port = int(argv[argv.index("--port") + 1])
            greets = self.proxy_greets and len(self.proxies()) >= self.mute_proxies
            if self.steal_ports:
                self.steal_ports -= 1
                await self.occupy(port)

            async def proxy_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
                await self._proxy_conn(writer, greets)

            proc = await self._bind(argv, port, proxy_conn, stderr=self.proxy_stderr)
        elif argv[0] == "kubectl" and "port-forward" in argv:
            port = int(argv[-1].split(":")[0])
            proc = await self._bind(argv, port, self._http_conn)
        else:
            proc = FakeProcess(argv, None, exit_code=0)
        self.spawned.append(proc)
        return proc

    # helpers for tests ----------------------------------------------------------------------
    def processes(self, binary: str, contains: str | None = None) -> list[FakeProcess]:
        return [p for p in self.spawned if p.argv[0] == binary and (contains is None or contains in p.argv)]

    def forwards(self) -> list[FakeProcess]:
        return self.processes("kubectl", "port-forward")

    def proxies(self) -> list[FakeProcess]:
        return self.processes("cloud-sql-proxy")

    async def occupy(self, port: int) -> None:
        """Another process (another portward session, say) starts listening on `port`."""
        self.thieves.append(await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", port))

    def release_thieves(self) -> None:
        for server in self.thieves:
            server.close()
        self.thieves.clear()

    def crash_forward(self) -> None:
        running = [p for p in self.forwards() if p.running]
        assert running, "no running port-forward to crash"
        running[-1].crash()

    # internals ------------------------------------------------------------------------------
    async def _bind(self, argv: list[str], port: int, handler, stderr: str = "") -> FakeProcess:
        try:
            server = await asyncio.start_server(handler, "127.0.0.1", port)
        except OSError:
            return FakeProcess(argv, None, exit_code=1, stderr=f"bind: address already in use :{port}")
        return FakeProcess(argv, server, stderr=stderr)

    async def _proxy_conn(self, writer: asyncio.StreamWriter, greets: bool) -> None:
        if greets:
            writer.write(MYSQL_GREETING)
            await writer.drain()
        writer.close()

    async def _http_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            writer.close()
            return
        lines = head.decode().split("\r\n")
        method, target, _ = lines[0].split(" ", 2)
        headers = {k.strip().lower(): v.strip() for k, v in (h.split(":", 1) for h in lines[1:] if ":" in h)}
        body = await reader.readexactly(int(headers.get("content-length", "0")))
        path = target.split("?", 1)[0]
        self.http_requests.append((method, path, body))
        route = self.routes.get((method, path))
        if route is None and method == "HEAD":
            route = self.routes.get(("GET", path))
        if callable(route):
            route = route()
        status, payload, extra = (route + ({},))[:3] if route else (404, "not found", {})
        data = json.dumps(payload).encode() if isinstance(payload, (dict, list)) else str(payload).encode()
        out = [f"HTTP/1.1 {status} X", f"Content-Length: {len(data)}", "Connection: close"]
        out += [f"{k}: {v}" for k, v in extra.items()]
        writer.write(("\r\n".join(out) + "\r\n\r\n").encode() + (b"" if method == "HEAD" else data))
        await writer.drain()
        writer.close()


@dataclass
class FakeDb:
    """`connect_db` stand-in: scripted SHOW GRANTS lines and one result set for other SELECTs."""

    grants: list[str] = field(default_factory=lambda: ["GRANT USAGE ON *.* TO `u`@`%`"])
    columns: list[str] = field(default_factory=lambda: ["x"])
    rows: list[tuple] = field(default_factory=lambda: [(1,)])
    affected_rows: int = 0
    error: Exception | None = None  # raised by every statement other than SHOW GRANTS and SET
    statements: list[str] = field(default_factory=list)
    connects: list[dict] = field(default_factory=list)

    def __call__(self, **kwargs: Any) -> FakeConnection:
        self.connects.append(kwargs)
        return FakeConnection(self)


class FakeConnection:
    def __init__(self, db: FakeDb) -> None:
        self.db = db
        self.closed = False

    def cursor(self) -> FakeCursor:
        return FakeCursor(self.db)

    def close(self) -> None:
        self.closed = True


class FakeCursor:
    def __init__(self, db: FakeDb) -> None:
        self.db = db
        self.description: list[tuple] | None = None
        self.rowcount = -1
        self._rows: list[tuple] = []

    def execute(self, sql: str, args: Any = None) -> int:
        self.db.statements.append(sql)
        upper = sql.strip().upper()
        if self.db.error is not None and not upper.startswith(("SHOW GRANTS", "SET")):
            raise self.db.error
        if upper.startswith("SHOW GRANTS"):
            self.description = [("Grants for u@%",)]
            self._rows = [(g,) for g in self.db.grants]
        elif upper.startswith("SET"):
            self.description, self._rows = None, []
        elif upper.startswith("SELECT"):
            self.description = [(c,) for c in self.db.columns]
            self._rows = list(self.db.rows)
        else:
            self.description, self._rows = None, []
            self.rowcount = self.db.affected_rows
            return self.rowcount
        self.rowcount = len(self._rows)
        return self.rowcount

    def fetchmany(self, size: int) -> list[tuple]:
        out, self._rows = self._rows[:size], self._rows[size:]
        return out

    def fetchall(self) -> list[tuple]:
        out, self._rows = self._rows, []
        return out

    def close(self) -> None:
        pass
