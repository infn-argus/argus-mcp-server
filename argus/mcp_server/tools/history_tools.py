from __future__ import annotations

import asyncio
import dataclasses
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from argus.core.context import AppContext
from argus.core.errors import ValidationError
from argus.core.excerpt import shorten
from mcp.types import EmbeddedResource, TextResourceContents

from argus.mcp_server.tools.registry import ATTACHMENTS_KEY, ToolDefinition
from argus.providers.logbook.models import LogbookAttachment
from argus.services.chart_image import HEIGHT_PX, WIDTH_PX, render_png
from argus.services.plot_service import KINDS, MAX_PVS, PlotResult, PlotService, validate

# 120 points draw a clear chart; a model that writes the chart re-types every
# point (~2.5k tokens here), and 300 took long enough to hit LibreChat's
# upstream stream cutoff (~5 min) on qwen38-27b-fp8.
_DEFAULT_POINTS = 120
_MIN_POINTS = 10
_MAX_POINTS = 2000

_MAX_COMPARE = 5

# What one answer may carry, shared by its PVs: every point stays in the conversation and is read again at
# each step. A bin keeps the min and max of its samples, so fewer points hide no spike.
_MAX_POINTS_IN_ALL = 360
# For what the archiver cannot down-sample (texts, waveforms), it returns every sample.
_MAX_POINT_CHARS_IN_ALL = 30_000
_MAX_ALARM_POINTS = 50
_MAX_ELEMENTS = 10

_GET_HISTORY_SCHEMA = {
    "type": "object",
    "properties": {
        "pv_name": {"type": "string", "description": "The PV to retrieve historical trend data for."},
        "compare_with": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": _MAX_COMPARE,
            "description": "Other PVs to compare over the same range (e.g. the setpoint, another magnet, a BPM). "
            "Each comes back as its own series, and viewer_url shows all of them on one chart.",
        },
        "start": {"type": "string", "description": "ISO 8601 start time. Defaults to 1 hour ago."},
        "end": {"type": "string", "description": "ISO 8601 end time. Defaults to now."},
        "max_points": {
            "type": "integer",
            "minimum": _MIN_POINTS,
            "maximum": _MAX_POINTS,
            "description": f"Most points to return (default {_DEFAULT_POINTS}). A range with more samples is "
            "down-sampled by the archiver into time bins (mean, min, max, count), so any range - an hour or a "
            f"month - fits. One answer holds at most {_MAX_POINTS_IN_ALL} points, shared by its PVs: for finer "
            "detail ask for a shorter range, and to show the user a chart call plot_pv_history. A PV that holds "
            "state codes is not averaged: each change comes with its own time if they fit in one answer.",
        },
    },
    "required": ["pv_name"],
}

_GET_ALARM_HISTORY_SCHEMA = {
    "type": "object",
    "properties": {
        "device_name": {"type": "string", "description": "The device to retrieve recent alarm history for."},
    },
    "required": ["device_name"],
}

_CREATE_LOGBOOK_ENTRY_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "Short title for the logbook entry."},
        "text": {"type": "string", "description": "The entry's body text."},
        "logbooks": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Which logbook(s) to post to - existing logbook names of this facility's Olog, "
            "which differ between facilities (don't assume 'Operations'). At least one required. If a name "
            "is wrong, the error lists the valid ones.",
        },
        "tags": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Optional tags, e.g. ['alarm'] or ['maintenance'] — used by get_alarm_history/get_maintenance_history filtering.",
        },
    },
    "required": ["title", "text", "logbooks"],
}


def _parse_time(value: str | None, default: datetime) -> datetime:
    if not value:
        return default
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError(f"Invalid ISO 8601 timestamp: {value!r}") from exc


async def _get_history(arguments: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
    pv_name = arguments.get("pv_name")
    if not pv_name or not isinstance(pv_name, str):
        raise ValidationError("pv_name cannot be empty and must be a string.")

    now = datetime.now(timezone.utc)
    start = _parse_time(arguments.get("start"), now - timedelta(hours=1))
    end = _parse_time(arguments.get("end"), now)

    max_points = arguments.get("max_points", _DEFAULT_POINTS)
    if isinstance(max_points, bool) or not isinstance(max_points, int) or not _MIN_POINTS <= max_points <= _MAX_POINTS:
        raise ValidationError(f"max_points must be an integer between {_MIN_POINTS} and {_MAX_POINTS}.")
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    if start >= end:
        raise ValidationError("start must be before end.")

    compare = arguments.get("compare_with") or []
    if not isinstance(compare, list) or len(compare) > _MAX_COMPARE or not all(
        isinstance(p, str) and p.strip() for p in compare
    ):
        raise ValidationError(f"compare_with must be a list of at most {_MAX_COMPARE} PV names.")
    compare = [p for p in dict.fromkeys(compare) if p != pv_name]
    pv_count = 1 + len(compare)
    asked_points, max_points = max_points, min(max_points, _MAX_POINTS_IN_ALL // pv_count)
    max_chars = _MAX_POINT_CHARS_IN_ALL // pv_count

    if not compare:
        series = await ctx.history_service.get_history(
            pv_name, start, end, max_points=max_points, exact_states=_MAX_POINTS_IN_ALL
        )
        payload = {"start": _iso(start), "end": _iso(end), **history_payload(series, max_chars)}
    else:
        all_series = await asyncio.gather(
            *(ctx.history_service.get_history(pv, start, end, max_points=max_points,
                                              exact_states=_MAX_POINTS_IN_ALL // pv_count)
              for pv in [pv_name, *compare])
        )
        payload = {
            "start": _iso(start),
            "end": _iso(end),
            "series": [history_payload(s, max_chars) for s in all_series],
        }
    if max_points < asked_points and any(s.binned for s in ([series] if not compare else all_series)):
        payload["points_reduced"] = (
            f"At most {max_points} points per PV instead of {asked_points}, to keep the answer short. The min and "
            "max of each bin are exact, the time of a change is known only to its bin: for finer detail ask "
            "again with a shorter range."
        )
    viewer = ctx.history_service.archiver_viewer_url([pv_name, *compare], start, end)
    if viewer:
        payload["viewer_url"] = viewer
    return payload


_PLOT_SCHEMA = {
    "type": "object",
    "properties": {
        "pvs": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": MAX_PVS,
            "description": "PVs to chart. trend/histogram/fft: 1-6 PVs. difference and scatter: exactly 2 "
            "(A, B): difference plots A-B, scatter plots B against A.",
        },
        "kind": {
            "type": "string",
            "enum": list(KINDS),
            "description": "trend: values over time (several PVs overlaid, a second axis for other units). "
            "difference: A-B over time (e.g. setpoint vs readback). scatter: B vs A, with correlation and a "
            "linear fit. histogram: distribution of values, with percentiles. fft: amplitude spectrum, with "
            "the strongest periodicities.",
        },
        "start": {"type": "string", "description": "ISO 8601 start time. Defaults to 1 hour ago."},
        "end": {"type": "string", "description": "ISO 8601 end time. Defaults to now."},
        "bins": {"type": "integer", "minimum": 5, "maximum": 200, "description": "Histogram bins (default 50)."},
        "title": {"type": "string", "description": "Chart title. Defaults to the kind and the PV names."},
    },
    "required": ["pvs"],
}

# The logbook write tools take charts with plot_pv_history's own arguments.
_MAX_CHARTS = 4
_CHARTS_PROPERTY = {
    "type": "array",
    "minItems": 1,
    "maxItems": _MAX_CHARTS,
    "items": _PLOT_SCHEMA,
    "description": "Charts to put in the entry, 1 to 4, each with the same arguments as plot_pv_history (pvs, "
    "kind, start, end, bins, title). ARGUS draws each one again from the archive as an image, attaches it to "
    "the entry and shows it after the text, with a link to the archiver's interactive view. To log a chart "
    "shown in the chat, pass the arguments you gave plot_pv_history - with explicit start and end, so the "
    "logbook shows the same window. Never paste chart data into the text.",
}
_CREATE_LOGBOOK_ENTRY_SCHEMA["properties"]["charts"] = _CHARTS_PROPERTY


@dataclasses.dataclass
class _ChartRequest:
    pvs: list[str]
    kind: str
    start: datetime
    end: datetime
    bins: int
    title: str | None

    def describe(self) -> str:
        return f"{self.title or self.kind} of {', '.join(self.pvs)} ({_iso(self.start)} to {_iso(self.end)})"


def _chart_request(arguments: dict[str, Any]) -> _ChartRequest:
    """plot_pv_history's arguments, checked - before anything is fetched."""
    if not isinstance(arguments, dict):
        raise ValidationError("Each chart must be an object with pvs (and kind, start, end, bins, title).")
    pvs = arguments.get("pvs")
    if isinstance(pvs, str):
        pvs = [pvs]
    kind = arguments.get("kind", "trend")
    bins = arguments.get("bins", 50)
    if isinstance(bins, bool) or not isinstance(bins, int) or not 5 <= bins <= 200:
        raise ValidationError("bins must be an integer between 5 and 200.")
    title = arguments.get("title")
    if title is not None and not isinstance(title, str):
        raise ValidationError("title must be a string.")

    now = datetime.now(timezone.utc)
    start = _parse_time(arguments.get("start"), now - timedelta(hours=1))
    end = _parse_time(arguments.get("end"), now)
    start = start if start.tzinfo else start.replace(tzinfo=timezone.utc)
    end = end if end.tzinfo else end.replace(tzinfo=timezone.utc)
    validate(pvs or [], kind, start, end)
    return _ChartRequest(pvs, kind, start, end, bins, title)


async def _draw(request: _ChartRequest, ctx: AppContext) -> PlotResult:
    return await PlotService(ctx.archiver).plot(
        request.pvs, request.kind, request.start, request.end, bins=request.bins, title=request.title
    )


async def _plot_pv_history(arguments: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
    request = _chart_request(arguments)
    pvs, start, end = request.pvs, request.start, request.end
    result = await _draw(request, ctx)
    payload: dict[str, Any] = dict(result.summary)
    viewer = ctx.history_service.archiver_viewer_url(pvs, start, end)
    if viewer:
        payload["viewer_url"] = viewer
    payload["chart"] = (
        "The chart is attached as an interactive page that the chat shows to the user (zoom, hover). Don't "
        "redraw it or list its points: explain the numbers above."
    )
    payload[ATTACHMENTS_KEY] = [
        EmbeddedResource(
            type="resource",
            resource=TextResourceContents(uri=result.uri, mimeType="text/html", text=result.html),
        )
    ]
    return payload


def _num(value: Any) -> Any:
    """Round to 6 significant digits: archiver floats carry noise digits that only cost tokens. Of a waveform,
    the first elements and how many there are."""
    if isinstance(value, list):
        more = [f"... {len(value)} elements in all"] if len(value) > _MAX_ELEMENTS else []
        return [_num(v) for v in value[:_MAX_ELEMENTS]] + more
    if isinstance(value, str):
        return shorten(value)
    return float(f"{value:.6g}") if isinstance(value, float) else value


def _newest_that_fit(rows: list[list[Any]], max_chars: int) -> list[list[Any]]:
    size = 0
    for n, row in enumerate(reversed(rows)):
        size += len(json.dumps(row)) + 8
        if n and size > max_chars:
            return rows[-n:]
    return rows


def _iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_EMPTY_BINS_NOTE = (
    " A row with count 0 starts a stretch without new samples, up to the next row or the end of the range: its "
    "value is the last one archived. There the PV did not change, or was not being archived. That last sample "
    "is in the row before, if there is one."
)


_STATE_CODES_NOTE = (
    " The PV holds state codes, so there is no mean: last is the code at the end of the bin. A code between min "
    "and max may never have occurred, and how long each one lasted is not known here: ask for a shorter range."
)


def _bin_times(series: Any) -> tuple[timedelta, str]:
    """From a bin's timestamp to the time to show, and what to say of it. A model takes a time as a start."""
    if not series.bin_seconds:
        return timedelta(0), "bin_middle is the middle of the bin."
    return timedelta(seconds=series.bin_seconds // 2), (
        f"A bin starts at bin_start and lasts {series.bin_seconds} s: a change in it happened at some time between "
        "the two, and only a shorter range tells when."
    )


def history_payload(series: Any, max_chars: int = _MAX_POINT_CHARS_IN_ALL) -> dict[str, Any]:
    """Compact, chart-ready: one row per point, columns named once."""
    samples = series.samples
    payload: dict[str, Any] = {
        "pv_name": series.pv_name,
        "units": series.units,
    }
    if not samples:
        payload.update(mode="empty", point_count=0, points=[],
                       note="No archived samples in this range: the PV may not be archived, or did not change.")
        return payload

    if series.binned:
        # A range answered raw has no bins; a binned reply may still hold a few raw points.
        half, about_times = _bin_times(series)
        rows = [
            [_iso(s.timestamp - half if s.count is not None else s.timestamp), _num(s.value),
             _num(s.min if s.min is not None else s.value),
             _num(s.max if s.max is not None else s.value),
             s.count if s.count is not None else 1]
            for n, s in enumerate(samples)
            if not (s.count == 0 and n and samples[n - 1].count == 0)  # of a run of empty bins, the first
        ]
        payload.update(
            mode="binned",
            samples_in_range=sum(r[4] for r in rows),
            point_count=len(rows),
            columns=["bin_start" if series.bin_seconds else "bin_middle", "last" if series.state_codes else "mean",
                     "min", "max", "count"],
            points=rows,
            note=f"Each point is a time bin of the archived samples. {about_times} "
            + ("" if series.state_codes else "For a chart, draw mean as the line and min..max as a band, so spikes "
               "the mean hides stay visible. ")
            + "Times are UTC."
            + (_STATE_CODES_NOTE if series.state_codes else "")
            + (_EMPTY_BINS_NOTE if any(r[4] == 0 for r in rows) else ""),
        )
        if series.bins_left_out:
            payload["bins_left_out"] = (
                f"{series.bins_left_out} bins with the same numbers as the bin before are not listed: the archiver "
                "did not say whether they hold new samples. Do not say what the PV did there; ask again with a "
                "shorter range."
            )
        lows = [r[2] for r in rows if isinstance(r[2], (int, float))]
        highs = [r[3] for r in rows if isinstance(r[3], (int, float))]
    else:
        rows = [[_iso(s.timestamp), _num(s.value)] for s in samples]
        payload.update(
            mode="raw",
            samples_in_range=len(rows),
            point_count=len(rows),
            columns=["time", "value"],
            points=rows,
            note="Every archived sample in the range (the archiver stores a sample only when the value "
            "changes, so hold each value until the next point). Times are UTC.",
        )
        lows = highs = [r[1] for r in rows if isinstance(r[1], (int, float))]
        alarms = [[_iso(s.timestamp), s.severity] for s in samples if s.severity]
        if alarms:
            payload["alarm_points"] = alarms[:_MAX_ALARM_POINTS]
            if len(alarms) > _MAX_ALARM_POINTS:
                payload["alarm_points_note"] = f"Only the first {_MAX_ALARM_POINTS} of {len(alarms)} are listed."

    if lows and highs:
        payload["summary"] = {
            "min": min(lows),
            "max": max(highs),
            "first": rows[0][1],
            "last": rows[-1][1],
        }
    shown = _newest_that_fit(rows, max_chars)
    if len(shown) < len(rows):
        payload.update(
            points=shown,
            point_count=len(shown),
            not_shown=f"The {len(rows) - len(shown)} points before {shown[0][0]} are not in this list, which would "
            "be too long; the summary, if there is one, counts them. Ask for a range that ends there to see them.",
        )
    return payload


async def _get_alarm_history(arguments: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
    device_name = arguments.get("device_name")
    if not device_name or not isinstance(device_name, str):
        raise ValidationError("device_name cannot be empty and must be a string.")

    entries = await ctx.history_service.get_alarm_history(device_name)
    return {"entries": [dataclasses.asdict(e) for e in entries]}


_ENTRY_ID_DESC = (
    "The entry's Olog id (e.g. 1234), or the Knowledge Hub's code for it (e.g. OLOG-SPARC-1234, as "
    "search_documentation and get_alarm_history show it)."
)

_GET_LOGBOOK_ENTRY_SCHEMA = {
    "type": "object",
    "properties": {"entry_id": {"type": "string", "description": _ENTRY_ID_DESC}},
    "required": ["entry_id"],
}

_UPDATE_LOGBOOK_ENTRY_SCHEMA = {
    "type": "object",
    "properties": {
        "entry_id": {"type": "string", "description": _ENTRY_ID_DESC},
        "title": {"type": "string", "description": "New title. Omit to keep the current one."},
        "text": {
            "type": "string",
            "description": "New full text, replacing the current text. Omit to keep it. To add to an entry, "
            "read it first with get_logbook_entry and send the old text plus the addition.",
        },
        "logbooks": {
            "type": "array",
            "items": {"type": "string"},
            "description": "New full list of logbooks. Omit to keep the current ones.",
        },
        "tags": {
            "type": "array",
            "items": {"type": "string"},
            "description": "New full list of tags. Omit to keep the current ones.",
        },
        "charts": {
            **_CHARTS_PROPERTY,
            "description": _CHARTS_PROPERTY["description"] + " Here they are added after the entry's text, "
            "next to its existing attachments; the other fields can be left out.",
        },
    },
    "required": ["entry_id"],
}


# --- charts in logbook entries ---------------------------------------------
#
# The chat's chart is an interactive page that only the chat keeps. To put a
# chart in Olog, the write tools take the same arguments as plot_pv_history;
# ARGUS draws the chart again from the archive as a PNG, uploads it with the
# entry and shows it in the text - ![](attachment/<id>){width= height=} is how
# Olog's own web client embeds an uploaded image.

# Shown in the entry at 3/4 of the PNG's size: sharp, and fits the page.
_SHOWN_WIDTH = WIDTH_PX * 3 // 4
_SHOWN_HEIGHT = HEIGHT_PX * 3 // 4


def _chart_requests(arguments: dict[str, Any]) -> list[_ChartRequest]:
    charts = arguments.get("charts")
    if charts is None:
        return []
    if not isinstance(charts, list) or not 1 <= len(charts) <= _MAX_CHARTS:
        raise ValidationError(f"charts must be a list of 1 to {_MAX_CHARTS} charts.")
    return [_chart_request(c) for c in charts]


async def _logbook_charts(
    requests: list[_ChartRequest], ctx: AppContext
) -> tuple[list[LogbookAttachment], str, list[dict[str, str]]]:
    """Each chart drawn as a PNG: the files to upload, the Markdown that shows them, and what was attached."""
    if not requests:
        return [], "", []
    results = await asyncio.gather(*(_draw(r, ctx) for r in requests))
    attachments, blocks, attached = [], [], []
    for n, (request, result) in enumerate(zip(requests, results), start=1):
        png = await asyncio.to_thread(render_png, result)
        attachment = LogbookAttachment(
            filename=f"argus-{request.kind}-{n}-{uuid.uuid4().hex[:8]}.png", content=png, mime_type="image/png"
        )
        caption = result.heading.replace("[", "(").replace("]", ")")
        line = f"*{caption}* - {_iso(request.start)} to {_iso(request.end)}, from the archiver"
        viewer = ctx.history_service.archiver_viewer_url(request.pvs, request.start, request.end)
        if viewer:
            line += f" · [interactive view]({viewer})"
        blocks.append(f"![{caption}](attachment/{attachment.id}){{width={_SHOWN_WIDTH} height={_SHOWN_HEIGHT}}}\n\n{line}")
        attachments.append(attachment)
        attached.append({"chart": request.describe(), "file": attachment.filename})
    return attachments, "\n\n".join(blocks), attached


def _describe_charts(requests: list[_ChartRequest]) -> str:
    if not requests:
        return ""
    return (f" With {len(requests)} chart{'s' if len(requests) > 1 else ''} drawn by ARGUS from the archive, "
            "attached as images and shown in the text: " + "; ".join(r.describe() for r in requests) + ".")


async def _get_logbook_entry(arguments: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
    entry_id = arguments.get("entry_id")
    if entry_id in (None, ""):
        raise ValidationError("entry_id is required.")
    entry = await ctx.history_service.get_logbook_entry(entry_id)
    return dataclasses.asdict(entry)


async def _update_logbook_entry(arguments: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
    entry_id = arguments.get("entry_id")
    if entry_id in (None, ""):
        raise ValidationError("entry_id is required.")
    changes = {k: arguments[k] for k in ("title", "text", "logbooks", "tags") if arguments.get(k) is not None}
    charts = _chart_requests(arguments)
    if not changes and not charts:
        raise ValidationError("Nothing to change: give at least one of title, text, logbooks, tags, charts.")
    for key in ("logbooks", "tags"):
        if key in changes and not isinstance(changes[key], list):
            raise ValidationError(f"{key} must be a list of strings.")
    attachments, markdown, attached = await _logbook_charts(charts, ctx)
    if attachments:
        changes.update(attachments=attachments, append_text=markdown)
    entry = await ctx.history_service.update_logbook_entry(entry_id, **changes)
    return _entry_payload(entry, attached)


def _entry_payload(entry: Any, attached: list[dict[str, str]]) -> dict[str, Any]:
    payload = dataclasses.asdict(entry)
    if attached:
        payload["charts_attached"] = attached
    return payload


async def _describe_create(arguments: dict[str, Any], ctx: AppContext) -> str:
    names = arguments.get("logbooks")
    if isinstance(names, list) and names:
        names = await ctx.history_service.check_logbook_write(names)
    logbooks = ", ".join(names or []) or "?"
    tags = f", tags {', '.join(arguments['tags'])}" if arguments.get("tags") else ""
    return (
        f"Post a NEW entry to the {logbooks} logbook{tags}, under your name: "
        f"title {arguments.get('title')!r}, text {arguments.get('text')!r}."
    ) + _describe_charts(_chart_requests(arguments))


async def _describe_update(arguments: dict[str, Any], ctx: AppContext) -> str:
    names = arguments.get("logbooks")
    if isinstance(names, list) and names:
        arguments = {**arguments, "logbooks": await ctx.history_service.check_logbook_write(names)}
    else:
        await ctx.history_service.check_logbook_write(None)
    parts = [f"{k} → {arguments[k]!r}" for k in ("title", "text", "logbooks", "tags") if arguments.get(k) is not None]
    charts = _chart_requests(arguments)
    if charts:
        parts.append("add the charts below after the text")
    return (f"Change logbook entry {arguments.get('entry_id')} under your name (the old version is kept as history): "
            + "; ".join(parts) + "." + _describe_charts(charts))


async def _create_logbook_entry(arguments: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
    title = arguments.get("title")
    text = arguments.get("text")
    logbooks = arguments.get("logbooks")
    if not title or not isinstance(title, str):
        raise ValidationError("title cannot be empty and must be a string.")
    if not text or not isinstance(text, str):
        raise ValidationError("text cannot be empty and must be a string.")
    if not logbooks or not isinstance(logbooks, list):
        raise ValidationError("logbooks cannot be empty and must be a list of strings.")

    attachments, markdown, attached = await _logbook_charts(_chart_requests(arguments), ctx)
    if markdown:
        text = f"{text.rstrip()}\n\n{markdown}"
    entry = await ctx.history_service.create_logbook_entry(
        title, text, logbooks, tags=arguments.get("tags"), attachments=attachments or None
    )
    return _entry_payload(entry, attached)


TOOLS = [
    ToolDefinition(
        name="get_history",
        description=(
            "Historical trend of a PV over a time range, from the Archiver Appliance - for questions like 'what "
            "did X do last night' and for charts. Returns compact rows (time, value) with a min/max/first/last "
            "summary; a long range is down-sampled by the archiver into at most max_points time bins "
            "(mean, min, max, count), so a month costs the same as an hour. viewer_url opens the same PV and "
            "range in the archiver's own interactive viewer (full resolution, zoom, instant): give it to the "
            "user whenever they want to see or plot a trend. Build a chart in the chat only if they ask for "
            "one there, from these points as they are - don't thin them further by hand."
        ),
        input_schema=_GET_HISTORY_SCHEMA,
        handler=_get_history,
    ),
    ToolDefinition(
        name="plot_pv_history",
        description=(
            "Draw a chart of archived PVs, computed by ARGUS from the Archiver Appliance and shown to the user "
            "as an interactive chart - you don't write the chart or copy any data. Kinds: trend (several PVs "
            "over time), difference (A-B, e.g. setpoint vs readback), scatter (B vs A, correlation and linear "
            "fit), histogram (distribution, percentiles), fft (spectrum, dominant periods). Returns the "
            "numbers behind the chart to explain, and viewer_url for the archiver's own viewer. Use it "
            "whenever the user asks for a graph, plot, comparison, correlation, distribution or spectrum of "
            "PV history."
        ),
        input_schema=_PLOT_SCHEMA,
        handler=_plot_pv_history,
    ),
    ToolDefinition(
        name="get_alarm_history",
        description="Get recent alarm-tagged logbook entries for a device.",
        input_schema=_GET_ALARM_HISTORY_SCHEMA,
        handler=_get_alarm_history,
    ),
    ToolDefinition(
        name="create_logbook_entry",
        description=(
            "WRITES: posts a NEW, permanent entry to the operations logbook, under the user's own name when "
            "they are signed in (e.g. to record an observation, an action taken, or a handover note). Use it "
            "only when the user explicitly asks to log/record/note something - never to read, list or search "
            "the logbook, never as a test, never as a side effect of an unrelated question. To change an "
            "existing entry use update_logbook_entry instead. Tag with 'alarm' or 'maintenance' if relevant "
            "so it surfaces in get_alarm_history/get_maintenance_history later. To include charts of archived "
            "PVs (e.g. one shown in the chat with plot_pv_history), pass them in charts: ARGUS attaches them "
            "as images."
        ),
        input_schema=_CREATE_LOGBOOK_ENTRY_SCHEMA,
        handler=_create_logbook_entry,
        writes=True,
        describe=_describe_create,
    ),
    ToolDefinition(
        name="get_logbook_entry",
        description=(
            "Read ONE logbook entry by id straight from Olog (title, text, logbooks, tags, author, date) - "
            "typically before changing it with update_logbook_entry. Read-only. To find entries, use "
            "get_alarm_history or search_documentation (on a Knowledge Hub server, logbook entries are "
            "documents with codes like OLOG-SPARC-1234)."
        ),
        input_schema=_GET_LOGBOOK_ENTRY_SCHEMA,
        handler=_get_logbook_entry,
    ),
    ToolDefinition(
        name="update_logbook_entry",
        description=(
            "WRITES: changes an EXISTING logbook entry (title, text, logbooks or tags), under the user's own "
            "name; Olog keeps the previous version as history. Use it only when the user explicitly asks to "
            "correct or amend an entry, or to add charts to it (charts: attached as images, after the text). "
            "Read the entry first with get_logbook_entry; text replaces the whole text, so to add something "
            "send the old text plus the addition. Never use it to read."
        ),
        input_schema=_UPDATE_LOGBOOK_ENTRY_SCHEMA,
        handler=_update_logbook_entry,
        writes=True,
        describe=_describe_update,
    ),
]
