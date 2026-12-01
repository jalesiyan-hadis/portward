from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import keyring
import mcp_types as types
import pytest
import yaml
from fakes import FakeDb, FakeRunner
from keyring.backend import KeyringBackend
from mcp import Client as McpClient

from portward.audit import AuditLog
from portward.config import load_config
from portward.server import build_server
from portward.tunnels import Tunnels

_handed_out: set[int] = set()


def free_port() -> int:
    while True:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if port not in _handed_out:
            _handed_out.add(port)
            return port


def db(
    *,
    access: str = "read_write",
    instance: str = "p:r:i",
    password: str = "env:PW_TEST",
    user: str = "u",
    name: str = "app",
) -> dict:
    return {
        "instance": instance,
        "engine": "mysql",
        "name": name,
        "user": user,
        "password": password,
        "access": access,
    }


def api(
    *,
    access: str = "read_write",
    context: str = "ctx-test",
    namespace: str = "ns",
    service: str = "web",
    port: int = 8080,
    health_path: str | None = None,
) -> dict:
    out = {
        "context": context,
        "namespace": namespace,
        "service": service,
        "port": port,
        "access": access,
    }
    if health_path:
        out["health_path"] = health_path
    return out


class MemoryKeyring(KeyringBackend):
    priority = 1  # type: ignore[assignment]

    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self.store.pop((service, username), None)


@pytest.fixture(autouse=True)
def memory_keyring() -> Any:
    previous = keyring.get_keyring()
    ring = MemoryKeyring()
    keyring.set_keyring(ring)
    yield ring
    keyring.set_keyring(previous)


@pytest.fixture(autouse=True)
def state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "state"
    monkeypatch.setenv("PORTWARD_STATE_DIR", str(path))
    monkeypatch.setenv("PW_TEST", "pw-test")
    return path


@dataclass
class Prompter:
    """Elicitation callback the test controls: accept | accept_false | decline | cancel | delay | unsupported."""

    mode: str = "accept"
    messages: list[str] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.messages)

    async def __call__(self, context: Any, params: types.ElicitRequestParams) -> types.ElicitResult:
        self.messages.append(params.message)
        if self.mode == "delay":
            await asyncio.sleep(2)
        if self.mode in ("accept", "delay"):
            return types.ElicitResult(action="accept", content={"confirm": True})
        if self.mode == "accept_false":
            return types.ElicitResult(action="accept", content={"confirm": False})
        return types.ElicitResult(action=self.mode)  # type: ignore[arg-type]


@dataclass
class Result:
    is_error: bool
    text: str
    data: Any = None


class Client:
    def __init__(self, session: Any) -> None:
        self.session = session

    async def call(self, tool: str, **args: Any) -> Result:
        res = await self.session.call_tool(tool, args)
        text = "\n".join(c.text for c in res.content if isinstance(c, types.TextContent))
        if res.is_error:
            return Result(True, text)
        data = res.structured_content
        if isinstance(data, dict) and set(data) == {"result"}:
            data = data["result"]
        if data is None:
            data = json.loads(text)
        return Result(False, text, data)

    async def ok(self, tool: str, **args: Any) -> Any:
        res = await self.call(tool, **args)
        assert not res.is_error, res.text
        return res.data


@dataclass
class Harness:
    tmp_path: Path
    runner: FakeRunner = field(default_factory=FakeRunner)
    db: FakeDb = field(default_factory=FakeDb)
    prompter: Prompter = field(default_factory=Prompter)
    protocol: str = "auto"  # "auto" negotiates the modern protocol, as Claude Code does; "legacy" the handshake era

    @property
    def config_path(self) -> Path:
        return self.tmp_path / "config.yaml"

    def write_config(self, envs: dict, **top: Any) -> Path:
        self.config_path.write_text(yaml.safe_dump({**top, "envs": envs}, sort_keys=False))
        return self.config_path

    @asynccontextmanager
    async def client(self, elicit_timeout_s: float = 5.0) -> AsyncIterator[Client]:
        config = load_config(self.config_path)
        tunnels = Tunnels(self.runner, idle_timeout_s=config.idle_timeout_s)
        audit = AuditLog(self.tmp_path / "state" / "audit.jsonl")
        server = build_server(config, tunnels, self.db, audit, elicit_timeout_s=elicit_timeout_s)
        callback = None if self.prompter.mode == "unsupported" else self.prompter
        try:
            async with McpClient(server, mode=self.protocol, elicitation_callback=callback) as s:
                yield Client(s)
        finally:
            await tunnels.close()
            self.runner.release_thieves()


@pytest.fixture
def h(tmp_path: Path) -> Harness:
    return Harness(tmp_path)


@pytest.fixture(params=["legacy", "auto"])
def hp(tmp_path: Path, request: pytest.FixtureRequest) -> Harness:
    """Harness run once per protocol generation, for scenarios that prompt."""
    return Harness(tmp_path, protocol=request.param)
