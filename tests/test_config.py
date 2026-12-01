from __future__ import annotations

import pytest
from conftest import Harness, api, db

from portward.config import ConfigError, load_config


def test_postgres_engine_rejected(h: Harness) -> None:
    h.write_config({"x": {"db": {**db(), "engine": "postgres"}}})
    with pytest.raises(ConfigError) as err:
        load_config(h.config_path)
    assert str(err.value) == "env 'x': db.engine 'postgres' is not supported yet (v1 supports mysql)"


@pytest.mark.parametrize(("kind", "field"), [("db", "port"), ("api", "local_port")])
def test_removed_local_port_fields_rejected(h: Harness, kind: str, field: str) -> None:
    resource = db() if kind == "db" else api()
    h.write_config({"x": {kind: {**resource, field: 13306}}})
    with pytest.raises(ConfigError) as err:
        load_config(h.config_path)
    assert str(err.value) == f"env 'x': {kind}.{field} is no longer used (ports are assigned per session); remove it"


@pytest.mark.parametrize(("value", "seconds"), [(None, 600), ("30s", 30), ("10m", 600), ("1h", 3600), (45, 45), (0, 0)])
def test_idle_timeout_parsed(h: Harness, value: object, seconds: int) -> None:
    top = {} if value is None else {"idle_timeout": value}
    h.write_config({"x": {"db": db()}}, **top)
    assert load_config(h.config_path).idle_timeout_s == seconds


@pytest.mark.parametrize("value", ["10", "5d", "-1", True, 1.5])
def test_invalid_idle_timeout_rejected(h: Harness, value: object) -> None:
    h.write_config({"x": {"db": db()}}, idle_timeout=value)
    with pytest.raises(ConfigError) as err:
        load_config(h.config_path)
    assert "idle_timeout must be a duration like 30s, 10m or 1h, or 0 to turn it off" in str(err.value)


def test_read_only_api_url_injection_rejected(h: Harness) -> None:
    h.write_config({"prod": {"api": api(access="read_only"), "inject": {"API_BASE_URL": "api.url"}}})
    with pytest.raises(ConfigError) as err:
        load_config(h.config_path)
    assert str(err.value) == "env 'prod': inject 'API_BASE_URL' uses api.url but api.access is read_only"
