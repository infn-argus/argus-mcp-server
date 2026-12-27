"""Start, stop and restart an IOC, and restart a service, without touching the beamline repo.

* restart: delete the IOC's pod; its StatefulSet/Deployment starts a new one.
* stop: scale the IOC's workload to 0 replicas. Refused when the IOC's ArgoCD Application
  syncs automatically with self-heal: ArgoCD would scale it straight back.
* start: sync the IOC's ArgoCD Application (the UI's Sync button), which applies the beamline
  repo's manifests - replicas included - at their target revision. An IOC that ArgoCD does
  not manage is scaled to 1 instead.

A service (gateway, archiver, logbook...) is only restarted, after the same checks as an IOC. It is not
stopped or started here: some are deployed by the Application of the whole beamline, and a sync of that
one would touch everything. ARGUS does not restart itself: the answer would be lost with it.

Only workloads of ARGUS's own namespace, and only the Application that manages that
workload (its tracking annotation) and deploys into that namespace, are ever touched.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from argus.core.errors import ArgusError, ValidationError

ACTIONS = ("restart", "start", "stop")
ARGUS_CHART = "argus-helm-chart"

# What the person loses while a service restarts, by the name epik8s deploys it as.
SERVICE_EFFECTS = {
    "gateway": "Clients that reach PVs through it lose them until it is back.",
    "pvagateway": "Clients that reach PVs through it lose them until it is back.",
    "archiver": "Nothing is archived until it is back: the history will have a gap.",
    "olog": "The logbook cannot be read or written until it is back.",
    "saveandrestore": "Snapshots cannot be taken or restored until it is back.",
    "alarmserver": "Alarms are not followed until it is back.",
    "channelfinder": "PVs cannot be searched by name until it is back.",
    "mysql": "The services that keep their data in it fail until it is back.",
}


class IocControlError(ArgusError):
    code = "ioc_control_refused"


@dataclass
class IocTarget:
    workload: Any                      # IocWorkload; None when the IOC is not deployed
    app: dict | None                   # the ArgoCD Application, when one manages it
    namespace: str
    ioc: str = ""
    service: bool = False              # a service of the beamline, not an IOC

    @property
    def app_name(self) -> str | None:
        return (self.app or {}).get("metadata", {}).get("name")

    @property
    def self_heals(self) -> bool:
        auto = ((self.app or {}).get("spec", {}).get("syncPolicy") or {}).get("automated") or {}
        return bool(auto) and auto.get("selfHeal", False) is not False

    @property
    def app_state(self) -> str:
        if not self.app:
            return "not managed by ArgoCD"
        st = self.app.get("status", {})
        op = (st.get("operationState") or {}).get("phase")
        return (f"ArgoCD {self.app_name}: {(st.get('sync') or {}).get('status', '?')}, "
                f"{(st.get('health') or {}).get('status', '?')}" + (f", last operation {op}" if op else ""))

    def describe(self) -> str:
        w = self.workload
        if w is None:
            return f"not deployed in {self.namespace} ({self.app_state})"
        return (f"{w.kind} {w.name} in {self.namespace} ({w.ready_replicas}/{w.replicas} ready; {self.app_state})")


class IocControlService:
    def __init__(self, kubernetes: Any, default_namespace: str, argocd_namespace: str = "argocd") -> None:
        self._k8s = kubernetes
        self._namespace = default_namespace
        self._argocd = argocd_namespace

    async def target(self, ioc: str, namespace: str | None = None) -> IocTarget:
        ns = namespace or self._namespace
        if ns != self._namespace:
            raise IocControlError(f"This ARGUS controls IOCs in '{self._namespace}' only, not '{ns}'.")
        name = (ioc or "").strip()
        if not name:
            raise ValidationError("Say which IOC or service: its name (or its pod's name).")
        stem = re.sub(r"-(\d+|[a-z0-9]{8,10}-[a-z0-9]{5})$", "", name)      # a pod name -> its workload

        def matching(workloads: list[Any]) -> list[Any]:
            return [w for w in workloads if name.lower() in (w.instance.lower(), w.name.lower())] or \
                   [w for w in workloads if stem.lower() in (w.instance.lower(), w.name.lower())]

        found = matching(await self._k8s.list_ioc_workloads(ns))
        service = False
        if not found:
            found = matching(await self._k8s.list_service_workloads(ns))
            service = bool(found)
        if not found:
            # Not deployed (never synced, or its workload is gone): its Application, by epik8s' naming
            # <namespace>-<ioc>-ioc, can still be started.
            # The full name first: IOC names often end in digits (thor-rasb-test-01), like a pod's ordinal.
            for ioc_name in dict.fromkeys([name.lower(), stem.lower()]):
                app = await self._k8s.get_argocd_application(f"{ns}-{ioc_name}-ioc", self._argocd)
                if app is not None:
                    self._same_namespace(app, ns)
                    return IocTarget(workload=None, app=app, namespace=ns, ioc=ioc_name)
            raise IocControlError(f"No IOC or service '{name}' is deployed in '{ns}', and there is no ArgoCD Application "
                                  f"{ns}-{name.lower()}-ioc to start it from.")
        if len(found) > 1:
            raise IocControlError(f"'{name}' matches several workloads: "
                                  + ", ".join(f"{w.kind} {w.name}" for w in found) + ". Name one.")
        workload = found[0]
        app = await self._k8s.get_argocd_application(workload.argocd_app, self._argocd) if workload.argocd_app else None
        if app is not None:
            self._same_namespace(app, ns)
        return IocTarget(workload=workload, app=app, namespace=ns, ioc=workload.instance, service=service)

    @staticmethod
    def _same_namespace(app: dict, ns: str) -> None:
        dest = ((app.get("spec") or {}).get("destination") or {}).get("namespace")
        if dest and dest != ns:
            raise IocControlError(f"ArgoCD Application {app['metadata']['name']} deploys into '{dest}', not "
                                  f"'{ns}': not touched.")

    async def preview(self, action: str, ioc: str, namespace: str | None = None) -> str:
        t = await self.target(ioc, namespace)
        self._check(action, t)
        if action == "stop":
            return (f"Stop IOC {t.ioc}: scale {t.describe()} to 0 replicas. Its PVs go offline until it "
                    "is started again; the beamline repo is not changed.")
        if action == "start":
            if t.app is None:
                return f"Start IOC {t.ioc}: scale {t.describe()} to 1 replica (not managed by ArgoCD)."
            return (f"Start IOC {t.ioc}: sync ArgoCD Application {t.app_name} to its target revision "
                    f"(applies the beamline repo's manifests, replicas included). Now: {t.describe()}.")
        if t.service:
            effect = SERVICE_EFFECTS.get(t.ioc.lower(), "It does not answer until it is back.")
            return f"Restart service {t.ioc}: delete its pod so {t.describe()} starts a new one. {effect}"
        return (f"Restart IOC {t.ioc}: delete its pod so {t.describe()} starts a new one. Its PVs go "
                "offline until it is back.")

    @staticmethod
    def _check(action: str, t: IocTarget) -> None:
        if action not in ACTIONS:
            raise ValidationError(f"action must be one of {', '.join(ACTIONS)}.")
        if t.service:
            where = f"in ArgoCD ({t.app_name})" if t.app_name else "in Kubernetes"
            if t.workload.chart == ARGUS_CHART:
                raise IocControlError(f"{t.workload.name} is ARGUS itself: it cannot {action} itself. A person can, {where}.")
            if action != "restart":
                raise IocControlError(f"{t.ioc} is a service: ARGUS can restart it, not {action} it. A person can, {where}.")
            if t.workload.replicas == 0:
                raise IocControlError(f"{t.ioc} is stopped (0 replicas): there is nothing to restart. A person can start it {where}.")
            if not t.workload.selector:
                raise IocControlError(f"The pods of {t.ioc} cannot be identified, so it was not restarted.")
            return
        if t.workload is None and action != "start":
            raise IocControlError(f"{t.ioc} is not deployed ({t.app_state}): there is nothing to {action}; start it "
                                  "instead.")
        if action == "stop":
            if t.self_heals:
                raise IocControlError(
                    f"{t.app_name} syncs automatically with self-heal: ArgoCD would start {t.ioc} again within "
                    "minutes, so it was not stopped. ARGUS cannot change an Application's sync policy: a person "
                    "has to turn its automatic sync off in ArgoCD (or set disable: true for the IOC in the beamline "
                    "repo), after which ARGUS can stop it.")
            if t.workload.replicas == 0:
                raise IocControlError(f"{t.ioc} is already stopped (0 replicas).")
        if action == "start":
            phase = ((t.app or {}).get("status", {}).get("operationState") or {}).get("phase")
            if phase == "Running":
                raise IocControlError(f"{t.app_name} is already syncing: wait for it to finish.")
        if action == "restart" and t.workload is not None and t.workload.replicas == 0:
            raise IocControlError(f"{t.ioc} is stopped (0 replicas): start it instead.")

    async def run(self, action: str, ioc: str, namespace: str | None = None, *, user: str = "argus") -> dict:
        t = await self.target(ioc, namespace)
        self._check(action, t)
        w = t.workload
        if action == "stop":
            await self._k8s.scale_ioc_workload(w.kind, w.name, t.namespace, 0)
            return {"ioc": t.ioc, "stopped": f"{w.kind} {w.name} scaled to 0", "argocd": t.app_state,
                    "next_step": "Start it again with action start (a sync of its ArgoCD Application)."}
        if action == "start":
            if t.app is None:
                await self._k8s.scale_ioc_workload(w.kind, w.name, t.namespace, 1)
                return {"ioc": t.ioc, "started": f"{w.kind} {w.name} scaled to 1 (not managed by ArgoCD)"}
            await self._k8s.sync_argocd_application(t.app_name, self._argocd, initiated_by=user)
            return {"ioc": t.ioc, "started": f"ArgoCD sync of {t.app_name} requested",
                    "next_step": "The pod comes up in a minute or so; check it with inspect_pod."}
        selector = ",".join(f"{k}={v}" for k, v in sorted(w.selector.items())) if t.service \
            else f"app.kubernetes.io/instance={w.instance}"
        pods = await self._k8s.list_iocs(t.namespace, label_selector=selector)
        if not pods:
            raise IocControlError(f"{t.ioc} has no pod to restart.")
        for pod in pods:
            await self._k8s.restart_pod(pod.name, t.namespace)
        return {"service" if t.service else "ioc": t.ioc, "restarted": [p.name for p in pods]}
