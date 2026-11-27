"""Load and validate ~/.config/portward/config.yaml."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(ValueError):
    """The config file is missing, malformed or violates a rule."""


@dataclass(frozen=True)
class DbResource:
    instance: str
    engine: str
    name: str
    user: str
    password: str
    port: int
    access: str


@dataclass(frozen=True)
class ApiResource:
    context: str
    namespace: str
    service: str
    port: int
    local_port: int
    access: str
    health_path: str | None = None


@dataclass(frozen=True)
class EnvAlias:
    name: str
    confirm: str
    db: DbResource | None = None
    api: ApiResource | None = None
    inject: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Config:
    envs: Mapping[str, EnvAlias]
    path: Path | None = None


def default_config_path() -> Path:
    raise NotImplementedError


def load_config(path: Path | None = None) -> Config:
    raise NotImplementedError
