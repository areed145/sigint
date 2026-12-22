"""Try an alarm on past data before it is turned on: when it would have gone off, and for how long (areed145/relay#198).

The alarm is run the way it will be live: the same reader, runner and event log, stepping through the past at the
scheduler's own pace, with stores in memory. So what this counts is what would have been sent, held delays, merged gaps and
all, and nothing is saved, published or paged. Runs in which nothing is past a limit or silent, with no alert open, are taken
as one: they can't differ, and a week is then a second or two instead of a quarter of a minute.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from .assets import Asset, AssetRegistry
from .events import EventLog
from .runner import DataSource, Runner, read_history
from .state import StateStore

LONGEST = pd.Timedelta("31D")
MOST_RUNS = 1000  # a long stretch at a quick pace is stepped through more slowly than live
MOST_TRENDS = 340  # a trend has no quiet runs to skip: a week every half hour
POINTS = 300  # buckets the readings are drawn from


class _Past:
    """What the historian held, read once."""

    def __init__(self, source: DataSource, data: pd.DataFrame) -> None:
        self.name, self.data = "past", data
        before = getattr(source, "last", None)
        if before is not None:  # only a source that can say what a tag last was, however long ago

            def last(tags: list[str], until: pd.Timestamp, after: pd.Timestamp | None = None) -> pd.DataFrame:
                rows = data[(data.index < until) & (data.index >= after if after is not None else True)][tags].dropna(how="all")
                return rows.tail(1) if len(rows) else before(tags, min(until, data.index.min()) if len(data) else until, after)

            self.last = last

    def read(self, tags: list[str], start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
        i, j = self.data.index.searchsorted(start), self.data.index.searchsorted(end, side="right")
        return self.data.iloc[i:j][tags]


class _Told:
    """A sink that keeps what would have been sent, and when."""

    def __init__(self) -> None:
        self.now = pd.Timestamp(0, tz="UTC")
        self.times: list[dict[str, Any]] = []

    @property
    def open(self) -> bool:
        return bool(self.times) and self.times[-1]["end"] is None

    def send(self, alert: Any) -> None:
        if alert.transition == "open":
            self.times.append({"at": self.now.isoformat(), "start": _iso(alert.start), "end": None})
        elif alert.transition == "close" and self.times:
            self.times[-1]["end"] = _iso(alert.end)


def _busy(values: pd.Series, limit: dict[str, Any], start: pd.Timestamp, runs: list[pd.Timestamp]) -> np.ndarray:
    """The runs that have something to judge: a reading past the limit, or a silence, since the run before the last."""
    at = values.index
    if after := limit.get("silent_after"):
        froms, tos = pd.DatetimeIndex([start]).append(at), at.append(pd.DatetimeIndex([runs[-1]]))
        long = tos - froms >= pd.Timedelta(after)
        froms, tos = froms[long], tos[long]
    else:
        low, high = limit.get("low"), limit.get("high")
        out = np.zeros(len(at), bool)
        out |= values.to_numpy() < low if low is not None else out
        out |= values.to_numpy() > high if high is not None else out
        # a tag that reports only changes is still what it last was
        ends = at[1:].append(pd.DatetimeIndex([runs[-1]])) if limit.get("holds") and len(at) else at
        froms, tos = at[out], ends[out]
    now = pd.DatetimeIndex(runs)
    before = pd.DatetimeIndex([start, start]).append(now)[: len(now)]
    return np.asarray(froms.sort_values().searchsorted(now, side="right") > tos.sort_values().searchsorted(before, side="left"))


def _iso(t: Any) -> str | None:
    if t is None:
        return None
    ts = pd.Timestamp(t)
    return str((ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")).isoformat())


def _utc(t: Any) -> pd.Timestamp:
    ts = pd.Timestamp(t)
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


def _drawn(values: pd.Series, since: pd.Timestamp, until: pd.Timestamp) -> list[list[Any]]:
    """The readings as ``[time, lowest, highest]`` per bucket, so a short spike still shows."""
    values = values[(values.index >= since) & (values.index <= until)].dropna()
    if values.empty:
        return []
    got = values.groupby(values.index.floor((until - since) / POINTS)).agg(["min", "max"])
    return [[t.isoformat(), float(lo), float(hi)] for t, lo, hi in got.itertuples()]


def times_off(asset: Asset, store: StateStore, source: DataSource, since: Any, until: Any = None, every: str = "15min"
              ) -> dict[str, Any]:  # fmt: skip
    """When an asset with one alarm would have gone off, had it been watched from ``since`` (a duration such as ``7D``) to
    ``until`` (now). ``store`` has its fitted monitors, and is changed. ``ConnectionError`` when the historian can't be
    read."""
    try:
        span = pd.Timedelta(str(since))
        ok = pd.Timedelta(0) < span <= LONGEST and not str(since).strip().replace(".", "").isdigit()
    except ValueError:
        ok = False
    if not ok:
        raise ValueError(f"since must be a duration such as 7D, up to {LONGEST.days} days, not {since!r}")
    end = _utc(until) if until is not None else pd.Timestamp.now(tz="UTC")
    start = end - span
    told, registry = _Told(), AssetRegistry(_memory())
    asset.watched_since = asset.created = start.timestamp()
    lookback = pd.Timedelta("7D") if asset.holds() else pd.Timedelta("1D")  # what a runner first reads
    [tag] = {t for r, t in asset.tags.items() if r in {**asset.setpoints, **(asset.source.get("forecast") or {})}}
    try:
        data = read_history(source, [tag], since=str(span + lookback), until=end)
    except Exception as e:  # any source error
        raise ConnectionError(f"the historian can't be read: {type(e).__name__}: {e}"[:300]) from e
    data = data.reindex(columns=[tag]).astype(float)
    data.index = pd.DatetimeIndex(data.index, tz="UTC") if data.empty else data.index
    asset.tags = {r: t for r, t in asset.tags.items() if t == tag}
    registry.put(asset)
    r = Runner(registry, store, _Past(source, data), events=EventLog(_memory(), sinks=[told]), workers=1, retries=0,
               run_log=_memory(), keep_runs=1)  # fmt: skip
    trend = bool(asset.source.get("forecast"))
    step = max(pd.Timedelta(every), span / (MOST_TRENDS if trend else MOST_RUNS))
    runs = [*pd.date_range(start, end, freq=step)[1:]]
    if not runs or runs[-1] < end:
        runs.append(end)
    [limit] = asset.setpoints.values() if not trend else [{}]
    busy = np.ones(len(runs), bool) if trend else _busy(data[tag].dropna(), limit, start, runs)
    ran = start
    for i, now in enumerate(runs):
        quiet = i > 0 and not busy[i] and not told.open
        if quiet and i + 1 < len(runs) and not busy[i + 1] and runs[i + 1] - ran < pd.Timedelta("20h"):
            continue
        ran = told.now = now
        rep = r.run_once(now=now)
        if bad := rep.failed:
            row = next(x for x in rep.rows if x["asset"] in bad)
            why = row.get("read_error") or row.get("run_error") or row.get("held_error") or asset.id
            raise ConnectionError(f"it couldn't be tried: {why}")
    seen = data[tag][data.index >= start].dropna()
    return {
        "since": start.isoformat(),
        "until": end.isoformat(),
        "every_s": step.total_seconds(),
        "times": told.times,
        "readings": {
            "count": int(len(seen)),
            "first": seen.index[0].isoformat() if len(seen) else None,
            "last": seen.index[-1].isoformat() if len(seen) else None,
            "unit": asset.units.get(tag),
            "drawn": _drawn(data[tag], start, end),
        },
    }


def _memory() -> StateStore:
    from .state import MemoryStore

    return MemoryStore()
