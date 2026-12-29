from datetime import datetime, timedelta

import httpx
import pytest
import respx

from argus.config.settings import ArchiverSettings
from argus.providers.archiver.archiver_appliance import ArchiverApplianceProvider
from argus.providers.archiver.exceptions import ArchiverQueryError, ArchiverUnavailableError, ArchiverUnconfiguredError


def _configured() -> ArchiverApplianceProvider:
    return ArchiverApplianceProvider(ArchiverSettings(_env_file=None, ARCHIVER_BASE_URL="http://archiver.test"))


async def test_unconfigured_raises_clean_error():
    provider = ArchiverApplianceProvider(ArchiverSettings(_env_file=None))
    assert provider.is_configured() is False
    with pytest.raises(ArchiverUnconfiguredError):
        await provider.get_data("QF12:CURRENT", datetime.now() - timedelta(hours=1), datetime.now())


@respx.mock
async def test_get_data_parses_samples():
    provider = _configured()
    respx.get("http://archiver.test/retrieval/data/getData.json").mock(
        return_value=httpx.Response(
            200,
            json=[{"data": [{"secs": 1700000000, "nanos": 0, "val": 4.2, "severity": 0}]}],
        )
    )
    series = await provider.get_data("QF12:CURRENT", datetime.now() - timedelta(hours=1), datetime.now())
    assert series.pv_name == "QF12:CURRENT"
    assert series.samples[0].value == 4.2


@respx.mock
async def test_get_data_translates_connection_error():
    provider = _configured()
    respx.get("http://archiver.test/retrieval/data/getData.json").mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(ArchiverUnavailableError):
        await provider.get_data("QF12:CURRENT", datetime.now() - timedelta(hours=1), datetime.now())


@respx.mock
async def test_get_data_unexpected_shape_raises_query_error():
    provider = _configured()
    # An empty list response means series[0] raises IndexError -> ArchiverQueryError.
    respx.get("http://archiver.test/retrieval/data/getData.json").mock(return_value=httpx.Response(200, json=[]))
    with pytest.raises(ArchiverQueryError):
        await provider.get_data("QF12:CURRENT", datetime.now() - timedelta(hours=1), datetime.now())


@respx.mock
async def test_get_data_max_points_uses_optimized_and_parses_bins_and_raw():
    provider = _configured()
    route = respx.get("http://archiver.test/retrieval/data/getData.json").mock(
        return_value=httpx.Response(200, json=[{
            "meta": {"EGU": "A"},
            "data": [
                {"secs": 1700000000, "nanos": 0, "val": [1.5, 0.2, 1.0, 2.0, 10.0]},
                {"secs": 1700000100, "nanos": 0, "val": 3.0, "severity": 0},
            ],
        }])
    )
    series = await provider.get_data("QF12:CURRENT", datetime.now() - timedelta(hours=1), datetime.now(),
                                      max_points=100)
    assert route.calls.last.request.url.params["pv"] == "optimized_100(QF12:CURRENT)"
    assert series.binned and series.units == "A"
    first, second = series.samples
    assert (first.value, first.min, first.max, first.count) == (1.5, 1.0, 2.0, 10)
    assert (second.value, second.count) == (3.0, None)
    assert first.timestamp.tzinfo is not None


@respx.mock
async def test_get_data_raw_waveform_is_not_mistaken_for_a_bin():
    provider = _configured()
    respx.get("http://archiver.test/retrieval/data/getData.json").mock(
        return_value=httpx.Response(200, json=[{"data": [{"secs": 1700000000, "val": [1, 2, 3, 4, 5]}]}])
    )
    series = await provider.get_data("WF", datetime.now() - timedelta(hours=1), datetime.now())
    assert series.samples[0].value == [1, 2, 3, 4, 5] and not series.binned


# --- bins without samples: optimized_N repeats the last bin that had some ---

_VACUUM = [2e-6, 1e-7, 1e-6, 3e-6, 500.0]
_RISE = [62.0, 204.0, 1e-6, 1010.0, 300.0]


def _appliance(bins, with_last):
    """An appliance that answers optimized_N with ``bins`` and optimLastSample_N with ``with_last``."""

    def answer(request):
        new = request.url.params["pv"].startswith("optimLastSample_")
        values = with_last if new else bins
        if isinstance(values, Exception):
            raise values
        if isinstance(values, httpx.Response):
            return values
        return httpx.Response(200, json=[{"meta": {"EGU": "mbar"}, "data": [
            {"secs": 1900000000 + 7200 * n, "nanos": 0, "val": v} for n, v in enumerate(values)]}])

    return respx.get("http://archiver.test/retrieval/data/getData.json").mock(side_effect=answer)


async def _bins(**kwargs):
    return await _configured().get_data("LAB:VAC:G1:PRES", datetime.now() - timedelta(days=15), datetime.now(),
                                        max_points=100, **kwargs)


@respx.mock
async def test_bins_without_samples_hold_the_last_value_and_not_the_last_statistics():
    route = _appliance(
        [_VACUUM, _RISE, _RISE, _RISE],
        [[*_VACUUM, 2e-6], [*_RISE, 1010.0], [1010.0, 0.0, 1010.0, 1010.0, 0.0, 1010.0],
         [1010.0, 0.0, 1010.0, 1010.0, 0.0, 1010.0]],
    )
    series = await _bins()
    assert [c.request.url.params["pv"] for c in route.calls] == [
        "optimized_100(LAB:VAC:G1:PRES)", "optimLastSample_100(LAB:VAC:G1:PRES)"]
    assert [(s.value, s.min, s.max, s.count) for s in series.samples] == [
        (2e-6, 1e-6, 3e-6, 500), (62.0, 1e-6, 1010.0, 300), (1010.0, 1010.0, 1010.0, 0), (1010.0, 1010.0, 1010.0, 0)]
    assert series.binned and series.units == "mbar" and series.bins_left_out == 0


@respx.mock
async def test_a_repeated_bin_that_has_samples_is_kept():
    # A signal that toggles regularly has the same numbers in every bin.
    toggles = [0.5, 0.5, 0.0, 1.0, 8.0]
    _appliance([toggles, toggles, toggles], [[*toggles, 1.0], [*toggles, 0.0], [1.0, 0.0, 1.0, 1.0, 0.0, 1.0]])
    assert [(s.value, s.count) for s in (await _bins()).samples] == [(0.5, 8), (0.5, 8), (1.0, 0)]


@respx.mock
async def test_a_first_bin_without_samples_is_not_counted_as_one():
    before = [5.0, 0.0, 5.0, 5.0, 1.0]
    _appliance([before, before, _VACUUM], [[5.0, 0.0, 5.0, 5.0, 0.0, 5.0]] * 2 + [[*_VACUUM, 2e-6]])
    assert [(s.value, s.count) for s in (await _bins()).samples] == [(5.0, 0), (5.0, 0), (2e-6, 500)]


@respx.mock
async def test_bins_that_all_differ_take_one_request():
    route = _appliance([_VACUUM, _RISE], AssertionError("not needed"))
    assert len((await _bins()).samples) == 2 and route.call_count == 1


@respx.mock
@pytest.mark.parametrize("answer", [
    httpx.Response(404), httpx.Response(200, json=[]), httpx.Response(200, text="<html>"),
    httpx.ReadTimeout("slow"), [_VACUUM, _RISE, _RISE, _RISE], [1010.0, 1010.0],
])
async def test_repeats_that_cannot_be_checked_are_left_out_and_counted(answer):
    _appliance([_VACUUM, _RISE, _RISE, _RISE], answer)
    series = await _bins()
    assert [s.value for s in series.samples] == [2e-6, 62.0] and series.bins_left_out == 2


@respx.mock
async def test_the_second_request_does_not_outlive_the_time_given():
    route = _appliance([_VACUUM, _RISE, _RISE], AssertionError("no time left"))
    series = await _bins(timeout=0.4)
    assert route.call_count == 1 and series.bins_left_out == 1
