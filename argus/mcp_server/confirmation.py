"""Two-step confirmation for write tools.

LibreChat (v0.8.7) has no way to ask the user before an MCP tool runs - no
approval setting, no MCP elicitation - so a model can write the moment it
decides to (it once posted a "TEST" logbook entry while saying it would search
the logbook). For clients that ask for it (X-Argus-Confirm-Writes, see
correlation.py), ARGUS enforces the pause itself:

1. A write tool called without ``confirmation_id`` does nothing. It answers
   ``confirmation_required`` with a plain-language preview of the action and a
   one-time ``confirmation_id``.
2. Only the same tool, called again with the same arguments plus that id, by
   the same caller, within CONFIRMATION_TTL_SECONDS, runs. The id is consumed.

This rules out one-shot writes and makes every write show the user what is
about to happen.

For those clients the id is a 6-digit code shown to the PERSON only, in a
small confirmation card (an MCP "ui://" page: LibreChat renders it in the
chat and gives the model only a marker for it, never its contents - the same
path as the charts). The model learns the code only when the person types it
back, so it cannot confirm its own preview: on BTF a model did exactly that,
previewing and confirming a logbook entry in one answer (2026-12-03).

A tool that confirms for every client (always_confirm) still answers a
client that didn't ask for confirmation - one that may show no cards, like
the voice agent - with an id the model sees; there the tool descriptions tell
it to ask, and the voice agent keeps its own operator gate.

Pending confirmations live in memory: a restart simply makes the model ask
again. One ARGUS replica per deployment, so no shared store is needed.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from dataclasses import dataclass
from typing import Any

from argus.core.jwt_claims import subject as jwt_subject

CONFIRMATION_TTL_SECONDS = 600
CONFIRMATION_ARG = "confirmation_id"


def arguments_digest(tool: str, arguments: dict[str, Any]) -> str:
    """A stable fingerprint of exactly what is to be written."""
    canonical = json.dumps(
        {"tool": tool, "arguments": {k: v for k, v in arguments.items() if k != CONFIRMATION_ARG}},
        sort_keys=True,
        default=str,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def caller_key(caller_token: str | None, correlation: dict[str, str] | None) -> str:
    """Who is confirming: LibreChat's user id, else the person their forwarded token is for, else a hash
    of the token, else nobody in particular. Never the token itself: it is refreshed every few minutes,
    and a preview made with one token must be confirmable with the next."""
    user_id = (correlation or {}).get("user_id")
    if user_id:
        return f"user:{user_id}"
    person = jwt_subject(caller_token)
    if person:
        return "sub:" + hashlib.sha256(person.encode()).hexdigest()[:32]
    if caller_token:
        return "token:" + hashlib.sha256(caller_token.encode()).hexdigest()[:32]
    return "anonymous"


CODE_DIGITS = 6
# Wrong codes a caller may try before all their pending confirmations are dropped:
# a person mistypes once or twice; a model guessing would go on.
MAX_WRONG_CODES = 5


def normalize_code(value: Any) -> str:
    """A code as the person typed it or the model passed it: "482 913", "482-913", or the number 82913
    (a JSON number loses the leading zero) are all "482913" / "082913". Anything else is returned as is."""
    text = str(value).strip()
    digits = text.replace(" ", "").replace("-", "")
    if digits.isdigit() and len(digits) <= CODE_DIGITS:
        return digits.zfill(CODE_DIGITS)
    return text


@dataclass
class _Pending:
    digest: str
    caller: str
    expires_at: float


class ConfirmationStore:
    def __init__(self, ttl: float = CONFIRMATION_TTL_SECONDS) -> None:
        self._ttl = ttl
        self._pending: dict[str, _Pending] = {}
        self._wrong: dict[str, int] = {}

    def _prune(self, now: float) -> None:
        for key in [k for k, p in self._pending.items() if p.expires_at <= now]:
            del self._pending[key]

    def issue(self, tool: str, arguments: dict[str, Any], caller: str, *, code: bool = False) -> str:
        """A one-time id for exactly this call; with code=True a 6-digit code, for a person to read and type."""
        now = time.monotonic()
        self._prune(now)
        while True:
            if code:
                confirmation_id = f"{secrets.randbelow(10 ** CODE_DIGITS):0{CODE_DIGITS}d}"
            else:
                confirmation_id = "confirm-" + secrets.token_urlsafe(9)
            if confirmation_id not in self._pending:
                break
        self._pending[confirmation_id] = _Pending(arguments_digest(tool, arguments), caller, now + self._ttl)
        return confirmation_id

    def redeem(self, confirmation_id: str, tool: str, arguments: dict[str, Any], caller: str) -> str | None:
        """Consume the id. None if it matches; otherwise why it doesn't (the id stays unusable either way)."""
        now = time.monotonic()
        self._prune(now)
        confirmation_id = normalize_code(confirmation_id)
        pending = self._pending.pop(confirmation_id, None)
        if pending is None:
            wrong = self._wrong.get(caller, 0) + 1
            self._wrong[caller] = wrong
            if wrong >= MAX_WRONG_CODES:
                for key in [k for k, p in self._pending.items() if p.caller == caller]:
                    del self._pending[key]
                self._wrong.pop(caller, None)
                return ("too many wrong confirmation codes: every pending confirmation of this user was "
                        "cancelled. Nothing was done. Never guess a code - call the tool again without "
                        "confirmation_id for a new preview, and ask the user for the code it shows them")
            return ("unknown or expired confirmation_id - use only the code the user typed; if they have none, "
                    "call the tool again without it to get a new one")
        if pending.caller != caller:
            if caller == "anonymous":
                # LibreChat stops sending the user's AAI token once it expires, which can happen in the
                # middle of one answer: the same person, not someone else.
                return (
                    "no sign-in came with this call (the user's sign-in token has probably expired during this "
                    "answer), so nothing was done. Do not retry now: tell the user, and ask them to send the "
                    "request again in a new message (that renews the sign-in)"
                )
            return "this confirmation_id was issued to another user"
        if pending.digest != arguments_digest(tool, arguments):
            return (
                "the arguments differ from the ones that were confirmed - call the tool again without "
                "confirmation_id to preview and confirm the new ones"
            )
        self._wrong.pop(caller, None)
        return None

    @property
    def ttl(self) -> float:
        return self._ttl
