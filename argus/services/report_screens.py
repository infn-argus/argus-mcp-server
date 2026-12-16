"""Screens (flags) that intercept the beam, for the daily report.

A screen in the beam makes its own camera the measurement, and takes the beam away from
everything after it: what a BPM reads downstream then is not a measurement. So, from the
`screens` section of deploy/argus-report.yaml:

    screens:
      inserted: high_limit          # motor role that is 1 when the screen is in the beam
      extracted: low_limit          # ... and when it is out; neither = moving, still in the way
      line:                         # in beam order; s in metres from the cathode
        - {motor: SCN01:MOT01, camera: SCN01:CAM01, s: 1.27}
      readings:                     # beam measurements along the line
        - {name: BPM01 x, pv: "X:BPM01:X", s: 1.499, scale: 1.0e-6, unit: mm}   # a PV in nm

each screen's camera is summarised only over the time the screen was in with no screen
before it in the way, and each reading only over the time nothing before it was. A
`key_pvs.beam_on.s` does the same for the beam signal. An entry without `s` is never masked
and masks nothing: its place in the line is unknown.

With `only_with_beam: true` the cameras count, besides, only while `key_pvs.beam_on` says there
is beam (its minute average `above` or `below` the limit): the centroid of a dark image is noise.
`readings_only_with_beam: true` does the same for the readings: a BPM without beam has no position, and the
average of a charge over the hours without beam is not the charge of the beam.

A camera's own statistics use every pixel, reflections included. An entry of `line` can name another
device that measures the spot better, resolved by a group and interface of its own:

        - {motor: SCN01:MOT01, camera: SCN01:CAM01, spot: SCN01, s: 1.27}

Its roles (total, centroid_x, centroid_y, sigma_x, sigma_y) then replace the camera's, never mixing the
two for the position and size. It can also have `peak`, the brightest point, `match`, how well its numbers describe the image (%), and
`saturated`, the saturated part of the image (%). The camera still says when it was acquiring.
"""

from __future__ import annotations

import asyncio
import math
from datetime import datetime, timedelta, timezone
from typing import Any

from argus.services.report_service import Resolution

Interval = tuple[datetime, datetime]
MIN_INTERVAL_S = 10          # shorter stays tell nothing about the beam
MAX_INTERVALS = 50           # per PV: the longest ones, so a flapping switch cannot flood the archiver
BIN_S = 300
BEAM_BIN_S = 60
MOMENT_ROLES = ("centroid_x", "centroid_y", "sigma_x", "sigma_y")
CAMERA_ROLES = ("total", *MOMENT_ROLES)
SPOT_ROLES = (*CAMERA_ROLES, "peak", "match", "saturated")
SATURATED_PERCENT = 0.01     # more than this, on average, and the size of the spot is not reliable


def _parse(t: str) -> datetime:
    return datetime.strptime(t, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _float(v: Any) -> float | None:
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def when(d: Any, value: float, start: datetime, end: datetime) -> list[Interval] | None:
    """The stretches of the window a discrete PV spent at `value`; None when its history is unknown."""
    if d is None or getattr(d, "share", None) is None or (d.first is None and not d.changes):
        return None
    known = _parse(d.known_from) if d.known_from else start
    out: list[Interval] = []
    current, t = d.first, known
    for at, v in [*((_parse(a), v) for a, v in d.changes), (end, None)]:
        if _float(current) == value and at > t:
            out.append((t, at))
        current, t = v, at
    return out


def merge(intervals: list[Interval]) -> list[Interval]:
    out: list[Interval] = []
    for a, b in sorted(intervals):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def subtract(intervals: list[Interval], holes: list[Interval]) -> list[Interval]:
    out: list[Interval] = []
    holes = merge(holes)
    for a, b in merge(intervals):
        for x, y in holes:
            if y <= a or x >= b:
                continue
            if x > a:
                out.append((a, x))
            a = max(a, y)
        if a < b:
            out.append((a, b))
    return out


def intersect(a: list[Interval], b: list[Interval]) -> list[Interval]:
    return subtract(a, subtract(a, b))


async def beam_intervals(config: dict, archiver: Any, start: datetime, end: datetime) -> list[Interval] | None:
    """When key_pvs.beam_on, averaged over a minute, was beyond its limit; None when that cannot be known."""
    beam = (config.get("key_pvs") or {}).get("beam_on")
    if not isinstance(beam, dict) or not beam.get("pv"):
        return None
    above, below = _float(beam.get("above")), _float(beam.get("below"))
    if above is None and below is None:
        return None
    try:
        series = await archiver.get_data(beam["pv"], start, end, timeout=30.0,
                                         max_points=max(1, round((end - start).total_seconds() / BEAM_BIN_S)))
    except Exception:  # noqa: BLE001 - no history: unknown, not fatal
        return None
    # A bin carries the time of its middle, a raw sample the time it starts to hold.
    half = timedelta(seconds=BEAM_BIN_S / 2 if series.binned else 0)
    samples = sorted(series.samples, key=lambda x: x.timestamp)
    if not any(x.timestamp >= start for x in samples):
        return None
    out: list[Interval] = []
    for x, following in zip(samples, [*samples[1:], None]):
        value = _float(x.value)
        if value is None or not ((above is not None and value >= above) or (below is not None and value <= below)):
            continue
        a, b = max(start, x.timestamp - half), min(end, following.timestamp - half if following else end)
        if a < b:
            out.append((a, b))
    return merge(out)


def hours(intervals: list[Interval]) -> float:
    return round(sum((b - a).total_seconds() for a, b in intervals) / 3600, 3)


def section(config: dict) -> dict:
    s = config.get("screens")
    return s if isinstance(s, dict) else {}


def needs_beam(config: dict) -> bool:
    return any(section(config).get(k) is True for k in ("only_with_beam", "readings_only_with_beam"))


def _rows(value: Any, *required: str) -> list[dict]:
    """The well-formed entries: the description is edited by hand, one typo must not stop the report."""
    return [r for r in value or [] if isinstance(r, dict) and all(isinstance(r.get(k), str) for k in required)] \
        if isinstance(value, list) else []


async def summarize(archiver: Any, sem: asyncio.Semaphore, pv: str, intervals: list[Interval]) -> dict[str, Any] | None:
    """Duration-weighted mean, and min and max, of a PV over the given stretches only."""
    kept = [i for i in merge(intervals) if (i[1] - i[0]).total_seconds() >= MIN_INTERVAL_S]
    kept = sorted(kept, key=lambda i: i[0] - i[1])[:MAX_INTERVALS]

    async def one(a: datetime, b: datetime):
        try:
            async with sem:
                points = max(10, round((b - a).total_seconds() / BIN_S))
                series = await archiver.get_data(pv, a, b, max_points=points, timeout=20.0)
        except Exception:  # noqa: BLE001 - no history for this stretch: left out, not fatal
            return None
        # The appliance also returns the last sample before the stretch: not part of it.
        rows = [(v, _float(s.min), _float(s.max)) for s in series.samples
                if a <= s.timestamp < b and (v := _float(s.value)) is not None]
        if not rows:
            return None
        return ((b - a).total_seconds(), sum(r[0] for r in rows) / len(rows),
                min(r[0] if r[1] is None else r[1] for r in rows), max(r[0] if r[2] is None else r[2] for r in rows))

    parts = [p for p in await asyncio.gather(*(one(a, b) for a, b in kept)) if p]
    if not parts:
        return None
    weight = sum(p[0] for p in parts)
    return {"mean": sum(p[0] * p[1] for p in parts) / weight, "min": min(p[2] for p in parts),
            "max": max(p[3] for p in parts), "hours": round(weight / 3600, 3)}


async def facts(config: dict, resolution: Resolution, results: dict, archiver: Any,
                start: datetime, end: datetime, concurrency: int = 16,
                beam_on: list[Interval] | None = None) -> dict[str, Any] | None:
    spec = section(config)
    line = _rows(spec.get("line"), "motor")
    if not line:
        return None
    inserted_role, extracted_role = spec.get("inserted") or "high_limit", spec.get("extracted") or "low_limit"
    devices = {d.device.name: d for d in resolution.devices}
    sem = asyncio.Semaphore(concurrency)
    window = [(start, end)]
    flags: list[dict[str, Any]] = []
    only_with_beam = spec.get("only_with_beam") is True
    readings_with_beam = spec.get("readings_only_with_beam") is True

    def history(device: str, role: str, value: float) -> list[Interval] | None:
        d = devices.get(device)
        return when(results.get(d.fields.get(role, "")), value, start, end) if d else None

    screens: list[dict[str, Any]] = []
    for entry in line:
        inside = history(entry["motor"], inserted_role, 1)
        # In the way whenever it is not fully out, moving included.
        not_out = history(entry["motor"], extracted_role, 0)
        screens.append({"name": entry["motor"].split(":")[0], "camera": entry.get("camera"), "spot": entry.get("spot"),
                        "s": _float(entry.get("s")),
                        "inside": inside, "blocking": merge([*(inside or []), *(not_out or [])])})

    def blocked_before(s: float | None) -> list[Interval]:
        if s is None:
            return []
        return merge([i for x in screens if x["s"] is not None and x["s"] < s for i in x["blocking"]])

    async def camera(x: dict) -> dict[str, Any]:
        row: dict[str, Any] = {"screen": x["name"], "s": x["s"], "known": x["inside"] is not None}
        if x["inside"] is None:
            return row
        shadow = blocked_before(x["s"])
        seen = subtract(x["inside"], shadow)
        row.update(inserted_hours=hours(x["inside"]), insertions=len(x["inside"]), in_at_end=bool(x["inside"])
                   and x["inside"][-1][1] == end, shadowed_hours=round(hours(x["inside"]) - hours(seen), 3))
        cam = devices.get(x["camera"] or "")
        if cam is None:
            return row
        row["camera"] = cam.device.name
        on = when(results.get(cam.fields.get("acquiring", "")), 1, start, end)
        if on is None:
            return row
        usable = subtract(seen, subtract(window, on))
        row["measuring_hours"] = hours(usable)
        counted = usable
        if only_with_beam:
            counted = intersect(usable, beam_on or [])
            row["beam_hours"] = hours(counted) if beam_on is not None else None
        fields = {r: cam.fields[r] for r in CAMERA_ROLES if r in cam.fields}
        if x["spot"]:
            row["spot"] = x["spot"]
            spot = devices.get(x["spot"])
            if spot is None:         # a typo: say it, rather than print the camera's numbers as if they were the spot's
                flags.append({"device": x["name"], "kind": "its spot device is not in the report's groups", "detail": x["spot"]})
            fields = {r: pv for r, pv in fields.items() if r not in MOMENT_ROLES}
            fields |= {r: spot.fields[r] for r in SPOT_ROLES if spot and r in spot.fields}
        values = await asyncio.gather(*(summarize(archiver, sem, pv, counted) for pv in fields.values()))
        stats = {r: v for r, v in zip(fields, values) if v}
        if "saturated" in stats and stats["saturated"]["mean"] > SATURATED_PERCENT:
            flags.append({"device": x["name"], "kind": "image saturated: the size of the spot is not reliable",
                          "detail": f"{stats['saturated']['mean']:.2g} % of the image on average"})
        moments = [stats[r] for r in MOMENT_ROLES if r in stats]
        # All exactly 0 for the whole time is the statistics plugin with ComputeCentroid off, not a beam.
        if moments and all(v["min"] == v["max"] == 0 for v in moments):
            stats = {r: v for r, v in stats.items() if r not in MOMENT_ROLES}
            row["centroid_off"] = True
            flags.append({"device": cam.device.name, "kind": "screen in, but the camera does not compute the centroid"})
        row["stats"] = stats
        if hours(seen) >= MIN_INTERVAL_S / 3600 and not usable:
            flags.append({"device": x["name"], "kind": "screen in the beam without its camera acquiring"})
        return row

    async def reading(r: dict) -> dict[str, Any]:
        s = _float(r.get("s"))
        valid = subtract(window, blocked_before(s))
        counted = intersect(valid, beam_on or []) if readings_with_beam else valid
        stats = await summarize(archiver, sem, r["pv"], counted)
        if stats and (scale := _float(r.get("scale"))) is not None:
            low, high = sorted((stats["min"] * scale, stats["max"] * scale))
            stats.update(mean=stats["mean"] * scale, min=low, max=high)
        row = {"name": r.get("name") or r["pv"], "pv": r["pv"], "s": s, "unit": r.get("unit"),
               "valid_hours": hours(valid), "stats": stats}
        if readings_with_beam:
            row["beam_hours"] = hours(counted) if beam_on is not None else None
        return row

    rows = await asyncio.gather(*(camera(x) for x in screens))
    readings = await asyncio.gather(*(reading(r) for r in _rows(spec.get("readings"), "pv")))
    out: dict[str, Any] = {"screens": list(rows), "readings": list(readings), "flags": flags}

    beam = (config.get("key_pvs") or {}).get("beam_on")
    if isinstance(beam, dict) and beam.get("pv") and (s := _float(beam.get("s"))) is not None:
        valid = subtract(window, blocked_before(s))
        if valid != window:
            out["beam"] = {"valid_hours": hours(valid), "stats": await summarize(archiver, sem, beam["pv"], valid)}
    if only_with_beam:
        out["only_with_beam"] = True
    if readings_with_beam:
        out["readings_only_with_beam"] = True
    if only_with_beam or readings_with_beam:
        out["beam_known"] = beam_on is not None
    out["window_hours"] = round((end - start) / timedelta(hours=1), 3)
    return out


def render(f: dict | None, fmt: Any) -> list[str]:
    if not f:
        return []

    def pair(stats: dict, x: str, y: str) -> str:
        return " / ".join(fmt(stats[r]["mean"]) if r in stats else "-" for r in (x, y))

    lines = ["## Screens in the beam", ""]
    used = [r for r in f["screens"] if r.get("inserted_hours")]
    unknown = [r["screen"] for r in f["screens"] if not r["known"]]
    gated = f.get("only_with_beam")
    matched = any("match" in (r.get("stats") or {}) for r in used)
    peaked = any("peak" in (r.get("stats") or {}) for r in used)
    light = "Light" if used and all(r.get("spot") for r in used) else "Image total"
    if used:
        lines += ["Camera values count only while the screen was in and no screen before it was in the way"
                  f"{', and there was beam' if gated else ''}.", ""]
        if gated and not f["beam_known"]:
            lines += ["When there was beam is not known (no history), so no camera value is given.", ""]
        lines += ["| Screen | In (h) | Times | At end | Behind another (h) | Camera measuring (h) |"
                  f"{' With beam (h) |' if gated else ''} {light}, mean / max |{' Peak, mean / max |' if peaked else ''} Centroid X / Y (px) | Size X / Y (px) |"
                  f"{' Match (%) |' if matched else ''}",
                  "| --- | --- | --- | --- | --- | --- | --- | --- | --- |" + (" --- |" if gated else "") + (" --- |" if matched else "") + (" --- |" if peaked else "")]
        for r in used:
            st = r.get("stats") or {}
            total = f"{fmt(st['total']['mean'])} / {fmt(st['total']['max'])}" if "total" in st else "-"
            if peaked:
                total += f" | {fmt(st['peak']['mean'])} / {fmt(st['peak']['max'])}" if "peak" in st else " | -"
            off = r.get("centroid_off")
            with_beam = f"{'-' if r.get('beam_hours') is None else fmt(r['beam_hours'])} | " if gated else ""
            lines.append(
                f"| {r['screen']} | {fmt(r['inserted_hours'])} | {r['insertions']} | {'in' if r['in_at_end'] else 'out'} | "
                f"{fmt(r['shadowed_hours'])} | {fmt(r['measuring_hours']) if 'measuring_hours' in r else 'no history'} | {with_beam}{total} | "
                f"{'not computed' if off else pair(st, 'centroid_x', 'centroid_y')} | "
                f"{'not computed' if off else pair(st, 'sigma_x', 'sigma_y')} |"
                + ((f" {fmt(st['match']['mean'])} |" if "match" in st else " - |") if matched else ""))
        if matched:
            lines += ["", "Match: how well the centroid and size describe the image. Low: the spot is not a Gaussian, "
                          "or there is more than one."]
    elif len(unknown) < len(f["screens"]):
        lines.append("No screen was in the beam.")
    if unknown:
        lines += [*([""] if lines[-1] else []), f"Position not known (no history), so nothing is masked for: {', '.join(unknown)}."]
    lines.append("")
    if f["readings"]:
        gated = f.get("readings_only_with_beam")
        lines += ["## Beam along the line", "", "Each reading counts only while no screen before it was in the way"
                  f"{', and there was beam' if gated else ''}.", ""]
        if gated and not f["beam_known"]:
            lines += ["When there was beam is not known (no history), so no reading is given.", ""]
        lines += [f"| Reading | Unit | Valid (h) |{' With beam (h) |' if gated else ''} Mean | Min | Max |",
                  "| --- | --- | --- | --- | --- | --- |" + (" --- |" if gated else "")]
        for r in f["readings"]:
            st = r["stats"]
            cells = f"{fmt(st['mean'])} | {fmt(st['min'])} | {fmt(st['max'])}" if st else "- | - | -"
            with_beam = f"{'-' if r.get('beam_hours') is None else fmt(r['beam_hours'])} | " if gated else ""
            lines.append(f"| {r['name']} | {r.get('unit') or ''} | {fmt(r['valid_hours'])} | {with_beam}{cells} |")
        lines.append("")
    return lines
