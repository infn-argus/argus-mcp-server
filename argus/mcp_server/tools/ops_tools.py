from __future__ import annotations

import dataclasses
from typing import Any

from argus.core.context import AppContext
from argus.core.errors import ValidationError
from argus.mcp_server.tools.registry import ToolDefinition

_SEARCH_PVS_SCHEMA = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "PV name pattern, tag, or property to search for."},
        "limit": {"type": "integer", "description": "Maximum number of results to return."},
    },
    "required": ["query"],
}

_NAMESPACE_SCHEMA = {
    "type": "object",
    "properties": {
        "namespace": {"type": "string", "description": "Kubernetes namespace. Defaults to the configured default."},
    },
    "required": [],
}

_RESTART_IOC_SCHEMA = {
    "type": "object",
    "properties": {
        "ioc": {"type": "string", "description": "The IOC's name (as deployed, e.g. sbncamera-02), or its pod's name."},
        "action": {"type": "string", "enum": ["restart", "start", "stop"],
                   "description": "restart (default): a new pod. stop: scale it to 0 (its PVs go offline). "
                   "start: sync its ArgoCD Application (or scale to 1 if ArgoCD does not manage it)."},
        "pod_name": {"type": "string", "description": "Restart only: the pod's name (same as ioc)."},
        "namespace": {"type": "string", "description": "Kubernetes namespace; defaults to this beamline's."},
    },
}

_EXECUTE_PROCEDURE_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "description": "The name of the pre-approved operational procedure to run."},
        "params": {"type": "object", "description": "Parameters for the procedure."},
    },
    "required": ["name"],
}


async def _search_pvs(arguments: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
    query = arguments.get("query")
    if not query or not isinstance(query, str):
        raise ValidationError("query cannot be empty and must be a string.")
    channels = await ctx.operations_service.search_pvs(query, limit=arguments.get("limit", 50))
    return {"channels": [dataclasses.asdict(c) for c in channels]}


async def _list_iocs(arguments: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
    pods = await ctx.operations_service.list_iocs(namespace=arguments.get("namespace"))
    return {"iocs": [dataclasses.asdict(p) for p in pods]}


def _caller() -> str:
    from argus.core.jwt_claims import claims
    from argus.core.request_context import current_caller_token
    token = current_caller_token()
    who = (claims(token) or {}).get("preferred_username") if token else None
    return f"argus:{who}" if who else "argus"


async def _restart_ioc(arguments: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
    action = arguments.get("action") or "restart"
    if arguments.get("ioc") or action != "restart":
        if ctx.ioc_control is None:
            raise ValidationError("Starting and stopping IOCs needs Kubernetes, which is not configured here.")
        ioc = arguments.get("ioc") or arguments.get("pod_name")
        return await ctx.ioc_control.run(action, ioc, arguments.get("namespace"), user=_caller())
    pod_name = arguments.get("pod_name")
    namespace = arguments.get("namespace")
    if not pod_name or not isinstance(pod_name, str):
        raise ValidationError("pod_name cannot be empty and must be a string.")
    if not namespace or not isinstance(namespace, str):
        raise ValidationError("namespace cannot be empty and must be a string.")

    accepted = await ctx.operations_service.restart_ioc(pod_name, namespace)
    return {"restarted": accepted, "pod_name": pod_name, "namespace": namespace}


async def _execute_procedure(arguments: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
    name = arguments.get("name")
    if not name or not isinstance(name, str):
        raise ValidationError("name cannot be empty and must be a string.")
    result = await ctx.operations_service.execute_procedure(name, arguments.get("params", {}))
    return {"result": result}


async def _machine_summary(arguments: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
    summary = await ctx.operations_service.machine_summary(namespace=arguments.get("namespace"))
    return dataclasses.asdict(summary)


async def _describe_restart_ioc(arguments: dict[str, Any], ctx: AppContext) -> str:
    action = arguments.get("action") or "restart"
    if (arguments.get("ioc") or action != "restart") and ctx.ioc_control is not None:
        # Raises when the action is refused (self-healing app, already stopped...): nothing to confirm then.
        return await ctx.ioc_control.preview(action, arguments.get("ioc") or arguments.get("pod_name"),
                                             arguments.get("namespace"))
    where = f" in namespace {arguments['namespace']}" if arguments.get("namespace") else ""
    return f"Restart the IOC pod {arguments.get('pod_name')}{where} (its PVs go offline until it is back)."


def _describe_procedure(arguments: dict[str, Any]) -> str:
    params = f" with parameters {arguments['params']}" if arguments.get("params") else ""
    return f"Run the operational procedure {arguments.get('name')!r}{params}."


TOOLS = [
    ToolDefinition(
        name="search_pvs",
        description=(
            "DO NOT use this to discover devices, IOCs, zones, or device types (e.g. 'magnets in BTF1', "
            "'what quadrupoles exist') — use list_beamline_devices for that, every time, first. Only use "
            "search_pvs when a specific PV name/tag/property is already what's being asked about (e.g. "
            "'find the PV for QUATB002's current readback'). ChannelFinder's channel naming/tagging does "
            "not correspond to device-type words like 'magnet' or 'quadrupole', so using this tool for "
            "discovery returns wrong/empty results — it searches PVs already registered in ChannelFinder "
            "by name pattern, tag, or property, nothing else."
        ),
        input_schema=_SEARCH_PVS_SCHEMA,
        handler=_search_pvs,
    ),
    ToolDefinition(
        name="list_iocs",
        description=(
            "List running IOCs and their Kubernetes pod status. Each entry's `ioc` is the IOC's name - the one "
            "to pass to other tools (inspect_pod, check_connectivity, find_leftover_iocs); `name` is its pod "
            "(an IOC run as a StatefulSet gets a '-0' suffix). An IOC name is not a device or PV name: an "
            "IOC serves devices whose PVs are <prefix>:<device>:... - use list_beamline_devices or "
            "search_pvs to find them."
        ),
        input_schema=_NAMESPACE_SCHEMA,
        handler=_list_iocs,
    ),
    ToolDefinition(
        name="restart_ioc",
        description=(
            "Restart, stop or start an IOC, without changing the beamline repo. action restart (default): a new "
            "pod. stop: scale its StatefulSet/Deployment to 0 - refused when its ArgoCD Application self-heals "
            "(ArgoCD would start it again). start: sync its ArgoCD Application to the repo's target revision, "
            "which also brings back the replicas a stop removed (an IOC ArgoCD does not manage is scaled to 1). "
            "Give the IOC's name as ioc."
        ),
        input_schema=_RESTART_IOC_SCHEMA,
        handler=_restart_ioc,
        writes=True,
        describe=_describe_restart_ioc,
    ),
    ToolDefinition(
        name="machine_summary",
        description="High-level machine-wide summary: IOC health counts and recent alarm count.",
        input_schema=_NAMESPACE_SCHEMA,
        handler=_machine_summary,
    ),
    ToolDefinition(
        name="execute_procedure",
        description="Run a named, pre-approved operational procedure.",
        input_schema=_EXECUTE_PROCEDURE_SCHEMA,
        handler=_execute_procedure,
        writes=True,
        describe=_describe_procedure,
    ),
]
