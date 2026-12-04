"""The daily report's RF, timing, laser-shutter and measurement sections."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from argus.providers.archiver.models import ArchiverSample, ArchiverSeries
from argus.services import daily_report
from argus.services.daily_report import DailyReport, render
from argus.services.report_service import inventory, resolve, signals

START = datetime(2026, 11, 3, tzinfo=timezone.utc)
END = START + timedelta(days=1)


def _s(hours: float, value, **kw) -> ArchiverSample:
    return ArchiverSample(timestamp=START + timedelta(hours=hours), value=value, **kw)


CONFIG = {
    "beamline": "X",
    "key_pvs": {"beam_on": {"pv": "X:BCM:CHARGE", "above": 100, "shutter_open": "X:SHT:RCAT_RB"}},
    "rf": {
        "stations": {
            "LLRF1": {"rf_on": "X:LLRF1:rf_ctrl", "interlock": "X:LLRF1:intlk",
                      "power_setpoint": "X:LLRF1:sp_power", "phase_setpoint": "X:LLRF1:sp_phase"},
            "LLRF9": "not a mapping",                                  # a typo must not stop the report
        },
        "channels": {"X:LLRF1:ad1:ch6": "K1_REVERSE", "X:LLRF1:ad1:ch4": "GUN_REVERSE"},
        "reflected": ["K1_REVERSE", "GUN_REVERSE", "UNKNOWN_CHANNEL"],
        "klystron_loops": {"S1": {"autoset": "X:KL1:AUTOSET_ON", "correction_avg": "X:KL1:CORR_AVG"}},
        "conditioning": ["X:RF:CONDITIONING01:STATUS"],
        "checks": {"reflected_power_spikes": {"factor_over_baseline": 3}},
    },
    "timing": {
        "evr": {"RF1": {"delay": "X:evr:Dly5-SP", "width": "X:evr:Wid5-SP"}, "bad": {"delay": "X:evr:*"}},
        "checks": {"setpoint_changes": True},
    },
    "laser_shutters": {
        "devices": {"CATLAS01": {"command": "X:SHT:CAT_SP", "position": "X:SHT:RCAT_RB"},
                    "EOSLAS01": {"command": "X:SHT:EOS_SP", "position": "X:SHT:REOS_RB"}},
        "auto_close": {"moving": "X:CHECKMOT:MOVING"},
    },
}

HISTORY = {
    "X:BCM:CHARGE": [_s(h, 220.0, min=200.0, max=240.0) for h in range(9, 20)],
    "X:SHT:RCAT_RB": [_s(-10, 0), _s(9, 1), _s(13, 0), _s(14, 1), _s(20, 0)],        # open 10 h, opened twice
    "X:SHT:CAT_SP": [_s(-10, 0), _s(9, 1), _s(13, 0), _s(14, 1), _s(20, 0)],
    "X:SHT:REOS_RB": [_s(-10, 0)],
    "X:SHT:EOS_SP": [_s(-10, 0), _s(16, 1)],                                       # commanded, never opened
    "X:CHECKMOT:MOVING": [_s(-10, 0), _s(13, 1), _s(13.01, 0)],
    "X:LLRF1:rf_ctrl": [_s(-10, "ON"), _s(14, "OFF"), _s(14.5, "ON")],
    "X:LLRF1:intlk": [_s(-10, 0), _s(14, 1), _s(14.4, 0)],
    "X:LLRF1:sp_power": [_s(-10, 27.7), _s(11, 28.0), _s(17, 27.5)],
    "X:LLRF1:sp_phase": [_s(-10, 135.0)],
    "X:LLRF1:ad1:ch6:amp_average_s": [_s(h, 0.2, max=0.25) for h in range(24)] + [_s(14, 0.3, max=2.0)],
    "X:LLRF1:ad1:ch4:amp_average_s": [_s(h, 0.25, max=0.3) for h in range(24)],
    "X:KL1:AUTOSET_ON": [_s(-10, 1)],
    "X:KL1:CORR_AVG": [_s(h, 2.0, min=1.9, max=2.1) for h in range(24)],
    "X:RF:CONDITIONING01:STATUS": [_s(-10, 0), _s(7, 1), _s(8, 0)],
    "X:evr:Dly5-SP": [_s(-10, 8977.2), _s(12, 8978.0)],
    "X:evr:Wid5-SP": [_s(-10, 100.0)],
}


class _Archiver:
    def __init__(self, history=HISTORY):
        self.history = history

    async def get_data(self, pv, start, end, *, max_points=None, timeout=8.0):
        if pv not in self.history:
            raise RuntimeError("no data")
        return ArchiverSeries(pv_name=pv, samples=[s for s in self.history[pv] if s.timestamp < end])


async def _expand(pattern, limit):
    return [], False


def _resolution(config=CONFIG):
    return resolve(config, inventory(["epicsConfiguration: {iocs: {}}"]))


def test_signals_read_the_sections_and_skip_what_is_malformed():
    by = {(s.section, s.item, s.role): s for s in signals(CONFIG)}
    assert by[("rf", "LLRF1", "rf_on")].discrete
    assert by[("rf", "K1_REVERSE", "reflected")].pv == "X:LLRF1:ad1:ch6:amp_average_s"
    assert not by[("rf", "K1_REVERSE", "reflected")].discrete
    assert ("rf", "UNKNOWN_CHANNEL", "reflected") not in by                  # not in rf.channels
    assert not any(s.item == "LLRF9" for s in by.values())
    assert by[("timing", "evr:RF1", "delay")].pv == "X:evr:Dly5-SP"
    assert ("timing", "evr:bad", "delay") not in by                         # patterns are not settings
    assert by[("rf", "CONDITIONING01", "conditioning")].discrete
    assert by[("shutters", "auto_close", "moving")].pv == "X:CHECKMOT:MOVING"
    assert by[("beam", "beam_on", "shutter_open")].pv == "X:SHT:RCAT_RB"
    # the report's coverage (and archiving) includes them
    assert {"X:LLRF1:sp_power", "X:SHT:REOS_RB", "X:evr:Wid5-SP"} <= set(_resolution().key_pvs)


def test_no_sections_no_signals():
    assert signals({}) == []
    assert signals({"rf": "oops", "timing": [], "laser_shutters": None}) == []


async def test_rf_timing_and_shutter_facts():
    facts = await DailyReport(_Archiver(), _expand).facts(CONFIG, _resolution(), START, END)
    rf = facts["rf"]
    st = rf["stations"]["LLRF1"]
    assert st["rf_on"]["share"] == {"ON": 0.9792, "OFF": 0.0208}
    assert len(st["interlock"]["changes"]) == 2
    assert st["power_setpoint"] == {"first": 27.7, "last": 27.5, "changes": 2,
                                    "times": ["2026-11-03T11:00:00Z", "2026-11-03T17:00:00Z"]}
    spikes = {r["channel"]: r["spike"] for r in rf["reflected"]}
    assert spikes == {"K1_REVERSE": True, "GUN_REVERSE": False}
    assert rf["klystron_loops"]["S1"]["correction_avg"]["mean"] == 2.0
    assert len(rf["conditioning"]["CONDITIONING01"]["changes"]) == 2
    kinds = {(f["device"], f["kind"]) for f in rf["flags"]}
    assert ("K1_REVERSE", "reflected power spike") in kinds and ("LLRF1", "interlock changed 2x") in kinds

    assert facts["timing"]["settings"] == 2 and facts["timing"]["read"] == 2
    assert [(c["channel"], c["role"], c["first"], c["last"]) for c in facts["timing"]["changed"]] == \
        [("evr:RF1", "delay", 8977.2, 8978.0)]

    sh = {r["shutter"]: r for r in facts["shutters"]["shutters"]}
    assert sh["CATLAS01"]["open_hours"] == 10.0 and sh["CATLAS01"]["opened"] == 2 and not sh["CATLAS01"]["open_at_end"]
    assert facts["shutters"]["motor_move_closures"] == 1
    assert [f["device"] for f in facts["shutters"]["flags"]] == ["EOSLAS01"]      # commanded open, still closed
    assert facts["beam"]["shutter"] == {"pv": "X:SHT:RCAT_RB", "open_hours": 10.0, "open_at_end": False}

    title, body = render(facts)
    assert "| LLRF1 | ON 98%, OFF 2% | 2 | 2 | 27.7 → 27.5 (2 changes) | 135 |" in body
    assert "2 channels read, 1 with spikes: K1_REVERSE max 2" in body
    assert "| evr:RF1 | delay | 8.98e+03 → 8.98e+03 (1 changes) | 2026-11-03T12:00:00Z |" in body
    assert "| CATLAS01 | 10 | 2 | closed |" in body
    assert "Closed 1 times by the motor-movement interlock" in body
    assert "Cathode laser shutter (`X:SHT:RCAT_RB`) open 10 h" in body
    assert "| shutters | EOSLAS01 | command and position disagree at end of window |" in body


async def test_a_stale_sample_is_a_gap_not_no_beam():
    """The appliance returns the last sample before the window: a BCM silent since October
    must not be reported as 'no beam' on a day it was not archived."""
    history = {"X:BCM:CHARGE": [ArchiverSample(timestamp=START - timedelta(days=6), value=0.9)]}
    facts = await DailyReport(_Archiver(history), _expand).facts(CONFIG, _resolution(), START, END)
    assert facts["beam"] is None
    assert "X:BCM:CHARGE" in facts["gaps"]
    assert "No beam" not in render(facts)[1]


async def test_old_beam_on_without_pv_does_not_break_the_report():
    config = {**CONFIG, "key_pvs": {"beam_on": {"all": [{"pv": "X:BCM:CHARGE", "above": 1}]}}}
    facts = await DailyReport(_Archiver(), _expand).facts(config, _resolution(config), START, END)
    assert facts["beam"] is None


# --- measurements -------------------------------------------------------------------

def _day(root):
    d = root / "2026_11_03"
    acq = d / "Emittance" / "UTL02_X" / "19h_05m_51s"
    elab = d / "Emittance" / "UTL02_X" / "19h_05m_51s_ElabEmit"
    acq.mkdir(parents=True)
    elab.mkdir()
    (acq / "pos001").mkdir()
    (acq / "info.txt").write_text("Name\tUTL02\nEnergy\t136\nUserComment\tafter the trajectory correction\n")
    (acq / "MAG.txt").write_text("Name\tReadout\tSetPoint\tStatus\nPTLQUA01\t0.7\t0.7\t1\n")
    (elab / "EmittanceResults.txt").write_text(
        "Ax\tLabel\tValue\tErr\tUnits\nX\tnemit\t3.33302\t0.286659 um\nBack-tracking @ CMBTHV01\n")
    spot = d / "Spot" / "AC201" / "12h_48m_55s"
    spot.mkdir(parents=True)
    (d / "FolderList.txt").write_text(
        "12h_48m_55s: Spot/AC201, SScoalne nAoCi2d   s c a n   p e r   m i s u r a   s p o t   s u   A C 2   "
        "1 1 0 - 1 2 5\n"
        "19h_05m_51s: Emittance/UTL02_X, \n")
    return d


async def test_measurements_from_the_data_share(tmp_path):
    _day(tmp_path)
    config = {"beamline": "X", "measurements": {"root": str(tmp_path)}}
    facts = await DailyReport(_Archiver({}), _expand).facts(config, _resolution(config), START, END)
    m = facts["measurements"]
    assert m["status"] == "ok" and m["counts"]["acquisitions"] == 2 and m["counts"]["not_analysed"] == 1
    assert m["best"]["Emittance/UTL02_X"]["nemit_um"] == 3.33302
    body = render(facts)[1]
    assert "2 acquisitions saved by the MATLAB tools" in body
    assert "| Emittance/UTL02_X | εnx = 3.33 ± 0.29 µm | 19:05:51 |" in body
    assert "| 19:05:51 | Emittance UTL02 X | εnx = 3.33 ± 0.29 µm | after the trajectory correction |" in body
    assert "| 12:48:55 | Spot AC201 | not analysed | Scan AC2 / Solenoid scan per misura spot su AC2 110-125 |" in body


async def test_measurements_not_mounted_or_absent_day_or_not_configured(tmp_path):
    config = {"beamline": "X", "measurements": {"root": str(tmp_path / "nowhere")}}
    facts = await DailyReport(_Archiver({}), _expand).facts(config, _resolution(config), START, END)
    assert facts["measurements"]["status"] == "unavailable"
    assert "were not read (the data share is not mounted here)" in render(facts)[1]

    config = {"beamline": "X", "measurements": {"root": str(tmp_path)}}            # mounted, no folder that day
    facts = await DailyReport(_Archiver({}), _expand).facts(config, _resolution(config), START, END)
    assert "No measurement folder for the day" in render(facts)[1]

    facts = await DailyReport(_Archiver({}), _expand).facts({"beamline": "X"}, _resolution({}), START, END)
    assert facts["measurements"] is None and "## Measurements" not in render(facts)[1]


async def test_a_hung_share_does_not_block_the_report(tmp_path, monkeypatch):
    def hang(root, day, timeout):
        import time
        time.sleep(2)

    monkeypatch.setattr(daily_report, "_read_measurements", hang)
    monkeypatch.setattr(daily_report, "MEASUREMENTS_GRACE_S", 0.1)
    config = {"beamline": "X", "measurements": {"root": str(tmp_path), "timeout_s": 0.1}}
    facts = await asyncio.wait_for(
        DailyReport(_Archiver({}), _expand).facts(config, _resolution(config), START, END), 1.5)
    assert facts["measurements"]["status"] == "timeout"
    assert "did not answer" in render(facts)[1]


async def test_an_env_root_overrides_the_description(tmp_path, monkeypatch):
    _day(tmp_path)
    monkeypatch.setenv("ARGUS_MEASUREMENTS_ROOT", str(tmp_path))
    config = {"beamline": "X", "measurements": {"root": "/nfs/data"}}
    facts = await DailyReport(_Archiver({}), _expand).facts(config, _resolution(config), START, END)
    assert facts["measurements"]["root"] == str(tmp_path)


def test_klystron_loop_working_point_is_not_an_operator_change():
    from argus.services.measurement_folders import diff_snapshots
    a = {"KLOOP": {"KL2_WP": 0.2169, "KL2_WP_EN": 1, "KL2_SLOW_GAIN": 0.15}}
    b = {"KLOOP": {"KL2_WP": 0.2189, "KL2_WP_EN": 0, "KL2_SLOW_GAIN": 0.15}}
    assert [c["name"] for c in diff_snapshots(a, b)] == ["KL2_WP_EN"]


def test_single_acquisitions_are_not_studies():
    from argus.services.daily_report import _render_measurements
    m = {"root": "/d", "day": "2026_11_03", "status": "ok", "counts": {"acquisitions": 3, "not_analysed": 0},
         "series": [{"type": "Spot", "screen": "AC101", "axis": None, "from": "12:39:18", "to": "12:39:18", "count": 1},
                    {"type": "Emittance", "screen": "UTL02", "axis": "X", "from": "17:37:49", "to": "19:05:51",
                     "count": 12}]}
    body = "\n".join(_render_measurements(m))
    assert "| Emittance | UTL02 X | 17:37:49 | 19:05:51 | 12 |" in body and "| Spot | AC101 |" not in body
