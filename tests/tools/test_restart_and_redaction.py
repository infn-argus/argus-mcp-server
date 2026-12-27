"""restart_ioc for services, and hidden credentials, end to end through the registry."""

import dataclasses

from argus.core.context import AppContext
from argus.core.redact import HIDDEN
from argus.core.request_context import confirm_writes_scope
from argus.mcp_server.server import build_registry
from argus.mcp_server.tools.registry import ToolDefinition, ToolRegistry
from argus.providers.kubernetes.exceptions import KubernetesError
from tests.confirm import card_code, payload
from tests.services.test_ioc_control import _service


def _with_control(app_context: AppContext):
    control, k8s = _service()
    return dataclasses.replace(app_context, ioc_control=control), k8s


async def test_a_pod_name_no_longer_skips_the_checks(app_context: AppContext):
    ctx, k8s = _with_control(app_context)
    registry = build_registry()
    refused = payload(await registry.dispatch("restart_ioc", {"pod_name": "argus-argus-mcp", "namespace": "sparc"}, ctx))
    assert refused["code"] == "ioc_control_refused" and "ARGUS itself" in refused["message"]
    unknown = payload(await registry.dispatch("restart_ioc", {"pod_name": "kafka-broker-0", "namespace": "sparc"}, ctx))
    assert unknown["code"] == "ioc_control_refused"
    assert k8s.deleted == []
    done = payload(await registry.dispatch("restart_ioc", {"pod_name": "gateway-0", "namespace": "sparc"}, ctx))
    assert done["status"] == "success" and k8s.deleted == ["gateway-0"]


async def test_a_service_restart_waits_for_the_code_of_the_person(app_context: AppContext):
    ctx, k8s = _with_control(app_context)
    registry = build_registry()
    with confirm_writes_scope(True):
        response = await registry.dispatch("restart_ioc", {"ioc": "gateway"}, ctx)
        assert "Restart service gateway" in payload(response)["action"] and k8s.deleted == []
        code = card_code(response)
        assert code not in response[0].text
        payload(await registry.dispatch("restart_ioc", {"ioc": "gateway", "confirmation_id": code}, ctx))
    assert k8s.deleted == ["gateway-0"]


async def test_restart_without_kubernetes_is_a_clear_error(app_context: AppContext):
    ctx = dataclasses.replace(app_context, ioc_control=None)
    out = payload(await build_registry().dispatch("restart_ioc", {"ioc": "gateway"}, ctx))
    assert out["status"] == "error" and "Kubernetes" in out["message"]


async def test_every_tool_result_and_error_hides_credentials(app_context: AppContext):
    async def history(arguments, ctx):
        return {"diff": "+  password: hunter2\n+  secretName: olog-tls", "rows": [{"token": "abcdef"}]}

    async def broken(arguments, ctx):
        raise KubernetesError("cannot reach https://argus:hunter2@git.example.org")

    registry = ToolRegistry()
    registry.register(ToolDefinition("history", "", {"type": "object", "properties": {}}, history))
    registry.register(ToolDefinition("broken", "", {"type": "object", "properties": {}}, broken))
    out = payload(await registry.dispatch("history", {}, app_context))
    assert out["diff"] == f"+  password: {HIDDEN}\n+  secretName: olog-tls" and out["rows"] == [{"token": HIDDEN}]
    error = payload(await registry.dispatch("broken", {}, app_context))
    assert "hunter2" not in error["message"] and "git.example.org" in error["message"]
