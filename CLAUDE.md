# portward

A local MCP server that gives Claude Code per-alias access to Cloud SQL MySQL (via `cloud-sql-proxy`) and Kubernetes
services (via `kubectl port-forward --context`). The safety rules are enforced in code, not by convention.

- Usage and config: [README.md](README.md)
- How the code fits together: [docs/architecture.md](docs/architecture.md)
- What is and isn't guaranteed: [docs/security-model.md](docs/security-model.md)

## Commands

```sh
uv sync                                                    # install
uv run pytest -q -m 'not live'                             # fast suite (no network, no real processes)
uv run pytest --cov=portward -m 'not live'                 # full suite with coverage
uv run ruff check . && uv run ruff format --check .        # lint (line length 120)
```

`tests/test_live.py` (`-m live`) hits a real environment. Run it only with the user's explicit OK, and **never
against production**.

## Rules for changing this code

- **Every safety rule lives in `src/portward/policy.py`** and fails closed: on anything unexpected, refuse.
  Don't put policy logic in `server.py` or `tunnels.py`.
- **The gate has two halves; keep it that way.** `Gate.ask` runs in the tool's resolver and may run **twice**
  (modern-protocol retry), so it must stay pure: no audit, no `once` memory, no raising. `Gate.settle` runs once
  in the tool body. See "Why the gate has two halves" in `docs/architecture.md`.
- **Every tool body is wrapped in `audited()`**: exactly one audit line per call, refusals included. Errors leave
  as `ToolError` (mcp 2.x drops the text of other exceptions).
- **Static refusals before the prompt.** A gated tool's `check_*` runs in the resolver and again in the body.
- **Never return, log or print a resolved secret.** Pass outward text through `mask()`. Error messages name the
  reference (`keyring:portward/prod`), never the value.
- **Every `kubectl` command line goes through `tunnels.kubectl()`**, which adds `--context`. Every child process
  goes through the `Runner`; children never inherit stdin or stdout (stdout is the MCP channel).
- **mcp SDK is 2.x** (`mcp.server.mcpserver.MCPServer`, `Resolve`, `Elicit`). `mcp.server.fastmcp` and
  `create_connected_server_and_client_session` no longer exist; the tests use `mcp.Client(server, mode=...)`.

## Tests

- Test through the seams only: the MCP tools (via `mcp.Client`), `load_config(path)`, and
  `cli.main(argv, runner=..., connect_db=...)`. Don't test private helpers directly.
- Fake only boundaries we don't own (`tests/fakes.py`): `FakeRunner` for processes (its spawned fakes bind real
  ports), `FakeDb` for MySQL, an in-memory keyring, the elicitation callback, and `urlopen` for tokeninfo.
- Prompt scenarios run on both protocols through the `hp` fixture (`legacy` and `auto`).
- Tunnels pick OS-assigned ports, so tests never configure ports. To simulate another session or process taking
  a port, use `FakeRunner.occupy(port)` or `steal_ports`.

## Docs

When behaviour changes, update the doc that describes it **in the same commit**:

- a safety guarantee or limit → `docs/security-model.md`
- a module, data flow or seam → `docs/architecture.md`
- a tool, config field or CLI command → `README.md`

## Workflow

- Specs live in `.claude/spec/`; they are gitignored and local only. `.claude/spec-workflow.json` holds the
  commands used by the spec-implement workflow.
- Commit locally on a feature branch using Conventional Commits (`feat:`, `fix:`, `test:`, `docs:`). Don't push
  or open a PR unless the user asks.
