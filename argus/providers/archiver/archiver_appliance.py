"""Archiver Appliance provider.

Talks to the well-known REST retrieval API
(``/retrieval/data/getData.json``) exposed by EPICS Archiver Appliance
deployments. No official Python client exists, so this is a thin httpx
wrapper — the same approach every EPICS site's own scripts use.
"""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, ClassVar
from urllib.parse import urlencode

import httpx

from argus.config.settings import ArchiverSettings
from argus.providers.archiver.exceptions import (
    ArchiverQueryError,
    ArchiverTimeoutError,
    ArchiverUnavailableError,
    ArchiverUnconfiguredError,
)
from argus.providers.archiver.models import ArchiverSample, ArchiverSeries
from argus.providers.base import ProviderHealth, ProviderStatus


_BINS = "optimized_"
# The same bins, plus each bin's last sample. Not used for every request: with few samples in the
# range it leaves out the last one before it, which optimized_N gives.
_BINS_WITH_LAST = "optimLastSample_"
# An EPICS multi-state record has at most 16 states.
_MAX_STATE_CODE = 15


def _repeated_bins(points: list[dict]) -> set[int]:
    """Positions of the bins that are identical to the one before."""
    return {
        n for n in range(1, len(points))
        if isinstance(points[n]["val"], list) and len(points[n]["val"]) == 5
        and points[n]["val"] == points[n - 1]["val"]
    }


def _without_repeats(points: list[dict], repeated: set[int], bins: dict[int, list]) -> tuple[list[dict], int]:
    """The points with the last archived value in every empty bin, and how many repeats had to be left out."""
    out: list[dict] = []
    left_out = 0
    for n, point in enumerate(points):
        known = bins.get(point["secs"]) if isinstance(point["val"], list) else None
        if known is not None and (n in repeated or known[4] == 0):
            count, last = known[4:]
            point = {**point, "val": [last, 0.0, last, last, 0] if count == 0 else known[:5]}
        elif n in repeated:
            left_out += 1
            continue
        out.append(point)
    return out, left_out


def _is_bin(value: Any) -> bool:
    return isinstance(value, list) and len(value) == 5


def _bin_seconds(points: list[dict]) -> int | None:
    times = [p["secs"] for p in points if _is_bin(p["val"])]
    return min((b - a for a, b in zip(times, times[1:]) if b > a), default=None)


def _averages_state_codes(points: list[dict], units: str | None) -> bool:
    """Whether a mean in these bins would mix codes: "on" (1) and "no connection" (5) average to 3, which reads
    as a third state. The appliance does not say which PVs are states: these have no unit and only small
    whole numbers."""
    if units:
        return False
    mixed = False
    for point in points:
        low, high = point["val"][2:4] if _is_bin(point["val"]) else (point["val"], point["val"])
        if not all(isinstance(v, (int, float)) and float(v).is_integer() and 0 <= v <= _MAX_STATE_CODE
                   for v in (low, high)):
            return False
        mixed = mixed or low != high
    return mixed


def _last_code(sample: ArchiverSample, known: list | None) -> float | None:
    if sample.count is None or sample.min == sample.max:
        return sample.value
    return known[5] if known else None


def _sample(point: dict, binned_query: bool) -> ArchiverSample:
    timestamp = datetime.fromtimestamp(point["secs"] + point.get("nanos", 0) / 1e9, tz=timezone.utc)
    value = point["val"]
    # optimized_N bins: [mean, stddev, min, max, count]. Raw points in the same
    # reply (a range with fewer samples than N) stay scalars.
    if binned_query and _is_bin(value):
        mean, _std, low, high, count = value
        return ArchiverSample(timestamp=timestamp, value=mean, min=low, max=high, count=int(count))
    return ArchiverSample(timestamp=timestamp, value=value, severity=point.get("severity"))


class ArchiverApplianceProvider:
    name: ClassVar[str] = "archiver"

    def __init__(self, settings: ArchiverSettings) -> None:
        self._settings = settings

    def is_configured(self) -> bool:
        return bool(self._settings.base_url)

    async def health(self) -> ProviderHealth:
        if not self.is_configured():
            return ProviderHealth(name=self.name, status=ProviderStatus.UNCONFIGURED)
        try:
            async with httpx.AsyncClient(timeout=3) as client:
                resp = await client.get(f"{self._settings.base_url}/retrieval/bpl/getVersion")
            if resp.status_code < 500:
                return ProviderHealth(name=self.name, status=ProviderStatus.OK)
        except httpx.HTTPError as exc:
            return ProviderHealth(name=self.name, status=ProviderStatus.UNAVAILABLE, detail=str(exc))
        return ProviderHealth(name=self.name, status=ProviderStatus.UNAVAILABLE)

    def _require_configured(self) -> None:
        if not self.is_configured():
            raise ArchiverUnconfiguredError("Archiver Appliance is not configured (set ARCHIVER_BASE_URL).")

    async def get_data(
        self,
        pv_name: str,
        start: datetime,
        end: datetime,
        *,
        operator: str | None = None,
        max_points: int | None = None,
        exact_states: int | None = None,
        timeout: float = 8.0,
    ) -> ArchiverSeries:
        """Samples of ``pv_name`` between start and end.

        ``max_points`` asks the appliance itself to down-sample with its
        ``optimized_N`` operator: a range with more than N samples comes back
        as about N time bins, each [mean, stddev, min, max, count]; a range
        with fewer comes back raw. One request, and the reduction happens on
        the appliance - a day of a 1 Hz PV is ~86k samples otherwise.

        A PV that stops changing has no samples in the bins that follow, and
        ``optimized_N`` fills those with the numbers of the last bin that had
        some: a pressure that rose from vacuum to 1000 mbar and stayed there
        reads "mean 60, min 1e-6" for days. Two equal bins can also be real (a
        signal that toggles regularly), so when a bin repeats, the appliance is
        asked again with an operator that tells the two apart. Empty bins then
        have ``count`` 0 and the last value archived; repeats that could
        not be told apart are left out and counted in ``bins_left_out``.

        With ``exact_states``, a PV that holds codes of a state is not averaged:
        it comes back raw - each change at its own time - if it has at most
        that many samples, or else as bins with the last code of each
        (``state_codes``).
        """
        self._require_configured()
        if max_points is not None and operator is None:
            operator = f"{_BINS}{int(max_points)}"
        binned_query = bool(operator and operator.startswith(_BINS))
        deadline = time.monotonic() + timeout
        payload = await self._retrieve(pv_name, start, end, operator, timeout)

        left_out = 0
        try:
            series = payload[0]
            points = series.get("data", [])
            units = (series.get("meta") or {}).get("EGU") or None
            bin_seconds = _bin_seconds(points) if binned_query else None
            state_codes = binned_query and exact_states is not None and _averages_state_codes(points, units)
            bins: dict[int, list] = {}
            if binned_query and (repeated := _repeated_bins(points)):
                bins = await self._bins_with_last(pv_name, start, end, operator, deadline - time.monotonic())
                points, left_out = _without_repeats(points, repeated, bins)
            samples = [_sample(point, binned_query) for point in points]
            if state_codes:
                if not left_out and sum(1 if s.count is None else s.count for s in samples) <= exact_states:
                    changes = await self._changes(pv_name, start, end, deadline - time.monotonic())
                    if changes:
                        return ArchiverSeries(pv_name=pv_name, samples=changes, units=units)
                bins = bins or await self._bins_with_last(
                    pv_name, start, end, operator, deadline - time.monotonic())
                samples = [replace(s, value=_last_code(s, bins.get(p["secs"]))) for s, p in zip(samples, points)]
        except (KeyError, IndexError, TypeError, AttributeError) as exc:
            raise ArchiverQueryError(f"Unexpected Archiver Appliance response shape for '{pv_name}': {exc}") from exc

        binned = any(s.count is not None for s in samples)
        return ArchiverSeries(pv_name=pv_name, samples=samples, units=units, binned=binned, bins_left_out=left_out,
                              bin_seconds=bin_seconds, state_codes=state_codes)

    async def _changes(
        self, pv_name: str, start: datetime, end: datetime, timeout: float
    ) -> list[ArchiverSample]:
        """Every sample in the range; none when the appliance does not answer in the time left."""
        if timeout < 0.5:
            return []
        try:
            payload = await self._retrieve(pv_name, start, end, None, timeout)
            return [_sample(point, False) for point in payload[0]["data"]]
        except (ArchiverTimeoutError, ArchiverUnavailableError, KeyError, IndexError, TypeError, ValueError):
            return []

    async def _bins_with_last(
        self, pv_name: str, start: datetime, end: datetime, operator: str, timeout: float
    ) -> dict[int, list]:
        """Each bin's [mean, stddev, min, max, count, last] by its time; empty when the appliance does not say."""
        if timeout < 0.5:  # the caller's time is up: better the trend without the repeats than no trend
            return {}
        try:
            payload = await self._retrieve(
                pv_name, start, end, operator.replace(_BINS, _BINS_WITH_LAST, 1), timeout
            )
            return {p["secs"]: p["val"] for p in payload[0]["data"] if isinstance(p["val"], list) and len(p["val"]) == 6}
        except (ArchiverTimeoutError, ArchiverUnavailableError, KeyError, IndexError, TypeError,
                ValueError):
            return {}

    async def _retrieve(
        self, pv_name: str, start: datetime, end: datetime, operator: str | None, timeout: float
    ) -> Any:
        params = {"pv": f"{operator}({pv_name})" if operator else pv_name, "from": _iso(start), "to": _iso(end)}
        url = f"{self._settings.base_url}/retrieval/data/getData.json"
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.get(url, params=params)
                resp.raise_for_status()
                return resp.json()
        except httpx.TimeoutException as exc:
            raise ArchiverTimeoutError(f"Timeout retrieving archiver data for '{pv_name}'") from exc
        except httpx.HTTPError as exc:
            raise ArchiverUnavailableError(f"Archiver Appliance unreachable: {exc}") from exc

    def viewer_url(self, pv_name: str | list[str], start: datetime, end: datetime) -> str | None:
        """Link to the appliance's own web viewer (archViewer) for these PVs and range:
        interactive, full resolution, opens instantly in the user's browser. Several
        PVs share one chart (one axis per unit)."""
        if not self.is_configured():
            return None

        def iso(ts: datetime) -> str:
            ts = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
            return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")

        pvs = [pv_name] if isinstance(pv_name, str) else list(pv_name)
        query = urlencode([("pv", pv) for pv in pvs] + [("from", iso(start)), ("to", iso(end))], safe=":")
        return f"{self._settings.base_url.rstrip('/')}/retrieval/ui/viewer/archViewer.html?{query}"

    async def get_latest(self, pv_name: str, *, timeout: float = 5.0) -> ArchiverSample | None:
        now = datetime.utcnow()
        series = await self.get_data(pv_name, now.replace(hour=0, minute=0, second=0), now, timeout=timeout)
        return series.samples[-1] if series.samples else None


    # --- management: which PVs are archived, and archiving more ------------
    # The appliance's management BPL (/mgmt/bpl/...), on the same host as retrieval.

    async def pv_status(self, pv_names: list[str], *, timeout: float = 10.0) -> dict[str, str]:
        """Each PV's archiving status as the appliance words it ("Being archived",
        "Not being archived", "Initial sampling"...)."""
        self._require_configured()
        status: dict[str, str] = {}
        for chunk in _chunks(pv_names, 50):
            payload = await self._mgmt("GET", "getPVStatus", params={"pv": ",".join(chunk)}, timeout=timeout)
            for row in payload if isinstance(payload, list) else []:
                if isinstance(row, dict) and row.get("pvName"):
                    status[row["pvName"]] = str(row.get("status") or "unknown")
        return status

    async def archive_pvs(self, pv_names: list[str], *, timeout: float = 30.0) -> dict[str, str]:
        """Ask the appliance to archive these PVs (its defaults decide the sampling).
        Returns each PV's answer, e.g. "Archive request submitted"."""
        self._require_configured()
        answers: dict[str, str] = {}
        for chunk in _chunks(pv_names, 50):
            payload = await self._mgmt("POST", "archivePV", json=[{"pv": pv} for pv in chunk], timeout=timeout)
            for row in payload if isinstance(payload, list) else []:
                if isinstance(row, dict) and row.get("pvName"):
                    answers[row["pvName"]] = str(row.get("status") or "unknown")
        return answers

    async def _mgmt(self, method: str, action: str, *, params: dict | None = None, json: object = None,
                    timeout: float) -> object:
        url = f"{self._settings.base_url}/mgmt/bpl/{action}"
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.request(method, url, params=params, json=json)
                resp.raise_for_status()
                return resp.json()
        except httpx.TimeoutException as exc:
            raise ArchiverTimeoutError(f"Timeout calling the Archiver Appliance's {action}") from exc
        except httpx.HTTPStatusError as exc:
            raise ArchiverQueryError(
                f"The Archiver Appliance refused {action} (HTTP {exc.response.status_code}): {exc.response.text[:200]}"
            ) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise ArchiverUnavailableError(f"Archiver Appliance {action} failed: {exc}") from exc


def _chunks(items: list[str], size: int) -> list[list[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _iso(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S.000Z")
