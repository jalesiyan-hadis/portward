"""Command line, run by a human: serve, init, doctor, log."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import re
import signal
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import questionary

from portward.audit import AuditLog, default_audit_path, parse_since
from portward.config import (
    ACCESS_MODES,
    CONFIRM_MODES,
    DEFAULT_INJECT,
    Config,
    ConfigError,
    EnvAlias,
    default_config_path,
    dump_alias,
    load_config,
)
from portward.policy import PolicyError, verify_read_only_grants
from portward.secrets import SecretError, resolve_secret
from portward.tunnels import AsyncioRunner, Completed, Runner, TemporaryTunnel, TunnelError, Tunnels, kubectl

HANDSHAKE_RETRY_S = 2.0
PROXY_INSTALL = "brew install cloud-sql-proxy  (or https://cloud.google.com/sql/docs/mysql/sql-proxy#install)"
TOOLS = {
    "gcloud": (["gcloud", "--version"], "https://cloud.google.com/sdk/docs/install"),
    "kubectl": (["kubectl", "version", "--client"], "gcloud components install kubectl  (or brew install kubectl)"),
    "cloud-sql-proxy": (["cloud-sql-proxy", "--version"], PROXY_INSTALL),
}


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: Runner | None = None,
    connect_db: Callable[..., Any] | None = None,
) -> int:
    parser = argparse.ArgumentParser(prog="portward", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="run the MCP server over stdio")
    sub.add_parser("init", help="interactively add an env alias to the config")
    doctor = sub.add_parser("doctor", help="check tools, credentials and each alias")
    doctor.add_argument("alias", nargs="?")
    log = sub.add_parser("log", help="print audit entries")
    log.add_argument("--alias")
    log.add_argument("--since", help="e.g. 30m, 12h, 1d, 2w")
    args = parser.parse_args(argv)

    runner = runner or AsyncioRunner()
    if connect_db is None:
        import pymysql

        connect_db = pymysql.connect
    try:
        if args.command == "serve":
            return _serve(runner, connect_db)
        if args.command == "init":
            return _init(runner)
        if args.command == "doctor":
            return asyncio.run(_doctor(args.alias, runner, connect_db))
        return _log(args.alias, args.since)
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


# --- serve ---------------------------------------------------------------------------------------


def _serve(runner: Runner, connect_db: Callable[..., Any]) -> int:
    from portward.server import build_server

    config = load_config()
    audit = AuditLog(default_audit_path())
    audit.prune(30)

    async def run() -> None:
        tunnels = Tunnels(runner)
        server = build_server(config, tunnels, connect_db, audit)
        task = asyncio.current_task()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, task.cancel)
        try:
            await server.run_stdio_async()
        except asyncio.CancelledError:
            pass
        finally:
            await tunnels.close()

    asyncio.run(run())
    return 0


# --- log -----------------------------------------------------------------------------------------


def _log(alias: str | None, since: str | None) -> int:
    window = parse_since(since) if since else None
    for e in AuditLog(default_audit_path()).read(alias=alias, since=window):
        aliases = ",".join(e.get("aliases") or []) or "-"
        tool, decision = e.get("tool"), e.get("decision")
        print(f"{e.get('ts')}  {aliases:<12} {tool:<16} {decision:<15} {e.get('outcome')}  {e.get('detail')}")
    return 0


# --- doctor --------------------------------------------------------------------------------------


@dataclass
class _Report:
    lines: list[str] = field(default_factory=list)
    failed: bool = False

    def check(self, name: str, ok: bool, detail: str = "", fix: str | None = None) -> bool:
        self.lines.append(f"[{'PASS' if ok else 'FAIL'}] {name}{': ' + detail if detail else ''}")
        if not ok:
            self.failed = True
            if fix:
                self.lines.append(f"       fix: {fix}")
        return ok


async def _doctor(alias_name: str | None, runner: Runner, connect_db: Callable[..., Any]) -> int:
    report = _Report()
    for name, (argv, fix) in TOOLS.items():
        await _check_tool(report, runner, name, argv, fix)
    account = await _check_adc(report, runner)

    path = default_config_path()
    try:
        config = load_config(path)
    except ConfigError as e:
        report.check("config", False, str(e), f"edit {path} or run `portward init`")
        return _finish(report)
    report.check("config", True, str(path))
    envs = _select_envs(report, config, alias_name)

    tunnels = Tunnels(runner)
    try:
        for env in envs:
            await _check_env(report, env, tunnels, runner, connect_db, account)
    finally:
        await tunnels.close()
    return _finish(report)


def _finish(report: _Report) -> int:
    print("\n".join(report.lines))
    return 1 if report.failed else 0


def _select_envs(report: _Report, config: Config, alias_name: str | None) -> list[EnvAlias]:
    if alias_name is None:
        return list(config.envs.values())
    if alias_name not in config.envs:
        report.check(f"env '{alias_name}'", False, f"unknown; valid envs: {', '.join(sorted(config.envs))}")
        return []
    return [config.envs[alias_name]]


async def _check_tool(report: _Report, runner: Runner, name: str, argv: list[str], fix: str) -> None:
    try:
        done = await runner.run(argv, timeout=30)
    except (FileNotFoundError, TimeoutError):
        report.check(name, False, "not found on PATH", fix)
        return
    version = (done.stdout or done.stderr).decode(errors="replace").strip().splitlines()[:1]
    if done.exit_code != 0:
        report.check(name, False, f"`{' '.join(argv)}` exited {done.exit_code}", fix)
        return
    major = re.search(r"version (\d+)\.", version[0]) if version else None
    if name == "cloud-sql-proxy" and major and major.group(1) == "1":
        report.check(name, False, f"{version[0]} found; 2.x is required", "brew upgrade cloud-sql-proxy")
        return
    report.check(name, True, version[0] if version else "")


async def _check_adc(report: _Report, runner: Runner) -> str:
    fix = "gcloud auth application-default login"
    try:
        done = await runner.run(["gcloud", "auth", "application-default", "print-access-token"], timeout=30)
    except (FileNotFoundError, TimeoutError):
        done = Completed(1, b"", b"gcloud not available")
    if done.exit_code != 0:
        report.check("ADC credentials", False, "no Application Default Credentials", fix)
        return "unknown (no ADC)"
    account = await asyncio.to_thread(_adc_account, done.stdout.decode().strip()) or "unknown"
    report.check("ADC credentials", True, f"account {account} (may differ from the active gcloud account)")
    return account


def _adc_account(token: str) -> str | None:
    data = urllib.parse.urlencode({"access_token": token}).encode()
    req = urllib.request.Request("https://oauth2.googleapis.com/tokeninfo", data=data)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.load(resp).get("email")
    except Exception:
        return None


async def _check_env(
    report: _Report,
    env: EnvAlias,
    tunnels: Tunnels,
    runner: Runner,
    connect_db: Callable[..., Any],
    account: str,
) -> None:
    label = f"env '{env.name}'"
    if env.db:
        db = env.db
        reachable = await _check_handshake(report, env, tunnels, account)
        try:
            password = await resolve_secret(db.password, runner)
            report.check(f"{label} password", True, f"{db.password} resolves")
        except SecretError as e:
            report.check(f"{label} password", False, str(e), "fix the reference or create the secret/keyring entry")
            password = None
        if db.access == "read_only" and reachable and password is not None:
            await _check_grants(report, env, tunnels, connect_db, password)
    if env.api:
        await _check_api(report, env, tunnels, runner)


async def _check_handshake(report: _Report, env: EnvAlias, tunnels: Tunnels, account: str) -> bool:
    """Retry once: a first failure is often temporary. On a final failure, show evidence and causes, assert none."""
    name = f"env '{env.name}' Cloud SQL {env.db.instance}"
    detail, stderr = await _try_handshake(env, tunnels)
    retried = detail is not None
    if retried:
        await asyncio.sleep(HANDSHAKE_RETRY_S)
        detail, stderr = await _try_handshake(env, tunnels)
    if detail is None:
        return report.check(name, True, "proxy handshake OK" + (" (passed on retry)" if retried else ""))
    causes = [
        f"the ADC account {account} lacks roles/cloudsql.client for this instance",
        "expired ADC (gcloud auth application-default login)",
        "the Cloud SQL Admin API is disabled",
        "a private-IP-only instance and this machine is off the VPC",
        "a wrong instance connection name",
        "a temporary network or start-up issue",
    ]
    evidence = (
        "\n       proxy stderr:" + "".join(f"\n         {line}" for line in stderr.splitlines()) if stderr else ""
    )
    return report.check(
        name,
        False,
        f"{detail} (failed twice){evidence}\n       possible causes:" + "".join(f"\n         - {c}" for c in causes),
        f"re-run `portward doctor {env.name}`; if it still fails, run "
        f"`cloud-sql-proxy --port 0 {env.db.instance}` by hand to read the full error",
    )


async def _try_handshake(env: EnvAlias, tunnels: Tunnels) -> tuple[str | None, str]:
    """One handshake through a fresh temporary proxy: (None, "") on success, else (what failed, proxy stderr)."""
    tunnel: TemporaryTunnel | None = None
    greeting = b""
    try:
        async with tunnels.temporary_db(env) as tunnel:
            reader, writer = await asyncio.open_connection("127.0.0.1", tunnel.port)
            try:
                greeting = await asyncio.wait_for(reader.read(64), 15)
            finally:
                writer.close()
    except (TunnelError, OSError, TimeoutError) as e:
        detail = str(e) or type(e).__name__
    else:
        if len(greeting) > 4 and greeting[4] == 10:
            return None, ""
        detail = "no MySQL greeting through the proxy"
    # Read after the proxy has exited, so its stderr is fully drained. A TunnelError already quotes it.
    stderr = "" if tunnel is None else _tail(tunnel.stderr_tail)
    return detail, stderr


def _tail(text: str, lines: int = 5, limit: int = 500) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])[-limit:]


async def _check_grants(
    report: _Report, env: EnvAlias, tunnels: Tunnels, connect_db: Callable[..., Any], password: str
) -> None:
    name = f"env '{env.name}' read-only grants"
    db = env.db
    try:
        async with tunnels.temporary_db(env) as tunnel:

            def check() -> None:
                conn = connect_db(
                    host="127.0.0.1",
                    port=tunnel.port,
                    user=db.user,
                    password=password,
                    database=db.name,
                    connect_timeout=15,
                )
                try:
                    verify_read_only_grants(conn)
                finally:
                    conn.close()

            await asyncio.to_thread(check)
        report.check(name, True, "only SELECT/USAGE/SHOW VIEW")
    except PolicyError as e:
        report.check(name, False, str(e), _grants_fix(str(e), db.user, db.name))
    except Exception as e:
        report.check(name, False, f"could not connect: {e}", "check the user, password and database name")


# Anchored on the quoted grant line, so the "WITH GRANT OPTION is not allowed" prose before it can't match.
_EXPANDED_SUPERUSER_RE = re.compile(
    r"(?:^|:\s)GRANT\s+(?P<privs>[^:]+?)\s+ON\s+\*\.\*\s+TO\s+.*WITH GRANT OPTION", re.IGNORECASE
)


def _grants_fix(refusal: str, user: str, database: str) -> str:
    """Name `cloudsqlsuperuser` when the refused line looks like it: MySQL 8 shows the user its active role expanded."""
    match = _EXPANDED_SUPERUSER_RE.search(refusal)
    privileges = {p.strip().upper() for p in match.group("privs").split(",")} if match else set()
    if not privileges - {"SELECT", "USAGE", "SHOW VIEW"}:
        return f"REVOKE the extra grants/roles from '{user}'@'%' (see README)"
    return (
        "this is most likely the `cloudsqlsuperuser` role, which gcloud grants by default (shown expanded in the "
        f"user's own SHOW GRANTS). As an admin with ROLE_ADMIN, run REVOKE `cloudsqlsuperuser`@`%` FROM '{user}'@'%'; "
        f"then GRANT SELECT ON {database}.* TO '{user}'@'%'; Don't use REVOKE ALL (fails under partial_revokes)."
    )


async def _check_api(report: _Report, env: EnvAlias, tunnels: Tunnels, runner: Runner) -> None:
    api = env.api
    label = f"env '{env.name}'"
    done = await runner.run(["kubectl", "--context", api.context, "config", "get-contexts", api.context, "-o", "name"])
    gke = re.fullmatch(r"gke_([^_]+)_([^_]+)_(.+)", api.context)
    fix = (
        f"gcloud container clusters get-credentials {gke.group(3)} --location {gke.group(2)} --project {gke.group(1)}"
        if gke
        else "add the context to your kubeconfig"
    )
    if not report.check(f"{label} kube context {api.context}", done.exit_code == 0, "", fix):
        return
    done = await runner.run(kubectl(api, "get", "svc", api.service, "-o", "name"))
    if not report.check(
        f"{label} service {api.namespace}/{api.service}",
        done.exit_code == 0,
        "",
        f"kubectl --context {api.context} -n {api.namespace} get svc",
    ):
        return
    if api.health_path:
        status = None
        try:
            async with tunnels.temporary_api(env) as port:
                status = await asyncio.to_thread(_get_status, port, api.health_path)
        except Exception as e:
            status = str(e)
        report.check(
            f"{label} health {api.health_path}",
            status == 200,
            f"answered {status}",
            f"kubectl --context {api.context} -n {api.namespace} get pods",
        )


def _get_status(port: int, path: str) -> int:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}{path}", timeout=15) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code


# --- init ----------------------------------------------------------------------------------------


class _Abort(Exception):
    pass


def _ask(question: Any) -> Any:
    answer = question.ask()
    if answer is None:
        raise _Abort
    return answer


def _init(runner: Runner) -> int:
    path = default_config_path()
    text = path.read_text() if path.exists() else ""
    existing = load_config(path) if text.strip() else None

    def sh(*argv: str) -> Completed:
        return asyncio.run(runner.run(list(argv), timeout=120))

    def sh_json(*argv: str) -> Any:
        done = sh(*argv)
        if done.exit_code != 0:
            raise _Abort(f"`{' '.join(argv)}` failed: {done.stderr.decode(errors='replace').strip()[-300:]}")
        return json.loads(done.stdout or b"null")

    written: list[str] = []
    try:
        projects = [p["projectId"] for p in sh_json("gcloud", "projects", "list", "--format=json") or []]
        chosen = _ask(
            questionary.checkbox(
                "Select GCP projects (type to filter, Space to select, Enter to confirm)",
                choices=projects,
                use_search_filter=True,
                use_jk_keys=False,
            )
        )
        if not chosen:
            print("no project selected (press Space to select, Enter to confirm); config unchanged", file=sys.stderr)
            return 1
        for project in chosen:
            text, alias = _init_project(project, path, text, existing, sh, sh_json)
            if alias:
                written.append(alias)
            existing = load_config(path) if text.strip() else None
    except _Abort as e:
        if e.args:
            print(e.args[0], file=sys.stderr)
        if written:
            print(f"aborted; {len(written)} alias(es) already written to {path} are kept: {', '.join(written)}")
            _print_closing_note(path)
        elif not e.args:
            print("aborted; config unchanged")
        return 1 if e.args else 0
    if written:
        _print_closing_note(path)
    return 0


def _print_closing_note(path: Path) -> None:
    print(
        f"\nconfig: {path}\n"
        "You can edit it by hand (aliases, inject names, ports, confirm mode).\n"
        "Then run `portward doctor [alias]` to validate it, and restart Claude Code:\n"
        "the config is read once at start."
    )


def _init_project(
    project: str, path: Path, text: str, existing: Config | None, sh: Any, sh_json: Any
) -> tuple[str, str | None]:
    """Walk one project; returns the config text and the alias written (None if nothing was written)."""
    db = _pick_db(project, sh_json)
    api = _pick_api(project, sh, sh_json)
    if not db and not api:
        print(f"{project}: nothing selected, skipped")
        return text, None
    alias = _ask(questionary.text("Alias name", default=project))
    replace_question = f"Alias '{alias}' already exists. Replace it?"
    if existing and alias in existing.envs and not _ask(questionary.confirm(replace_question, default=False)):
        print(f"kept existing alias '{alias}'")
        return text, None
    used = _used_ports(existing, exclude=alias)
    for kind, resource in (("db", db), ("api", api)):
        if resource:
            access = questionary.select(f"{kind}.access", choices=list(ACCESS_MODES), default="read_only")
            resource["access"] = _ask(access)
    default_confirm = "once" if any(r and r["access"] == "read_only" for r in (db, api)) else "never"
    body: dict[str, Any] = {}
    if db:
        db["password"] = _ask(
            questionary.text(
                "Password reference (k8s:ctx/ns/secret/key | keyring:svc/name | env:VAR)",
                default=f"keyring:portward/{alias}",
            )
        )
        db["port"] = int(_ask(questionary.text("Local DB port", default=str(_suggest_port(13306, used)))))
        used.add(db["port"])
        body["db"] = db
    if api:
        api["local_port"] = int(_ask(questionary.text("Local API port", default=str(_suggest_port(18080, used)))))
        health = _ask(questionary.text("Health path (blank for none)", default="")).strip()
        if health:
            api["health_path"] = health
        body["api"] = api
    body["confirm"] = _ask(questionary.select("confirm mode", choices=list(CONFIRM_MODES), default=default_confirm))
    inject = {
        var: key
        for var, key in DEFAULT_INJECT.items()
        if (key.startswith("db.") and db) or (key == "api.url" and api and api["access"] == "read_write")
    }
    if inject:
        if _ask(questionary.confirm(f"Inject {', '.join(inject)} into run_script?", default=True)):
            body["inject"] = inject
        else:
            _print_inject_hint(alias, path)
    new_text = _write_alias(text, alias, body)
    candidate = path.with_suffix(".yaml.new")
    candidate.parent.mkdir(parents=True, exist_ok=True)
    candidate.write_text(new_text)
    try:
        load_config(candidate)
    except ConfigError:
        candidate.unlink()
        raise
    candidate.replace(path)
    print(f"wrote alias '{alias}' to {path}")
    return new_text, alias


def _print_inject_hint(alias: str, path: Path) -> None:
    example = "\n".join(
        f"      PROD_DB_{var}: db.{var.lower()}" for var in ("HOST", "PORT", "USER", "PASSWORD", "NAME")
    )
    print(
        f"no inject variables set for '{alias}'. To add them (any names), edit {path} and add under '{alias}':\n"
        f"    inject:\n{example}\n"
        "valid values: db.host, db.port, db.user, db.password, db.name, api.url"
    )


def _pick_db(project: str, sh_json: Any) -> dict | None:
    instances = sh_json("gcloud", "sql", "instances", "list", "--project", project, "--format=json") or []
    if not instances:
        return None
    names = [i["connectionName"] for i in instances]
    instance = _ask(questionary.select(f"Cloud SQL instance in {project}", choices=[*names, "none"], default=names[0]))
    if instance == "none":
        return None
    users = sh_json(
        "gcloud", "sql", "users", "list", "--instance", instance.split(":")[2], "--project", project, "--format=json"
    )
    user_names = [u["name"] for u in users or []]
    user = _ask(questionary.select("DB user", choices=user_names, default=user_names[0] if user_names else None))
    name = _ask(questionary.text("Default database name"))
    return {"instance": instance, "engine": "mysql", "name": name, "user": user}


def _pick_api(project: str, sh: Any, sh_json: Any) -> dict | None:
    clusters = sh_json("gcloud", "container", "clusters", "list", "--project", project, "--format=json") or []
    if not clusters:
        return None
    labels = {f"{c['name']} ({c['location']})": c for c in clusters}
    choice = _ask(questionary.select(f"GKE cluster in {project}", choices=[*labels, "none"], default="none"))
    if choice == "none":
        return None
    cluster = labels[choice]
    context = f"gke_{project}_{cluster['location']}_{cluster['name']}"
    if sh("kubectl", "--context", context, "config", "get-contexts", context, "-o", "name").exit_code != 0:
        if not _ask(questionary.confirm(f"Kube context {context} not found. Run get-credentials?", default=True)):
            return None
        sh_json(
            "gcloud",
            "container",
            "clusters",
            "get-credentials",
            cluster["name"],
            "--location",
            cluster["location"],
            "--project",
            project,
            "--format=json",
        )
    namespaces = [
        n["metadata"]["name"]
        for n in sh_json("kubectl", "--context", context, "get", "namespaces", "-o", "json")["items"]
    ]
    namespace = _ask(
        questionary.select("Namespace", choices=namespaces, default="default" if "default" in namespaces else None)
    )
    services = {
        s["metadata"]["name"]: s
        for s in sh_json("kubectl", "--context", context, "-n", namespace, "get", "svc", "-o", "json")["items"]
    }
    service = _ask(questionary.select("Service", choices=list(services)))
    ports = [str(p["port"]) for p in services[service]["spec"].get("ports", [])]
    port = _ask(questionary.select("Service port", choices=ports, default=ports[0] if ports else None))
    return {"context": context, "namespace": namespace, "service": service, "port": int(port)}


def _used_ports(config: Config | None, exclude: str) -> set[int]:
    used: set[int] = set()
    for env in config.envs.values() if config else []:
        if env.name == exclude:
            continue
        if env.db:
            used.add(env.db.port)
        if env.api:
            used.add(env.api.local_port)
    return used


def _suggest_port(start: int, used: set[int]) -> int:
    port = start
    while True:
        if port not in used:
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) != 0:
                    return port
        port += 1


def _write_alias(text: str, alias: str, body: dict) -> str:
    """Append the alias block, or replace only that alias's own lines; every other byte is kept."""
    if not text.strip():
        return "envs:\n" + dump_alias(alias, body, indent=2)
    lines = text.splitlines(keepends=True)
    indent = _alias_indent(lines)
    block = dump_alias(alias, body, indent=len(indent))
    header = re.compile(rf"^{indent}['\"]?{re.escape(alias)}['\"]?\s*:\s*(#.*)?$")
    start = next((i for i, line in enumerate(lines) if header.match(line.rstrip("\n"))), None)
    if start is None:
        return text + ("" if text.endswith("\n") else "\n") + block
    end = start + 1
    while end < len(lines):
        line = lines[end]
        if line.strip() and len(line) - len(line.lstrip()) <= len(indent):
            break
        end += 1
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1  # keep blank separator lines that precede the next alias
    return "".join(lines[:start]) + block + "".join(lines[end:])


def _alias_indent(lines: list[str]) -> str:
    after_envs = False
    for line in lines:
        stripped = line.strip()
        if re.match(r"^envs\s*:", line):
            after_envs = True
            continue
        if after_envs and stripped and not stripped.startswith("#"):
            return line[: len(line) - len(line.lstrip())]
    return "  "
