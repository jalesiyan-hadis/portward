# portward

Safe per-alias access to GCP Cloud SQL MySQL and Kubernetes services for Claude Code, through a local MCP server.
Claude asks for an environment by alias. portward opens the right tunnel, then enforces the safety rules itself
(read-only grants, GET-only APIs, confirmation prompts, an audit log) instead of relying on manual steps.

## Install

```sh
claude mcp add portward -- uvx portward serve
```

Requires `gcloud`, `kubectl`, `cloud-sql-proxy` 2.x and Application Default Credentials
(`gcloud auth application-default login`). Check with `portward doctor`.

## Config

`~/.config/portward/config.yaml` (override with `PORTWARD_CONFIG`), created with `portward init` or by hand:

```yaml
envs:
  prod:
    db:
      instance: "my-project:europe-west6:main"   # Cloud SQL connection name
      engine: mysql
      name: app
      user: claude-ro
      password: "keyring:portward/prod"         # or k8s:<ctx>/<ns>/<secret>/<key>, env:<VAR>
      port: 13306                               # fixed local port, unique across the file
      access: read_only
    api:
      context: gke_my-project_europe-west6_main # always passed as --context
      namespace: app
      service: web
      port: 8080
      local_port: 18080
      health_path: /health
      access: read_only
    confirm: once                               # never | once | always
    inject:                                     # env vars for run_script
      REMOTE_DB_HOST: db.host
      REMOTE_DB_PORT: db.port
      REMOTE_DB_USERNAME: db.user
      REMOTE_DB_PASSWORD: db.password
      REMOTE_DB_NAME: db.name
  test:                                         # a test environment the agent may change
    db:
      instance: "my-test-project:europe-west6:main"
      engine: mysql
      name: app
      user: app
      password: "keyring:portward/test"
      port: 13307                               # its own port
      access: read_write
    confirm: never
```

The server reads the config once at start, so edits take effect only after the client restarts.
No MCP tool writes the config.

## Safety model

Full detail, including what portward does **not** protect against: [docs/security-model.md](docs/security-model.md).

- **Read-only DB**: every new connection runs `SHOW GRANTS`. Only `SELECT`, `USAGE` and `SHOW VIEW` pass.
  Any other privilege, `WITH GRANT OPTION`, or any granted role (such as `cloudsqlsuperuser`) is refused.
  `query` sessions also run `SET SESSION TRANSACTION READ ONLY`.
- **Read-write DB** (`db.access: read_write`, for test environments): no grants check and no read-only session.
  `query` runs any single statement, including DDL, and `run_script` children get the credentials. The default
  confirm mode is `never`. For anything shared, such as staging, `confirm: once` is recommended.
- **Read-only API**: only `GET` and `HEAD`. The forward exists only for the duration of the call.
- **Prompts**: `confirm: once` or `always` asks through MCP elicitation, which needs an interactive Claude Code terminal.
  Only an explicit accept with `confirm = true` proceeds. Decline, cancel (Esc), or a client without elicitation
  support all mean refuse. On the legacy protocol, no answer within 120 s also means refuse.
- **`forward`** (a raw port) is refused on any read-only alias and under `confirm: always`.
- **Audit**: every tool call appends a line to `~/.local/state/portward/audit.jsonl` (override with
  `PORTWARD_STATE_DIR`). Lines older than 30 days are pruned. Secrets are never logged and are masked in output.

### Creating a read-only Cloud SQL user

This applies only to `read_only` aliases; a `read_write` alias uses whatever user you give it.

```sql
-- as an admin-capable user; a gcloud-created user starts with the cloudsqlsuperuser role
REVOKE `cloudsqlsuperuser`@`%` FROM 'claude-ro'@'%';
GRANT SELECT ON app.* TO 'claude-ro'@'%';
```

Use database-level grants: `REVOKE ALL … ON *.*` fails under `partial_revokes`.

## Tools

| Tool | What it does |
|---|---|
| `list_envs()` | Aliases, the resources each has, access per resource, and confirm mode. Never secrets. |
| `query(env, sql, max_rows=500)` | One statement, 60 s timeout, at most 5000 rows. Returns `{columns, rows, row_count, truncated, affected_rows}`. |
| `run_script(env, command, cwd=None, timeout_s=1800)` | Runs a local command with each alias's `inject` variables set. `env` may be a list. Output is trimmed to 20 KB per stream and passwords are masked. |
| `forward(env, target)` | A raw `127.0.0.1` port for `db` or `api`. Refused on read-only aliases and under `confirm: always`. |
| `http(env, method, path, body=None, headers=None)` | An API call through the forward. Returns `{status, headers, body}`. |
| `wait_for_rollout(env, image=None, timeout_s=1200)` | Waits for the Deployment behind the service and, optionally, for every ready pod to run `image`. Then restarts the forward and polls `health_path`. |
| `status()` | Running proxies and forwards (port, pid, reconnects, last error) plus the last 20 audit entries. |

## `portward init`

An interactive walk-through: pick GCP projects, then per project a Cloud SQL instance, DB user and database, and/or a
GKE cluster, namespace, service and port. It offers `get-credentials` when the kube context is missing. Then enter the
alias, access modes, confirm mode, password reference, local ports and the inject map. The alias is appended to the
config. Entering an existing alias name asks before replacing it, and every other alias is left byte-for-byte unchanged.

## `portward doctor [alias]`

Prints PASS/FAIL per check, each FAIL with the command that fixes it:
- `gcloud`, `kubectl` and `cloud-sql-proxy` 2.x are on PATH.
- ADC credentials are present. It prints the ADC account, which can differ from your active gcloud account.
- Per alias:
  - the config is valid
  - a proxy handshake to the instance succeeds (reads the MySQL greeting; no credentials used)
  - the password reference resolves (the value is never printed)
  - the kube context and the service exist
  - the health path answers
  - for read-only DBs, the grants check passes

## CLI

| Command | Purpose |
|---|---|
| `portward serve` | Run the MCP server over stdio. |
| `portward init` | Interactively add an alias. Existing aliases are left untouched. |
| `portward doctor [alias]` | Pass/fail checks, each with a fix command. |
| `portward log [--alias A] [--since 1d]` | Print audit entries. |

## Development

```sh
uv sync
uv run pytest -m 'not live'
uv run ruff check . && uv run ruff format --check .
```

`live` tests hit a real **test** environment (`PORTWARD_LIVE_ALIAS`, `PORTWARD_LIVE_RO_ALIAS`). Never run them against production.
