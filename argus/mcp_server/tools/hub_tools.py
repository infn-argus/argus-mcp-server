"""The ARGUS Knowledge Hub workspaces this server asks in, and where things physically are.

Registered only when the hub is configured (KNOWLEDGE_HUB_URL and
KNOWLEDGE_HUB_TOKEN): list_beamline_devices, search_documentation and the
logbook reads fan out across these workspaces, and list_beamline_devices
takes one of their ids to narrow to it. where_is asks the hub's own tool and
passes on the floor-plan page it sends, which the chat shows the person.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from mcp.types import EmbeddedResource, TextResourceContents

from argus.core.context import AppContext
from argus.core.errors import ProviderUnconfiguredError
from argus.mcp_server.tools.registry import ATTACHMENTS_KEY, ToolDefinition


def _hub(ctx: AppContext):
    hub = ctx.knowledge_hub
    if hub is None or not hub.is_configured():
        raise ProviderUnconfiguredError(
            "The ARGUS Knowledge Hub is not configured (set KNOWLEDGE_HUB_URL and KNOWLEDGE_HUB_TOKEN)."
        )
    return hub


def _pages(parts: list[dict[str, Any]]) -> list[EmbeddedResource]:
    """The hub's ui:// pages, as MCP content to send on; anything else it sent is left out."""
    pages = []
    for part in parts:
        res = part.get("resource") if part.get("type") == "resource" else None
        if isinstance(res, dict) and str(res.get("uri", "")).startswith("ui://") and res.get("text"):
            pages.append(EmbeddedResource(type="resource", resource=TextResourceContents(
                uri=res["uri"], mimeType=res.get("mimeType") or "text/html", text=res["text"])))
    return pages


async def _where_is(arguments: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
    hub = _hub(ctx)
    args = {"uid_or_key": str(arguments["uid_or_key"])}
    if arguments.get("relative_to"):
        args["relative_to"] = str(arguments["relative_to"])
    # The record is in one workspace: the first, in the configured order, that finds it answers.
    for ws in await hub.workspace_ids(arguments.get("workspace")):
        found, parts = await hub.call_tool_parts("where_is", args, workspace=ws)
        if isinstance(found, dict) and found.get("found"):
            out = {"workspace": ws, **found}
            pages = _pages(parts)
            if pages:
                out["floor_plan_page"] = (
                    "The floor plan, with them marked, is shown to the person under your answer: say so in "
                    "one line and don't describe the picture."
                )
                out[ATTACHMENTS_KEY] = pages
            return out
    return {"found": False, "looked_for": args["uid_or_key"]}


async def _list_knowledge_hub_workspaces(arguments: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
    hub = _hub(ctx)
    workspaces = await hub.list_workspaces()
    return {
        "workspaces": [dataclasses.asdict(w) for w in workspaces],
        "restricted_to": hub.configured_workspaces() or None,
    }


TOOLS = [
    ToolDefinition(
        name="list_knowledge_hub_workspaces",
        description=(
            "The ARGUS Knowledge Hub workspaces this server reads devices, documentation and logbook "
            "entries from (id, name, whether it is a shared catalogue). Searches already cover all of "
            "them; call this only to say where an answer came from or to narrow list_beamline_devices "
            "to one workspace."
        ),
        input_schema={"type": "object", "properties": {}, "required": []},
        handler=_list_knowledge_hub_workspaces,
    ),
    ToolDefinition(
        name="where_is",
        description=(
            "Where a device or other object physically is, from the ARGUS Knowledge Hub: the places it is in, "
            "nearest first (rack, room, floor, building), and the floor plan it is on - its own point or its "
            "rack's. With relative_to (other objects, comma-separated keys), where they are too and "
            "how far from the first and which way, said as '<other> is N m <direction> of <first>': keep that "
            "direction as it is. When they are on a floor plan, the plan with them marked is shown to the "
            "person under your answer. Say when a point is the rack's rather than the object's own. It takes "
            "the hub's key or uid, not a device name: get them from list_beamline_devices first (its `link` "
            "holds the key)."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "uid_or_key": {"type": "string", "description": "The object's key or uid in the hub (not its name)"},
                "relative_to": {"type": "string", "description": "Other objects' keys or uids, comma-separated"},
                "workspace": {"type": "string", "description": "Ask only in this workspace (list_knowledge_hub_workspaces)"},
            },
            "required": ["uid_or_key"],
        },
        handler=_where_is,
    ),
]
