"""Load and validate ~/.config/portward/config.yaml.

The server loads this once at start; nothing in portward writes it except `portward init`.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ACCESS_MODES = ("read_only", "read_write")
CONFIRM_MODES = ("never", "once", "always")
SECRET_SCHEMES = ("k8s:", "keyring:", "env:")
INJECT_KEYS = ("db.host", "db.port", "db.user", "db.password", "db.name", "api.url")
DEFAULT_INJECT = {
    "REMOTE_DB_HOST": "db.host",
    "REMOTE_DB_PORT": "db.port",
    "REMOTE_DB_USERNAME": "db.user",
    "REMOTE_DB_PASSWORD": "db.password",
    "REMOTE_DB_NAME": "db.name",
    "API_BASE_URL": "api.url",
}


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

    @property
    def read_only(self) -> bool:
        return any(r is not None and r.access == "read_only" for r in (self.db, self.api))


@dataclass(frozen=True)
class Config:
    envs: Mapping[str, EnvAlias]


def default_config_path() -> Path:
    override = os.environ.get("PORTWARD_CONFIG")
    return Path(override) if override else Path.home() / ".config" / "portward" / "config.yaml"


def load_config(path: Path | None = None) -> Config:
    path = path or default_config_path()
    try:
        raw = yaml.safe_load(path.read_text()) or {}
    except FileNotFoundError as e:
        raise ConfigError(f"config not found at {path} (run `portward init`)") from e
    except yaml.YAMLError as e:
        raise ConfigError(f"{path}: invalid YAML: {e}") from e
    if not isinstance(raw, dict) or set(raw) - {"envs"}:
        raise ConfigError(f"{path}: the only top-level key allowed is 'envs'")
    envs_raw = raw.get("envs") or {}
    if not isinstance(envs_raw, dict):
        raise ConfigError(f"{path}: 'envs' must be a mapping of alias -> settings")
    envs = {str(name): _parse_alias(str(name), body) for name, body in envs_raw.items()}
    _check_ports(envs)
    return Config(envs=envs)


def dump_alias(name: str, body: Mapping[str, Any], indent: int = 2) -> str:
    """YAML block for one alias, indented to sit under the top-level `envs:` key."""
    text = yaml.safe_dump({name: dict(body)}, sort_keys=False, default_flow_style=False, indent=indent)
    pad = " " * indent
    return "".join(f"{pad}{line}\n" if line else "\n" for line in text.splitlines())


class _Fields:
    """Typed field access that names the alias and field in every error."""

    def __init__(self, alias: str, prefix: str, data: Any) -> None:
        if not isinstance(data, dict):
            raise ConfigError(f"env '{alias}': {prefix or 'settings'} must be a mapping")
        self.alias, self.prefix, self.data = alias, prefix, data

    def err(self, key: str, msg: str) -> ConfigError:
        return ConfigError(f"env '{self.alias}': {self.prefix}{key} {msg}")

    def str(self, key: str, *, required: bool = True, choices: tuple[str, ...] | None = None) -> Any:
        value = self.data.get(key)
        if value is None:
            if required:
                raise self.err(key, "is required")
            return None
        if not isinstance(value, str) or not value:
            raise self.err(key, "must be a non-empty string")
        if choices and value not in choices:
            raise self.err(key, f"must be one of {', '.join(choices)} (got '{value}')")
        return value

    def port(self, key: str) -> int:
        value = self.data.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
            raise self.err(key, "must be a port number (1-65535)")
        return value


def _parse_alias(name: str, body: Any) -> EnvAlias:
    top = _Fields(name, "", body)
    unknown = set(body) - {"db", "api", "confirm", "inject"}
    if unknown:
        raise top.err(sorted(unknown)[0], "is not a known setting")
    db = _parse_db(name, body["db"]) if body.get("db") is not None else None
    api = _parse_api(name, body["api"]) if body.get("api") is not None else None
    if db is None and api is None:
        raise ConfigError(f"env '{name}': needs at least one of db or api")
    default_confirm = "once" if any(r and r.access == "read_only" for r in (db, api)) else "never"
    confirm = top.str("confirm", required=False, choices=CONFIRM_MODES) or default_confirm
    inject = _parse_inject(name, body.get("inject") or {}, db, api)
    return EnvAlias(name=name, confirm=confirm, db=db, api=api, inject=inject)


def _parse_db(alias: str, data: Any) -> DbResource:
    f = _Fields(alias, "db.", data)
    engine = f.str("engine", required=False) or "mysql"
    if engine != "mysql":
        raise ConfigError(f"env '{alias}': db.engine '{engine}' is not supported yet (v1 supports mysql)")
    instance = f.str("instance")
    if instance.count(":") != 2:
        raise f.err("instance", f"must be a Cloud SQL connection name <project>:<region>:<instance> (got '{instance}')")
    password = f.str("password")
    if not password.startswith(SECRET_SCHEMES):
        raise f.err("password", f"must be a reference starting with {', '.join(SECRET_SCHEMES)}")
    return DbResource(
        instance=instance,
        engine=engine,
        name=f.str("name"),
        user=f.str("user"),
        password=password,
        port=f.port("port"),
        access=f.str("access", choices=ACCESS_MODES),
    )


def _parse_api(alias: str, data: Any) -> ApiResource:
    f = _Fields(alias, "api.", data)
    health = f.str("health_path", required=False)
    if health is not None and not health.startswith("/"):
        raise f.err("health_path", "must start with '/'")
    return ApiResource(
        context=f.str("context"),
        namespace=f.str("namespace"),
        service=f.str("service"),
        port=f.port("port"),
        local_port=f.port("local_port"),
        access=f.str("access", choices=ACCESS_MODES),
        health_path=health,
    )


def _parse_inject(alias: str, data: Any, db: DbResource | None, api: ApiResource | None) -> dict[str, str]:
    if not isinstance(data, dict):
        raise ConfigError(f"env '{alias}': inject must be a mapping of ENV_VAR -> value key")
    out: dict[str, str] = {}
    for var, key in data.items():
        if key not in INJECT_KEYS:
            raise ConfigError(
                f"env '{alias}': inject '{var}' uses unknown key '{key}' (valid: {', '.join(INJECT_KEYS)})"
            )
        resource = db if key.startswith("db.") else api
        if resource is None:
            raise ConfigError(f"env '{alias}': inject '{var}' uses {key} but the alias has no {key.split('.')[0]}")
        if key == "api.url" and resource.access == "read_only":
            raise ConfigError(f"env '{alias}': inject '{var}' uses api.url but api.access is read_only")
        out[str(var)] = key
    return out


def _check_ports(envs: Mapping[str, EnvAlias]) -> None:
    owners: dict[int, tuple[str, str]] = {}  # port -> (alias, owner id)
    instance_ports: dict[str, tuple[str, int]] = {}
    for name, env in envs.items():
        if env.db:
            seen = instance_ports.setdefault(env.db.instance, (name, env.db.port))
            if seen[1] != env.db.port:
                raise ConfigError(
                    f"env '{name}': db.port {env.db.port} differs from env '{seen[0]}' (port {seen[1]}) "
                    f"on the same instance {env.db.instance}; aliases on one instance must share a port"
                )
            _claim(owners, env.db.port, name, f"db:{env.db.instance}")
        if env.api:
            _claim(owners, env.api.local_port, name, f"api:{name}")


def _claim(owners: dict[int, tuple[str, str]], port: int, alias: str, owner: str) -> None:
    prev = owners.setdefault(port, (alias, owner))
    if prev[1] != owner:
        raise ConfigError(f"env '{alias}' and env '{prev[0]}' both use local port {port}; local ports must be unique")
