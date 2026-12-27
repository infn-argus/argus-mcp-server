from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from argus.services.ioc_control import IocControlError, IocControlService


@dataclass
class Workload:
    kind: str
    name: str
    instance: str
    replicas: int
    ready_replicas: int
    argocd_app: str | None
    chart: str | None = "ioc-chart"
    selector: dict = field(default_factory=dict)


@dataclass
class Pod:
    name: str


def _app(name, dest="sparc", self_heal=False, phase=None):
    sync = {"automated": {"prune": True, "selfHeal": True}} if self_heal else {}
    return {"metadata": {"name": name}, "spec": {"destination": {"namespace": dest}, "syncPolicy": sync},
            "status": {"sync": {"status": "Synced"}, "health": {"status": "Healthy"},
                       **({"operationState": {"phase": phase}} if phase else {})}}


class K8s:
    def __init__(self, workloads, apps):
        self.workloads, self.apps = workloads, apps
        self.scaled, self.synced, self.deleted, self.selectors = [], [], [], []

    async def list_ioc_workloads(self, ns):
        return [w for w in self.workloads if w.chart == "ioc-chart"]

    async def list_service_workloads(self, ns):
        return [w for w in self.workloads if w.chart != "ioc-chart"]

    async def get_argocd_application(self, name, ns):
        return self.apps.get(name)

    async def scale_ioc_workload(self, kind, name, ns, replicas):
        self.scaled.append((name, replicas))

    async def sync_argocd_application(self, name, ns, *, initiated_by):
        self.synced.append((name, initiated_by))

    async def list_iocs(self, ns, *, label_selector=None):
        self.selectors.append(label_selector)
        if label_selector == "app.kubernetes.io/instance=gateway,beamline=sparc":
            return [Pod("gateway-0")]
        return [Pod("sbncamera-02-0")] if "sbncamera-02" in (label_selector or "") else []

    async def restart_pod(self, name, ns):
        self.deleted.append(name)


def _service(**apps):
    workloads = [
        Workload("StatefulSet", "sbncamera-02", "sbncamera-02", 1, 1, "sparc-sbncamera-02-ioc"),
        Workload("StatefulSet", "llrfs01", "llrfs01", 1, 1, "sparc-llrfs01-ioc"),
        Workload("StatefulSet", "handmade", "handmade", 0, 0, None),
        Workload("StatefulSet", "gateway", "gateway", 1, 1, "sparc-gateway-service", "ca-gateway-chart",
                 {"beamline": "sparc", "app.kubernetes.io/instance": "gateway"}),
        Workload("Deployment", "webolog", "webolog", 0, 0, "sparc-webolog-service", "generic-application-chart",
                 {"app.kubernetes.io/instance": "webolog"}),
        Workload("Deployment", "backend", "backend", 1, 1, "sparc-deploy-all", "epik8s-dashboard-backend",
                 {"app.kubernetes.io/name": "epik8s-dashboard-backend"}),
        Workload("Deployment", "argus-argus-mcp", "argus", 1, 1, "sparc-argus-service", "argus-helm-chart",
                 {"app.kubernetes.io/instance": "argus"}),
        Workload("StatefulSet", "elsewhere", "elsewhere", 1, 1, "btf-elsewhere-ioc"),
    ]
    defaults = {"sparc-sbncamera-02-ioc": _app("sparc-sbncamera-02-ioc"),
                "sparc-llrfs01-ioc": _app("sparc-llrfs01-ioc", self_heal=True),
                "sparc-gateway-service": _app("sparc-gateway-service", self_heal=True),
                "sparc-deploy-all": _app("sparc-deploy-all", self_heal=True),
                "btf-elsewhere-ioc": _app("btf-elsewhere-ioc", dest="btf")}
    k8s = K8s(workloads, {**defaults, **apps})
    return IocControlService(k8s, "sparc"), k8s


async def test_stop_scales_to_zero_and_start_syncs_the_app():
    svc, k8s = _service()
    assert "scale StatefulSet sbncamera-02" in await svc.preview("stop", "sbncamera-02")
    await svc.run("stop", "sbncamera-02")
    assert k8s.scaled == [("sbncamera-02", 0)]
    await svc.run("start", "sbncamera-02-0", user="argus:jdoe")        # a pod name finds its IOC
    assert k8s.synced == [("sparc-sbncamera-02-ioc", "argus:jdoe")]


async def test_stop_is_refused_when_argocd_would_undo_it():
    svc, k8s = _service()
    with pytest.raises(IocControlError, match="self-heal"):
        await svc.preview("stop", "llrfs01")
    with pytest.raises(IocControlError, match="self-heal"):
        await svc.run("stop", "llrfs01")
    assert k8s.scaled == []


async def test_restart_deletes_the_pod():
    svc, k8s = _service()
    out = await svc.run("restart", "sbncamera-02")
    assert out["restarted"] == ["sbncamera-02-0"] and k8s.deleted == ["sbncamera-02-0"]


async def test_unmanaged_ioc_starts_by_scaling_and_cannot_be_restarted_while_stopped():
    svc, k8s = _service()
    with pytest.raises(IocControlError, match="start it instead"):
        await svc.run("restart", "handmade")
    await svc.run("start", "handmade")
    assert k8s.scaled == [("handmade", 1)] and k8s.synced == []


async def test_guards():
    svc, _ = _service(**{"sparc-sbncamera-02-ioc": _app("sparc-sbncamera-02-ioc", phase="Running")})
    with pytest.raises(IocControlError, match="already syncing"):
        await svc.run("start", "sbncamera-02")
    with pytest.raises(IocControlError, match="not touched"):
        await svc.run("start", "elsewhere")                              # its app deploys into btf
    with pytest.raises(IocControlError, match="only"):
        await svc.run("stop", "sbncamera-02", "btf")                     # another namespace
    with pytest.raises(IocControlError, match="No IOC or service"):
        await svc.run("stop", "nothing")
    with pytest.raises(IocControlError, match="already stopped"):
        await svc.run("stop", "handmade")


async def test_an_undeployed_ioc_can_be_started_from_its_application():
    svc, k8s = _service(**{"sparc-newioc-ioc": _app("sparc-newioc-ioc")})
    assert "not deployed in sparc" in await svc.preview("start", "newioc")
    await svc.run("start", "newioc")
    assert k8s.synced == [("sparc-newioc-ioc", "argus")]
    with pytest.raises(IocControlError, match="start it instead"):
        await svc.run("stop", "newioc")
    with pytest.raises(IocControlError, match="no ArgoCD Application sparc-ghost-ioc"):
        await svc.run("start", "ghost")


async def test_an_ioc_name_ending_in_digits_is_not_taken_for_a_pod_name():
    svc, k8s = _service(**{"sparc-thor-rasb-test-01-ioc": _app("sparc-thor-rasb-test-01-ioc")})
    await svc.run("start", "thor-rasb-test-01")
    assert k8s.synced == [("sparc-thor-rasb-test-01-ioc", "argus")]


async def test_a_service_restarts_after_the_same_checks_as_an_ioc():
    svc, k8s = _service()
    shown = await svc.preview("restart", "gateway-0")                    # as list_iocs names its pod
    assert "Restart service gateway" in shown and "1/1 ready" in shown
    assert "sparc-gateway-service: Synced, Healthy" in shown and "lose them until it is back" in shown
    assert k8s.deleted == []
    assert await svc.run("restart", "gateway") == {"service": "gateway", "restarted": ["gateway-0"]}
    assert k8s.deleted == ["gateway-0"]
    assert k8s.selectors == ["app.kubernetes.io/instance=gateway,beamline=sparc"]   # its own pods only


@pytest.mark.parametrize("action", ["stop", "start"])
async def test_a_service_is_never_stopped_or_started(action):
    svc, k8s = _service()
    for name in ("gateway", "backend"):  # syncing backend's Application would sync the whole beamline
        with pytest.raises(IocControlError, match="is a service: ARGUS can restart it"):
            await svc.preview(action, name)
        with pytest.raises(IocControlError, match="is a service"):
            await svc.run(action, name)
    assert k8s.scaled == k8s.synced == k8s.deleted == []


async def test_service_guards():
    svc, k8s = _service()
    with pytest.raises(IocControlError, match="ARGUS itself"):
        await svc.run("restart", "argus")
    with pytest.raises(IocControlError, match="nothing to restart"):
        await svc.run("restart", "webolog")
    with pytest.raises(IocControlError, match="only"):
        await svc.run("restart", "gateway", "btf")                       # another facility
    with pytest.raises(IocControlError, match="No IOC or service"):
        await svc.run("restart", "kafka-broker-0")                       # a pod that no workload here owns
    assert k8s.deleted == []
