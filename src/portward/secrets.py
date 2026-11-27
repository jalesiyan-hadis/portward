"""Resolve password references (k8s:, keyring:, env:) without ever exposing the value."""

from __future__ import annotations


class SecretError(RuntimeError):
    """A reference could not be resolved. The message names the reference, never a value."""


async def resolve_secret(ref: str, run) -> str:
    raise NotImplementedError
