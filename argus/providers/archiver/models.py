from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class ArchiverSample:
    """One archived sample - or, for a down-sampled series, one time bin.

    A bin's ``value`` is the mean of the samples in it; ``min``/``max``/``count``
    say what the mean hides (a spike, an empty stretch). A bin with ``count`` 0
    has no new sample: its ``value`` is the last one archived before it (the PV
    did not change, or was not being archived). Raw samples leave them None.

    A bin's ``timestamp`` is its middle, as the appliance gives it. In a series
    of ``state_codes`` its ``value`` is the last code in it, None if unknown.
    """

    timestamp: datetime
    value: float | None
    severity: int | None = None
    min: float | None = None
    max: float | None = None
    count: int | None = None


@dataclass
class ArchiverSeries:
    pv_name: str
    samples: list[ArchiverSample] = field(default_factory=list)
    units: str | None = None
    binned: bool = False
    # Bins identical to the one before that are not in samples, because the appliance
    # did not say whether they are real or a repeat (see ArchiverApplianceProvider.get_data).
    bins_left_out: int = 0
    bin_seconds: int | None = None
    # The bins hold codes of a state and not a quantity, so they are not averaged.
    state_codes: bool = False
