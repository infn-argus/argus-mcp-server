from __future__ import annotations

from datetime import datetime, timedelta, timezone

from argus.providers.archiver.models import ArchiverSample, ArchiverSeries
from argus.services.daily_report import DailyReport, render
from argus.services.report_screens import merge, subtract
from argus.services.report_service import inventory, resolve, signals

START = datetime(2026, 12, 16, tzinfo=timezone.utc)
END = START + timedelta(days=1)


def _t(h: float) -> datetime:
    return START + timedelta(hours=h)


def _s(h: float, value) -> ArchiverSample:
    return ArchiverSample(timestamp=_t(h), value=value)


VALUES = """
epicsConfiguration:
  iocs:
    mot: {devgroup: mot, iocprefix: X, devices: [{name: "SCN01:MOT01"}, {name: "SCN02:MOT01"}]}
    cam: {devgroup: cam, iocprefix: X, devices: [{name: "SCN01:CAM01"}, {name: "SCN02:CAM01"}]}
"""
CONFIG = {
    "beamline": "X",
    "interfaces": {
        "motor": {"high_limit": "{pv}.HLS", "low_limit": "{pv}.LLS"},
        "camera": {"acquiring": "{pv}:Acquire_RBV", "total": "{pv}:Total", "centroid_x": "{pv}:CX", "sigma_x": "{pv}:SX"},
    },
    "groups": {"motors": {"select": {"devgroup": "mot"}, "interface": "motor"},
               "cameras": {"select": {"devgroup": "cam"}, "interface": "camera"}},
    "key_pvs": {"beam_on": {"pv": "X:NACQ", "above": 1, "s": 1.5}},
    "screens": {
        "inserted": "high_limit", "extracted": "low_limit",
        "line": [{"motor": "SCN01:MOT01", "camera": "SCN01:CAM01", "s": 1.0},
                 {"motor": "SCN02:MOT01", "camera": "SCN02:CAM01", "s": 5.0}],
        "readings": [{"name": "BPM00 x", "pv": "X:BPM00", "s": 0.5}, {"name": "BPM01 x", "pv": "X:BPM01", "s": 1.5},
                     {"name": "BPM02 x", "pv": "X:BPM02", "s": 6.0}, "a typo"],
    },
}


def _history() -> dict:
    every = [h + 0.5 for h in range(24)]
    return {
        # SCN01 in 6-12 h (leaves "out" a quarter of an hour earlier); SCN02 in 10-18 h
        "X:SCN01:MOT01.HLS": [_s(-1, 0), _s(6, 1), _s(12, 0)],
        "X:SCN01:MOT01.LLS": [_s(-1, 1), _s(5.75, 0), _s(12.25, 1)],
        "X:SCN02:MOT01.HLS": [_s(-1, 0), _s(10, 1), _s(18, 0)],
        "X:SCN02:MOT01.LLS": [_s(-1, 1), _s(10, 0), _s(18, 1)],
        "X:SCN01:CAM01:Acquire_RBV": [_s(-1, 1)], "X:SCN02:CAM01:Acquire_RBV": [_s(-1, 1)],
        "X:SCN01:CAM01:Total": [_s(h, 100.0 if 6 <= h < 12 else 7.0) for h in every],
        "X:SCN01:CAM01:CX": [_s(h, 0.0) for h in every], "X:SCN01:CAM01:SX": [_s(h, 0.0) for h in every],
        # behind SCN01 until 12.25 h: the 900s are not beam
        "X:SCN02:CAM01:Total": [_s(h, 900.0 if h < 12.25 else 50.0) for h in every],
        "X:SCN02:CAM01:CX": [_s(h, 320.0) for h in every], "X:SCN02:CAM01:SX": [_s(h, 4.0) for h in every],
        "X:BPM00": [_s(h, 1.0) for h in every],
        "X:BPM01": [_s(h, 99.0 if 5.75 <= h < 12.25 else 2.0) for h in every],
        "X:BPM02": [_s(h, 99.0 if 5.75 <= h < 18 else 3.0) for h in every],
        "X:NACQ": [_s(h, 5.0 if 6 <= h < 12 else 2.0) for h in every],
    }


class _Archiver:
    def __init__(self, history: dict) -> None:
        self.history = history

    async def get_data(self, pv, start, end, *, max_points=None, timeout=8.0):
        if pv not in self.history:
            raise RuntimeError("no data")
        return ArchiverSeries(pv_name=pv, samples=[s for s in self.history[pv] if s.timestamp < end])


async def _expand(pattern, limit):
    return [], False


async def _facts(history: dict, config: dict = CONFIG) -> dict:
    return await DailyReport(_Archiver(history), _expand).facts(config, resolve(config, inventory([VALUES])), START, END)


def test_intervals():
    assert merge([(_t(3), _t(5)), (_t(1), _t(4))]) == [(_t(1), _t(5))]
    assert subtract([(_t(0), _t(10))], [(_t(2), _t(3)), (_t(9), _t(12))]) == [(_t(0), _t(2)), (_t(3), _t(9))]


async def test_a_screen_shadows_what_comes_after_it():
    facts = await _facts(_history())
    first, second = facts["screens"]["screens"]
    assert first["inserted_hours"] == 6 and first["shadowed_hours"] == 0 and first["measuring_hours"] == 6
    assert first["stats"]["total"]["mean"] == 100
    assert second["inserted_hours"] == 8 and second["shadowed_hours"] == 2.25 and second["measuring_hours"] == 5.75
    assert second["stats"]["total"]["max"] == 50 and second["stats"]["centroid_x"]["mean"] == 320

    before, between, after = facts["screens"]["readings"]
    assert before["valid_hours"] == 24 and before["stats"]["mean"] == 1
    assert between["valid_hours"] == 17.5 and between["stats"]["max"] == 2       # moving counts as in the way
    assert after["valid_hours"] == 11.75 and after["stats"]["max"] == 3
    assert facts["beam"]["max"] == 2 and facts["beam"]["valid_hours"] == 17.5


async def test_zero_centroids_are_not_computed_rather_than_a_position():
    facts = await _facts(_history())
    first = facts["screens"]["screens"][0]
    assert first["centroid_off"] and list(first["stats"]) == ["total"]
    _, body = render(facts)
    assert "| SCN01 | 6 | 1 | out | 0 | 6 | 100 / 100 | not computed | not computed |" in body
    assert "| SCN02 | 8 | 1 | out | 2.25 | 5.75 | 50 / 50 | 320 / - | 4 / - |" in body
    assert "the camera does not compute the centroid" in body


async def test_a_camera_that_is_off_is_flagged():
    history = _history() | {"X:SCN01:CAM01:Acquire_RBV": [_s(-1, 0)]}
    facts = await _facts(history)
    assert facts["screens"]["screens"][0]["measuring_hours"] == 0
    assert ("SCN01", "screen in the beam without its camera acquiring") in \
        {(f["device"], f["kind"]) for f in facts["screens"]["flags"]}


async def test_unknown_positions_mask_nothing_and_are_said():
    history = {k: v for k, v in _history().items() if ".HLS" not in k and ".LLS" not in k}
    facts = await _facts(history)
    assert facts["screens"]["readings"][2]["valid_hours"] == 24 and "valid_hours" not in facts["beam"]
    assert "nothing is masked for: SCN01, SCN02" in render(facts)[1]


async def test_position_known_only_from_its_first_sample():
    history = _history() | {"X:SCN01:MOT01.HLS": [_s(6, 1)], "X:SCN01:MOT01.LLS": [_s(6, 0)]}
    assert (await _facts(history))["screens"]["screens"][0]["inserted_hours"] == 18


async def test_beam_hidden_all_day_is_not_reported_as_no_beam():
    history = _history() | {"X:SCN01:MOT01.HLS": [_s(-1, 1)], "X:SCN01:MOT01.LLS": [_s(-1, 0)]}
    assert "`X:NACQ` has no valid reading in the window." in render(await _facts(history))[1]


async def test_without_a_screens_section_nothing_changes():
    config = {k: v for k, v in CONFIG.items() if k != "screens"}
    facts = await _facts(_history(), config)
    assert facts["screens"] is None and facts["beam"]["max"] == 5 and "Screens in the beam" not in render(facts)[1]


def test_readings_are_required_pvs():
    assert [s.pv for s in signals(CONFIG) if s.section == "screens"] == ["X:BPM00", "X:BPM01", "X:BPM02"]


async def test_readings_are_scaled_to_their_unit():
    config = CONFIG | {"screens": CONFIG["screens"] | {
        "readings": [{"name": "BPM00 x", "pv": "X:BPM00", "s": 0.5, "scale": -1e-3, "unit": "mm"}]}}
    history = _history() | {"X:BPM00": [_s(1, 1000.0), _s(2, 3000.0)]}
    facts = await _facts(history, config)
    assert facts["screens"]["readings"][0]["stats"] | {"hours": 0} == {"mean": -2.0, "min": -3.0, "max": -1.0, "hours": 0}
    assert "| BPM00 x | mm | 24 | -2 | -3 | -1 |" in render(facts)[1]
