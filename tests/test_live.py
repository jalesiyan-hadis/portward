"""Live checks against a real **test** environment. Never point these at production.

Run only with the owner's explicit OK:
    PORTWARD_LIVE_ALIAS=<rw test alias> PORTWARD_LIVE_RO_ALIAS=<ro test alias> uv run pytest -m live
They read the real config (PORTWARD_CONFIG or ~/.config/portward/config.yaml).
"""

from __future__ import annotations

import os

import pymysql
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from portward.audit import AuditLog
from portward.cli import main
from portward.config import load_config
from portward.server import build_server
from portward.tunnels import AsyncioRunner, Tunnels

pytestmark = pytest.mark.live


async def _select_one(alias: str, tmp_path) -> None:
    tunnels = Tunnels(AsyncioRunner())
    server = build_server(load_config(), tunnels, pymysql.connect, AuditLog(tmp_path / "audit.jsonl"))

    async def accept(context, params):
        from mcp import types

        return types.ElicitResult(action="accept", content={"confirm": True})

    try:
        async with create_connected_server_and_client_session(server, elicitation_callback=accept) as s:
            res = await s.call_tool("query", {"env": alias, "sql": "SELECT 1 AS x"})
            assert not res.isError, res.content
    finally:
        await tunnels.close()


@pytest.mark.parametrize("var", ["PORTWARD_LIVE_ALIAS", "PORTWARD_LIVE_RO_ALIAS"])
async def test_live_select_one(var: str, tmp_path) -> None:
    alias = os.environ.get(var)
    if not alias:
        pytest.skip(f"{var} not set")
    await _select_one(alias, tmp_path)


def test_live_doctor() -> None:
    alias = os.environ.get("PORTWARD_LIVE_ALIAS")
    if not alias:
        pytest.skip("PORTWARD_LIVE_ALIAS not set")
    assert main(["doctor", alias]) == 0
