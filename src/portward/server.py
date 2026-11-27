"""The MCP server: seven thin tools over config, tunnels, policy and audit."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from mcp.server.fastmcp import FastMCP

from portward.audit import AuditLog
from portward.config import Config
from portward.tunnels import Tunnels


def build_server(
    config: Config,
    tunnels: Tunnels,
    connect_db: Callable[..., Any],
    audit: AuditLog,
    *,
    elicit_timeout_s: float = 120.0,
) -> FastMCP:
    raise NotImplementedError
