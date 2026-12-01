"""The MCP server: seven thin tools over config, tunnels, policy and audit."""

# No `from __future__ import annotations`: MCPServer inspects real annotations (Context, Resolve).

import asyncio
import contextlib
import json
import os
import shlex
import time
import urllib.error
import urllib.request
from collections.abc import AsyncIterator, Callable
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, ElicitationResult, MCPServer, Resolve
from mcp.server.mcpserver.exceptions import ToolError

from portward.audit import AuditLog
from portward.config import Config, EnvAlias
from portward.policy import (
    Confirm,
    Decision,
    Gate,
    PolicyError,
    check_api_method,
    check_forward,
    check_single_statement,
    refuse,
    verify_read_only_grants,
)
from portward.secrets import resolve_secret
from portward.tunnels import Tunnels, kubectl

MAX_ROWS_CAP = 5000
QUERY_TIMEOUT_S = 60
HTTP_TIMEOUT_S = 60
OUTPUT_LIMIT = 20 * 1024
POLL_S = 1.0

INSTRUCTIONS = """\
portward gives safe, audited access to configured environments by alias (see list_envs).
Use query for SQL, run_script to run a local command with DB/API connection env vars injected,
http for API calls, and wait_for_rollout after a deploy. Never open kubectl port-forwards or edit
.env DB variables yourself. Read-only aliases refuse writes; refusals are final, do not work around them."""


def build_server(
    config: Config,
    tunnels: Tunnels,
    connect_db: Callable[..., Any],
    audit: AuditLog,
    *,
    elicit_timeout_s: float = 120.0,
) -> MCPServer:
    mcp = MCPServer("portward", instructions=INSTRUCTIONS)
    gate = Gate(elicit_timeout_s)
    secrets: dict[str, str] = {}
    run = tunnels.runner

    def mask(text: str) -> str:
        for value in secrets.values():
            text = text.replace(value, "****")
        return text

    @contextlib.asynccontextmanager
    async def audited(tool: str, aliases: list[str], detail: str) -> AsyncIterator[dict]:
        """Exactly one audit line per call; every exception becomes a masked ToolError."""
        call: dict[str, Any] = {"decision": Decision.ALLOWED, "outcome": None}
        try:
            yield call
        except PolicyError as e:
            call["decision"], call["outcome"] = e.decision, str(e)
            raise ToolError(mask(str(e))) from None
        except Exception as e:
            if not call.get("settled"):  # after settle, keep the gate's verdict: approved, then failed
                call["decision"] = Decision.REFUSED_ERROR
            call["outcome"] = f"error: {e}"
            raise ToolError(mask(f"{type(e).__name__}: {e}" if not str(e) else str(e))) from None
        finally:
            audit.record(
                {
                    "aliases": aliases,
                    "tool": tool,
                    "detail": mask(detail),
                    "decision": str(call["decision"]),
                    "outcome": mask(str(call["outcome"])),
                }
            )

    def settle(call: dict, confirmation: Any, aliases: list[EnvAlias]) -> None:
        call["decision"] = gate.settle(confirmation, aliases)
        call["settled"] = True

    def lookup(name: str) -> EnvAlias:
        env = config.envs.get(name)
        if env is None:
            valid = ", ".join(sorted(config.envs)) or "(none configured)"
            raise refuse(f"unknown env '{name}'; valid envs: {valid}")
        return env

    def need(env: EnvAlias, kind: str) -> None:
        if getattr(env, kind) is None:
            raise refuse(f"env '{env.name}' has no {kind} resource")

    async def password(env: EnvAlias) -> str:
        ref = env.db.password
        if ref not in secrets:
            secrets[ref] = await resolve_secret(ref, run)
        return secrets[ref]

    async def open_db(env: EnvAlias, port: int, *, session_read_only: bool) -> Any:
        """Connect through the proxy on `port`; on read_only aliases verify grants before anything else runs."""
        pw = await password(env)

        def connect() -> Any:
            conn = connect_db(
                host="127.0.0.1",
                port=port,
                user=env.db.user,
                password=pw,
                database=env.db.name,
                connect_timeout=15,
                read_timeout=QUERY_TIMEOUT_S,
                write_timeout=QUERY_TIMEOUT_S,
                autocommit=True,
            )
            try:
                if env.db.access == "read_only":
                    verify_read_only_grants(conn)
                    if session_read_only:
                        cur = conn.cursor()
                        cur.execute("SET SESSION TRANSACTION READ ONLY")
                        cur.execute(f"SET SESSION max_execution_time={QUERY_TIMEOUT_S * 1000}")
                        cur.close()
            except BaseException:
                conn.close()
                raise
            return conn

        return await asyncio.to_thread(connect)

    async def http_call(port: int, method: str, path: str, body: Any, headers: dict | None) -> dict:
        def send() -> dict:
            data, hdrs = None, dict(headers or {})
            if body is not None:
                if isinstance(body, (dict, list)):
                    data = json.dumps(body).encode()
                    hdrs.setdefault("Content-Type", "application/json")
                else:
                    data = str(body).encode()
            req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method, headers=hdrs)
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                with opener.open(req, timeout=HTTP_TIMEOUT_S) as resp:
                    status, resp_headers, raw = resp.status, dict(resp.headers), resp.read()
            except urllib.error.HTTPError as e:
                status, resp_headers, raw = e.code, dict(e.headers), e.read()
            return {"status": status, "headers": resp_headers, "body": trim(mask(raw.decode(errors="replace")))}

        return await asyncio.to_thread(send)

    async def api_request(env: EnvAlias, method: str, path: str, body: Any = None, headers: dict | None = None) -> dict:
        if env.api.access == "read_only":
            async with tunnels.temporary_api(env) as port:
                return await http_call(port, method, path, body, headers)
        async with tunnels.use_api(env) as port:
            return await http_call(port, method, path, body, headers)

    # --- tools ---------------------------------------------------------------------------------

    @mcp.tool()
    async def list_envs() -> dict:
        """List configured env aliases, their resources, access mode per resource and confirm mode."""
        async with audited("list_envs", [], "") as call:
            envs = []
            for env in config.envs.values():
                resources = {kind: {"access": r.access} for kind in ("db", "api") if (r := getattr(env, kind))}
                envs.append({"alias": env.name, "confirm": env.confirm, "resources": resources})
            call["outcome"] = f"{len(envs)} envs"
            return {"envs": envs}

    # Static checks, run in the resolver (before any prompt) and again in the body (fail closed).
    # Each returns the aliases the call touches.

    def check_query(env: str, sql: str) -> list[EnvAlias]:
        alias = lookup(env)
        need(alias, "db")
        check_single_statement(sql)
        return [alias]

    def check_run_script(env: str | list[str], command: list[str]) -> list[EnvAlias]:
        aliases = [lookup(n) for n in dict.fromkeys(_names(env))]
        if not command:
            raise refuse("refused: command is empty")
        owners: dict[str, str] = {}
        for alias in aliases:
            for var in alias.inject:
                if var in owners:
                    raise refuse(
                        f"refused: inject variable {var} is set by both env '{owners[var]}' and env "
                        f"'{alias.name}'; run them separately"
                    )
                owners[var] = alias.name
        return aliases

    def check_forward_call(env: str, target: str) -> list[EnvAlias]:
        alias = lookup(env)
        check_forward(alias, target)
        return [alias]

    def check_http(env: str, method: str, path: str) -> list[EnvAlias]:
        alias = lookup(env)
        check_api_method(alias, method)
        if not path.startswith("/"):
            raise refuse(f"refused: path must start with '/' (got '{path}')")
        return [alias]

    def check_rollout(env: str) -> list[EnvAlias]:
        alias = lookup(env)
        need(alias, "api")
        return [alias]

    # Resolvers: fill each gated tool's `confirmation` argument before the body runs.

    async def ask_query(env: str, sql: str, ctx: Context) -> Any:
        return await gate.ask(ctx, lambda: check_query(env, sql), "query", sql)

    async def ask_run_script(env: str | list[str], command: list[str], ctx: Context) -> Any:
        return await gate.ask(ctx, lambda: check_run_script(env, command), "run_script", shlex.join(command))

    async def ask_forward(env: str, target: str, ctx: Context) -> Any:
        return await gate.ask(ctx, lambda: check_forward_call(env, target), "forward", f"raw local port for {target}")

    async def ask_http(env: str, method: str, path: str, ctx: Context) -> Any:
        return await gate.ask(ctx, lambda: check_http(env, method.upper(), path), "http", f"{method.upper()} {path}")

    async def ask_rollout(env: str, ctx: Context, image: str | None = None) -> Any:
        return await gate.ask(ctx, lambda: check_rollout(env), "wait_for_rollout", f"wait for rollout, image={image}")

    @mcp.tool()
    async def query(
        env: str,
        sql: str,
        confirmation: Annotated[ElicitationResult[Confirm], Resolve(ask_query)],
        max_rows: int = 500,
    ) -> dict:
        """Run ONE SQL statement on the env's database. Read-only envs run in a read-only session.
        Returns {columns, rows, row_count, truncated, affected_rows}; max_rows is capped at 5000."""
        async with audited("query", [env], sql) as call:
            aliases = check_query(env, sql)
            settle(call, confirmation, aliases)
            async with tunnels.use_db(aliases[0]) as port:
                conn = await open_db(aliases[0], port, session_read_only=True)
                try:
                    result = await asyncio.to_thread(_execute, conn, sql, max(1, min(max_rows, MAX_ROWS_CAP)))
                finally:
                    await asyncio.to_thread(conn.close)
            call["outcome"] = (
                f"{result['row_count']} rows" if result["columns"] else f"{result['affected_rows']} affected"
            )
            return result

    @mcp.tool()
    async def run_script(
        env: str | list[str],
        command: list[str],
        confirmation: Annotated[ElicitationResult[Confirm], Resolve(ask_run_script)],
        cwd: str | None = None,
        timeout_s: int = 1800,
    ) -> dict:
        """Run a local command with each alias's `inject` env vars (DB host/port/user/password/name, API URL).
        Returns {exit_code, stdout, stderr}; output is trimmed to 20 KB per stream and passwords are masked."""
        async with audited("run_script", _names(env), shlex.join(command)) as call:
            aliases = check_run_script(env, command)
            settle(call, confirmation, aliases)
            child_env = dict(os.environ)
            async with contextlib.AsyncExitStack() as held:  # the child's tunnels stay open until it exits
                for alias in aliases:
                    values: dict[str, str] = {}
                    if alias.db:
                        port = await held.enter_async_context(tunnels.use_db(alias))
                        # Opening a connection verifies read-only grants before any child process exists.
                        conn = await open_db(alias, port, session_read_only=False)
                        await asyncio.to_thread(conn.close)
                        values |= {
                            "db.host": "127.0.0.1",
                            "db.port": str(port),
                            "db.user": alias.db.user,
                            "db.password": await password(alias),
                            "db.name": alias.db.name,
                        }
                    if alias.api and alias.api.access == "read_write":
                        values["api.url"] = f"http://127.0.0.1:{await held.enter_async_context(tunnels.use_api(alias))}"
                    child_env |= {var: values[key] for var, key in alias.inject.items()}
                try:
                    done = await run.run(command, env=child_env, cwd=cwd, timeout=timeout_s)
                except TimeoutError:
                    raise TimeoutError(f"command timed out after {timeout_s}s and was killed") from None
                except FileNotFoundError:
                    raise FileNotFoundError(f"command not found: {command[0]}") from None
            call["outcome"] = f"exit {done.exit_code}"
            return {
                "exit_code": done.exit_code,
                "stdout": trim(mask(done.stdout.decode(errors="replace"))),
                "stderr": trim(mask(done.stderr.decode(errors="replace"))),
            }

    @mcp.tool()
    async def forward(
        env: str,
        target: Literal["db", "api"],
        confirmation: Annotated[ElicitationResult[Confirm], Resolve(ask_forward)],
    ) -> dict:
        """Return a raw local port for the env's db or api. Refused on read-only envs and confirm: always."""
        async with audited("forward", [env], f"forward {target}") as call:
            (alias,) = check_forward_call(env, target)
            settle(call, confirmation, [alias])
            port = await tunnels.forward(alias, target)
            call["outcome"] = f"port {port}"
            return {"host": "127.0.0.1", "port": port}

    @mcp.tool()
    async def http(
        env: str,
        method: str,
        path: str,
        confirmation: Annotated[ElicitationResult[Confirm], Resolve(ask_http)],
        body: dict | list | str | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict:
        """Call the env's API through its kubectl forward. Read-only APIs allow only GET and HEAD.
        Returns {status, headers, body} with the body trimmed to 20 KB."""
        method = method.upper()
        async with audited("http", [env], f"{method} {path}") as call:
            (alias,) = check_http(env, method, path)
            settle(call, confirmation, [alias])
            result = await api_request(alias, method, path, body, headers)
            call["outcome"] = f"HTTP {result['status']}"
            return result

    @mcp.tool()
    async def wait_for_rollout(
        env: str,
        confirmation: Annotated[ElicitationResult[Confirm], Resolve(ask_rollout)],
        image: str | None = None,
        timeout_s: int = 1200,
    ) -> dict:
        """After a deploy: wait for the Deployment behind the env's service to roll out (and, if `image` is
        given, for every ready pod to run that tag), restart the API forward and poll health_path."""
        async with audited("wait_for_rollout", [env], f"rollout image={image or '*'}") as call:
            (alias,) = check_rollout(env)
            settle(call, confirmation, [alias])
            started = time.monotonic()
            try:
                async with asyncio.timeout(timeout_s):
                    deployment, images = await _rollout(alias, image, timeout_s)
            except TimeoutError:
                raise TimeoutError(
                    f"timed out after {timeout_s}s waiting for the rollout of svc/{alias.api.service}"
                ) from None
            result = {
                "deployment": deployment,
                "image": ", ".join(images),
                "seconds": round(time.monotonic() - started, 1),
                "ready": True,
            }
            call["outcome"] = f"ready {result['image']}"
            return result

    async def _rollout(alias: EnvAlias, image: str | None, timeout_s: int) -> tuple[str, list[str]]:
        api = alias.api
        svc = await _kubectl_json(api, "get", "svc", api.service, "-o", "json")
        selector = (svc.get("spec") or {}).get("selector") or {}
        if not selector:
            raise RuntimeError(f"service {api.service} has no selector")
        items = (await _kubectl_json(api, "get", "deployments", "-o", "json")).get("items", [])
        matches = [
            d["metadata"]["name"]
            for d in items
            if selector.items() <= d["spec"]["template"]["metadata"].get("labels", {}).items()
        ]
        if len(matches) != 1:
            raise RuntimeError(
                f"expected one deployment matching svc/{api.service} selector, found {matches or 'none'}"
            )
        deployment = matches[0]
        done = await run.run(
            kubectl(api, "rollout", "status", f"deployment/{deployment}", f"--timeout={timeout_s}s"),
            timeout=timeout_s,
        )
        if done.exit_code != 0:
            raise RuntimeError(f"rollout status failed: {done.stderr.decode(errors='replace').strip()[-500:]}")
        label = ",".join(f"{k}={v}" for k, v in selector.items())
        while True:
            pods = (await _kubectl_json(api, "get", "pods", "-l", label, "-o", "json")).get("items", [])
            images = sorted({img for pod in pods if _pod_ready(pod) for img in _pod_images(pod)})
            if images and (image is None or all(image in img for img in images)):
                break
            await asyncio.sleep(POLL_S)
        if api.access == "read_write":
            await tunnels.restart_api(alias)
        if api.health_path:
            while True:
                with contextlib.suppress(Exception):
                    if (await api_request(alias, "GET", api.health_path))["status"] == 200:
                        break
                await asyncio.sleep(POLL_S)
        return deployment, images

    async def _kubectl_json(api: Any, *args: str) -> dict:
        done = await run.run(kubectl(api, *args), timeout=60)
        if done.exit_code != 0:
            raise RuntimeError(
                f"kubectl {' '.join(args)} failed: {done.stderr.decode(errors='replace').strip()[-500:]}"
            )
        return json.loads(done.stdout)

    @mcp.tool()
    async def status() -> dict:
        """Running proxies and forwards (aliases, port, pid, reconnects, last error) and the last 20 audit entries."""
        async with audited("status", [], "") as call:
            result = {"tunnels": tunnels.status(), "audit": audit.tail(20)}
            call["outcome"] = f"{len(result['tunnels'])} tunnels"
            return result

    return mcp


def _names(env: str | list[str]) -> list[str]:
    return [env] if isinstance(env, str) else list(env)


def _execute(conn: Any, sql: str, limit: int) -> dict:
    cur = conn.cursor()
    try:
        cur.execute(sql)
        if cur.description is None:
            return {
                "columns": [],
                "rows": [],
                "row_count": 0,
                "truncated": False,
                "affected_rows": max(cur.rowcount, 0),
            }
        columns = [d[0] for d in cur.description]
        fetched = cur.fetchmany(limit + 1)
    finally:
        cur.close()
    rows = [[_cell(v) for v in row] for row in fetched[:limit]]
    return {
        "columns": columns,
        "rows": rows,
        "row_count": len(rows),
        "truncated": len(fetched) > limit,
        "affected_rows": 0,
    }


def _cell(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        try:
            return raw.decode()
        except UnicodeDecodeError:
            return "0x" + raw.hex()
    return str(value)  # dates, times, decimals


def trim(text: str, limit: int = OUTPUT_LIMIT) -> str:
    """Keep head and tail of oversized output with a marker saying how much was cut."""
    raw = text.encode()
    if len(raw) <= limit:
        return text
    half = limit // 2
    cut = len(raw) - 2 * half
    return raw[:half].decode(errors="ignore") + f"\n…[{cut} bytes trimmed]…\n" + raw[-half:].decode(errors="ignore")


def _pod_ready(pod: dict) -> bool:
    conditions = (pod.get("status") or {}).get("conditions") or []
    return any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)


def _pod_images(pod: dict) -> list[str]:
    return [c.get("image", "") for c in (pod.get("status") or {}).get("containerStatuses") or []]
