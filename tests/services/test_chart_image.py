import math
import struct
from datetime import datetime, timedelta, timezone

import pytest

from argus.providers.archiver.models import ArchiverSample, ArchiverSeries
from argus.services.chart_image import render_png
from argus.services.plot_service import KINDS, PlotService

T0 = datetime(2026, 11, 26, 8, tzinfo=timezone.utc)


class _Archive:
    """PV "BIN..." comes back binned (min/max band), in another unit: a second y axis."""

    async def get_data(self, pv, start, end, max_points=0, exact_states=None):
        binned = pv.startswith("BIN")
        samples = []
        for i in range(240):
            v = 20 + math.sin(i / 6) if binned else 2.0 * (1 + i // 60) + 0.01 * math.sin(i)
            samples.append(ArchiverSample(T0 + timedelta(seconds=15 * i), v, min=v - 0.3 if binned else None,
                                          max=v + 0.3 if binned else None, count=5 if binned else None))
        return ArchiverSeries(pv, samples, "degC" if binned else "A", binned)


@pytest.mark.parametrize("kind", KINDS)
async def test_every_kind_draws_as_a_png_of_the_given_size(kind):
    pvs = ["A", "B"] if kind in ("difference", "scatter") else ["A", "BINTEMP"]
    result = await PlotService(_Archive()).plot(pvs, kind, T0, T0 + timedelta(hours=1))
    png = render_png(result, width=800, height=400)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert struct.unpack(">II", png[16:24]) == (800, 400)
