"""Two-step writes for clients that ask for them (X-Argus-Confirm-Writes), end to end through the registry."""

import json

import httpx
import respx

from tests.confirm import card_code, payload

from argus.config.settings import LogbookSettings
from argus.core.context import AppContext
from argus.core.request_context import caller_token_scope, confirm_writes_scope
from argus.mcp_server.server import build_registry
from argus.providers.logbook.logbook import LogbookProvider
from argus.services.history_service import HistoryService

WRITE_TOOLS = {
    "set_pv", "set_pv_value", "restart_ioc", "execute_procedure", "create_logbook_entry", "update_logbook_entry",
    "create_saverestore_configuration", "take_saverestore_snapshot", "restore_saverestore_snapshot",
    "create_magnet_set", "apply_magnet_set", "archive_pvs", "remove_leftover_ioc",
}
# Confirmed for every client, header or not: these write a whole set of the machine at once,
# or stop/delete an IOC deployment.
ALWAYS_CONFIRMED = {"restore_saverestore_snapshot", "apply_magnet_set", "remove_leftover_ioc"}


def _with_olog(app_context: AppContext) -> AppContext:
    logbook = LogbookProvider(LogbookSettings(_env_file=None, LOGBOOK_BASE_URL="http://olog.test"))
    history = HistoryService(archiver=app_context.archiver, logbook=logbook, elastic=app_context.elastic, loki=app_context.loki)
    return AppContext(**{**app_context.__dict__, "logbook": logbook, "history_service": history})


def _payload(response) -> dict:
    return payload(response)


def test_only_write_tools_gain_confirmation_and_only_for_confirming_clients():
    registry = build_registry()
    plain = {t.name: t for t in registry.list_tools()}
    confirming = {t.name: t for t in registry.list_tools(confirm_writes=True)}

    assert {n for n, t in plain.items() if "confirmation_id" in t.inputSchema["properties"]} == ALWAYS_CONFIRMED
    with_confirmation = {n for n, t in confirming.items() if "confirmation_id" in t.inputSchema["properties"]}
    assert with_confirmation == WRITE_TOOLS
    assert "two steps" in confirming["create_logbook_entry"].description
    # Read tools are identical either way.
    assert confirming["get_pv"] == plain["get_pv"]


async def test_without_the_header_writes_run_in_one_call_as_before(app_context: AppContext):
    registry = build_registry()
    payload = _payload(await registry.dispatch("set_pv", {"pv_name": "QF12:CURRENT", "value": 5.0}, app_context))
    assert payload["status"] == "success"
    assert app_context.epics_ca.values["QF12:CURRENT"] == 5.0


async def test_a_confirming_client_writes_only_on_the_confirmed_second_call(app_context: AppContext):
    registry = build_registry()
    args = {"pv_name": "QF12:CURRENT", "value": 7.5}
    with confirm_writes_scope(True):
        first = _payload(await registry.dispatch("set_pv", dict(args), app_context))
        assert first["status"] == "confirmation_required"
        assert first["action"] == "Write 7.5 to PV QF12:CURRENT (a live change to the machine)."
        assert app_context.epics_ca.values["QF12:CURRENT"] == 4.2  # nothing written

        second = _payload(
            await registry.dispatch("set_pv", {**args, "confirmation_id": first["confirmation_id"]}, app_context)
        )
        assert second["status"] == "success"
        assert app_context.epics_ca.values["QF12:CURRENT"] == 7.5

        again = _payload(
            await registry.dispatch("set_pv", {**args, "confirmation_id": first["confirmation_id"]}, app_context)
        )
        assert again["status"] == "error" and again["code"] == "confirmation_invalid"


async def test_a_confirmation_cannot_be_reused_for_different_arguments(app_context: AppContext):
    registry = build_registry()
    with confirm_writes_scope(True):
        first = _payload(await registry.dispatch("set_pv", {"pv_name": "QF12:CURRENT", "value": 1.0}, app_context))
        swapped = _payload(
            await registry.dispatch(
                "set_pv", {"pv_name": "QF12:CURRENT", "value": 99.0, "confirmation_id": first["confirmation_id"]}, app_context
            )
        )
    assert swapped["code"] == "confirmation_invalid"
    assert app_context.epics_ca.values["QF12:CURRENT"] == 4.2


async def test_read_tools_never_ask_for_confirmation(app_context: AppContext):
    with confirm_writes_scope(True):
        payload = _payload(await build_registry().dispatch("get_pv", {"pv_name": "QF12:CURRENT"}, app_context))
    assert payload["status"] == "success"


@respx.mock
async def test_a_confirmed_logbook_entry_is_posted_once_as_the_signed_in_user(app_context: AppContext):
    ctx = _with_olog(app_context)
    route = respx.put("http://olog.test/Olog/logs").mock(
        return_value=httpx.Response(200, json={"id": 9, "title": "Beam lost", "description": "x", "owner": "jdoe"})
    )
    args = {"title": "Beam lost", "text": "x", "logbooks": ["Operations"]}
    respx.get("http://olog.test/Olog/logbooks").mock(return_value=httpx.Response(200, json=[{"name": "operations"}]))
    registry = build_registry()
    with confirm_writes_scope(True), caller_token_scope("eyJuser"):
        first = _payload(await registry.dispatch("create_logbook_entry", dict(args), ctx))
        assert first["status"] == "confirmation_required" and not route.called
        assert "NEW entry to the operations logbook" in first["action"]
        done = _payload(
            await registry.dispatch("create_logbook_entry", {**args, "confirmation_id": first["confirmation_id"]}, ctx)
        )
    assert done["status"] == "success" and done["author"] == "jdoe"
    assert route.call_count == 1
    assert route.calls.last.request.headers["authorization"] == "Bearer eyJuser"


@respx.mock
async def test_another_user_cannot_use_someone_elses_confirmation(app_context: AppContext):
    ctx = _with_olog(app_context)
    route = respx.put("http://olog.test/Olog/logs").mock(return_value=httpx.Response(200, json={"id": 9}))
    respx.get("http://olog.test/Olog/logbooks").mock(return_value=httpx.Response(200, json=[{"name": "operations"}]))
    args = {"title": "t", "text": "x", "logbooks": ["Operations"]}
    registry = build_registry()
    with confirm_writes_scope(True):
        with caller_token_scope("eyJalice"):
            first = _payload(await registry.dispatch("create_logbook_entry", dict(args), ctx))
        with caller_token_scope("eyJbob"):
            stolen = _payload(
                await registry.dispatch("create_logbook_entry", {**args, "confirmation_id": first["confirmation_id"]}, ctx)
            )
    assert stolen["code"] == "confirmation_invalid" and not route.called


# --- the code is for the person, not the model ------------------------------


async def test_the_model_gets_no_code_only_the_person_does(app_context: AppContext):
    registry = build_registry()
    args = {"pv_name": "QF12:CURRENT", "value": 7.5}
    with confirm_writes_scope(True):
        response = await registry.dispatch("set_pv", dict(args), app_context)
        seen_by_model = json.loads(response[0].text)
        code = card_code(response)
        assert seen_by_model["status"] == "confirmation_required" and "confirmation_id" not in seen_by_model
        assert code and len(code) == 6 and code not in response[0].text
        card = response[1].resource
        assert card.mimeType == "text/html" and "Write 7.5 to PV QF12:CURRENT" in card.text

        # What the BTF model did on 2026-12-03: confirm its own preview, with whatever id it has.
        for guess in ("confirm", "000000", seen_by_model.get("request_id", "x")):
            refused = _payload(await registry.dispatch("set_pv", {**args, "confirmation_id": guess}, app_context))
            assert refused["code"] == "confirmation_invalid"
        assert app_context.epics_ca.values["QF12:CURRENT"] == 4.2

        # The person types the code back, however they write it.
        typed = f"{code[:3]} {code[3:]}"
        done = _payload(await registry.dispatch("set_pv", {**args, "confirmation_id": typed}, app_context))
    assert done["status"] == "success" and app_context.epics_ca.values["QF12:CURRENT"] == 7.5


def test_a_code_passed_as_a_number_keeps_its_leading_zero():
    from argus.mcp_server.confirmation import ConfirmationStore

    store = ConfirmationStore()
    store._pending.clear()
    code = store.issue("set_pv", {"pv_name": "A"}, "user:1", code=True)
    store._pending["012345"] = store._pending.pop(code)
    assert store.redeem(12345, "set_pv", {"pv_name": "A"}, "user:1") is None


def test_guessing_codes_cancels_the_callers_pending_confirmations():
    from argus.mcp_server.confirmation import MAX_WRONG_CODES, ConfirmationStore

    store = ConfirmationStore()
    code = store.issue("set_pv", {"pv_name": "A"}, "user:1", code=True)
    other = store.issue("set_pv", {"pv_name": "A"}, "user:2", code=True)
    wrong = [f"{(int(code) + n) % 10**6:06d}" for n in range(1, MAX_WRONG_CODES + 1)]
    answers = [store.redeem(w, "set_pv", {"pv_name": "A"}, "user:1") for w in wrong if w != other]
    assert "too many wrong" in answers[-1]
    assert "unknown or expired" in store.redeem(code, "set_pv", {"pv_name": "A"}, "user:1")
    assert store.redeem(other, "set_pv", {"pv_name": "A"}, "user:2") is None  # another user's is untouched


def test_confirming_clients_are_told_to_ask_for_the_code():
    tools = {t.name: t for t in build_registry().list_tools(confirm_writes=True)}
    assert "6-digit confirmation code, which you cannot see" in tools["set_pv"].description
    assert "code the user typed" in tools["set_pv"].inputSchema["properties"]["confirmation_id"]["description"]


async def test_several_pvs_are_confirmed_once_with_one_code(app_context: AppContext):
    registry = build_registry()
    cams = [f"LEL:SCN0{i}:CAM01:Acquire" for i in range(1, 8)]
    args = {"writes": [{"pv_name": pv, "value": 1} for pv in cams]}
    with confirm_writes_scope(True):
        response = await registry.dispatch("set_pv", json.loads(json.dumps(args)), app_context)
        cards = [r for r in response[1:] if str(getattr(getattr(r, "resource", None), "uri", "")).startswith("ui://argus/confirm/")]
        assert len(cards) == 1
        first = _payload(response)
        assert first["status"] == "confirmation_required"
        assert first["action"].startswith("Write 7 PVs") and all(pv in first["action"] for pv in cams)
        assert not any(pv in app_context.epics_ca.values for pv in cams)

        # Dropping one camera is a different set of writes: the code doesn't cover it.
        fewer = {"writes": args["writes"][:-1], "confirmation_id": first["confirmation_id"]}
        assert _payload(await registry.dispatch("set_pv", fewer, app_context))["code"] == "confirmation_invalid"

        first = _payload(await registry.dispatch("set_pv", json.loads(json.dumps(args)), app_context))
        done = _payload(
            await registry.dispatch("set_pv", {**args, "confirmation_id": first["confirmation_id"]}, app_context)
        )
        assert done["status"] == "success"
        assert all(app_context.epics_ca.values[pv] == 1 for pv in cams)


async def test_set_pv_rejects_mixing_one_pv_and_writes(app_context: AppContext):
    registry = build_registry()
    bad = {"pv_name": "QF12:CURRENT", "value": 1, "writes": [{"pv_name": "X", "value": 1}]}
    with confirm_writes_scope(True):
        answer = _payload(await registry.dispatch("set_pv", bad, app_context))
    assert answer["status"] == "error"
    assert app_context.epics_ca.values["QF12:CURRENT"] == 4.2
