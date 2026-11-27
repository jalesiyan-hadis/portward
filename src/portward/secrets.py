"""Resolve password references (k8s:, keyring:, env:) without ever exposing the value."""

from __future__ import annotations

import base64
import binascii
import json
import os
from typing import TYPE_CHECKING

import keyring
from keyring.errors import KeyringError

if TYPE_CHECKING:
    from portward.tunnels import Runner


class SecretError(RuntimeError):
    """A reference could not be resolved. The message names the reference, never a value."""


async def resolve_secret(ref: str, run: Runner) -> str:
    scheme, _, rest = ref.partition(":")
    if scheme == "env":
        value = os.environ.get(rest)
        if not value:
            raise SecretError(f"password reference '{ref}': environment variable {rest} is not set")
        return value
    if scheme == "keyring":
        service, _, name = rest.partition("/")
        try:
            value = keyring.get_password(service, name)
        except KeyringError as e:
            raise SecretError(f"password reference '{ref}': keyring error ({type(e).__name__})") from None
        if not value:
            raise SecretError(f"password reference '{ref}': no keyring entry (run `keyring set {service} {name}`)")
        return value
    if scheme == "k8s":
        return await _k8s_secret(ref, rest, run)
    raise SecretError(f"password reference '{ref}': unknown scheme (use k8s:, keyring: or env:)")


async def _k8s_secret(ref: str, rest: str, run: Runner) -> str:
    parts = rest.split("/")
    if len(parts) != 4 or not all(parts):
        raise SecretError(f"password reference '{ref}': expected k8s:<context>/<namespace>/<secret>/<key>")
    context, namespace, secret, key = parts
    done = await run.run(["kubectl", "--context", context, "-n", namespace, "get", "secret", secret, "-o", "json"])
    if done.exit_code != 0:
        stderr = done.stderr.decode(errors="replace").strip()[-300:]
        raise SecretError(f"password reference '{ref}': kubectl failed: {stderr}")
    try:
        encoded = json.loads(done.stdout).get("data", {}).get(key)
        if encoded is None:
            raise SecretError(f"password reference '{ref}': secret '{secret}' has no key '{key}'")
        return base64.b64decode(encoded).decode()
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise SecretError(f"password reference '{ref}': secret data is not valid") from None
