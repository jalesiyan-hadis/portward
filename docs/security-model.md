# portward security model

portward is a guard on **one path**: calls an agent makes through portward's MCP tools. This page says what that
path guarantees, and what it does not. It describes the code as implemented (`src/portward/`).

## What portward guarantees (for calls through its tools)

### Read-only databases are verified, not assumed
- **When the check runs.** Every connection portward opens to a `db.access: read_only` alias runs
  `SHOW GRANTS FOR CURRENT_USER()` before any statement (`policy.verify_read_only_grants`). That covers every
  `query`, and the check `run_script` makes before it spawns anything.
- **Allowed and refused.** The connection is refused, quoting the offending grant line, unless **every** line is a
  `GRANT` of `SELECT`, `USAGE` and/or `SHOW VIEW` only, without `WITH GRANT OPTION`.
- **Role grants are refused.** MySQL 8 lists role membership (``GRANT `cloudsqlsuperuser`@`%` TO …``) without
  expanding it, so a role could hide anything.
- **Unrecognised lines are refused.** Unknown grant forms and `REVOKE` lines (from `partial_revokes`) also fail.
  The parser fails closed.
- **`query` adds a read-only session** on top of that: `SET SESSION TRANSACTION READ ONLY` and
  `max_execution_time = 60000`.
- **One statement per call.** `query` refuses input with more than one statement. Quote- and comment-aware;
  an executable comment (`/*! … */`) after a `;` counts as a statement. The MySQL client is also opened without
  multi-statement support.

### Read-only APIs are GET/HEAD only, and leave no listener
- `http` refuses every method except `GET` and `HEAD` on a `read_only` API, before any prompt or tunnel.
- The `kubectl port-forward` for a read-only API exists only for the one call, on an OS-assigned port. It is then
  terminated, so `status()` never lists it.
- `run_script` never starts the forward for a read-only API. Injecting `api.url` on such an alias is a config
  error, because a script holding the URL could POST freely.

### No raw ports on gated aliases
`forward` hands out a plain local port, which would bypass every rule above. It is refused when any resource of the
alias is `read_only`, or when the alias uses `confirm: always`.

### Confirmation fails closed
- **Mechanism.** `confirm: once | always` asks through MCP elicitation in the SDK's resolver form, which works on both
  protocol generations. Only `accept` with `confirm = true` proceeds.
- **Refusals.** Each of these refuses and is audited:
  - decline
  - cancel (Esc)
  - `confirm = false`
  - a client that cannot elicit
  - any error in the confirmation path
  - on the legacy protocol, no answer within 120 s
- **Modern protocol and timeouts.** On the modern protocol the server holds no open wait. The call proceeds only if
  the client comes back with an accepted answer, so there is nothing to time out.
- **`once` memory.** `once` is remembered per alias for the life of the server process, and only after an accept.
- **Static refusals come first.** The prompt is never shown for a call that would be refused anyway:
  - unknown alias
  - multiple statements
  - forbidden method
  - `forward` refusal
  - conflicting inject variables

### Explicit Kubernetes context
Every `kubectl` command that touches a cluster carries `--context <configured context>`. This covers port-forwards,
rollout and pod lookups, and `k8s:` secret references. The current kube context is never consulted. The one
exception is the machine check in `doctor` (`kubectl version --client`), which talks to no cluster.

### Config is read once
- The server loads the config at start and never re-reads it, so an edit made mid-session (for example by an agent's
  file tools) has no effect until a human restarts the client.
- No MCP tool writes the config.

### Secrets stay out of results
- **Where passwords never appear.** Resolved passwords are never returned by `list_envs` or `status`, and never
  written to the audit log.
- **Where they are masked.** They are replaced by `****` in `run_script` output, HTTP bodies, error messages and audit
  text.
- **Errors name the reference, not the value.** A reference that fails to resolve is reported by its name
  (`keyring:portward/prod`).

### Everything is audited
- Every tool call, including refusals, appends exactly one JSON line to `audit.jsonl`: aliases, tool, detail,
  decision and outcome.
- `decision` is the gate's verdict (for example `prompt_accepted`, the record of what a human approved). An error
  after it does not overwrite it; it shows up in `outcome` as `error: …`.
- Child processes never inherit portward's stdin or stdout, and all tunnels are terminated when the server stops.
- Tunnels belong to one server (one Claude Code session) and run on OS-assigned ports. portward never sets out to
  reuse a listener another session or process opened. When something else takes the picked port before the child
  binds it, the child exits and the start is retried on a fresh port.
  - **Limit:** readiness is a TCP connect. If the other process answers before the child has failed its bind, the
    child's exit is noticed only on a later call. The window is small, because the OS hands out random free ports.
- A tunnel no tool call has used for `idle_timeout` (default 10 minutes) is terminated, so an idle session doesn't
  keep a proxy listening. Tunnels handed out by `forward` are the exception and live until the server stops.

## What portward does not protect against

- **The agent's own tools.** An agent with Bash or file access can run `kubectl`, `mysql`, `cloud-sql-proxy` or
  `keyring` itself, read `.env` files, or edit `~/.config/portward/config.yaml`.
  - portward governs only calls made through it.
  - Pair it with Claude Code permission rules: deny edits to the config directory, and deny raw `kubectl port-forward`.
  - Give the agent instructions to use portward for DB and API access.
  - A `keyring:` password stays prompt-protected against other programs only while its macOS Keychain item doesn't
    "Always Allow" the shared Python interpreter (see the README's "Keychain prompts" note).
- **Clients that auto-answer elicitation.** The confirmation gate is only as strong as the client's elicitation
  handling. An agent client may answer prompts by itself, and Claude Code `Elicitation` hooks can auto-accept.
  portward cannot tell an auto-accept from a human one.
- **Headless runs.** `claude -p`, the VS Code extension and the desktop app cancel elicitation, so every gated call is
  refused there. This is safe, but it means `confirm: once | always` aliases are unusable in those clients.
- **`read_write` aliases with `confirm: never`.** These run any single statement (including DDL) and any HTTP method
  without a prompt. The audit log is the only record.
- **What a `run_script` child does with its credentials.** For a read-only DB:
  - The child is limited by the verified grants of the user, not by a read-only session, because it opens its own
    connections.
  - Grants widened by someone after the check are not re-checked for connections the child already holds.
  - The child receives the plaintext password in its environment.
- **Masking is textual.** A password that a script prints encoded, split or transformed is not masked.
- **Reach of your Google credentials.** `cloud-sql-proxy` uses your Application Default Credentials. Any instance
  those credentials can reach, an alias can point at.
- **Tamper-proof audit.** `audit.jsonl` is a local file writable by your user, and therefore by an agent with file
  access.
