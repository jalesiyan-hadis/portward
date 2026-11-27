from __future__ import annotations

import pytest
from conftest import Harness, api, db

from portward.config import ConfigError, load_config


def test_postgres_engine_rejected(h: Harness) -> None:
    h.write_config({"x": {"db": {**db(13306), "engine": "postgres"}}})
    with pytest.raises(ConfigError) as err:
        load_config(h.config_path)
    assert str(err.value) == "env 'x': db.engine 'postgres' is not supported yet (v1 supports mysql)"


def test_distinct_instances_sharing_port_rejected(h: Harness) -> None:
    h.write_config({"a": {"db": db(13306, instance="p:r:one")}, "b": {"db": db(13306, instance="p:r:two")}})
    with pytest.raises(ConfigError) as err:
        load_config(h.config_path)
    assert "'a'" in str(err.value) and "'b'" in str(err.value) and "13306" in str(err.value)


def test_read_only_api_url_injection_rejected(h: Harness) -> None:
    h.write_config({"prod": {"api": api(18080, access="read_only"), "inject": {"API_BASE_URL": "api.url"}}})
    with pytest.raises(ConfigError) as err:
        load_config(h.config_path)
    assert str(err.value) == "env 'prod': inject 'API_BASE_URL' uses api.url but api.access is read_only"
