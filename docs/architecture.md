# portward architecture

How the code is put together. For **what** portward promises (and what it does not), see
[security-model.md](security-model.md). For usage, see the [README](../README.md).

## Module map

```mermaid
flowchart TD
    cli["cli.py<br/>serve · init · doctor · log"] --> server
    cli --> tunnels
    server["server.py<br/>build_server: the 7 MCP tools"] --> policy
    server --> tunnels
    server --> secrets
    server --> audit
    policy["policy.py<br/>Gate · grants · statements · method/forward rules"] --> config
    tunnels["tunnels.py<br/>Runner (process boundary) · Tunnels"] --> config
    secrets["secrets.py<br/>env: · keyring: · k8s:"] --> tunnels
    audit["audit.py<br/>audit.jsonl"]
    config["config.py<br/>load_config · frozen dataclasses"]
```

Dependencies point one way: `cli → server → {policy, tunnels, secrets, audit} → config`. Only `config.py` has no
portward imports.

| Module | Owns | Key entry points |
|---|---|---|
| `config.py` | The config file: parsing, validation, the data model (`Config`, `EnvAlias`, `DbResource`, `ApiResource`, all frozen) | `load_config(path=None)`, `dump_alias()` |
| `policy.py` | **Every safety rule.** Fails closed. | `Gate.ask` / `Gate.settle`, `verify_read_only_grants`, `check_single_statement`, `check_api_method`, `check_forward` |
| `tunnels.py` | Child processes and tunnels | `Runner` protocol, `AsyncioRunner`, `Tunnels.ensure_db/ensure_api/restart_api/temporary_db/temporary_api/status/close` |
| `secrets.py` | Resolving password references | `resolve_secret(ref, run)` |
| `audit.py` | The append-only JSONL log | `AuditLog.record/read/tail/prune` |
| `server.py` | Wiring: the MCP tools, the audit wrapper, masking, DB/HTTP calls | `build_server(config, tunnels, connect_db, audit)` |
| `cli.py` | The `portward` command | `main(argv, *, runner, connect_db)` |

`build_server` takes its collaborators as arguments (`Tunnels` wrapping a `Runner`, a `connect_db` callable, an
`AuditLog`). Production passes `AsyncioRunner` and `pymysql.connect`; the tests pass fakes.

## Life of a tool call

Every alias-bound tool (`query`, `run_script`, `forward`, `http`, `wait_for_rollout`) follows the same shape.
`list_envs` and `status` skip the gate.

```mermaid
sequenceDiagram
    participant C as MCP client (Claude Code)
    participant R as resolver ask_<tool>
    participant G as Gate
    participant B as tool body
    participant T as Tunnels / DB
    C->>R: call tool(args)
    R->>R: check_<tool>: unknown alias? 2 statements? POST on read-only?
    R->>G: ask(ctx, precheck, tool, detail)
    G-->>R: NoPrompt | Refusal | Elicit(Confirm)
    R-->>C: Elicit → client shows prompt, retries call with the answer
    C->>B: (retry) body runs once
    B->>B: enter audited()  — exactly one audit line, whatever happens
    B->>B: check_<tool> again, then gate.settle(confirmation) → raises on refuse/decline/cancel
    B->>T: ensure_db / ensure_api / temporary_api, connect, SHOW GRANTS, run
    B-->>C: result (masked, trimmed) or ToolError
```

### Why the gate has two halves

The gate uses the MCP SDK 2.x **resolver** form of elicitation
(`confirmation: Annotated[ElicitationResult[Confirm], Resolve(ask_x)]`). This constrains the design:

- **The resolver can run twice.** On the modern protocol the client retries the whole call with the answer, so the
  resolver runs on each attempt. `Gate.ask` must therefore be **pure**: no audit line, no `once` memory, no raising.
  It returns a value describing the outcome: `NoPrompt`, `Refusal`, or `Elicit`.
- **The body runs once.** `Gate.settle` runs there, inside `audited()`. It turns the outcome into a `Decision` or
  raises a `PolicyError`, and only it records the `once` memory.
- **Legacy protocol.** `ctx.session.can_send_request` is true only on legacy. There `ask` itself awaits
  `ctx.elicit(...)` under `asyncio.wait_for(timeout)`, which is why the 120 s timeout exists only on legacy.
- **Static checks run first.** They run in the resolver (so no prompt is shown for a call that would be refused),
  and again in the body (so the refusal is audited and raised as a readable `ToolError`).
- **Errors are `ToolError`.** In SDK 2.x a generic exception loses its message, so `audited()` converts every
  exception to `ToolError` after masking secrets.

### `audited()`

A context manager in `build_server`. It guarantees **one audit line per call**, refusals included. It records the
decision (`allowed`, `prompt_accepted`, `prompt_declined`, `refused_policy`, `refused_error`) and the outcome, and
masks every resolved password in the detail, outcome and error text.

- **`decision` is the gate's verdict; `outcome` is what happened.** Each tool body stores the `settle` result and
  marks the call as settled (`call["settled"]`). An error after that keeps the decision and shows up in `outcome` as
  `error: …`. So an accepted prompt followed by a MySQL error records `prompt_accepted` + `error: …`, and a
  `confirm: never` call that fails records `allowed` + `error: …`.
- **Errors before settling** (in a static check or the confirmation path) record `refused_error`.
- **Refusals** (`PolicyError`) keep their own decision and are stored as their message, which always starts with
  exactly one `refused: `.

## Database path

1. `tunnels.use_db(alias)` holds one `cloud-sql-proxy` **per Cloud SQL instance** for the duration of the tool call,
   starting it lazily on first use on an OS-assigned port (see [Tunnel ports and idle timeout](#tunnel-ports-and-idle-timeout)).
   Aliases on the same instance share it. A dead proxy is restarted on the next call.
2. `password(alias)` resolves the reference once and caches it for the server's lifetime; the cached values feed
   `mask()`.
3. `open_db` connects with `connect_db(...)` (pymysql, no multi-statements). On a `read_only` alias it runs
   `verify_read_only_grants` **before anything else**, then (for `query`) `SET SESSION TRANSACTION READ ONLY` and
   `max_execution_time`.
4. `query` opens a new connection per call, fetches at most `max_rows + 1` rows to detect truncation, and closes.
   `run_script` opens and closes one connection only to verify grants, then hands the credentials and the proxy's
   current port to the child through the `inject` map. It holds its tunnels until the child exits.

## API path

- **`read_write` API:** a **supervised** `kubectl port-forward --context …` per alias on an OS-assigned port, held
  through `use_api(alias)`. `_supervise` restarts it with backoff (0.5 s, doubling to 30 s, reset after 60 s stable)
  and counts reconnects for `status()`.
- **`read_only` API:** `temporary_api(alias)` opens a forward on an OS-assigned port for the one call and terminates
  it afterwards. No listener is left behind, and the agent never learns a usable port.
- `wait_for_rollout` finds the one Deployment matching the service selector, runs `kubectl rollout status`, and
  polls the ready pods until they all run `image`. It then restarts the forward (read_write APIs only; read-only
  ones get a temporary forward per request) and polls `health_path` until it returns 200. The whole call runs under
  `asyncio.timeout(timeout_s)`.

## Process boundary

`tunnels.Runner` is the only place portward starts processes:

- `spawn(argv)` for long-lived tunnels.
- `run(argv, env, cwd, timeout)` for one-shot commands: kubectl queries and `run_script`.

`AsyncioRunner` never lets a child inherit stdin or stdout, because stdout is the MCP channel. It starts each child
in its own session and kills the process group on timeout or cancellation.

`_start` waits until the port accepts connections, or the process exits (reporting its stderr).

## Tunnel ports and idle timeout

Every Claude Code session runs its own `portward serve`, so tunnels belong to one server and never to a shared
fixed port. That lets several sessions use the same alias at once.

- **Ports.** `_start` takes a port from `free_port()` (bind to port 0, then release it). Picking and binding are two
  steps, so another process can take the port in between. When the child exits while something else now listens
  on its port, `_start` retries on a fresh port, up to `START_ATTEMPTS` (3). Any other failure is final.
- **Restarts keep the port when they can.** A dead proxy (restarted on the next call), a crashed forward (restarted
  by `_supervise`) and `restart_api` (after a rollout) all try the old port first, and fall back to a fresh one only
  when it is taken. `last_error` then says `restarted on port <new> because port <old> was taken`.
- **Leases.** `use_db` / `use_api` are context managers. Each holds the tunnel (`users` + 1) under the lock that
  also starts it, so a tunnel can't be reaped between being started and being used. `query` and `http` hold it for
  one call, `run_script` until its child exits.
- **Idle timeout.** When `users` drops to 0, `_release` starts a reaper task that sleeps `idle_timeout_s` (the
  config's `idle_timeout`, default 10 minutes, `0` = off). A new lease cancels it. If it wakes with the tunnel
  still unused and still registered, it removes and stops the tunnel; the next call starts a new one.
- **`forward`.** `tunnels.forward` marks the tunnel `forwarded`. Such a tunnel is never reaped, because portward
  can't see whether the caller still uses the port. It lives until the server stops.
- `status()` shows each tunnel's current `port`, `in_use` (the lease count) and `forwarded`.

Every kubectl command line is built by `tunnels.kubectl(api, …)`, which always adds `--context`.

## CLI

- `serve`: loads the config **once**, prunes the audit log to 30 days, runs `build_server(...).run_stdio_async()`,
  and closes all tunnels when stdio ends or on SIGINT/SIGTERM.
- `doctor`: independent PASS/FAIL checks. It uses `temporary_db` / `temporary_api`, so it works while `serve` is
  running. `temporary_db` yields a `TemporaryTunnel` (`port` and the proxy's `stderr_tail`), so the handshake check
  can quote the proxy's own error. A failed handshake is retried once with a fresh proxy.
- `init`: a questionary walk-through. `_write_alias` appends the new alias or replaces only that alias's block. The
  candidate file is validated with `load_config` before it replaces the real one.
- `log`: reads `audit.jsonl`.

## Testing approach

The tests cross the same seams production does:

- **The 7 MCP tools,** through an in-memory `mcp.Client(build_server(...))`. Prompt scenarios run on both protocols
  (`legacy` and `auto`).
- **`load_config(path)`.**
- **`cli.main(argv, runner=…, connect_db=…)`.**

Only the boundaries portward doesn't own are faked (`tests/fakes.py`, `tests/conftest.py`):

| Boundary | Fake |
|---|---|
| Processes | `FakeRunner`: records argv/env, replays scripted results. Spawned fakes **bind real ports**: the proxy fake sends a MySQL greeting; the port-forward fake is a tiny HTTP server. |
| MySQL | `FakeDb`: scripted `SHOW GRANTS` and result sets; records every statement. |
| Keyring | An in-memory backend. |
| Prompts | The client's `elicitation_callback` (accept, decline, cancel, delay, unsupported); scripted questionary answers for `init`. |
| Network | `urlopen` patched for the tokeninfo call in `doctor` tests. |

`tests/test_live.py` (marker `live`) runs against a real **test** environment and is excluded by default.

## Where to change things

| Change | Place |
|---|---|
| A new safety rule | `policy.py`, called from the tool's `check_*` (static) or after `settle` (needs a connection) |
| A new tool | `server.py`: a `check_*`, an `ask_*` resolver if gated, and a body wrapped in `audited()` |
| A new config field | `config.py` (dataclass + validation), then `README.md` and, if user-facing, `cli._init_project` |
| A new secret scheme | `secrets.resolve_secret` and the scheme check in `config.py` |
| A new external command | Through `Runner`; kubectl only through `tunnels.kubectl()` |
