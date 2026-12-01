"""MCP tool behaviour, exercised through an in-memory client session against build_server()."""

from __future__ import annotations

import asyncio
import base64
import json
import time

import pytest
from conftest import Harness, api, db
from fakes import RunCall

from portward.tunnels import Completed

RO_GRANTS = ["GRANT USAGE ON *.* TO `ro`@`%`", "GRANT SELECT ON `app`.* TO `ro`@`%`"]
SUPERUSER_GRANT = "GRANT `cloudsqlsuperuser`@`%` TO `ro`@`%`"
DEFAULT_INJECT = {
    "REMOTE_DB_HOST": "db.host",
    "REMOTE_DB_PORT": "db.port",
    "REMOTE_DB_USERNAME": "db.user",
    "REMOTE_DB_PASSWORD": "db.password",
    "REMOTE_DB_NAME": "db.name",
}


def script_rollout(h: Harness, *, pod_images: list[str], rollout=None) -> list[RunCall]:
    """Script svc/deployment/pods lookups; returns the list that collects pod polls."""
    h.runner.script(["get", "svc", "web"], (0, json.dumps({"spec": {"selector": {"app": "web"}}})))
    deployment = {
        "metadata": {"name": "web"},
        "spec": {"selector": {"matchLabels": {"app": "web"}}, "template": {"metadata": {"labels": {"app": "web"}}}},
    }
    h.runner.script(["get", "deployments"], (0, json.dumps({"items": [deployment]})))
    h.runner.script(["rollout", "status"], rollout or (0, 'deployment "web" successfully rolled out'))
    polls: list[RunCall] = []

    async def pods(call: RunCall) -> Completed:
        image = pod_images[min(len(polls), len(pod_images) - 1)]
        polls.append(call)
        pod = {
            "metadata": {"name": "web-1"},
            "status": {
                "conditions": [{"type": "Ready", "status": "True"}],
                "containerStatuses": [{"name": "web", "ready": True, "image": image}],
            },
        }
        return Completed(0, json.dumps({"items": [pod]}).encode(), b"")

    h.runner.script(["get", "pods"], pods)
    return polls


# --- happy path ------------------------------------------------------------------------------


def proxy_port(h: Harness, instance: str = "p:r:i") -> str:
    """The local port of the last proxy spawned for `instance`."""
    return [p for p in h.runner.proxies() if p.argv[-1] == instance][-1].argv[2]


async def test_query_read_write_never_starts_proxy_without_prompt(h: Harness) -> None:
    h.write_config({"test": {"db": db(), "confirm": "never"}})
    async with h.client() as c:
        out = await c.ok("query", env="test", sql="SELECT 1 AS x")
    ((binary, flag, port, instance),) = [proc.argv for proc in h.runner.proxies()]
    assert (binary, flag, instance) == ("cloud-sql-proxy", "--port", "p:r:i")
    assert 0 < int(port) < 65536
    assert h.runner.thieves == []
    assert h.prompter.count == 0
    assert out["columns"] == ["x"]
    assert out["rows"] == [[1]]
    assert out["row_count"] == 1
    assert out["truncated"] is False


async def test_proxy_is_reused_across_queries(h: Harness) -> None:
    h.write_config({"test": {"db": db(), "confirm": "never"}})
    async with h.client() as c:
        await c.ok("query", env="test", sql="SELECT 1 AS x")
        await c.ok("query", env="test", sql="SELECT 1 AS x")
    assert len(h.runner.proxies()) == 1


async def test_aliases_on_one_instance_share_proxy(h: Harness) -> None:
    h.write_config({"a": {"db": db(), "confirm": "never"}, "b": {"db": db(), "confirm": "never"}})
    async with h.client() as c:
        await c.ok("query", env="a", sql="SELECT 1 AS x")
        await c.ok("query", env="b", sql="SELECT 1 AS x")
        status = await c.ok("status")
    assert len(h.runner.proxies()) == 1
    assert len([t for t in status["tunnels"] if t["kind"] == "db"]) == 1


async def test_http_forward_pins_context_and_passes_status(h: Harness) -> None:
    h.write_config({"test": {"api": api(), "confirm": "never"}})
    h.runner.routes[("POST", "/run")] = (201, {"ok": True})
    async with h.client() as c:
        out = await c.ok("http", env="test", method="POST", path="/run", body={"a": 1})
    (fwd,) = h.runner.forwards()
    assert "--context" in fwd.argv and fwd.argv[fwd.argv.index("--context") + 1] == "ctx-test"
    assert "svc/web" in fwd.argv
    assert out["status"] == 201


async def test_read_only_once_prompts_once_and_sets_read_only_session(hp: Harness) -> None:
    hp.db.grants = RO_GRANTS
    hp.write_config({"prod": {"db": db(access="read_only"), "confirm": "once"}})
    async with hp.client() as c:
        first = await c.ok("query", env="prod", sql="SELECT 1 AS x")
        second = await c.ok("query", env="prod", sql="SELECT 1 AS x")
    assert hp.prompter.count == 1
    assert first["rows"] == [[1]] and second["rows"] == [[1]]
    assert "SET SESSION TRANSACTION READ ONLY" in hp.db.statements


async def test_run_script_injects_both_aliases_and_masks_passwords(hp: Harness, monkeypatch) -> None:
    monkeypatch.setenv("PW_PROD", "pw-prod")
    hp.db.grants = RO_GRANTS
    hp.write_config(
        {
            "test": {"db": db(instance="p:r:test"), "confirm": "never", "inject": DEFAULT_INJECT},
            "prod": {
                "db": db(instance="p:r:prod", access="read_only", password="env:PW_PROD"),
                "confirm": "once",
                "inject": {k.replace("REMOTE_", "PROD_"): v for k, v in DEFAULT_INJECT.items()},
            },
        }
    )

    async def echo_env(call: RunCall) -> Completed:
        return Completed(0, "\n".join(f"{k}={v}" for k, v in sorted(call.env.items())).encode(), b"")

    hp.runner.script(["env"], echo_env)
    async with hp.client() as c:
        out = await c.ok("run_script", env=["test", "prod"], command=["env"])
    (child,) = [r for r in hp.runner.runs if r.argv == ["env"]]
    assert child.env["REMOTE_DB_HOST"] == "127.0.0.1"
    assert child.env["REMOTE_DB_PORT"] == proxy_port(hp, "p:r:test")
    assert child.env["REMOTE_DB_PASSWORD"] == "pw-test"
    assert child.env["PROD_DB_PORT"] == proxy_port(hp, "p:r:prod")
    assert child.env["REMOTE_DB_PORT"] != child.env["PROD_DB_PORT"]
    assert child.env["PROD_DB_PASSWORD"] == "pw-prod"
    assert "REMOTE_DB_PASSWORD=****" in out["stdout"]
    assert "PROD_DB_PASSWORD=****" in out["stdout"]
    assert "pw-test" not in out["stdout"] and "pw-prod" not in out["stdout"]


async def test_wait_for_rollout_ready_with_image_and_restarted_forward(h: Harness) -> None:
    h.write_config({"test": {"api": api(health_path="/health"), "confirm": "never"}})
    h.runner.routes[("GET", "/health")] = (200, "ok")
    script_rollout(h, pod_images=["gcr.io/x/web:build-42"])
    async with h.client() as c:
        await c.ok("http", env="test", method="GET", path="/health")
        out = await c.ok("wait_for_rollout", env="test", image="build-42", timeout_s=30)
    assert out["ready"] is True
    assert out["deployment"] == "web"
    assert "build-42" in out["image"]
    forwards = h.runner.forwards()
    assert len(forwards) == 2
    assert not forwards[0].running
    assert forwards[1].argv[-1] == forwards[0].argv[-1]  # restarted on the same local port
    rollout_at = next(i for i, a in enumerate(h.runner.commands) if "rollout" in a)
    last_forward_at = max(i for i, a in enumerate(h.runner.commands) if "port-forward" in a)
    assert last_forward_at > rollout_at


async def test_each_tool_call_writes_one_audit_line_without_secrets(h: Harness) -> None:
    h.write_config({"test": {"db": db(), "confirm": "never"}})
    async with h.client() as c:
        await c.ok("query", env="test", sql="SELECT 1 AS x")
        status = await c.ok("status")
    entries = [e for e in status["audit"] if e["tool"] == "query"]
    assert len(entries) == 1
    (entry,) = entries
    assert entry["aliases"] == ["test"]
    assert entry["detail"] == "SELECT 1 AS x"
    assert entry["decision"] == "allowed"
    assert entry["outcome"] == "1 rows"
    assert "pw-test" not in json.dumps(status["audit"])


# --- edge cases ------------------------------------------------------------------------------


async def test_read_only_refuses_role_grant(h: Harness) -> None:
    h.db.grants = ["GRANT USAGE ON *.* TO `ro`@`%`", SUPERUSER_GRANT]
    h.write_config({"prod": {"db": db(access="read_only"), "confirm": "never"}})
    async with h.client() as c:
        res = await c.call("query", env="prod", sql="SELECT 1 AS x")
    assert res.is_error
    assert SUPERUSER_GRANT in res.text
    assert not [s for s in h.db.statements if s.strip().upper().startswith("SELECT")]


async def test_read_only_refuses_insert_privilege(h: Harness) -> None:
    h.db.grants = ["GRANT USAGE ON *.* TO `ro`@`%`", "GRANT SELECT, INSERT ON `app`.* TO `ro`@`%`"]
    h.write_config({"prod": {"db": db(access="read_only"), "confirm": "never"}})
    async with h.client() as c:
        res = await c.call("query", env="prod", sql="SELECT 1 AS x")
    assert res.is_error
    assert "INSERT" in res.text


async def test_read_only_refuses_grant_option(h: Harness) -> None:
    h.db.grants = ["GRANT SELECT ON `app`.* TO `ro`@`%` WITH GRANT OPTION"]
    h.write_config({"prod": {"db": db(access="read_only"), "confirm": "never"}})
    async with h.client() as c:
        res = await c.call("query", env="prod", sql="SELECT 1 AS x")
    assert res.is_error
    assert "WITH GRANT OPTION" in res.text


async def test_confirm_always_prompts_every_call(hp: Harness) -> None:
    hp.write_config({"test": {"db": db(), "confirm": "always"}})
    async with hp.client() as c:
        for _ in range(3):
            await c.ok("query", env="test", sql="SELECT 1 AS x")
    assert hp.prompter.count == 3


async def test_read_only_api_refuses_post_without_forward_or_prompt(h: Harness) -> None:
    h.write_config({"prod": {"api": api(access="read_only"), "confirm": "once"}})
    async with h.client() as c:
        res = await c.call("http", env="prod", method="POST", path="/x")
    assert res.is_error
    assert h.prompter.count == 0
    assert h.runner.forwards() == []


async def test_read_only_api_allows_get_and_head(h: Harness) -> None:
    h.write_config({"prod": {"api": api(access="read_only"), "confirm": "once"}})
    h.runner.routes[("GET", "/health")] = (200, "ok")
    async with h.client() as c:
        get = await c.ok("http", env="prod", method="GET", path="/health")
        head = await c.ok("http", env="prod", method="HEAD", path="/health")
    assert get["status"] == 200
    assert head["status"] == 200


async def test_forward_refused_when_resource_read_only(h: Harness) -> None:
    h.write_config({"prod": {"db": db(access="read_only"), "confirm": "never"}})
    async with h.client() as c:
        res = await c.call("forward", env="prod", target="db")
    assert res.is_error
    assert "raw port bypasses" in res.text
    assert h.runner.proxies() == []


async def test_forward_refused_under_confirm_always(h: Harness) -> None:
    h.write_config({"test": {"db": db(), "confirm": "always"}})
    async with h.client() as c:
        res = await c.call("forward", env="test", target="db")
    assert res.is_error
    assert "raw port bypasses" in res.text
    assert h.prompter.count == 0


async def test_forward_prompts_once_and_returns_port(hp: Harness) -> None:
    hp.write_config({"test": {"db": db(), "confirm": "once"}})
    async with hp.client() as c:
        first = await c.ok("forward", env="test", target="db")
        second = await c.ok("forward", env="test", target="db")
    assert hp.prompter.count == 1
    assert first == {"host": "127.0.0.1", "port": int(proxy_port(hp))}
    assert second == first


async def test_run_script_refuses_duplicate_inject_variable(h: Harness) -> None:
    h.write_config(
        {
            "a": {"db": db(instance="p:r:a"), "confirm": "never", "inject": {"REMOTE_DB_HOST": "db.host"}},
            "b": {"db": db(instance="p:r:b"), "confirm": "never", "inject": {"REMOTE_DB_HOST": "db.host"}},
        }
    )
    async with h.client() as c:
        res = await c.call("run_script", env=["a", "b"], command=["env"])
    assert res.is_error
    assert "REMOTE_DB_HOST" in res.text
    assert h.runner.commands == []


async def test_query_refuses_multiple_statements(h: Harness) -> None:
    h.write_config({"test": {"db": db(), "confirm": "never"}})
    async with h.client() as c:
        res = await c.call("query", env="test", sql="SELECT 1; DELETE FROM t")
    assert res.is_error
    assert "multiple statements" in res.text
    assert "DELETE FROM t" not in h.db.statements


async def test_semicolon_inside_string_literal_is_one_statement(h: Harness) -> None:
    h.write_config({"test": {"db": db(), "confirm": "never"}})
    async with h.client() as c:
        out = await c.ok("query", env="test", sql="SELECT 'a;b' AS s")
    assert out["rows"] == [[1]]


async def test_query_truncates_to_default_500(h: Harness) -> None:
    h.db.rows = [(i,) for i in range(600)]
    h.write_config({"test": {"db": db(), "confirm": "never"}})
    async with h.client() as c:
        out = await c.ok("query", env="test", sql="SELECT x FROM t")
    assert len(out["rows"]) == 500
    assert out["row_count"] == 500
    assert out["truncated"] is True


async def test_query_caps_max_rows_at_5000(h: Harness) -> None:
    h.db.rows = [(i,) for i in range(6000)]
    h.write_config({"test": {"db": db(), "confirm": "never"}})
    async with h.client() as c:
        out = await c.ok("query", env="test", sql="SELECT x FROM t", max_rows=10000)
    assert len(out["rows"]) == 5000
    assert out["truncated"] is True


async def test_api_forward_restarts_after_crash(h: Harness) -> None:
    h.write_config({"test": {"api": api(), "confirm": "never"}})
    h.runner.routes[("GET", "/health")] = (200, "ok")
    async with h.client() as c:
        await c.ok("http", env="test", method="GET", path="/health")
        (before,) = [t for t in (await c.ok("status"))["tunnels"] if t["kind"] == "api"]
        h.runner.crash_forward()
        deadline = time.monotonic() + 10
        reconnects = 0
        while time.monotonic() < deadline:
            status = await c.ok("status")
            (entry,) = [t for t in status["tunnels"] if t["kind"] == "api"]
            reconnects = entry["reconnects"]
            if reconnects:
                break
            await asyncio.sleep(0.1)
        after = await c.ok("http", env="test", method="GET", path="/health")
    assert reconnects == 1
    assert entry["port"] == before["port"]
    assert after["status"] == 200


async def test_api_forward_restarts_on_new_port_when_old_one_taken(h: Harness) -> None:
    h.write_config({"test": {"api": api(), "confirm": "never"}})
    h.runner.routes[("GET", "/health")] = (200, "ok")
    async with h.client() as c:
        await c.ok("http", env="test", method="GET", path="/health")
        (before,) = [t for t in (await c.ok("status"))["tunnels"] if t["kind"] == "api"]
        h.runner.crash_forward()
        await h.runner.occupy(before["port"])
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            (entry,) = [t for t in (await c.ok("status"))["tunnels"] if t["kind"] == "api"]
            if entry["reconnects"]:
                break
            await asyncio.sleep(0.1)
        after = await c.ok("http", env="test", method="GET", path="/health")
    assert entry["port"] != before["port"]
    assert f"port {before['port']} was taken" in entry["last_error"]
    assert after["status"] == 200


async def test_run_script_trims_large_stdout(h: Harness) -> None:
    h.write_config({"test": {"db": db(), "confirm": "never", "inject": DEFAULT_INJECT}})
    big = "".join(f"line-{i:05d}\n" for i in range(10000))
    h.runner.script(["python", "big.py"], (0, big))
    async with h.client() as c:
        out = await c.ok("run_script", env="test", command=["python", "big.py"])
    assert len(out["stdout"].encode()) <= 20 * 1024 + 100
    assert "line-00000" in out["stdout"]
    assert "line-09999" in out["stdout"]
    assert "bytes trimmed" in out["stdout"]


async def test_wait_for_rollout_waits_for_new_image(h: Harness) -> None:
    h.write_config({"test": {"api": api(), "confirm": "never"}})
    polls = script_rollout(h, pod_images=["gcr.io/x/web:build-41", "gcr.io/x/web:build-42"])
    async with h.client() as c:
        out = await c.ok("wait_for_rollout", env="test", image="build-42", timeout_s=30)
    assert out["ready"] is True
    assert "build-42" in out["image"]
    assert len(polls) >= 2


async def test_every_kubectl_call_carries_context(h: Harness) -> None:
    h.write_config(
        {
            "rw": {"api": api(context="ctx-rw"), "confirm": "never"},
            "ro": {
                "api": api(context="ctx-ro", access="read_only"),
                "db": db(password="k8s:ctx-ro/ns/sec/KEY"),
                "confirm": "never",
            },
        }
    )
    h.runner.routes[("GET", "/health")] = (200, "ok")
    secret = {"data": {"KEY": base64.b64encode(b"s3cret").decode()}}
    h.runner.script(["get", "secret"], (0, json.dumps(secret)))
    script_rollout(h, pod_images=["gcr.io/x/web:build-42"])
    async with h.client() as c:
        await c.ok("http", env="rw", method="GET", path="/health")
        await c.ok("wait_for_rollout", env="rw", image="build-42", timeout_s=30)
        await c.ok("http", env="ro", method="GET", path="/health")
        await c.ok("query", env="ro", sql="SELECT 1 AS x")
    kubectl = [a for a in h.runner.commands if a[0] == "kubectl"]
    assert len(kubectl) >= 6
    assert all("--context" in a for a in kubectl)


# --- error handling --------------------------------------------------------------------------


_UNCONFIRMED = [
    ("decline", "declined", "prompt_declined"),
    ("cancel", "cancelled", "prompt_declined"),
    ("accept_false", "not confirmed", "prompt_declined"),
    ("unsupported", "cannot show confirmation prompts", "refused_error"),
]


# The server-side timeout exists only on the legacy protocol: on the modern one the server holds no wait.
@pytest.mark.parametrize(
    ("protocol", "mode", "reason", "decision"),
    [(p, *row) for p in ("legacy", "auto") for row in _UNCONFIRMED]
    + [("legacy", "delay", "timed out", "refused_error")],
)
async def test_unconfirmed_prompt_refuses(h: Harness, protocol: str, mode: str, reason: str, decision: str) -> None:
    h.protocol = protocol
    h.prompter.mode = mode
    h.write_config({"test": {"db": db(), "confirm": "once"}})
    async with h.client(elicit_timeout_s=0.2) as c:
        res = await c.call("query", env="test", sql="SELECT 1 AS x")
        status = await c.ok("status")
    assert res.is_error
    assert reason in res.text
    (entry,) = [e for e in status["audit"] if e["tool"] == "query"]
    assert entry["decision"] == decision
    assert h.runner.proxies() == []


async def test_audit_outcome_of_a_refusal_has_one_refused_prefix(h: Harness) -> None:
    h.prompter.mode = "decline"
    h.write_config(
        {
            "test": {"db": db(), "confirm": "never"},
            "gated": {"db": db(instance="p:r:g"), "confirm": "once"},
            "ro": {"api": api(access="read_only"), "confirm": "never"},
        }
    )
    async with h.client() as c:
        calls = [
            await c.call("query", env="test", sql="SELECT 1; SELECT 2"),
            await c.call("query", env="nope", sql="SELECT 1"),
            await c.call("http", env="ro", method="POST", path="/x"),
            await c.call("query", env="gated", sql="SELECT 1"),
        ]
        status = await c.ok("status")
    assert all(res.is_error for res in calls)
    outcomes = [e["outcome"] for e in status["audit"] if e["tool"] in ("query", "http")]
    assert len(outcomes) == 4
    for outcome in outcomes:
        assert outcome.startswith("refused: ")
        assert "refused: refused:" not in outcome


async def test_error_after_accepted_prompt_keeps_the_decision(hp: Harness) -> None:
    hp.db.error = RuntimeError("(1142, 'SELECT command denied')")
    hp.write_config({"test": {"db": db(), "confirm": "always"}})
    async with hp.client() as c:
        res = await c.call("query", env="test", sql="SELECT 1 AS x")
        status = await c.ok("status")
    assert res.is_error
    assert "1142" in res.text
    (entry,) = [e for e in status["audit"] if e["tool"] == "query"]
    assert entry["decision"] == "prompt_accepted"
    assert entry["outcome"].startswith("error: ")


async def test_error_after_settle_without_prompt_records_allowed(h: Harness) -> None:
    h.db.error = RuntimeError("(1142, 'SELECT command denied')")
    h.write_config({"test": {"db": db(), "confirm": "never"}})
    async with h.client() as c:
        res = await c.call("query", env="test", sql="SELECT 1 AS x")
        status = await c.ok("status")
    assert res.is_error
    (entry,) = [e for e in status["audit"] if e["tool"] == "query"]
    assert entry["decision"] == "allowed"
    assert entry["outcome"].startswith("error: ")


async def test_port_taken_between_pick_and_bind_retries_on_fresh_port(h: Harness) -> None:
    h.write_config({"test": {"db": db(), "confirm": "never"}})
    h.runner.steal_ports = 1
    async with h.client() as c:
        out = await c.ok("query", env="test", sql="SELECT 1 AS x")
    first, second = h.runner.proxies()
    assert first.returncode == 1  # its port was taken by another process
    assert first.argv[2] != second.argv[2]
    assert out["rows"] == [[1]]


# --- several sessions and idle tunnels --------------------------------------------------------


async def test_two_sessions_use_the_same_alias_at_once(h: Harness) -> None:
    h.write_config({"test": {"db": db(), "api": api(), "confirm": "never"}})
    h.runner.routes[("GET", "/health")] = (200, "ok")
    async with h.client() as one, h.client() as two:
        a = await one.ok("query", env="test", sql="SELECT 1 AS x")
        b = await two.ok("query", env="test", sql="SELECT 1 AS x")
        ha = await one.ok("http", env="test", method="GET", path="/health")
        hb = await two.ok("http", env="test", method="GET", path="/health")
    assert a["rows"] == b["rows"] == [[1]]
    assert ha["status"] == hb["status"] == 200
    assert len({p.argv[2] for p in h.runner.proxies()}) == 2
    assert len({f.argv[-1] for f in h.runner.forwards()}) == 2


async def wait_until(predicate, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return predicate()


async def test_idle_tunnels_close_and_reopen_on_next_call(h: Harness) -> None:
    h.write_config({"test": {"db": db(), "api": api(), "confirm": "never"}}, idle_timeout="1s")
    h.runner.routes[("GET", "/health")] = (200, "ok")
    async with h.client() as c:
        await c.ok("query", env="test", sql="SELECT 1 AS x")
        await c.ok("http", env="test", method="GET", path="/health")
        (proxy,), (fwd,) = h.runner.proxies(), h.runner.forwards()
        assert await wait_until(lambda: not proxy.running and not fwd.running)
        assert (await c.ok("status"))["tunnels"] == []
        await c.ok("query", env="test", sql="SELECT 1 AS x")
    assert len(h.runner.proxies()) == 2


async def test_tunnel_used_by_running_script_is_not_reaped(h: Harness) -> None:
    h.write_config({"test": {"db": db(), "confirm": "never", "inject": DEFAULT_INJECT}}, idle_timeout="1s")

    async def slow(call: RunCall) -> Completed:
        await asyncio.sleep(1.6)
        return Completed(0, b"done", b"")

    h.runner.script(["slow"], slow)
    async with h.client() as c:
        script = asyncio.ensure_future(c.ok("run_script", env="test", command=["slow"]))
        await asyncio.sleep(1.3)
        (proxy,) = h.runner.proxies()
        assert proxy.running
        assert (await c.ok("status"))["tunnels"][0]["in_use"] == 1
        await script
        assert await wait_until(lambda: not proxy.running)


async def test_forwarded_tunnel_is_never_reaped(h: Harness) -> None:
    h.write_config({"test": {"db": db(), "confirm": "never"}}, idle_timeout="1s")
    async with h.client() as c:
        out = await c.ok("forward", env="test", target="db")
        await c.ok("query", env="test", sql="SELECT 1 AS x")
        await asyncio.sleep(1.5)
        (proxy,) = h.runner.proxies()
        assert proxy.running
        ((entry,),) = [(await c.ok("status"))["tunnels"]]
    assert entry["forwarded"] is True
    assert entry["port"] == out["port"]


@pytest.mark.parametrize("ref", ["k8s:ctx/ns/sec/KEY", "keyring:portward/prod", "env:PORTWARD_TEST_UNSET"])
async def test_unresolvable_secret_names_reference(h: Harness, ref: str) -> None:
    h.runner.script(["get", "secret"], (0, json.dumps({"data": {"OTHER": base64.b64encode(b"x").decode()}})))
    h.write_config({"test": {"db": db(password=ref), "confirm": "never"}})
    async with h.client() as c:
        res = await c.call("query", env="test", sql="SELECT 1 AS x")
    assert res.is_error
    assert ref in res.text


async def test_wait_for_rollout_times_out(h: Harness) -> None:
    async def hang(call: RunCall) -> Completed:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    h.write_config({"test": {"api": api(), "confirm": "never"}})
    script_rollout(h, pod_images=["gcr.io/x/web:build-42"], rollout=hang)
    async with h.client() as c:
        started = time.monotonic()
        res = await c.call("wait_for_rollout", env="test", timeout_s=5)
        elapsed = time.monotonic() - started
    assert res.is_error
    assert "timed out" in res.text
    assert elapsed < 7


async def test_unknown_alias_lists_valid_aliases(h: Harness) -> None:
    h.write_config({"alpha": {"db": db(instance="p:r:a")}, "beta": {"db": db(instance="p:r:b")}})
    async with h.client() as c:
        res = await c.call("query", env="nope", sql="SELECT 1")
    assert res.is_error
    assert "alpha" in res.text and "beta" in res.text


async def test_run_script_refuses_on_role_grant_before_spawning(hp: Harness) -> None:
    hp.db.grants = ["GRANT USAGE ON *.* TO `ro`@`%`", SUPERUSER_GRANT]
    hp.write_config({"prod": {"db": db(access="read_only"), "confirm": "once", "inject": DEFAULT_INJECT}})
    async with hp.client() as c:
        res = await c.call("run_script", env="prod", command=["python", "x.py"])
    assert res.is_error
    assert SUPERUSER_GRANT in res.text
    assert [r for r in hp.runner.runs if r.argv[0] == "python"] == []


async def test_read_only_get_closes_forward(h: Harness) -> None:
    h.write_config({"prod": {"api": api(access="read_only"), "confirm": "never"}})
    h.runner.routes[("GET", "/health")] = (200, "ok")
    async with h.client() as c:
        out = await c.ok("http", env="prod", method="GET", path="/health")
        status = await c.ok("status")
    assert out["status"] == 200
    (fwd,) = h.runner.forwards()
    assert not fwd.running
    assert [t for t in status["tunnels"] if t["kind"] == "api"] == []


async def test_config_edit_mid_session_has_no_effect(h: Harness) -> None:
    h.db.grants = RO_GRANTS
    h.write_config({"prod": {"db": db(access="read_only"), "confirm": "once"}})
    async with h.client() as c:
        h.write_config({"prod": {"db": db(access="read_write"), "confirm": "never"}})
        await c.call("query", env="prod", sql="DELETE FROM t")
    assert any(s.upper().startswith("SHOW GRANTS") for s in h.db.statements)
    assert "SET SESSION TRANSACTION READ ONLY" in h.db.statements
