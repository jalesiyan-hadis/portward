"""CLI behaviour through cli.main(argv) with the fake runner, fake DB and scripted questionary answers."""

from __future__ import annotations

import io
import json
import urllib.request
from typing import Any

import pytest
import questionary
from conftest import Harness, db

from portward import cli
from portward.cli import main
from portward.config import load_config

ABORT = object()  # a scripted answer that aborts the prompt, as Esc or Ctrl-C does


class ScriptedQuestions:
    """Answers questionary prompts by message substring; falls back to the prompt's default."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.asked: list[str] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for kind in ("select", "checkbox", "text", "confirm", "autocomplete"):
            monkeypatch.setattr(questionary, kind, self._prompt)

    def _prompt(self, message: str, *args: Any, default: Any = None, **kwargs: Any) -> Any:
        self.asked.append(message)
        answer = next((v for k, v in self.answers.items() if k.lower() in message.lower()), default)
        if answer is ABORT:
            answer = None
        elif answer is None and kwargs.get("choices"):
            raise AssertionError(f"no scripted answer for {message!r}")

        class _Question:
            def ask(self) -> Any:
                return answer

        return _Question()


def script_gcloud_inventory(h: Harness) -> None:
    h.runner.script(["projects", "list"], (0, json.dumps([{"projectId": "p1", "name": "Project One"}])))
    h.runner.script(
        ["sql", "instances", "list"], (0, json.dumps([{"name": "main", "connectionName": "p1:europe-west6:main"}]))
    )
    h.runner.script(["sql", "users", "list"], (0, json.dumps([{"name": "ro"}, {"name": "root"}])))
    h.runner.script(["container", "clusters", "list"], (0, "[]"))


EXISTING = """\
envs:
  # hand-written, keep me exactly
  test:
    db:
      instance: "p:r:test"
      engine: mysql
      name: app
      user: u
      password: "env:PW_TEST"
      access: read_write   # trailing comment
    confirm: never
"""


def run_init(h: Harness, monkeypatch: pytest.MonkeyPatch, answers: dict[str, Any]) -> ScriptedQuestions:
    monkeypatch.setenv("PORTWARD_CONFIG", str(h.config_path))
    script_gcloud_inventory(h)
    questions = ScriptedQuestions(answers)
    questions.install(monkeypatch)
    assert main(["init"], runner=h.runner, connect_db=h.db) == 0
    return questions


def test_init_appends_alias_leaving_existing_bytes(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    h.config_path.write_text(EXISTING)
    questions = run_init(
        h,
        monkeypatch,
        {
            "projects": ["p1"],
            "Cloud SQL instance": "p1:europe-west6:main",
            "DB user": "ro",
            "Database name": "app",
            "Alias name": "prod",
            "db.access": "read_only",
        },
    )
    text = h.config_path.read_text()
    assert text.startswith(EXISTING)
    config = load_config(h.config_path)
    assert set(config.envs) == {"test", "prod"}
    assert config.envs["prod"].db.instance == "p1:europe-west6:main"
    assert config.envs["prod"].db.user == "ro"
    assert not any("local" in m.lower() and "port" in m.lower() for m in questions.asked)
    assert "port:" not in text[len(EXISTING) :]


def test_init_asks_before_replacing_existing_alias(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    h.config_path.write_text(EXISTING)
    questions = run_init(
        h,
        monkeypatch,
        {
            "projects": ["p1"],
            "Cloud SQL instance": "p1:europe-west6:main",
            "DB user": "ro",
            "Database name": "app",
            "Alias name": "test",
            "Replace": False,
        },
    )
    assert any("replace" in m.lower() for m in questions.asked)
    assert h.config_path.read_text() == EXISTING


def test_init_fails_loudly_on_empty_project_selection(h: Harness, monkeypatch, capsys) -> None:
    monkeypatch.setenv("PORTWARD_CONFIG", str(h.config_path))
    script_gcloud_inventory(h)
    ScriptedQuestions({"projects": []}).install(monkeypatch)
    code = main(["init"], runner=h.runner, connect_db=h.db)
    assert code == 1
    assert "no project selected" in capsys.readouterr().err
    assert not h.config_path.exists()


PROD_ANSWERS = {
    "projects": ["p1"],
    "Cloud SQL instance": "p1:europe-west6:main",
    "DB user": "ro",
    "Database name": "app",
    "Alias name": "prod",
    "db.access": "read_only",
}


def test_init_declining_inject_explains_how_to_add_custom_names(h: Harness, monkeypatch, capsys) -> None:
    run_init(h, monkeypatch, {**PROD_ANSWERS, "Inject": False})
    out = capsys.readouterr().out
    assert "no inject variables" in out
    assert str(h.config_path) in out
    assert load_config(h.config_path).envs["prod"].inject == {}


def test_init_prints_closing_note_after_writing_an_alias(h: Harness, monkeypatch, capsys) -> None:
    run_init(h, monkeypatch, PROD_ANSWERS)
    out = capsys.readouterr().out
    assert "no inject variables" not in out
    assert "portward doctor" in out
    assert "restart" in out


@pytest.mark.parametrize("how", ["user", "error"])
def test_init_abort_after_a_written_alias_reports_it_kept(h: Harness, monkeypatch, capsys, how: str) -> None:
    monkeypatch.setenv("PORTWARD_CONFIG", str(h.config_path))
    script_gcloud_inventory(h)
    h.runner.script(["projects", "list"], (0, json.dumps([{"projectId": "p1"}, {"projectId": "p2"}])))
    answers = {**PROD_ANSWERS, "projects": ["p1", "p2"]}
    if how == "user":
        answers = {"instance in p2": ABORT, **answers}
    else:
        h.runner.script(["sql", "instances", "list", "p2"], (1, ""))
    ScriptedQuestions(answers).install(monkeypatch)
    code = main(["init"], runner=h.runner, connect_db=h.db)
    out = capsys.readouterr().out
    assert code == (0 if how == "user" else 1)
    assert set(load_config(h.config_path).envs) == {"prod"}
    assert "config unchanged" not in out
    assert "kept: prod" in out
    assert "portward doctor" in out
    assert "restart" in out


def test_init_abort_before_writing_leaves_config_unchanged(h: Harness, monkeypatch, capsys) -> None:
    h.config_path.write_text(EXISTING)
    run_init(h, monkeypatch, {**PROD_ANSWERS, "Cloud SQL instance": ABORT})
    assert h.config_path.read_text() == EXISTING
    assert "config unchanged" in capsys.readouterr().out


class _TokenInfo(io.BytesIO):
    def __enter__(self) -> _TokenInfo:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def run_doctor(h: Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    monkeypatch.setenv("PORTWARD_CONFIG", str(h.config_path))
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *a, **k: _TokenInfo(json.dumps({"email": "dev@example.com"}).encode())
    )
    h.runner.script(["gcloud", "--version"], (0, "Google Cloud SDK 500.0.0"))
    h.runner.script(["kubectl", "version"], (0, "Client Version: v1.31.0"))
    h.runner.script(["cloud-sql-proxy", "--version"], (0, "cloud-sql-proxy version 2.14.0"))
    h.runner.script(["application-default", "print-access-token"], (0, "ya29.token"))
    monkeypatch.setattr(cli, "HANDSHAKE_RETRY_S", 0)
    code = main(["doctor"], runner=h.runner, connect_db=h.db)
    return code, capsys.readouterr().out


def test_doctor_reports_missing_proxy_with_install_hint(h: Harness, monkeypatch, capsys) -> None:
    h.write_config({"test": {"db": db(), "confirm": "never"}})
    h.runner.missing.add("cloud-sql-proxy")
    code, out = run_doctor(h, monkeypatch, capsys)
    assert code != 0
    assert [ln for ln in out.splitlines() if "cloud-sql-proxy" in ln and "FAIL" in ln]
    assert "brew install cloud-sql-proxy" in out


def test_doctor_reports_adc_account_without_sql_access(h: Harness, monkeypatch, capsys) -> None:
    h.write_config({"test": {"db": db(), "confirm": "never"}})
    h.runner.proxy_greets = False
    h.runner.proxy_stderr = "failed to connect to instance: config error: googleapi: Error 403: NOT_AUTHORIZED"
    code, out = run_doctor(h, monkeypatch, capsys)
    assert code != 0
    assert [ln for ln in out.splitlines() if "Cloud SQL" in ln and "FAIL" in ln]
    assert "Error 403: NOT_AUTHORIZED" in out
    assert "dev@example.com" in out
    assert "roles/cloudsql.client" in out
    assert "add-iam-policy-binding" not in out
    assert len(h.runner.proxies()) == 2


EXPANDED_SUPERUSER = (
    "GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, DROP, RELOAD, SHUTDOWN, PROCESS, REFERENCES, INDEX, ALTER, "
    "SHOW DATABASES, CREATE TEMPORARY TABLES, LOCK TABLES, EXECUTE, REPLICATION SLAVE, REPLICATION CLIENT, "
    "CREATE VIEW, SHOW VIEW, CREATE ROUTINE, ALTER ROUTINE, CREATE USER, EVENT, TRIGGER ON *.* TO `ro`@`%` "
    "WITH GRANT OPTION"
)


@pytest.mark.parametrize(
    ("grant", "hint"),
    [
        (EXPANDED_SUPERUSER, "REVOKE `cloudsqlsuperuser`@`%` FROM 'ro'@'%'"),
        ("GRANT SELECT, INSERT ON `app`.* TO `ro`@`%`", "REVOKE the extra grants/roles from 'ro'@'%'"),
        ("GRANT SELECT ON *.* TO `ro`@`%` WITH GRANT OPTION", "REVOKE the extra grants/roles from 'ro'@'%'"),
    ],
)
def test_doctor_grants_hint_names_expanded_superuser_role(h: Harness, monkeypatch, capsys, grant, hint) -> None:
    h.write_config({"prod": {"db": db(access="read_only", user="ro"), "confirm": "once"}})
    h.db.grants = ["GRANT USAGE ON *.* TO `ro`@`%`", grant]
    code, out = run_doctor(h, monkeypatch, capsys)
    assert code != 0
    assert [ln for ln in out.splitlines() if "read-only grants" in ln and "FAIL" in ln]
    assert hint in out
    assert ("cloudsqlsuperuser" in out) == (grant == EXPANDED_SUPERUSER)


def test_doctor_handshake_passes_on_retry(h: Harness, monkeypatch, capsys) -> None:
    h.write_config({"test": {"db": db(), "confirm": "never"}})
    h.runner.mute_proxies = 1
    code, out = run_doctor(h, monkeypatch, capsys)
    assert code == 0, out
    assert [ln for ln in out.splitlines() if "Cloud SQL" in ln and "PASS" in ln and "retry" in ln]
