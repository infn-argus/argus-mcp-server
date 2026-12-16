"""The daily operations report: facts computed from archived history, rendered as a logbook entry.

Code measures, the model explains: every number here is computed from the Archiver
Appliance for the PVs deploy/argus-report.yaml names (see report_service.py). The facts
are kept as JSON next to the rendered Markdown, so a later summary written by a model can
be checked against them.

Two kinds of PV are read differently:
* discrete (states, setpoints, motor done/limit flags, acquiring, alarms, interlocks):
  raw samples - every change, with its time, and the value at the start and end;
* continuous (readbacks, pressures, rates, centroids...): 5-minute bins from the appliance
  (mean, min, max), so a day of a 1 Hz PV is ~288 points.
"""

from __future__ import annotations

import asyncio
import os
import statistics
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from argus.services import measurement_folders, report_screens
from argus.services.report_service import Resolution, ResolvedDevice, Signal, signals

# Roles read raw, change by change; every other role is read in bins.
DISCRETE_ROLES = {
    "state", "state_setpoint", "setpoint", "done_moving", "high_limit", "low_limit", "acquiring",
    "detector_state", "status", "alarm", "warning", "gap_setpoint", "high_voltage", "overlays",
    "interlocks", "alarms", "errors",
}
BINS_PER_DAY = 288
MAX_ROWS = 25
CONCURRENCY = 16
MEASUREMENTS_TIMEOUT_S = 300
MEASUREMENTS_GRACE_S = 30      # on top of the parser's own deadline, for a share that blocks even that
REFLECTED_SPIKE_FACTOR = 3.0


@dataclass
class Discrete:
    first: Any = None
    last: Any = None
    changes: list[tuple[str, Any]] = field(default_factory=list)   # (ISO time, new value) inside the window
    # fraction of the window spent at each value (as text)
    share: dict[str, float] = field(default_factory=dict)
    # set when nothing is known before the first sample in the window: when that sample was
    known_from: str | None = None


@dataclass
class Continuous:
    bins: int = 0
    first: float | None = None
    last: float | None = None
    mean: float | None = None
    median: float | None = None
    min: float | None = None
    max: float | None = None
    stdev_of_bins: float | None = None
    units: str | None = None
    # set when no sample fell inside the window: when the PV last changed before it
    last_sample_time: str | None = None


def _iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _num(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _key(v: Any) -> str:
    n = _num(v)
    return str(int(n)) if n is not None and n == int(n) else str(v)


def summarize_discrete(samples: list, start: datetime, end: datetime) -> Discrete:
    """Changes inside [start, end) and the share of the window at each value. The last sample
    before start gives the value the window started with."""
    out = Discrete()
    samples = sorted(samples, key=lambda s: s.timestamp)
    before = [s for s in samples if s.timestamp < start]
    inside = [s for s in samples if start <= s.timestamp < end]
    if not before and not inside:
        return out
    current = before[-1].value if before else None
    t = start
    durations: dict[str, float] = {}
    for s in inside:
        if current is None:          # nothing known before the first sample: no share, no change
            current, t = s.value, s.timestamp
            out.known_from = _iso(s.timestamp)
            continue
        if s.value == current:
            continue
        durations[_key(current)] = durations.get(_key(current), 0.0) + (s.timestamp - t).total_seconds()
        out.changes.append((_iso(s.timestamp), s.value))
        current, t = s.value, s.timestamp
    durations[_key(current)] = durations.get(_key(current), 0.0) + (end - t).total_seconds()
    out.first = before[-1].value if before else inside[0].value
    out.last = current
    total = (end - start).total_seconds() or 1.0
    out.share = {k: round(v / total, 4) for k, v in durations.items()}
    return out


def summarize_continuous(samples: list) -> Continuous:
    means = [m for m in (_num(s.value) for s in samples) if m is not None]
    if not means:
        return Continuous()
    lows = [x for x in (_num(s.min) if s.min is not None else _num(s.value) for s in samples) if x is not None]
    highs = [x for x in (_num(s.max) if s.max is not None else _num(s.value) for s in samples) if x is not None]
    return Continuous(bins=len(means), first=means[0], last=means[-1], mean=statistics.fmean(means),
                      median=statistics.median(means), min=min(lows), max=max(highs),
                      stdev_of_bins=statistics.pstdev(means) if len(means) > 1 else 0.0)


def _open_hours(d: Discrete, hours: float) -> float:
    return round(d.share.get("1", 0.0) * hours, 2)


def _discrete(results: dict, pv: str) -> Discrete | None:
    s = results.get(pv)
    return s if isinstance(s, Discrete) and (s.first is not None or s.changes) else None


def _setting(d: Discrete | None) -> dict[str, Any] | None:
    """A setpoint over the window: where it started, ended, and how often it was changed."""
    if d is None:
        return None
    return {"first": d.first, "last": d.last, "changes": len(d.changes), "times": [t for t, _ in d.changes[-5:]]}


def _rf_facts(config: dict, sigs: list[Signal], results: dict) -> dict[str, Any] | None:
    rf = [s for s in sigs if s.section == "rf"]
    if not rf:
        return None
    checks = ((config.get("rf") or {}).get("checks") or {})
    factor = float((checks.get("reflected_power_spikes") or {}).get("factor_over_baseline") or REFLECTED_SPIKE_FACTOR)
    stations: dict[str, dict[str, Any]] = {}
    reflected, loops, conditioning, flags = [], {}, {}, []
    for s in rf:
        if s.role in ("rf_on", "interlock"):
            d = _discrete(results, s.pv)
            row = stations.setdefault(s.item, {})
            if d is not None:
                row[s.role] = {"first": d.first, "last": d.last, "changes": d.changes[-10:], "share": d.share}
                if d.changes:
                    flags.append({"device": s.item, "kind": f"{s.role.replace('_', ' ')} changed {len(d.changes)}x",
                                  "detail": d.changes[-5:]})
        elif s.role in ("power_setpoint", "phase_setpoint"):
            stations.setdefault(s.item, {})[s.role] = _setting(_discrete(results, s.pv))
        elif s.role == "reflected":
            c = results.get(s.pv)
            if isinstance(c, Continuous) and c.bins:
                spike = bool(c.median and c.max is not None and c.max > factor * c.median)
                reflected.append({"channel": s.item, "pv": s.pv, "max": c.max, "median": c.median, "spike": spike})
                if spike:
                    flags.append({"device": s.item, "kind": "reflected power spike",
                                  "detail": {"max": c.max, "median": c.median}})
        elif s.role == "autoset":
            loops.setdefault(s.item, {})["autoset"] = _setting(_discrete(results, s.pv))
        elif s.role == "correction_avg":
            c = results.get(s.pv)
            if isinstance(c, Continuous) and c.bins:
                loops.setdefault(s.item, {})["correction_avg"] = {"mean": c.mean, "min": c.min, "max": c.max}
        elif s.role == "conditioning":
            d = _discrete(results, s.pv)
            if d is not None:
                conditioning[s.item] = {"first": d.first, "last": d.last, "changes": d.changes[-10:]}
    return {"stations": stations, "reflected": reflected, "klystron_loops": loops, "conditioning": conditioning,
            "flags": flags}


def _timing_facts(sigs: list[Signal], results: dict) -> dict[str, Any] | None:
    timing = [s for s in sigs if s.section == "timing"]
    if not timing:
        return None
    changed, read = [], 0
    for s in timing:
        setting = _setting(_discrete(results, s.pv))
        if setting is None:
            continue
        read += 1
        if setting["changes"]:
            changed.append({"channel": s.item, "role": s.role, **setting})
    return {"settings": len(timing), "read": read, "changed": changed}


def _shutter_facts(sigs: list[Signal], results: dict, hours: float) -> dict[str, Any] | None:
    sh = [s for s in sigs if s.section == "shutters"]
    if not sh:
        return None
    rows: dict[str, dict[str, Any]] = {}
    flags: list[dict[str, Any]] = []
    auto_closures = None
    for s in sh:
        d = _discrete(results, s.pv)
        if s.item == "auto_close":
            if d is not None:
                auto_closures = sum(1 for _, v in d.changes if _num(v) == 1)
            continue
        row = rows.setdefault(s.item, {"shutter": s.item})
        if d is None:
            continue
        if s.role == "position":
            row.update(open_hours=_open_hours(d, hours), opened=sum(1 for _, v in d.changes if _num(v) == 1),
                       open_at_end=_num(d.last) == 1, position_pv=s.pv)
        else:
            row["command_last"] = d.last
    for row in rows.values():
        if "command_last" in row and "open_at_end" in row and (_num(row["command_last"]) == 1) != row["open_at_end"]:
            flags.append({"device": row["shutter"], "kind": "command and position disagree at end of window",
                          "detail": {"command": row["command_last"], "open": row["open_at_end"]}})
    return {"shutters": list(rows.values()), "motor_move_closures": auto_closures, "flags": flags}


def _read_measurements(root: str, day: str, timeout: float) -> dict[str, Any]:
    """The day's MATLAB folders, compacted for facts.json (no per-acquisition snapshots)."""
    if not os.path.isdir(root):
        return {"root": root, "day": day, "status": "unavailable", "reason": "the data share is not mounted here"}
    r = measurement_folders.run(root, day, timeout)
    changed = Counter(c["name"] for ch in r["changes"] for c in ch["changes"])
    return {
        "root": root, "day": day, "status": r["status"], "counts": r["counts"],
        "timeline": [{k: t.get(k) for k in ("hms", "type", "screen", "axis", "scan_device", "analysed", "headline",
                                           "comment")} for t in r["timeline"]],
        "series": [{k: s.get(k) for k in ("from", "to", "type", "screen", "axis", "count")} for s in r["series"]],
        "best": r["best"],
        "most_changed": changed.most_common(10),
        "warnings": r["warnings"][:20],
    }


class DailyReport:
    """Reads the history of every PV the description needs and computes the day's facts."""

    def __init__(self, archiver: Any, expand: Any, logbook: Any | None = None) -> None:
        self._archiver = archiver
        self._expand = expand
        self._logbook = logbook

    async def _series(self, pv: str, discrete: bool, start: datetime, end: datetime) -> Discrete | Continuous | None:
        try:
            if discrete:
                # from a little earlier, to know the value the day started with
                series = await self._archiver.get_data(pv, start - timedelta(days=7), end, timeout=20.0)
                return summarize_discrete(series.samples, start, end)
            series = await self._archiver.get_data(pv, start, end, max_points=BINS_PER_DAY, timeout=20.0)
            # The appliance also returns the last sample before the window. Alone, it is not the
            # day's value (a BCM silent since October is not "no beam today"): a gap, not data.
            inside = [s for s in series.samples if s.timestamp >= start]
            if not inside and series.samples:
                last = max(series.samples, key=lambda s: s.timestamp)
                return Continuous(last=_num(last.value), units=series.units, last_sample_time=_iso(last.timestamp))
            summary = summarize_continuous(inside)
            summary.units = series.units
            return summary
        except Exception:  # noqa: BLE001 - a PV without history is a data gap, reported, not fatal
            return None

    async def facts(self, config: dict, resolution: Resolution, start: datetime, end: datetime) -> dict[str, Any]:
        sem = asyncio.Semaphore(CONCURRENCY)
        reads: dict[str, bool] = {}
        for d in resolution.devices:
            for role, pv in d.fields.items():
                if "*" not in pv and "?" not in pv:
                    reads[pv] = role in DISCRETE_ROLES
        key = (config.get("key_pvs") or {})
        trips = config.get("trips") or []
        trip_pvs: dict[str, list[str]] = {}
        for trip in trips:
            names: list[str] = []
            for watch in trip.get("watch") or []:
                if "{" in watch:
                    continue
                if "*" in watch or "?" in watch:
                    matched, _ = await self._expand(watch, 2000)
                    names += matched
                else:
                    names.append(watch)
            trip_pvs[trip.get("name", "trip")] = names
            for n in names:
                reads[n] = True
        beam = key.get("beam_on") if isinstance(key.get("beam_on"), dict) else None
        if beam and not beam.get("pv"):
            beam = None                       # beam_on without a pv: nothing to judge the beam by
        if beam:
            reads[beam["pv"]] = False
        sigs = signals(config)
        for s in sigs:
            reads.setdefault(s.pv, s.discrete)
        measurements = asyncio.create_task(self._measurements(config, start))

        async def read(pv: str, discrete: bool):
            async with sem:
                return pv, await self._series(pv, discrete, start, end)

        results = dict(await asyncio.gather(*(read(pv, disc) for pv, disc in reads.items())))
        gaps = sorted(pv for pv, s in results.items() if s is None or (isinstance(s, Continuous) and not s.bins)
                      or (isinstance(s, Discrete) and s.first is None and not s.changes))

        facts: dict[str, Any] = {
            "beamline": resolution.beamline, "start": _iso(start), "end": _iso(end),
            "pvs_read": len(reads), "pvs_without_history": len(gaps), "gaps": gaps,
            "groups": {}, "trips": {}, "beam": None, "logbook": [],
        }
        for group, rules in (config.get("groups") or {}).items():
            members = [d for d in resolution.devices if d.group == group]
            if members:
                facts["groups"][group] = self._group_facts(members, rules or {}, results)
        for name, names in trip_pvs.items():
            events = []
            for pv in names:
                s = results.get(pv)
                if isinstance(s, Discrete):
                    events += [{"pv": pv, "time": t, "value": v} for t, v in s.changes if _num(v) not in (0.0, None)]
            facts["trips"][name] = sorted(events, key=lambda e: e["time"])
        hours = (end - start).total_seconds() / 3600
        if beam:
            s = results.get(beam["pv"])
            if isinstance(s, Continuous) and s.bins:
                facts["beam"] = {"pv": beam["pv"], "above": beam.get("above"), "mean": s.mean, "max": s.max,
                                 "bins_with_data": s.bins}
            shutter = results.get(beam.get("shutter_open") or "")
            if facts["beam"] is not None and isinstance(shutter, Discrete) and shutter.first is not None:
                facts["beam"]["shutter"] = {"pv": beam["shutter_open"], "open_hours": _open_hours(shutter, hours),
                                            "open_at_end": _num(shutter.last) == 1}
        below = _num(beam.get("below")) if beam else None
        beam_on = None
        if below is not None or report_screens.section(config).get("only_with_beam") is True:
            beam_on = await report_screens.beam_intervals(config, self._archiver, start, end)
        facts["screens"] = await report_screens.facts(config, resolution, results, self._archiver, start, end, CONCURRENCY,
                                                      beam_on=beam_on)
        if facts["beam"] is not None and (masked := (facts["screens"] or {}).get("beam")):
            stats = masked["stats"] or {}
            facts["beam"].update(mean=stats.get("mean"), max=stats.get("max"), valid_hours=masked["valid_hours"])
        if facts["beam"] is not None and below is not None and beam_on is not None:
            on = await report_screens.summarize(self._archiver, sem, beam["pv"], beam_on) or {}
            facts["beam"].update(below=below, on_hours=report_screens.hours(beam_on), on_mean=on.get("mean"))
        facts["rf"] = _rf_facts(config, sigs, results)
        facts["timing"] = _timing_facts(sigs, results)
        facts["shutters"] = _shutter_facts(sigs, results, hours)
        facts["measurements"] = await measurements
        if pointing := (config.get("groups") or {}).get("pointing"):
            facts["groups"]["pointing"] = self._pointing(resolution, pointing, results)
        if self._logbook is not None:
            try:
                facts["logbook"] = await self._entries(start, end)
            except Exception as exc:  # noqa: BLE001 - said in the report, not fatal
                facts["logbook_error"] = str(exc)[:300]
        return facts

    def _group_facts(self, members: list[ResolvedDevice], rules: dict, results: dict) -> dict[str, Any]:
        rows = []
        for d in members:
            row: dict[str, Any] = {"device": d.device.name, "function": d.function, "paths": d.paths}
            for role, pv in d.fields.items():
                s = results.get(pv)
                if s is not None:
                    row[role] = asdict(s)
            rows.append(row)
        out: dict[str, Any] = {"devices": len(members), "rows": rows}
        # flags the renderer lists; computed here so the facts say what was flagged and why
        tol = (rules.get("checks") or {}).get("readback_vs_setpoint")
        flags: list[dict[str, Any]] = []
        for row in rows:
            for role in ("state", "status", "detector_state"):
                if row.get(role, {}).get("changes"):
                    flags.append({"device": row["device"], "kind": f"{role} changes",
                                  "detail": row[role]["changes"][-5:]})
            sp, rb = row.get("setpoint"), row.get("readback")
            # A supply that is off reads ~0 A whatever its setpoint: compare only while it is ON.
            state_now = _num((row.get("state") or {}).get("last"))
            is_on = state_now is None or state_now == (tol or {}).get("on_state", 1)
            if tol and is_on and sp and rb and _num(sp.get("last")) is not None and rb.get("last") is not None:
                diff = abs(rb["last"] - _num(sp["last"]))
                if diff > max(tol.get("abs", 0), tol.get("rel", 0) * abs(_num(sp["last"]))):
                    flags.append({"device": row["device"], "kind": "readback off setpoint",
                                  "detail": {"setpoint": _num(sp["last"]), "readback": rb["last"]}})
            # Screens and flags rest on a limit switch when in or out: only hitting one during the window counts.
            for role in ("high_limit", "low_limit"):
                hits = [t for t, v in (row.get(role) or {}).get("changes", []) if _num(v) == 1]
                if hits:
                    flags.append({"device": row["device"], "kind": f"{role.replace('_', ' ')} switch hit",
                                  "detail": hits[-5:]})
            if (dm := row.get("done_moving")) and _num(dm.get("last")) == 0:
                flags.append({"device": row["device"], "kind": "still moving at end of window"})
            pres = row.get("pressure")
            spikes = (rules.get("checks") or {}).get("spikes")
            if spikes and pres and pres.get("median") and pres.get("max") and \
                    pres["max"] > spikes.get("factor_over_baseline", 10) * pres["median"]:
                flags.append({"device": row["device"], "kind": "pressure spike",
                              "detail": {"max": pres["max"], "median": pres["median"]}})
        out["flags"] = flags
        return out

    @staticmethod
    def _pointing(resolution: Resolution, rules: dict, results: dict) -> dict[str, Any]:
        """Per camera: when the laser was on it (total above a share of its median), and how much the
        centroid moved then - bin means, so seconds-scale jitter is not counted."""
        frac = ((rules.get("checks") or {}).get("laser_present") or {}).get("above_fraction_of_median", 0.2)
        rows = []
        for d in resolution.devices:
            if d.group != "cameras":
                continue
            total = results.get(d.fields.get("total", ""))
            cx = results.get(d.fields.get("centroid_x", ""))
            cy = results.get(d.fields.get("centroid_y", ""))
            if not isinstance(total, Continuous) or not total.bins or not total.median:
                continue
            if not any(isinstance(c, Continuous) and c.bins for c in (cx, cy)):
                continue
            rows.append({"camera": d.device.name, "zones": d.device.zones,
                         "laser_present_threshold": frac * total.median,
                         "centroid_x": asdict(cx) if isinstance(cx, Continuous) else None,
                         "centroid_y": asdict(cy) if isinstance(cy, Continuous) else None})
        return {"cameras": rows}

    @staticmethod
    async def _measurements(config: dict, start: datetime) -> dict[str, Any] | None:
        """The MATLAB measurement folders of the day, when the description names a data share
        (measurements.root, or ARGUS_MEASUREMENTS_ROOT) and this pod can read it. Never raises:
        an absent or hung share is said in the report."""
        spec = config.get("measurements") if isinstance(config.get("measurements"), dict) else None
        root = os.environ.get("ARGUS_MEASUREMENTS_ROOT") or (spec or {}).get("root")
        if spec is None or not root:
            return None
        day = start.strftime("%Y_%m_%d")
        timeout = float(spec.get("timeout_s") or MEASUREMENTS_TIMEOUT_S)
        try:
            # The share is read in a thread under a deadline: a dead NFS server blocks the call,
            # never the report.
            return await asyncio.wait_for(asyncio.to_thread(_read_measurements, str(root), day, timeout),
                                          timeout + MEASUREMENTS_GRACE_S)
        except asyncio.TimeoutError:
            return {"root": str(root), "day": day, "status": "timeout",
                    "reason": f"the data share did not answer within {int(timeout + MEASUREMENTS_GRACE_S)} s"}
        except Exception as exc:  # noqa: BLE001 - said in the report, not fatal
            return {"root": str(root), "day": day, "status": "error", "reason": f"{type(exc).__name__}: {exc}"[:300]}

    async def _entries(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        entries = await self._logbook.search_entries(since=start, limit=200, timeout=15.0)
        out = []
        for e in entries:
            if e.created_at and e.created_at.replace(tzinfo=e.created_at.tzinfo or timezone.utc) >= end:
                continue
            out.append({"id": e.id, "title": e.title, "author": e.author, "logbooks": e.logbooks,
                        "time": _iso(e.created_at) if e.created_at else None})
        return sorted(out, key=lambda x: x["time"] or "")


# --- rendering --------------------------------------------------------------------


def _fmt(v: Any) -> str:
    n = _num(v)
    if n is None:
        return str(v)
    if n != 0 and (abs(n) < 1e-3 or abs(n) >= 1e5):
        return f"{n:.2e}"
    return f"{n:.3g}"


def _changed(row: dict, role: str) -> int:
    return len((row.get(role) or {}).get("changes") or [])


def _moves(row: dict) -> int:
    """A move is the motor leaving done (DMOV going to 0)."""
    return sum(1 for _, v in (row.get("done_moving") or {}).get("changes") or [] if _num(v) == 0)


def _cell(v: Any) -> str:
    return "" if v is None else str(v).replace("|", "/").replace("\n", " ")


def _states(share: dict | None) -> str:
    """'ON 75%, OFF 25%': the share of the window at each value (enums arrive as text)."""
    if not share:
        return "-"
    return ", ".join(f"{k} {round(v * 100)}%" for k, v in sorted(share.items(), key=lambda kv: -kv[1]))


def _span(setting: dict | None) -> str:
    """'27.7 → 30 (3 changes)' for a setpoint over the window."""
    if not setting:
        return "-"
    if not setting["changes"]:
        return _fmt(setting["last"])
    return f"{_fmt(setting['first'])} → {_fmt(setting['last'])} ({setting['changes']} changes)"


def _render_measurements(m: dict | None) -> list[str]:
    if not m:
        return []
    lines = ["## Measurements", ""]
    if "counts" not in m and m.get("status") in ("unavailable", "timeout", "error"):
        return lines + [f"The MATLAB measurement folders were not read ({m.get('reason')}): `{m['root']}/{m['day']}`.", ""]
    if m.get("status") == "missing":
        return lines + [f"No measurement folder for the day (`{m['root']}/{m['day']}`).", ""]
    c = m.get("counts") or {}
    partial = " Reading stopped at the deadline: the list is partial." if m.get("status") == "timeout" else ""
    lines += [f"{c.get('acquisitions', 0)} acquisitions saved by the MATLAB tools in `{m['root']}/{m['day']}`, "
              f"{c.get('not_analysed', 0)} not analysed.{partial}", ""]
    if m.get("best"):
        lines += ["| Best of the day | Result | At |", "| --- | --- | --- |"]
        for k, v in sorted(m["best"].items()):
            lines.append(f"| {k} | {measurement_folders.fmt_headline(v)} | {v.get('hms')} |")
        lines.append("")
    # A study is a run of acquisitions on one screen; single ones are in the tables above and below.
    studies = [s for s in m.get("series") or [] if s.get("count", 0) >= 2]
    if studies:
        lines += ["| Study | Screen | From | To | Acquisitions |", "| --- | --- | --- | --- | --- |"]
        for s in studies[:MAX_ROWS]:
            where = " ".join(x for x in (s.get("screen"), s.get("axis")) if x)
            lines.append(f"| {s['type']} | {where} | {s['from']} | {s['to']} | {s['count']} |")
        if len(studies) > MAX_ROWS:
            lines.append(f"| ... | {len(studies) - MAX_ROWS} more | | | |")
        lines.append("")
    if m.get("most_changed"):
        lines.append("Most changed between acquisitions: " +
                     ", ".join(f"{name} ({n}x)" for name, n in m["most_changed"]) + ".")
        lines.append("")
    commented = [t for t in m.get("timeline") or [] if t.get("comment") or t.get("analysed") is False]
    if commented:
        lines += ["| Time | Measurement | Result | Operator comment |", "| --- | --- | --- | --- |"]
        for t in commented[:MAX_ROWS]:
            where = " ".join(x for x in (t.get("type"), t.get("screen"), t.get("axis")) if x)
            result = measurement_folders.fmt_headline(t.get("headline")) or (
                "not analysed" if t.get("analysed") is False else "")
            lines.append(f"| {t['hms']} | {_cell(where)} | {_cell(result)} | {_cell(t.get('comment'))} |")
        lines.append("")
    if m.get("warnings"):
        lines.append(f"{len(m['warnings'])} data problems in the folders, e.g. `{m['warnings'][0]['where']}`: "
                     f"{m['warnings'][0]['msg']}.")
        lines.append("")
    return lines


def _render_rf(rf: dict | None) -> list[str]:
    if not rf or not rf.get("stations"):
        return []
    lines = ["## RF", "", "| Station | RF on (share) | On/off changes | Interlock changes | Power setpoint | "
             "Phase setpoint |", "| --- | --- | --- | --- | --- | --- |"]
    for name, st in rf["stations"].items():
        on = st.get("rf_on") or {}
        lines.append(f"| {name} | {_states(on.get('share'))} | {len(on.get('changes') or [])} | "
                     f"{len((st.get('interlock') or {}).get('changes') or [])} | {_span(st.get('power_setpoint'))} | "
                     f"{_span(st.get('phase_setpoint'))} |")
    lines.append("")
    spikes = [r for r in rf.get("reflected") or [] if r["spike"]]
    if rf.get("reflected"):
        lines.append(f"Reflected power: {len(rf['reflected'])} channels read, {len(spikes)} with spikes"
                     + (": " + ", ".join(f"{r['channel']} max {_fmt(r['max'])} (median {_fmt(r['median'])})"
                                         for r in spikes) if spikes else "") + ".")
        lines.append("")
    for loop, data in (rf.get("klystron_loops") or {}).items():
        auto = data.get("autoset")
        corr = data.get("correction_avg")
        lines.append(f"Klystron loop {loop}: autoset {_span(auto)}"
                     + (f", correction mean {_fmt(corr['mean'])} (min {_fmt(corr['min'])}, max {_fmt(corr['max'])})"
                        if corr else "") + ".")
    if rf.get("klystron_loops"):
        lines.append("")
    for name, data in (rf.get("conditioning") or {}).items():
        if data["changes"]:
            lines.append(f"Conditioning {name}: {len(data['changes'])} status changes, last {data['changes'][-1][0]}.")
    return lines + ([""] if lines[-1] != "" else [])


def _render_timing(t: dict | None) -> list[str]:
    if not t:
        return []
    lines = ["## Timing", "", f"{t['settings']} delays and widths, {t['read']} with history; "
             f"{len(t['changed'])} changed.", ""]
    if t["changed"]:
        lines += ["| Channel | Setting | Start → end | Last change |", "| --- | --- | --- | --- |"]
        lines += [f"| {c['channel']} | {c['role']} | {_span(c)} | {c['times'][-1] if c['times'] else ''} |"
                  for c in t["changed"][:MAX_ROWS]]
        lines.append("")
    return lines


def _render_shutters(s: dict | None) -> list[str]:
    if not s or not s.get("shutters"):
        return []
    lines = ["## Laser shutters", "", "| Shutter | Open (h) | Times opened | At end |", "| --- | --- | --- | --- |"]
    for r in s["shutters"]:
        if "open_hours" not in r:
            lines.append(f"| {r['shutter']} | - | - | no history |")
            continue
        lines.append(f"| {r['shutter']} | {_fmt(r['open_hours'])} | {r['opened']} | "
                     f"{'open' if r['open_at_end'] else 'closed'} |")
    lines.append("")
    if s.get("motor_move_closures"):
        lines += [f"Closed {s['motor_move_closures']} times by the motor-movement interlock (a screen or flag moving).", ""]
    return lines


def render(facts: dict[str, Any]) -> tuple[str, str]:
    """Title and Markdown body of the logbook entry, from the facts alone."""
    day = facts["start"][:10]
    title = f"{facts['beamline']} daily report {day}"
    lines = [f"Automatic report for {facts['start']} to {facts['end']} (UTC), computed from the archiver. "
             f"{facts['pvs_read']} PVs read; {facts['pvs_without_history']} had no history in the window.", ""]
    if facts.get("beam"):
        b = facts["beam"]
        lines += ["## Beam", ""]
        if "valid_hours" in b:
            lines += [f"Counted over the {_fmt(b['valid_hours'])} h with no screen in the way before it.", ""]
        if "on_hours" in b and not b["on_hours"]:
            lines.append(f"No beam: the minute average of `{b['pv']}` never went below {_fmt(b['below'])}.")
        elif "on_hours" in b:
            lines.append(f"Beam on for {_fmt(b['on_hours'])} h (minute average of `{b['pv']}` below {_fmt(b['below'])}); "
                         f"mean then {_fmt(b['on_mean'])}.")
        elif b.get("max") is None:
            lines.append(f"`{b['pv']}` has no valid reading in the window.")
        elif b.get("above") is not None and b["max"] is not None and b["max"] < b["above"]:
            lines.append(f"No beam: `{b['pv']}` never reached {_fmt(b['above'])} (max {_fmt(b['max'])}).")
        else:
            lines.append(f"`{b['pv']}`: mean {_fmt(b['mean'])}, max {_fmt(b['max'])}.")
        if sh := b.get("shutter"):
            lines.append(f"Cathode laser shutter (`{sh['pv']}`) open {_fmt(sh['open_hours'])} h, "
                         f"{'open' if sh['open_at_end'] else 'closed'} at the end of the window.")
        lines.append("")
    lines += report_screens.render(facts.get("screens"), _fmt)
    trips = {k: v for k, v in facts.get("trips", {}).items() if v}
    lines += ["## Trips", ""]
    if trips:
        lines += ["| Trip | Count | Last |", "| --- | --- | --- |"]
        lines += [f"| {k} | {len(v)} | {v[-1]['time']} `{v[-1]['pv']}` |" for k, v in trips.items()]
    else:
        lines += ["None recorded."]
    lines.append("")
    lines += _render_measurements(facts.get("measurements"))
    lines += _render_rf(facts.get("rf"))
    lines += _render_timing(facts.get("timing"))
    lines += _render_shutters(facts.get("shutters"))

    groups = facts.get("groups", {})
    if mags := groups.get("magnets"):
        changed = sorted((r for r in mags["rows"] if _changed(r, "setpoint")), key=lambda r: -_changed(r, "setpoint"))
        lines += ["## Magnets", "", f"{mags['devices']} power supplies; {len(changed)} had setpoint changes.", ""]
        if changed:
            lines += ["| Magnet | Function | Setpoint changes | Start | End |", "| --- | --- | --- | --- | --- |"]
            lines += [f"| {r['device']} | {r.get('function') or ''} | {_changed(r, 'setpoint')} | "
                      f"{_fmt(r['setpoint']['first'])} | {_fmt(r['setpoint']['last'])} |" for r in changed[:MAX_ROWS]]
            lines.append("")
    if mots := groups.get("motors"):
        moved = sorted((r for r in mots["rows"] if _moves(r)), key=lambda r: -_moves(r))
        lines += ["## Motors", "", f"{mots['devices']} motors; {len(moved)} moved.", ""]
        if moved:
            lines += ["| Motor | Function | Moves | Start | End |", "| --- | --- | --- | --- | --- |"]
            lines += [f"| {r['device']} | {r.get('function') or ''} | {_moves(r)} | "
                      f"{_fmt((r.get('readback') or {}).get('first'))} | {_fmt((r.get('readback') or {}).get('last'))} |"
                      for r in moved[:MAX_ROWS]]
            lines.append("")
    if cams := groups.get("cameras"):
        used = [r for r in cams["rows"] if (r.get("acquiring") or {}).get("share", {}).get("1", 0) > 0
                or _num((r.get("acquiring") or {}).get("last")) == 1]
        lines += ["## Cameras", "", f"{cams['devices']} cameras; {len(used)} acquired during the window.", ""]
        if used:
            lines += ["| Camera | Acquiring (h) | Median rate (Hz) |", "| --- | --- | --- |"]
            hours = (datetime.fromisoformat(facts["end"].replace("Z", "+00:00"))
                     - datetime.fromisoformat(facts["start"].replace("Z", "+00:00"))).total_seconds() / 3600
            lines += [f"| {r['device']} | {_fmt((r['acquiring'].get('share') or {}).get('1', 0) * hours)} | "
                      f"{_fmt((r.get('frame_rate') or {}).get('median'))} |" for r in used[:MAX_ROWS]]
            lines.append("")
    if (point := groups.get("pointing")) and point.get("cameras"):
        lines += ["## Laser pointing", "", "| Camera | Centroid X range (px) | Centroid Y range (px) |",
                  "| --- | --- | --- |"]
        for r in point["cameras"][:MAX_ROWS]:
            cx, cy = r.get("centroid_x") or {}, r.get("centroid_y") or {}
            rx = _fmt(cx["max"] - cx["min"]) if cx.get("max") is not None else "-"
            ry = _fmt(cy["max"] - cy["min"]) if cy.get("max") is not None else "-"
            lines.append(f"| {r['camera']} | {rx} | {ry} |")
        lines.append("")
    if vac := groups.get("vacuum"):
        worst = sorted((r for r in vac["rows"] if (r.get("pressure") or {}).get("max") is not None),
                       key=lambda r: -r["pressure"]["max"])
        lines += ["## Vacuum", "", f"{vac['devices']} gauges and pumps.", ""]
        if worst:
            lines += ["| Device | Max pressure | Median | Units |", "| --- | --- | --- | --- |"]
            lines += [f"| {r['device']} | {_fmt(r['pressure']['max'])} | {_fmt(r['pressure']['median'])} | "
                      f"{r['pressure'].get('units') or ''} |" for r in worst[:10]]
            lines.append("")
    # RF and shutter flags first: a few machine-level events, not to be pushed past the row limit by
    # dozens of supply state changes.
    flags = [(section, f) for section in ("rf", "shutters", "screens") for f in (facts.get(section) or {}).get("flags", [])]
    flags += [(g, f) for g, data in groups.items() for f in data.get("flags", [])]
    lines += ["## Flags", ""]
    if flags:
        lines += ["| Group | Device | What |", "| --- | --- | --- |"]
        lines += [f"| {g} | {f['device']} | {f['kind']} |" for g, f in flags[:MAX_ROWS * 2]]
        if len(flags) > MAX_ROWS * 2:
            lines.append(f"| ... | {len(flags) - MAX_ROWS * 2} more | |")
    else:
        lines.append("None.")
    lines.append("")
    entries = facts.get("logbook") or []
    lines += ["## Logbook", ""]
    if facts.get("logbook_error"):
        lines.append(f"The logbook could not be read: {facts['logbook_error']}")
    else:
        lines.append(f"{len(entries)} entries in the window.")
    for e in entries[:MAX_ROWS]:
        lines.append(f"- {e['time']} #{e['id']} {e['title']} ({e.get('author') or '?'})")
    lines.append("")
    if facts["gaps"]:
        lines += ["## Data gaps", "", f"{len(facts['gaps'])} PVs had no history in the window (not archived "
                  "yet, or their IOC was down), e.g. " + ", ".join(f"`{p}`" for p in facts["gaps"][:10]) + "."]
    return title, "\n".join(lines).strip() + "\n"


_WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def report_wanted(config: dict, start: datetime) -> bool:
    """Whether the description wants a report for the day starting at `start`: its schedule.days
    lists weekdays (mon..sun, or full names); no list means every day."""
    days = (config.get("schedule") or {}).get("days")
    if not days:
        return True
    wanted = {str(d).strip().lower()[:3] for d in days}
    unknown = wanted - set(_WEEKDAYS)
    if unknown:
        raise ValueError(f"schedule.days has unknown day(s): {sorted(unknown)}; use mon..sun.")
    return _WEEKDAYS[start.weekday()] in wanted


def day_window(day: str | None = None, *, tz: timezone = timezone.utc) -> tuple[datetime, datetime]:
    """The 24 hours of `day` (YYYY-MM-DD), or of yesterday."""
    if day:
        start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=tz)
    else:
        today = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
        start = today - timedelta(days=1)
    return start, start + timedelta(days=1)

