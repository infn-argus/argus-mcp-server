"""Tool registration and the single error->structured-response dispatch boundary.

MCP tools orchestrate services; they never contain business logic themselves.
Every handler is `async def handler(arguments: dict, ctx: AppContext) -> dict`
returning the fields to merge into `{"status": "success", ...}` — the registry
takes care of JSON encoding, exceptions, and request-id/logging scope.
"""

from __future__ import annotations

import html
import json
import math
import uuid
import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import structlog
from mcp.types import EmbeddedResource, TextContent, TextResourceContents, Tool

from argus.core.context import AppContext
from argus.core.errors import ArgusError
from argus.core.redact import redact
from argus.core.request_context import current_caller_token, request_scope, writes_need_confirmation
from argus.mcp_server.confirmation import CONFIRMATION_ARG, ConfirmationStore, caller_key

logger = structlog.get_logger(__name__)

ToolHandler = Callable[[dict[str, Any], AppContext], Awaitable[dict[str, Any]]]

_CONFIRM_NOTE = (
    " This tool WRITES. It runs in two steps: call it first WITHOUT confirmation_id - nothing is changed, "
    "and you get a preview and a confirmation_id. Show the user the preview in plain words and ask them "
    "to confirm. Only after the user explicitly says yes, call it again with exactly the same arguments "
    "plus that confirmation_id. Never confirm on the user's behalf, and never call it to read anything."
)
_CONFIRM_PROPERTY = {
    "type": "string",
    "description": "Only on the second call, after the user explicitly confirmed the preview: the "
    "confirmation_id the first call returned.",
}
# For clients that asked for confirmation (X-Argus-Confirm-Writes): the code is shown to the person
# only, in a confirmation card, and the model gets it only from their reply (confirmation.py).
_CODE_NOTE = (
    " This tool WRITES. It runs in two steps: call it first WITHOUT confirmation_id - nothing is changed: "
    "the user is shown the action and a 6-digit confirmation code, which you cannot see. Ask them to reply "
    "with the code to confirm. Only when their reply contains a code, call it again with exactly the same "
    "arguments plus confirmation_id = that code. Never invent or guess a code, and never call it to read "
    "anything."
)
_CODE_PROPERTY = {
    "type": "string",
    "description": "Only on the second call: the 6-digit code the user typed in their reply.",
}


# A handler may return this key with a list of extra MCP content items
# (EmbeddedResource...) to send after its JSON answer.
ATTACHMENTS_KEY = "_attachments"


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: ToolHandler
    # State-changing (a PV write, a pod restart, a logbook entry...): subject
    # to two-step confirmation for clients that ask for it (confirmation.py).
    writes: bool = False
    # Plain-language preview of what a call would do, shown to the user
    # before they confirm; defaults to the tool name and its arguments. It may
    # take (arguments, ctx) and be async, to show what will really happen
    # (e.g. the PVs a configuration will get) - and an ArgusError it raises
    # stops the call before any confirmation is asked for.
    describe: Callable[..., str | Awaitable[str]] | None = None
    # Confirm in two steps for EVERY client, not only those asking for it -
    # for writes whose blast radius is the whole machine (restoring a
    # snapshot), where a client without its own gate must not get one-shot.
    always_confirm: bool = False

    def needs_confirmation(self, client_confirms_writes: bool) -> bool:
        return self.writes and (client_confirms_writes or self.always_confirm)

    def as_mcp_tool(self, confirm_writes: bool = False) -> Tool:
        if not self.needs_confirmation(confirm_writes):
            return Tool(name=self.name, description=self.description, inputSchema=self.input_schema)
        schema = dict(self.input_schema)
        prop, note = (_CODE_PROPERTY, _CODE_NOTE) if confirm_writes else (_CONFIRM_PROPERTY, _CONFIRM_NOTE)
        schema["properties"] = {**schema.get("properties", {}), CONFIRMATION_ARG: prop}
        return Tool(name=self.name, description=self.description + note, inputSchema=schema)

    async def preview(self, arguments: dict[str, Any], ctx: AppContext) -> str:
        if self.describe is None:
            shown = ", ".join(f"{k}={v!r}" for k, v in arguments.items())
            return f"{self.name}({shown})"
        takes_ctx = len(inspect.signature(self.describe).parameters) > 1
        result = self.describe(arguments, ctx) if takes_ctx else self.describe(arguments)
        return await result if inspect.isawaitable(result) else result


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolDefinition] = {}
        self.confirmations = ConfirmationStore()

    def register(self, tool: ToolDefinition) -> None:
        if tool.name in self._tools:
            raise ValueError(f"Tool '{tool.name}' is already registered")
        self._tools[tool.name] = tool

    def register_many(self, tools: list[ToolDefinition]) -> None:
        for tool in tools:
            self.register(tool)

    def list_tools(self, confirm_writes: bool = False) -> list[Tool]:
        """The tools; write tools gain the confirmation_id argument when the client confirms writes."""
        return [tool.as_mcp_tool(confirm_writes) for tool in self._tools.values()]

    async def dispatch(
        self,
        name: str,
        arguments: dict[str, Any],
        ctx: AppContext,
        *,
        correlation: dict[str, str] | None = None,
    ) -> list[TextContent | EmbeddedResource]:
        tool = self._tools.get(name)
        if tool is None:
            return [_error_response("unknown_tool", f"Unknown tool: {name}")]

        with request_scope(extra=correlation):
            structlog.contextvars.bind_contextvars(tool=name)
            try:
                if tool.needs_confirmation(writes_need_confirmation()):
                    gate = await self._confirmation_gate(tool, arguments, ctx, correlation)
                    if gate is not None:
                        return gate
                    arguments = {k: v for k, v in arguments.items() if k != CONFIRMATION_ARG}
                result = await tool.handler(arguments, ctx)
                # Extra MCP content (e.g. a ui:// chart page) rides after the JSON,
                # which stays first: clients and tests read response[0] as the answer.
                attachments = result.pop(ATTACHMENTS_KEY, None) if isinstance(result, dict) else None
                return [_success_response(result), *(attachments or [])]
            except ArgusError as exc:
                logger.warning("tool_error", code=exc.code, error=str(exc))
                return [_error_response(exc.code, str(exc))]
            except NotImplementedError as exc:
                logger.info("tool_not_implemented", error=str(exc))
                return [_error_response("not_implemented", str(exc))]
            except Exception:
                logger.exception("tool_unexpected_error")
                return [_error_response("internal_error", "An internal error occurred.")]
            finally:
                structlog.contextvars.unbind_contextvars("tool")


    async def _confirmation_gate(
        self, tool: ToolDefinition, arguments: dict[str, Any], ctx: AppContext, correlation: dict[str, str] | None
    ) -> list[TextContent | EmbeddedResource] | None:
        """None when this call carries a valid confirmation; otherwise the response that stands in for it."""
        caller = caller_key(current_caller_token(), correlation)
        confirmation_id = arguments.get(CONFIRMATION_ARG)
        call_args = {k: v for k, v in arguments.items() if k != CONFIRMATION_ARG}
        if confirmation_id in (None, ""):
            action = await tool.preview(call_args, ctx)  # may raise: nothing to confirm then
            # A client that asked for confirmation shows cards (LibreChat): the code goes to the person.
            person_only = writes_need_confirmation()
            issued = self.confirmations.issue(tool.name, call_args, caller, code=person_only)
            logger.info("write_confirmation_requested", person_only=person_only)
            if person_only:
                return [
                    _json_response({
                        "status": "confirmation_required",
                        "action": action,
                        "tool": tool.name,
                        "arguments": call_args,
                        "expires_in_seconds": int(self.confirmations.ttl),
                        "next_step": (
                            "Nothing has been changed. The user is shown a confirmation card with this action "
                            "and a 6-digit code; you cannot see the code. Place the card's UI resource marker "
                            "in your reply, say in plain words what will happen, and ask the user to reply with "
                            "the code to confirm (or to ignore it to cancel). Then stop and wait for their "
                            f"reply. Only if it contains a code, call {tool.name} again with exactly the same "
                            f"arguments plus {CONFIRMATION_ARG} = that code. Never invent or guess a code."
                        ),
                    }),
                    confirmation_card(tool.name, action, issued, int(self.confirmations.ttl)),
                ]
            return [_json_response(
                {
                    "status": "confirmation_required",
                    "action": action,
                    "tool": tool.name,
                    "arguments": call_args,
                    CONFIRMATION_ARG: issued,
                    "expires_in_seconds": int(self.confirmations.ttl),
                    "next_step": (
                        "Nothing has been changed. Show the user the action above and ask them to confirm. "
                        f"Only if they explicitly agree, call {tool.name} again with exactly the same "
                        f"arguments plus {CONFIRMATION_ARG}=\"{issued}\"."
                    ),
                }
            )]
        problem = self.confirmations.redeem(str(confirmation_id), tool.name, call_args, caller)
        if problem is not None:
            logger.warning("write_confirmation_rejected", reason=problem)
            return [_error_response("confirmation_invalid", problem)]
        logger.info("write_confirmed")
        return None


# Tells the chat the page's height, so it shows all of it (MCP-UI "ui-size-change"). Repeated: on load, a
# few times after (the host may start listening late), and whenever the content's size changes.
_SIZE_SCRIPT = """<script>
function size(){try{parent.postMessage({type:"ui-size-change",payload:{height:Math.ceil(document.body.getBoundingClientRect().height)}},"*")}catch(e){}}
size();window.addEventListener("load",size);[100,400,1200,3000].forEach(function(t){setTimeout(size,t)});
if(window.ResizeObserver){new ResizeObserver(size).observe(document.body)}
</script>"""


def confirmation_card(tool: str, action: str, code: str, ttl_seconds: int) -> EmbeddedResource:
    """The confirmation shown to the person: what will happen, and the code to type back to confirm it.
    A ui:// page, so the chat renders it and the model never reads it."""
    minutes = max(1, ttl_seconds // 60)
    # LibreChat starts a card at 150 px and grows it on ui-size-change - but only once it listens, which
    # can be after the page's first message: the card says its size again when loaded and when it changes
    # (_SIZE_SCRIPT). The code still comes first, so it shows even at 150 px.
    page = f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Confirm {html.escape(tool)}</title>
<style>body{{margin:0;font-family:system-ui,sans-serif;background:#fff8e6;color:#222}}
.c{{padding:10px 16px;border-left:5px solid #e0a000}}
.t{{display:flex;align-items:baseline;gap:14px;flex-wrap:wrap;margin:0 0 4px}}
.k{{font:700 26px ui-monospace,monospace;letter-spacing:5px}}.h{{font-size:14px;font-weight:600}}
.n{{font-size:12px;color:#555;margin:0 0 8px}}.a{{font-size:13px;line-height:1.35;margin:0;white-space:pre-wrap}}</style></head>
<body><div class="c">
<div class="t"><span class="h">To confirm, reply with this code:</span>
<span class="k" data-confirmation-code="{code}">{code[:3]} {code[3:]}</span></div>
<p class="n">ARGUS asks you to confirm the change below. To cancel, just don't send the code. It is valid for {minutes} minutes, only for this exact change.</p>
<p class="a">{html.escape(action)}</p>
</div>{_SIZE_SCRIPT}</body></html>"""
    return EmbeddedResource(
        type="resource",
        resource=TextResourceContents(uri=f"ui://argus/confirm/{uuid.uuid4().hex}", mimeType="text/html", text=page),
    )


def _json_response(payload: dict[str, Any]) -> TextContent:
    text = json.dumps(_sanitize(payload), indent=2, default=_json_default, allow_nan=False)
    return TextContent(type="text", text=text)


def _json_default(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if hasattr(value, "__dict__"):
        return redact(value.__dict__)
    return redact(str(value))


def _sanitize(value: Any) -> Any:
    """Recursively replace NaN/Infinity with None — not valid JSON, would break strict parsers."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(v) for v in value]
    return value


def _success_response(result: dict[str, Any]) -> TextContent:
    # Credentials found in a repo or a log are hidden here, once for every tool. Confirmation previews are
    # not touched: the person must see exactly what they approve, and it is their own request.
    payload = redact(_sanitize({"status": "success", **result}))
    text = json.dumps(payload, indent=2, default=_json_default, allow_nan=False)
    return TextContent(type="text", text=text)


def _error_response(code: str, message: str) -> TextContent:
    payload = {"status": "error", "code": code, "message": redact(message)}
    return TextContent(type="text", text=json.dumps(payload, indent=2))
