from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone
from typing import Any

from argus.core.context import AppContext
from argus.core.errors import ValidationError
from argus.core.excerpt import MAX_CHARS, Group, LogLine, group_lines, shorten
from argus.core.json_text import nested_length
from argus.core.redact import redact_text
from argus.mcp_server.tools.registry import ToolDefinition

_GET_LOGS_SCHEMA = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "Search query (Elasticsearch query_string syntax)."},
        "index": {"type": "string", "description": "Index to search. Defaults to the configured default index."},
        "limit": {"type": "integer", "description": "Maximum number of log records to return."},
    },
    "required": ["query"],
}

_SEARCH_POD_LOGS_SCHEMA = {
    "type": "object",
    "properties": {
        "namespace": {
            "type": "string",
            "description": "Kubernetes namespace to search. Omit to search across all namespaces.",
        },
        "pod": {
            "type": "string",
            "description": "Exact pod name to search. Omit to search across all pods matching the other filters.",
        },
        "container": {"type": "string", "description": "Exact container name to search."},
        "query": {"type": "string", "description": "Free-text substring filter applied to log lines."},
        "since_minutes": {
            "type": "integer",
            "description": "How far back to search, in minutes. Defaults to 60.",
        },
        "limit": {
            "type": "integer",
            "description": "Maximum number of log lines to read, newest first. Defaults to 200.",
        },
        "every_line": {
            "type": "boolean",
            "description": (
                "true shows every line on its own instead of grouping similar ones - to follow a value or an "
                "exact sequence of events. Use it with a pod and a short since_minutes. Defaults to false."
            ),
        },
    },
    "required": [],
}


async def _get_logs(arguments: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
    query = arguments.get("query")
    if not query or not isinstance(query, str):
        raise ValidationError("query cannot be empty and must be a string.")

    limit = arguments.get("limit", 100)
    records = await ctx.history_service.get_logs(query, index=arguments.get("index"), limit=limit)
    return {"logs": [dataclasses.asdict(r) for r in records]}


async def _search_pod_logs(arguments: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
    since_minutes = arguments.get("since_minutes", 60)
    since = datetime.now(timezone.utc) - timedelta(minutes=since_minutes)
    limit = arguments.get("limit", 200)
    query = arguments.get("query")
    every_line = arguments.get("every_line", False)
    if not isinstance(every_line, bool):
        raise ValidationError("every_line must be true or false.")
    entries = await ctx.history_service.search_pod_logs(
        namespace=arguments.get("namespace"),
        pod=arguments.get("pod"),
        container=arguments.get("container"),
        query=query,
        since=since,
        limit=limit,
    )
    # Credentials are hidden before lines are cut: half a token would not be recognised.
    lines = [LogLine(e.timestamp, (e.namespace, e.pod, e.container), redact_text(e.line)) for e in entries]
    result = _shown_logs(group_lines(lines, similar=not every_line), query)
    if limit and len(entries) >= limit:
        result["older_lines_not_read"] = (
            f"Only the newest {len(entries)} lines were read, back to {entries[-1].timestamp.isoformat()}. "
            "There may be older ones: raise limit, or narrow by pod or query, before saying when something began."
        )
    return {"lines_read": len(entries), **result}


def _shown_logs(groups: list[Group], query: str | None) -> dict[str, Any]:
    """The groups by pod, newest first, as many as fit - and what did not fit."""
    sources: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    size = 0
    shown = 0
    for group in groups:
        entry: dict[str, Any] = {"time": group.last.isoformat(timespec="milliseconds"),
                                 "line": shorten(group.line, query)}
        if group.count > 1:
            entry["similar_lines"] = group.count
            entry["first_time"] = group.first.isoformat(timespec="milliseconds")
            if differences := group.differences():
                entry["values_that_differ"] = differences
        size += nested_length(entry, 4)
        if group.source not in sources:
            size += nested_length(dict.fromkeys(("namespace", "pod", "container"), "") | {"lines": []}, 2)
            size += sum(len(name or "") for name in group.source)
        if shown and size > MAX_CHARS:
            break
        sources.setdefault(group.source, []).append(entry)
        shown += 1
    result: dict[str, Any] = {
        "logs": [
            {"namespace": namespace, "pod": pod, "container": container, "lines": lines}
            for (namespace, pod, container), lines in sources.items()
        ]
    }
    if left := groups[shown:]:
        pods = list(dict.fromkeys(g.source[1] for g in left))
        result["not_shown"] = {
            "lines": sum(g.count for g in left),
            "pods": pods[:30] + ([f"and {len(pods) - 30} more"] if len(pods) > 30 else []),
            "note": "Too long to show. Ask again with one of these pods, or with a query, before concluding "
                    "anything about them.",
        }
    return result


TOOLS = [
    ToolDefinition(
        name="get_logs",
        description=(
            "Search historical application/IOC logs in Elasticsearch — a separate system from live "
            "Kubernetes pod logs, use search_pod_logs instead for pod/container log history."
        ),
        input_schema=_GET_LOGS_SCHEMA,
        handler=_get_logs,
    ),
    ToolDefinition(
        name="search_pod_logs",
        description=(
            "Search Kubernetes pod log history in Loki (7-day retention, survives pod restarts) by "
            "namespace/pod/container and an optional free-text filter. Defaults to the last 60 minutes "
            "across all namespaces/pods when no filters are given — pass at least namespace or pod to "
            "narrow it down for anything but a broad 'what's been happening lately' sweep. Lines are grouped "
            "by pod, newest first. Similar lines are shown once, the newest, with how many there were "
            "(similar_lines), since when, and the parts that differ between them (values_that_differ: ports, "
            "devices, readings). not_shown and older_lines_not_read say what is missing: never report the "
            "absence of an error without looking at them. For a "
            "specific device/IOC's own recent logs, prefer diagnose_device instead — it already "
            "resolves the device's pod automatically and includes this alongside live PVs, ArgoCD "
            "state, and history in one call."
        ),
        input_schema=_SEARCH_POD_LOGS_SCHEMA,
        handler=_search_pod_logs,
    ),
]
