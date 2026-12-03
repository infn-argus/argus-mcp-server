"""A PlotService chart drawn again as a static PNG, for places that can't run the interactive page.

The chat shows the Plotly page; a logbook entry needs a picture that Olog can
store and show inline. This draws the same traces (the dicts PlotService
built for Plotly) with matplotlib, server-side - no browser, no network.
Only what PlotService produces is handled: lines (step or straight), min/max
bands, markers coloured by time, histograms, a second y axis, a log x axis.
"""

from __future__ import annotations

import io
from datetime import datetime
from typing import Any

import matplotlib
import matplotlib.dates as mdates
from matplotlib.figure import Figure

from argus.services.plot_service import PlotResult

WIDTH_PX = 1200
HEIGHT_PX = 560
_DPI = 100


def _axis_title(spec: Any) -> str:
    if isinstance(spec, dict):
        spec = spec.get("title")
    if isinstance(spec, dict):
        spec = spec.get("text")
    return str(spec or "")


def _dates(xs: list[Any]) -> list[datetime]:
    return [datetime.fromisoformat(str(x).replace("Z", "+00:00")) for x in xs]


def _values(ys: list[Any]) -> list[float]:
    return [float("nan") if y is None else float(y) for y in ys]


def render_png(result: PlotResult, *, width: int = WIDTH_PX, height: int = HEIGHT_PX) -> bytes:
    """The chart as PNG bytes, width x height pixels.

    A Figure of its own, not pyplot: no global state, so it is safe to run in
    a worker thread (asyncio.to_thread) while the server serves other calls."""
    layout = result.layout
    fig = Figure(figsize=(width / _DPI, height / _DPI), dpi=_DPI)
    ax = fig.subplots()
    axes = {"y": ax}
    if "yaxis2" in layout:
        axes["y2"] = ax.twinx()
        axes["y2"].set_ylabel(_axis_title(layout["yaxis2"]))
    x_is_date = (layout.get("xaxis") or {}).get("type") == "date"
    colours = iter(matplotlib.rcParams["axes.prop_cycle"].by_key()["color"] * 4)
    group_colour: dict[str, str] = {}

    for trace in result.traces:
        target = axes.get(trace.get("yaxis", "y"), ax)
        group = trace.get("legendgroup")
        colour = group_colour.get(group) if group else None
        if colour is None:
            colour = next(colours)
            if group:
                group_colour[group] = colour
        if trace.get("type") == "histogram":
            target.hist(_values(trace.get("x", [])), bins=trace.get("nbinsx", 50), alpha=trace.get("opacity", 0.9),
                        label=trace.get("name"), color=colour)
            continue
        xs = trace.get("x", [])
        x = _dates(xs) if x_is_date else _values(xs)
        y = _values(trace.get("y", []))
        if trace.get("fill") == "toself":  # min/max band of binned data
            target.fill(x, y, alpha=trace.get("opacity", 0.25), color=colour, linewidth=0)
            continue
        mode = trace.get("mode", "lines")
        line = trace.get("line") or {}
        label = trace.get("name") if trace.get("showlegend", True) else None
        if "markers" in mode:
            marker = trace.get("marker") or {}
            c = marker.get("color")
            if isinstance(c, list) and c:
                points = target.scatter(x, y, c=_values(c), cmap="viridis", s=12, label=label)
                bar = fig.colorbar(points, ax=target)
                bar.set_label(_axis_title(marker.get("colorbar")))
            else:
                target.scatter(x, y, s=12, color=colour, label=label)
        else:
            target.plot(x, y, color=colour, label=label, linewidth=line.get("width", 1.5),
                        linestyle="--" if line.get("dash") == "dash" else "-",
                        drawstyle="steps-post" if line.get("shape") == "hv" else "default")

    xaxis = layout.get("xaxis") or {}
    ax.set_xlabel(_axis_title(xaxis))
    ax.set_ylabel(_axis_title(layout.get("yaxis")))
    if xaxis.get("type") == "log":
        ax.set_xscale("log")
    if x_is_date:
        locator = mdates.AutoDateLocator()
        ax.xaxis.set_major_locator(locator)
        ax.xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator))
    ax.grid(True, alpha=0.3)
    ax.set_title(result.heading, fontsize=12)
    handles, labels = [], []
    for a in axes.values():
        h, lab = a.get_legend_handles_labels()
        handles += h
        labels += lab
    if handles:
        ax.legend(handles, labels, loc="best", fontsize=9)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=_DPI)
    return buf.getvalue()
