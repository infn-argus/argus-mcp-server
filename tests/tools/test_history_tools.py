import json

import httpx
import respx

from argus.core.request_context import caller_token_scope
from argus.mcp_server.server import build_registry


async def test_create_logbook_entry_missing_title_returns_validation_error(app_context):
    registry = build_registry()
    response = await registry.dispatch(
        "create_logbook_entry", {"text": "body", "logbooks": ["operations"]}, app_context
    )
    payload = json.loads(response[0].text)
    assert payload["status"] == "error"
    assert payload["code"] == "validation_error"


async def test_create_logbook_entry_missing_logbooks_returns_validation_error(app_context):
    registry = build_registry()
    response = await registry.dispatch(
        "create_logbook_entry", {"title": "t", "text": "body"}, app_context
    )
    payload = json.loads(response[0].text)
    assert payload["status"] == "error"
    assert payload["code"] == "validation_error"


async def test_create_logbook_entry_unconfigured_returns_structured_error(app_context):
    respx.get("http://olog.test/Olog/logbooks").mock(return_value=httpx.Response(200, json=[{"name": "operations"}]))
    registry = build_registry()
    with caller_token_scope("eyJuser"):
        response = await registry.dispatch(
            "create_logbook_entry",
            {"title": "t", "text": "body", "logbooks": ["operations"]},
            app_context,
        )
    payload = json.loads(response[0].text)
    assert payload["status"] == "error"
    assert payload["code"] == "logbook_unconfigured"


@respx.mock
async def test_create_logbook_entry_success(app_context):
    app_context.logbook._settings.base_url = "http://olog.test"
    respx.put("http://olog.test/Olog/logs").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 1,
                "title": "t",
                "description": "body",
                "logbooks": [{"name": "operations"}],
                "tags": [],
                "owner": "shift-crew",
            },
        )
    )
    respx.get("http://olog.test/Olog/logbooks").mock(return_value=httpx.Response(200, json=[{"name": "operations"}]))
    registry = build_registry()
    with caller_token_scope("eyJuser"):
        response = await registry.dispatch(
            "create_logbook_entry",
            {"title": "t", "text": "body", "logbooks": ["operations"]},
            app_context,
        )
    payload = json.loads(response[0].text)
    assert payload["status"] == "success"
    assert payload["title"] == "t"
    assert payload["logbooks"] == ["operations"]


# --- get_history: down-sampled, chart-ready ---------------------------------

_ARCHIVER = "http://archiver.test/retrieval/data/getData.json"


def _bin(secs, mean, low, high, count):
    return {"secs": secs, "nanos": 0, "val": [mean, 0.1, low, high, float(count)], "severity": 0, "status": 0}


async def _history(app_context, args):
    app_context.archiver._settings.base_url = "http://archiver.test"
    response = await build_registry().dispatch("get_history", args, app_context)
    return json.loads(response[0].text)


@respx.mock
async def test_get_history_asks_the_archiver_to_downsample_and_returns_bins(app_context):
    route = respx.get(_ARCHIVER).mock(
        return_value=httpx.Response(200, json=[{
            "meta": {"name": "GUNQUA01:CURRENT_RB", "EGU": "A", "PREC": "5"},
            "data": [_bin(1795696848, -0.0020741810344827587, -0.00256, -0.00162, 232),
                     _bin(1795697136, -0.00201, -0.0021, -0.0019, 230)],
        }])
    )
    payload = await _history(app_context, {
        "pv_name": "GUNQUA01:CURRENT_RB", "start": "2026-11-26T12:00:00+00:00", "end": "2026-11-27T12:00:00+00:00",
    })
    assert route.calls.last.request.url.params["pv"] == "optimized_120(GUNQUA01:CURRENT_RB)"
    assert payload["status"] == "success"
    assert (payload["mode"], payload["units"], payload["point_count"], payload["samples_in_range"]) == (
        "binned", "A", 2, 462)
    assert payload["columns"] == ["time", "mean", "min", "max", "count"]
    # 6 significant digits, UTC ISO times
    assert payload["points"][0] == ["2026-11-26T12:40:48Z", -0.00207418, -0.00256, -0.00162, 232]
    assert payload["summary"] == {"min": -0.00256, "max": -0.00162, "first": -0.00207418, "last": -0.00201}
    assert payload["viewer_url"] == (
        "http://archiver.test/retrieval/ui/viewer/archViewer.html?pv=GUNQUA01:CURRENT_RB"
        "&from=2026-11-26T12:00:00.000Z&to=2026-11-27T12:00:00.000Z"
    )


@respx.mock
async def test_get_history_short_range_comes_back_raw(app_context):
    respx.get(_ARCHIVER).mock(
        return_value=httpx.Response(200, json=[{
            "meta": {"EGU": "A"},
            "data": [{"secs": 1795696848, "nanos": 0, "val": 0.0002, "severity": 0},
                     {"secs": 1795696849, "nanos": 0, "val": 0.0005, "severity": 1}],
        }])
    )
    payload = await _history(app_context, {"pv_name": "AC1HCR01:CURRENT_RB", "max_points": 50})
    assert payload["mode"] == "raw" and payload["columns"] == ["time", "value"]
    assert payload["points"] == [["2026-11-26T12:40:48Z", 0.0002], ["2026-11-26T12:40:49Z", 0.0005]]
    assert payload["alarm_points"] == [["2026-11-26T12:40:49Z", 1]]
    assert payload["summary"]["max"] == 0.0005


@respx.mock
async def test_get_history_empty_range_says_so(app_context):
    respx.get(_ARCHIVER).mock(return_value=httpx.Response(200, json=[{"data": []}]))
    payload = await _history(app_context, {"pv_name": "NOT:ARCHIVED"})
    assert payload["mode"] == "empty" and payload["points"] == [] and "not be archived" in payload["note"]


async def test_get_history_validates_max_points_and_range(app_context):
    for args in ({"pv_name": "X", "max_points": 5}, {"pv_name": "X", "max_points": 5000},
                 {"pv_name": "X", "max_points": "300"},
                 {"pv_name": "X", "start": "2026-11-27T12:00:00", "end": "2026-11-27T11:00:00"}):
        payload = await _history(app_context, args)
        assert payload["code"] == "validation_error", args


# --- compare_with and plot_pv_history ---------------------------------------


def _raw(points):
    return [{"secs": s, "nanos": 0, "val": v, "severity": 0} for s, v in points]


def _archiver_by_pv(series_by_pv, units="A"):
    def handler(request):
        pv = request.url.params["pv"]
        name = pv[pv.index("(") + 1:-1] if "(" in pv else pv
        return httpx.Response(200, json=[{"meta": {"EGU": units}, "data": series_by_pv.get(name, [])}])
    return handler


@respx.mock
async def test_get_history_compare_with_returns_each_series_and_one_viewer(app_context):
    respx.get(_ARCHIVER).mock(side_effect=_archiver_by_pv({
        "A": _raw([(1795696848, 1.0), (1795696900, 2.0)]), "B": _raw([(1795696848, 5.0)]),
    }))
    payload = await _history(app_context, {
        "pv_name": "A", "compare_with": ["B", "A"],
        "start": "2026-11-26T12:00:00+00:00", "end": "2026-11-27T12:00:00+00:00",
    })
    assert [s["pv_name"] for s in payload["series"]] == ["A", "B"]
    assert payload["series"][1]["summary"]["last"] == 5.0
    assert "pv=A&pv=B&from=" in payload["viewer_url"]


async def _plot(app_context, args):
    app_context.archiver._settings.base_url = "http://archiver.test"
    return await build_registry().dispatch("plot_pv_history", args, app_context)


_T0 = 1795680000  # 2026-11-26T08:00:00Z
_RANGE = {"start": "2026-11-26T08:00:00+00:00", "end": "2026-11-26T09:00:00+00:00"}


@respx.mock
async def test_plot_trend_returns_numbers_and_an_inline_chart_page(app_context):
    respx.get(_ARCHIVER).mock(side_effect=_archiver_by_pv({"A": _raw([(_T0 + i * 60, float(i)) for i in range(60)])}))
    response = await _plot(app_context, {"pvs": ["A"], **_RANGE})
    payload = json.loads(response[0].text)
    assert payload["status"] == "success" and payload["kind"] == "trend"
    assert payload["stats"]["A"]["max"] == 59.0 and payload["pvs"][0]["units"] == "A"
    assert "_attachments" not in payload and "Don't redraw" in payload["chart"]
    page = response[1].resource
    assert str(page.uri).startswith("ui://argus/plot/") and page.mimeType == "text/html"
    assert "Plotly.newPlot" in page.text and "ui-size-change" in page.text


@respx.mock
async def test_plot_scatter_correlation_and_fit(app_context):
    a = [(_T0 + i * 10, float(i)) for i in range(300)]
    b = [(_T0 + i * 10, 2.0 * i + 1.0) for i in range(300)]
    respx.get(_ARCHIVER).mock(side_effect=_archiver_by_pv({"A": _raw(a), "B": _raw(b)}))
    payload = json.loads((await _plot(app_context, {"pvs": ["A", "B"], "kind": "scatter", **_RANGE}))[0].text)
    assert payload["pearson_r"] > 0.999
    assert abs(payload["fit"]["slope"] - 2.0) < 0.01 and abs(payload["fit"]["intercept"] - 1.0) < 0.1


@respx.mock
async def test_plot_difference_holds_last_value_between_samples(app_context):
    # A steps 0 -> 10 at +30 min; B is constant 4: A-B is -4 then 6.
    respx.get(_ARCHIVER).mock(side_effect=_archiver_by_pv({
        "A": _raw([(_T0, 0.0), (_T0 + 1800, 10.0)]), "B": _raw([(_T0, 4.0)]),
    }))
    payload = json.loads((await _plot(app_context, {"pvs": ["A", "B"], "kind": "difference", **_RANGE}))[0].text)
    d = payload["difference"]
    assert (d["min"], d["max"], d["max_abs"]) == (-4.0, 6.0, 6.0)


@respx.mock
async def test_plot_fft_finds_the_period(app_context):
    import math as m

    # 10-minute oscillation sampled every 5 s over an hour.
    pts = [(_T0 + i * 5, m.sin(2 * m.pi * i * 5 / 600)) for i in range(720)]
    respx.get(_ARCHIVER).mock(side_effect=_archiver_by_pv({"A": _raw(pts)}))
    payload = json.loads((await _plot(app_context, {"pvs": ["A"], "kind": "fft", **_RANGE}))[0].text)
    top = max(payload["spectra"]["A"]["peaks"], key=lambda p: p["amplitude"])
    assert abs(top["period_s"] - 600) < 40


@respx.mock
async def test_plot_histogram_percentiles(app_context):
    respx.get(_ARCHIVER).mock(side_effect=_archiver_by_pv({"A": _raw([(_T0 + i, float(i % 100)) for i in range(1000)])}))
    payload = json.loads((await _plot(app_context, {"pvs": ["A"], "kind": "histogram", **_RANGE}))[0].text)
    st = payload["stats"]["A"]
    assert st["p50"] == 49.5 and st["min"] == 0.0 and st["max"] == 99.0


async def test_plot_validation(app_context):
    for args in ({"pvs": []}, {"pvs": ["A"], "kind": "pie"}, {"pvs": ["A"], "kind": "scatter"},
                 {"pvs": ["A", "B", "C"], "kind": "difference"}, {"pvs": ["A"] * 7},
                 {"pvs": ["A"], "bins": 1}):
        payload = json.loads((await _plot(app_context, args))[0].text)
        assert payload["code"] == "validation_error", args


@respx.mock
async def test_plot_unarchived_pv_is_a_clear_error(app_context):
    respx.get(_ARCHIVER).mock(side_effect=_archiver_by_pv({}))
    payload = json.loads((await _plot(app_context, {"pvs": ["NOPE"], **_RANGE}))[0].text)
    assert payload["code"] == "validation_error" and "NOPE" in payload["message"]


# --- get_history: what one answer may carry ---


def _samples(values):
    return [{"secs": 1795696848 + n, "nanos": 0, "val": v, "severity": 0} for n, v in enumerate(values)]


def _archiver_answers(data):
    return respx.get(_ARCHIVER).mock(return_value=httpx.Response(200, json=[{"meta": {}, "data": data}]))


@respx.mock
async def test_get_history_shares_the_points_among_the_pvs_and_says_so(app_context):
    route = _archiver_answers([_bin(1795696848 + n, 1.0 + n / 100, 0.5, 9.5, 10) for n in range(60)])
    payload = await _history(app_context, {"pv_name": "A", "compare_with": ["B", "C", "D", "E", "F"]})
    assert {c.request.url.params["pv"] for c in route.calls} == {f"optimized_60({pv})" for pv in "ABCDEF"}
    assert "60 points per PV instead of 120" in payload["points_reduced"]
    assert payload["series"][0]["summary"]["max"] == 9.5


@respx.mock
async def test_get_history_limits_a_request_for_too_many_points(app_context):
    route = _archiver_answers([_bin(1795696848 + n, 1.0 + n / 100, 0.5, 9.5, 10) for n in range(360)])
    payload = await _history(app_context, {"pv_name": "A", "max_points": 2000})
    assert route.calls.last.request.url.params["pv"] == "optimized_360(A)"
    assert payload["point_count"] == 360 and "instead of 2000" in payload["points_reduced"]
    assert "not_shown" not in payload


@respx.mock
async def test_get_history_says_nothing_of_a_limit_that_changed_nothing(app_context):
    # Fewer samples than points: all of them came back.
    _archiver_answers(_samples([1.0, 2.0]))
    assert "points_reduced" not in await _history(app_context, {"pv_name": "A", "max_points": 2000})
    assert "points_reduced" not in await _history(app_context, {"pv_name": "A"})


@respx.mock
async def test_get_history_of_texts_keeps_the_newest_and_says_what_is_missing(app_context):
    # The archiver does not down-sample texts: it returns every sample.
    _archiver_answers(_samples([f"state {n} " + "x" * 60 for n in range(5000)]))
    payload = await _history(app_context, {"pv_name": "LAB:STATE"})
    shown = payload["points"]
    assert shown[-1][1].startswith("state 4999 ")
    assert len(shown) == payload["point_count"] < payload["samples_in_range"] == 5000
    assert f"{5000 - len(shown)} points before {shown[0][0]}" in payload["not_shown"]
    assert len(json.dumps(payload)) < 40_000


@respx.mock
async def test_get_history_summary_counts_the_points_not_shown(app_context):
    _archiver_answers(_samples([-7.0] + [1.0] * 4999))
    payload = await _history(app_context, {"pv_name": "A"})
    assert "not_shown" in payload and payload["summary"]["min"] == -7.0


@respx.mock
async def test_get_history_of_a_waveform_shows_its_first_elements(app_context):
    _archiver_answers(_samples([[0.123456789] * 2048]))
    payload = await _history(app_context, {"pv_name": "LAB:WAVEFORM"})
    assert payload["points"][0][1] == [0.123457] * 10 + ["... 2048 elements in all"]


@respx.mock
async def test_get_history_says_when_alarms_are_not_all_listed(app_context):
    data = _samples([1.0] * 80)
    for point in data[:70]:
        point["severity"] = 2
    _archiver_answers(data)
    payload = await _history(app_context, {"pv_name": "A"})
    assert len(payload["alarm_points"]) == 50 and "first 50 of 70" in payload["alarm_points_note"]


# --- stretches without samples ---


def _pressure_rise(knows_empty_bins=True):
    """Vacuum, a rise to 1010 at the end of the second bin, then two days without samples and one more sample."""
    vacuum, rise, later = [2e-6, 0.1, 1e-6, 3e-6, 500.0], [62.0, 204.0, 1e-6, 1010.0, 300.0], [1010.0, 0.0, 1010.0, 1010.0, 1.0]
    held = [1010.0, 0.0, 1010.0, 1010.0, 0.0, 1010.0]
    old = [vacuum, rise, rise, rise, rise, later]
    new = [[*vacuum, 2e-6], [*rise, 1010.0], held, held, held, [*later, 1010.0]]

    def answer(request):
        asks_last = request.url.params["pv"].startswith("optimLastSample_")
        if asks_last and not knows_empty_bins:
            return httpx.Response(404)
        return httpx.Response(200, json=[{"meta": {"EGU": "mbar"}, "data": [
            {"secs": 1900000000 + 57600 * n, "nanos": 0, "val": v} for n, v in enumerate(new if asks_last else old)]}])

    respx.get(_ARCHIVER).mock(side_effect=answer)


@respx.mock
async def test_get_history_gives_a_stretch_without_samples_once_with_the_value_held(app_context):
    _pressure_rise()
    payload = await _history(app_context, {"pv_name": "LAB:VAC:G1:PRES"})
    assert [row[1:] for row in payload["points"]] == [
        [2e-6, 1e-6, 3e-6, 500], [62.0, 1e-6, 1010.0, 300], [1010.0, 1010.0, 1010.0, 0], [1010.0, 1010.0, 1010.0, 1]]
    assert payload["samples_in_range"] == 801 and payload["point_count"] == 4
    assert "count 0" in payload["note"] and "was not being archived" in payload["note"]
    assert payload["summary"]["last"] == 1010.0 and "bins_left_out" not in payload


@respx.mock
async def test_get_history_says_which_bins_it_could_not_check(app_context):
    _pressure_rise(knows_empty_bins=False)
    payload = await _history(app_context, {"pv_name": "LAB:VAC:G1:PRES"})
    assert [row[4] for row in payload["points"]] == [500, 300, 1]
    assert payload["bins_left_out"].startswith("3 bins") and "count 0" not in payload["note"]


@respx.mock
async def test_get_history_without_empty_bins_does_not_mention_them(app_context):
    _archiver_answers([_bin(1795696848 + n, 1.0 + n, 0.5, 9.5, 10) for n in range(5)])
    assert "count 0" not in (await _history(app_context, {"pv_name": "A"}))["note"]


@respx.mock
async def test_plot_draws_the_value_held_in_a_stretch_without_samples(app_context):
    _pressure_rise()
    response = await _plot(app_context, {"pvs": ["LAB:VAC:G1:PRES"], "kind": "trend"})
    payload, page = json.loads(response[0].text), response[1].resource.text
    assert payload["pvs"][0]["samples_in_range"] == 801 and "bins_left_out" not in payload["pvs"][0]
    assert page.count("62.0") == 1  # the mean of the bin with the rise, not repeated for two days


@respx.mock
async def test_plot_says_when_bins_could_not_be_checked(app_context):
    _pressure_rise(knows_empty_bins=False)
    response = await _plot(app_context, {"pvs": ["LAB:VAC:G1:PRES"], "kind": "trend"})
    payload = json.loads(response[0].text)
    assert payload["pvs"][0]["bins_left_out"] == 3
