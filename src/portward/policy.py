"""Every safety rule in one place: confirmation prompts, method/forward rules, read-only grants, single statements.

Fail closed: anything unexpected on a policy path refuses.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from mcp.server.mcpserver import Elicit
from pydantic import BaseModel, Field

from portward.config import EnvAlias


class Decision(StrEnum):
    ALLOWED = "allowed"
    PROMPT_ACCEPTED = "prompt_accepted"
    PROMPT_DECLINED = "prompt_declined"
    REFUSED_POLICY = "refused_policy"
    REFUSED_ERROR = "refused_error"


class PolicyError(Exception):
    """A refusal. Its message always starts with exactly one `refused: `, which the audit outcome keeps as is."""

    def __init__(self, decision: Decision, message: str) -> None:
        super().__init__(message if message.startswith("refused: ") else f"refused: {message}")
        self.decision = decision


def refuse(message: str) -> PolicyError:
    return PolicyError(Decision.REFUSED_POLICY, message)


class Confirm(BaseModel):
    confirm: bool = Field(description="Allow this call?")


@dataclass(frozen=True)
class Refusal:
    """Resolver outcome: refuse without prompting (the tool body raises it, so it is audited)."""

    decision: Decision
    message: str


class NoPrompt:
    """Resolver outcome: no confirmation needed (`never`, or `once` already confirmed)."""


class Gate:
    """Confirmation prompts via MCP elicitation, in two phases.

    `ask` runs in each tool's resolver, before the body. On the modern protocol the client retries the
    call with the answer, so `ask` may run more than once: it is pure and never raises.
    `settle` runs once in the tool body: it raises every refusal and records the `once` memory.
    """

    def __init__(self, timeout_s: float = 120.0) -> None:
        self.timeout_s = timeout_s
        self._confirmed: set[str] = set()

    async def ask(self, ctx: Any, precheck: Callable[[], list[EnvAlias]], tool: str, detail: str) -> Any:
        try:
            pending = [a for a in precheck() if self._needs_prompt(a)]
            if not pending:
                return NoPrompt()
            if not _client_can_elicit(ctx):
                return Refusal(
                    Decision.REFUSED_ERROR,
                    "refused: this client cannot show confirmation prompts; gated calls need an interactive "
                    "Claude Code terminal (headless runs, VS Code and the desktop app refuse them)",
                )
            names = ", ".join(f"'{a.name}'" for a in pending)
            scopes = {"for the rest of this session" if a.confirm == "once" else "for this call only" for a in pending}
            message = f"portward: allow `{tool}` on env {names} ({'; '.join(sorted(scopes))})?\n\n{detail}"
            if ctx.session.can_send_request:  # legacy protocol: the server waits, so bound the wait
                try:
                    return await asyncio.wait_for(ctx.elicit(message, Confirm), self.timeout_s)
                except TimeoutError:
                    return Refusal(
                        Decision.REFUSED_ERROR,
                        f"refused: confirmation for {tool} on {names} timed out after {self.timeout_s:g}s",
                    )
            return Elicit(message, Confirm)  # modern protocol: the client answers on its retry
        except PolicyError as e:
            return Refusal(e.decision, str(e))
        except Exception as e:
            return Refusal(Decision.REFUSED_ERROR, f"refused: confirmation failed ({type(e).__name__}: {e})")

    def settle(self, outcome: Any, aliases: list[EnvAlias]) -> Decision:
        data = getattr(outcome, "data", None)
        if getattr(outcome, "action", None) == "accept" and hasattr(data, "action"):
            outcome, data = data, getattr(data, "data", None)  # legacy: the resolver returned the elicit result
        if isinstance(data, Refusal):
            raise PolicyError(data.decision, data.message)
        if isinstance(data, NoPrompt):
            return Decision.ALLOWED
        where = f"confirmation for env {', '.join(repr(a.name) for a in aliases)}"
        action = getattr(outcome, "action", None)
        if action == "decline":
            raise PolicyError(Decision.PROMPT_DECLINED, f"refused: the user declined the {where}")
        if action == "cancel":
            raise PolicyError(Decision.PROMPT_DECLINED, f"refused: the user cancelled the {where}")
        if action != "accept" or not isinstance(data, Confirm) or data.confirm is not True:
            raise PolicyError(Decision.PROMPT_DECLINED, f"refused: the {where} was accepted but not confirmed")
        self._confirmed.update(a.name for a in aliases if a.confirm == "once")
        return Decision.PROMPT_ACCEPTED

    def _needs_prompt(self, alias: EnvAlias) -> bool:
        return alias.confirm == "always" or (alias.confirm == "once" and alias.name not in self._confirmed)


def _client_can_elicit(ctx: Any) -> bool:
    try:
        params = ctx.session.client_params
    except Exception:
        return True  # unknown: let the SDK's own capability check refuse
    return params is None or bool(params.capabilities and params.capabilities.elicitation)


def check_api_method(alias: EnvAlias, method: str) -> None:
    if alias.api is None:
        raise refuse(f"env '{alias.name}' has no api resource")
    if alias.api.access == "read_only" and method.upper() not in ("GET", "HEAD"):
        raise refuse(f"env '{alias.name}': api is read_only, so only GET and HEAD are allowed (got {method.upper()})")


def check_forward(alias: EnvAlias, target: str) -> None:
    if getattr(alias, target, None) is None:
        raise refuse(f"env '{alias.name}' has no {target} resource")
    why = None
    if alias.read_only:
        why = "it has a read_only resource"
    elif alias.confirm == "always":
        why = "it uses confirm: always"
    if why:
        raise refuse(
            f"forward refused for env '{alias.name}' because {why}: a raw port bypasses every portward gate "
            "(read-only checks, prompts, audit). Use query, http or run_script instead."
        )


# --- read-only grants ---------------------------------------------------------------------------

_ALLOWED_PRIVILEGES = {"SELECT", "USAGE", "SHOW VIEW"}
_GRANT_RE = re.compile(r"^GRANT\s+(?P<privs>.+?)\s+ON\s+(?P<target>.+?)\s+TO\s+.+$", re.IGNORECASE | re.DOTALL)


def verify_read_only_grants(conn: Any) -> None:
    """Run SHOW GRANTS and refuse unless the user holds only SELECT / USAGE / SHOW VIEW.

    Role grants (`GRANT `role`@`%` TO ...`) are refused: MySQL 8 lists them without expanding,
    so a role like cloudsqlsuperuser would otherwise slip through.
    """
    cur = conn.cursor()
    try:
        cur.execute("SHOW GRANTS FOR CURRENT_USER()")
        lines = [str(row[0]) for row in cur.fetchall()]
    finally:
        cur.close()
    if not lines:
        raise refuse("read-only check failed: SHOW GRANTS returned nothing")
    for line in lines:
        problem = _grant_problem(line)
        if problem:
            raise refuse(f"read-only check failed: {problem}: {line}")


def _grant_problem(line: str) -> str | None:
    text = line.strip()
    if "WITH GRANT OPTION" in text.upper():
        return "WITH GRANT OPTION is not allowed for a read-only user"
    match = _GRANT_RE.match(text)
    if not match:
        return "granted role or unrecognised grant (only SELECT, USAGE, SHOW VIEW are allowed)"
    privileges = re.sub(r"\([^)]*\)", "", match.group("privs"))  # drop column lists
    extra = [p for p in (x.strip().upper() for x in privileges.split(",")) if p not in _ALLOWED_PRIVILEGES]
    if extra:
        return f"privilege {', '.join(extra)} is not allowed for a read-only user"
    return None


# --- single statement --------------------------------------------------------------------------


def check_single_statement(sql: str) -> None:
    """Refuse empty input and more than one statement; `;` inside quotes or comments does not count."""
    i, n = 0, len(sql)
    quote: str | None = None
    ended = False
    content = False
    multiple = refuse("refused: multiple statements are not allowed; send one statement per query call")
    while i < n:
        ch = sql[i]
        if quote:
            if ch == "\\" and quote != "`":
                i += 2
                continue
            if ch == quote:
                if i + 1 < n and sql[i + 1] == quote:
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch == "#" or (sql.startswith("--", i) and (i + 2 >= n or sql[i + 2].isspace())):
            end = sql.find("\n", i)
            i = n if end < 0 else end + 1
            continue
        if sql.startswith("/*", i):
            if ended and sql.startswith(("/*!", "/*+"), i):  # executable comments are code
                raise multiple
            end = sql.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        if ch == ";":
            ended = True
        elif not ch.isspace():
            if ended:
                raise multiple
            content = True
            if ch in "'\"`":
                quote = ch
        i += 1
    if not content:
        raise refuse("refused: empty statement")
