import base64
import json

import httpx
import respx

from argus.config.settings import GitHubSettings
from argus.core.context import AppContext
from argus.core.excerpt import MAX_CHARS
from argus.mcp_server.server import build_registry
from argus.providers.git.github import GitHubProvider
from argus.services.beamline_inventory_service import BeamlineDevice, BeamlineInventoryService, InventoryListing
from argus.services.knowledge_service import KnowledgeService

_YAML = """
iocDefaults:
  danfysik:
    devtype: sys8x00
    devgroup: mag

epicsConfiguration:
  iocs:
    - name: "danfysik-1"
      iocprefix: "BTF:MAG:DANFYSIK"
      template: "danfysik"
      zones: TL
      devices:
        - name: QUATM002
          geo: 53
        - name: DHRTB101
          geo: 29
"""

# Real epik8s beamline repos (epik8s-btf, epik8-sparc, epik8s-euaps) key
# `epicsConfiguration.iocs` by IOC name (a mapping), not a list like _YAML
# above - unlike this module's own fixture. Regression coverage for the
# AttributeError this caused when iterated as a list.
_YAML_IOCS_AS_MAP = """
iocDefaults:
  danfysik:
    devtype: sys8x00
    devgroup: mag

epicsConfiguration:
  iocs:
    danfysik-1:
      name: "danfysik-1"
      iocprefix: "BTF:MAG:DANFYSIK"
      template: "danfysik"
      zones: TL
      devices:
        - name: QUATM002
          geo: 53
        - name: DHRTB101
          geo: 29
"""


def _configured_context(app_context: AppContext) -> AppContext:
    configured_github = GitHubProvider(GitHubSettings(_env_file=None, GITHUB_TOKEN="ghp_test"))
    knowledge_service = KnowledgeService(github=configured_github, gitlab=app_context.gitlab)
    return AppContext(
        **{
            **app_context.__dict__,
            "github": configured_github,
            "knowledge_service": knowledge_service,
            "beamline_inventory_service": BeamlineInventoryService(knowledge=knowledge_service),
        }
    )


def _disabled_github_context(app_context: AppContext) -> AppContext:
    disabled_github = GitHubProvider(GitHubSettings(_env_file=None, GITHUB_BASE_URL=""))
    knowledge_service = KnowledgeService(github=disabled_github, gitlab=app_context.gitlab)
    return AppContext(
        **{
            **app_context.__dict__,
            "github": disabled_github,
            "knowledge_service": knowledge_service,
            "beamline_inventory_service": BeamlineInventoryService(knowledge=knowledge_service),
        }
    )


@respx.mock
async def test_list_beamline_devices_classifies_magnets(app_context: AppContext):
    encoded = base64.b64encode(_YAML.encode()).decode()
    respx.get("https://api.github.com/repos/infn-epics/epik8s-btf/contents/deploy/values.yaml").mock(
        return_value=httpx.Response(200, json={"content": encoded, "encoding": "base64", "sha": "abc123"})
    )
    registry = build_registry()
    response = await registry.dispatch(
        "list_beamline_devices",
        {"repo": "https://github.com/infn-epics/epik8s-btf.git", "devgroup": "mag", "devfunc": "QUA"},
        _configured_context(app_context),
    )
    payload = json.loads(response[0].text)
    assert payload["status"] == "success"
    assert payload["device_count"] == 1
    assert payload["devices"][0]["name"] == "QUATM002"
    assert payload["devices"][0]["devfunc"] == "QUA"


@respx.mock
async def test_list_beamline_devices_classifies_magnets_when_iocs_is_a_map(app_context: AppContext):
    encoded = base64.b64encode(_YAML_IOCS_AS_MAP.encode()).decode()
    respx.get("https://api.github.com/repos/infn-epics/epik8s-btf/contents/deploy/values.yaml").mock(
        return_value=httpx.Response(200, json={"content": encoded, "encoding": "base64", "sha": "abc123"})
    )
    registry = build_registry()
    response = await registry.dispatch(
        "list_beamline_devices",
        {"repo": "https://github.com/infn-epics/epik8s-btf.git", "devgroup": "mag", "devfunc": "QUA"},
        _configured_context(app_context),
    )
    payload = json.loads(response[0].text)
    assert payload["status"] == "success"
    assert payload["device_count"] == 1
    assert payload["devices"][0]["name"] == "QUATM002"
    assert payload["devices"][0]["devfunc"] == "QUA"


async def test_list_beamline_devices_missing_repo_without_default_returns_validation_error(app_context):
    # No repo argument AND no GIT_DEFAULT_REPOS configured (app_context's default) -- still a clean
    # validation_error, just raised by KnowledgeService._resolve_repo now instead of the tool handler.
    registry = build_registry()
    response = await registry.dispatch("list_beamline_devices", {}, app_context)
    payload = json.loads(response[0].text)
    assert payload["status"] == "error"
    assert payload["code"] == "validation_error"


@respx.mock
async def test_list_beamline_devices_missing_repo_uses_configured_default(app_context: AppContext):
    configured_github = GitHubProvider(GitHubSettings(_env_file=None, GITHUB_TOKEN="ghp_test"))
    knowledge_service = KnowledgeService(
        github=configured_github,
        gitlab=app_context.gitlab,
        default_repos=["https://github.com/infn-epics/epik8s-btf.git"],
    )
    ctx = AppContext(
        **{
            **app_context.__dict__,
            "github": configured_github,
            "knowledge_service": knowledge_service,
            "beamline_inventory_service": BeamlineInventoryService(knowledge=knowledge_service),
        }
    )
    encoded = base64.b64encode(_YAML.encode()).decode()
    respx.get("https://api.github.com/repos/infn-epics/epik8s-btf/contents/deploy/values.yaml").mock(
        return_value=httpx.Response(200, json={"content": encoded, "encoding": "base64", "sha": "abc123"})
    )
    registry = build_registry()
    response = await registry.dispatch("list_beamline_devices", {"devgroup": "mag"}, ctx)
    payload = json.loads(response[0].text)
    assert payload["status"] == "success"
    assert payload["device_count"] == 2  # both devices inherit devgroup=mag from the danfysik template


async def test_list_beamline_devices_unconfigured_repo_returns_structured_error(app_context):
    registry = build_registry()
    response = await registry.dispatch(
        "list_beamline_devices",
        {"repo": "https://github.com/infn-epics/epik8s-btf.git"},
        _disabled_github_context(app_context),
    )
    payload = json.loads(response[0].text)
    assert payload["status"] == "error"
    assert payload["code"] == "github_unconfigured"


# --- long lists ---


class _Inventory:
    def __init__(self, devices):
        self.devices = devices

    async def list_inventory(self, repo, **filters):
        return InventoryListing(source="yaml", devices=self.devices)


def _psu(n: int, *, ioc: str = "ioc-psu-1", prefix: str = "LAB:MAG", name: str | None = None, **fields):
    name = name or f"QF{n:03}"
    pvs = {"current_setpoint": f"{prefix}:{name}:CURRENT_SP", "current_readback": f"{prefix}:{name}:CURRENT_RB"}
    return BeamlineDevice(**{
        "name": name, "ioc_name": ioc, "iocprefix": prefix, "devgroup": "mag", "devtype": "psu", "devfunc": "QUA",
        "zones": ["LAB"], "geo": float(n), "asset": "https://docs.example.org/" + "a" * 60, "key_pvs": pvs, **fields,
    })


async def _list(app_context, devices, **arguments):
    context = AppContext(**{**app_context.__dict__, "beamline_inventory_service": _Inventory(devices)})
    response = await build_registry().dispatch("list_beamline_devices", arguments, context)
    return json.loads(response[0].text), response[0].text


def _names(payload):
    return sorted((ioc, name) for g in payload["device_groups"] for ioc, names in g["names_by_ioc"].items() for name in names)


async def test_short_list_keeps_every_field(app_context):
    payload, _ = await _list(app_context, [_psu(n) for n in range(5)])
    assert len(payload["devices"]) == payload["device_count"] == 5
    assert payload["devices"][0]["geo"] == 0.0 and "device_groups" not in payload


async def test_long_list_names_every_device_and_gives_its_exact_pvs(app_context):
    devices = [_psu(n) for n in range(150)] + [_psu(n, ioc="ioc-psu-2", prefix="LAB:TL") for n in range(150, 250)]
    payload, text = await _list(app_context, devices)
    assert payload["device_count"] == 250 and "devices" not in payload and "not_shown" not in payload
    assert _names(payload) == sorted((d.ioc_name, d.name) for d in devices)
    pvs = {
        pattern.replace("<name>", name)
        for g in payload["device_groups"] for names in g["names_by_ioc"].values() for name in names
        for pattern in g["key_pvs"].values()
    }
    assert pvs == {pv for d in devices for pv in d.key_pvs.values()}
    assert "Too many devices" in payload["note"] and len(text) < MAX_CHARS + 1_000


async def test_a_name_that_is_part_of_another_word_does_not_become_a_pattern(app_context):
    # Device "MAG" on LAB:MAGNETS:MAG: only the whole part is its name.
    odd = _psu(0, name="MAG", prefix="LAB:MAGNETS")
    payload, _ = await _list(app_context, [odd] + [_psu(n) for n in range(1, 200)])
    group = next(g for g in payload["device_groups"] if "MAG" in g["names_by_ioc"].get("ioc-psu-1", []))
    assert group["key_pvs"]["current_setpoint"] == "LAB:MAGNETS:<name>:CURRENT_SP"


async def test_very_long_list_leaves_out_the_pvs_before_any_name(app_context):
    # One IOC and prefix per device: the PV names cannot be shared.
    devices = [_psu(n, ioc=f"ioc-{n}", prefix=f"LAB:CAM{n:03}") for n in range(300)]
    payload, _ = await _list(app_context, devices)
    assert _names(payload) == sorted((d.ioc_name, d.name) for d in devices)
    assert all("key_pvs" not in g for g in payload["device_groups"])
    assert "PVs are left out" in payload["note"] and "Do not guess" in payload["note"]


async def test_a_list_that_cannot_fit_says_how_many_devices_are_missing(app_context):
    devices = [_psu(n, zones=[f"ZONE-{n}"], devgroup=("mag", "vac")[n % 2]) for n in range(900)]
    payload, text = await _list(app_context, devices)
    missing = payload["not_shown"]
    assert payload["device_count"] == 900 == len(_names(payload)) + missing["devices"]
    assert sum(missing["by_devgroup"].values()) == missing["devices"] and set(missing["by_devgroup"]) == {"mag", "vac"}
    assert "all of them" not in payload["note"] and len(text) < MAX_CHARS + 1_500


async def test_name_gives_the_details_of_one_device(app_context):
    payload, _ = await _list(app_context, [_psu(n) for n in range(300)], name="qf123")
    (device,) = payload["devices"]
    assert device["name"] == "QF123" and device["geo"] == 123.0
    payload, _ = await _list(app_context, [_psu(1)], name="QF999")
    assert payload["device_count"] == 0 and payload["devices"] == []
    payload, _ = await _list(app_context, [_psu(1)], name=5)
    assert payload["code"] == "validation_error"
