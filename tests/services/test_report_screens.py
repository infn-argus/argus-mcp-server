from __future__ import annotations

from datetime import datetime, timedelta, timezone

from argus.providers.archiver.models import ArchiverSample, ArchiverSeries
from argus.services.daily_report import DailyReport, render
from argus.services.report_screens import beam_intervals, merge, subtract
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


def _with(screens: dict | None = None, beam: dict | None = None) -> dict:
    return CONFIG | {"screens": CONFIG["screens"] | (screens or {}),
                     "key_pvs": {"beam_on": beam or CONFIG["key_pvs"]["beam_on"]}}


CHARGE = {"pv": "X:FCT", "below": -30, "s": 0.2}


def _charge() -> dict:           # beam 8-11 h, a negative signal
    return {"X:FCT": [_s(h / 2, -120.0 if 8 <= h / 2 < 11 else -0.5) for h in range(48)]}


async def test_beam_can_be_below_a_limit():
    facts = await _facts(_history() | _charge(), _with(beam=CHARGE))
    assert facts["beam"]["on_hours"] == 3 and facts["beam"]["on_mean"] == -120
    assert "Beam on for 3 h (minute average of `X:FCT` below -30); mean then -120." in render(facts)[1]


async def test_never_below_the_limit_is_no_beam():
    facts = await _facts(_history() | {"X:FCT": [_s(h, -2.0) for h in range(24)]}, _with(beam=CHARGE))
    assert "No beam: the minute average of `X:FCT` never went below -30." in render(facts)[1]


async def test_cameras_count_only_with_beam_when_asked():
    dark = [_s(h + 0.5, 100.0 if 8 <= h < 11 else 5000.0) for h in range(24)]
    history = _history() | _charge() | {"X:SCN01:CAM01:Total": dark}
    first = (await _facts(history, _with({"only_with_beam": True}, CHARGE)))["screens"]["screens"][0]
    assert first["measuring_hours"] == 6 and first["beam_hours"] == 3 and first["stats"]["total"]["max"] == 100
    assert (await _facts(history, _with(beam=CHARGE)))["screens"]["screens"][0]["stats"]["total"]["max"] == 5000


async def test_unknown_beam_gives_no_camera_values():
    facts = await _facts(_history(), _with({"only_with_beam": True}, CHARGE))
    assert facts["screens"]["screens"][0]["beam_hours"] is None and facts["screens"]["screens"][0]["stats"] == {}
    assert "When there was beam is not known" in render(facts)[1]


async def test_binned_samples_are_centred_on_their_time():
    class Binned(_Archiver):
        async def get_data(self, pv, start, end, *, max_points=None, timeout=8.0):
            bins = [ArchiverSample(timestamp=START + timedelta(seconds=30 + 60 * i), value=-99.0 if i in (10, 11) else 0.0,
                                   count=60) for i in range(1440)]
            return ArchiverSeries(pv_name=pv, samples=bins, binned=True)

    on = await beam_intervals(_with(beam=CHARGE), Binned({}), START, END)
    assert on == [(START + timedelta(minutes=10), START + timedelta(minutes=12))]


async def test_above_is_reported_as_before():
    """A beamline that uses `above` and none of the new options reads and prints what it did."""
    facts = await _facts(_history(), {k: v for k, v in CONFIG.items() if k != "screens"})
    assert set(facts["beam"]) == {"pv", "above", "mean", "max", "bins_with_data"}
    body = render(facts)[1]
    assert "`X:NACQ`: mean 2.75, max 5." in body and "With beam" not in body and "Beam on for" not in body


SPOT_VALUES = VALUES + """
    spots: {devgroup: diag, devtype: spot, iocprefix: "X:SPOT", devices: [{name: SCN01}, {name: SCN02}]}
"""


def _spot_config(name: str = "SCN02") -> dict:
    first, second = CONFIG["screens"]["line"]
    return CONFIG | {
        "interfaces": CONFIG["interfaces"] | {"spot": {
            "centroid_x": "{pv}:X", "sigma_x": "{pv}:SX", "match": "{pv}:MATCH", "saturated": "{pv}:SAT"}},
        "groups": CONFIG["groups"] | {"spots": {"select": {"devtype": "spot"}, "interface": "spot"}},
        "screens": CONFIG["screens"] | {"line": [first, second | {"spot": name}]}}


async def _spot_facts(config: dict, saturated: float = 0.0) -> dict:
    every = [h + 0.5 for h in range(24)]
    history = _history() | {f"X:SPOT:SCN02:{k}": [_s(h, v) for h in every]
                            for k, v in {"X": 500.0, "SX": 20.0, "MATCH": 80.0, "SAT": saturated}.items()}
    # no light for an hour: the spot publishes NaN
    history["X:SPOT:SCN02:X"][14] = _s(14.5, float("nan"))
    return await DailyReport(_Archiver(history), _expand).facts(config, resolve(config, inventory([SPOT_VALUES])), START, END)


async def test_a_spot_device_replaces_the_cameras_centroid_and_size():
    facts = await _spot_facts(_spot_config())
    first, second = facts["screens"]["screens"]
    assert "spot" not in first and first["centroid_off"]
    assert second["stats"]["centroid_x"]["mean"] == 500 and second["stats"]["sigma_x"]["mean"] == 20
    assert second["stats"]["total"]["max"] == 50 and second["measuring_hours"] == 5.75      # still the camera's
    body = render(facts)[1]
    assert "| SCN02 | 8 | 1 | out | 2.25 | 5.75 | 50 / 50 | 500 / - | 20 / - | 80 |" in body
    assert "| not computed | not computed | - |" in body and "saturated" not in body


async def test_a_saturated_spot_is_flagged():
    facts = await _spot_facts(_spot_config(), saturated=0.2)
    assert ("SCN02", "image saturated: the size of the spot is not reliable") in \
        {(f["device"], f["kind"]) for f in facts["screens"]["flags"]}


async def test_an_unknown_spot_device_does_not_fall_back_on_the_camera():
    facts = await _spot_facts(_spot_config("SCN99"))
    assert list(facts["screens"]["screens"][1]["stats"]) == ["total"]
    assert "its spot device is not in the report's groups" in render(facts)[1]


async def test_the_peak_has_its_column_when_a_spot_device_gives_it():
    config = _spot_config()
    config["interfaces"]["spot"] |= {"total": "{pv}:LIGHT", "peak": "{pv}:PEAK"}
    history = _history() | {f"X:SPOT:SCN02:{k}": [_s(h + 0.5, v) for h in range(24)]
                            for k, v in {"LIGHT": 900.0, "PEAK": 60.0, "X": 500.0, "SX": 20.0, "MATCH": 80.0}.items()}

    async def body(cfg):
        return render(await DailyReport(_Archiver(history), _expand).facts(
            cfg, resolve(cfg, inventory([SPOT_VALUES])), START, END))[1]

    text = await body(config)
    assert "| Image total, mean / max | Peak, mean / max | Centroid" in text       # SCN01 still counts the whole image
    assert "| SCN02 | 8 | 1 | out | 2.25 | 5.75 | 900 / 900 | 60 / 60 | 500 / - | 20 / - | 80 |" in text
    assert "| 100 / 100 | - | not computed | not computed | - |" in text
    table = [x for x in text.split("## Screens in the beam")[1].splitlines() if x.startswith("|")]
    assert len({x.count("|") for x in table[:4]}) == 1
    config["screens"]["line"] = [entry | {"spot": "SCN02"} for entry in config["screens"]["line"]]
    assert "| Light, mean / max | Peak, mean / max |" in await body(config)


async def test_readings_count_only_with_beam_when_asked():
    noise = [_s(h + 0.5, 2.0 if 8 <= h < 11 else 70.0) for h in range(24)]      # BPM00: before every screen
    history = _history() | _charge() | {"X:BPM00": noise}
    facts = await _facts(history, _with({"readings_only_with_beam": True}, CHARGE))
    before, between, _ = facts["screens"]["readings"]
    assert before["valid_hours"] == 24 and before["beam_hours"] == 3
    assert before["stats"]["mean"] == before["stats"]["max"] == 2
    assert between["beam_hours"] == 0 and between["stats"] is None      # SCN01 was in for all of the beam
    body = render(facts)[1]
    assert "| Reading | Unit | Valid (h) | With beam (h) | Mean | Min | Max |" in body
    assert "| BPM00 x |  | 24 | 3 | 2 | 2 | 2 |" in body and "| BPM01 x |  | 17.5 | 0 | - | - | - |" in body
    assert "With beam (h) | Image total" not in body                    # the cameras have their own option

    without = await _facts(history, _with(beam=CHARGE))
    assert without["screens"]["readings"][0]["stats"]["max"] == 70 and "beam_hours" not in without["screens"]["readings"][0]
    assert "| Reading | Unit | Valid (h) | Mean | Min | Max |" in render(without)[1]


async def test_the_beam_limit_can_be_above_for_the_readings_too():
    beam = {"pv": "X:FCT", "above": 30, "s": 0.2}
    history = _history() | {"X:FCT": [_s(h / 2, 120.0 if 8 <= h / 2 < 11 else 0.5) for h in range(48)]}
    facts = await _facts(history, _with({"readings_only_with_beam": True}, beam))
    assert facts["screens"]["readings"][0]["beam_hours"] == 3


async def test_unknown_beam_gives_no_readings():
    facts = await _facts(_history(), _with({"readings_only_with_beam": True}, CHARGE))
    assert facts["screens"]["readings"][0]["stats"] is None and facts["screens"]["readings"][0]["beam_hours"] is None
    assert "When there was beam is not known (no history), so no reading is given." in render(facts)[1]
