"""Try an alarm on past data before it is turned on: when it would have gone off, and for how long (areed145/relay#198).

The alarm is run the way it will be live: the same reader, runner and event log, stepping through the past at the
scheduler's own pace, with stores in memory. So what this counts is what would have been sent, held delays, merged gaps and
all, and nothing is saved, published or paged. Runs in which nothing is past a limit or silent, with no alert open, are taken
as one, and so are those in which every reading is past it with one open: they can't differ, and a week is then a second or
two instead of half a minute. One alarm is tried at a time, since a try takes its turn with the live runs for the processor.
"""

from __future__ import annotations

import copy
import threading
from typing import Any

import numpy as np
import pandas as pd

from . import conditions
from .assets import Asset, AssetRegistry
from .events import EventLog
from .runner import DataSource, Runner, read_history
from .state import StateStore

SHORTEST, LONGEST = pd.Timedelta("1h"), pd.Timedelta("31D")
MOST_RUNS = 1000  # a long stretch at a quick pace is stepped through more slowly than live, when too much is going on in it
MOST_LIVE = 400  # runs that can't be skipped before a long stretch is taken to be such a one
MOST_TRENDS = 340  # a trend has no quiet runs to skip: a week every half hour
POINTS = 300  # buckets the readings are drawn from
WAIT = 20.0  # seconds to wait for a try that is running
_turn = threading.Lock()


class _Past:
    """What the historian held, read once."""

    def __init__(self, source: DataSource, data: pd.DataFrame) -> None:
        self.name, self.data = "past", data
        before = getattr(source, "last", None)
        if before is not None:  # only a source that can say what a tag last was, however long ago
            older: dict[tuple[str, ...], pd.DataFrame] = {}  # from before what was read: asked once, since it can't change

            def last(tags: list[str], until: pd.Timestamp, after: pd.Timestamp | None = None) -> pd.DataFrame:
                rows = data[data.index < until][tags].dropna(how="all").tail(1)
                if rows.empty:
                    if tuple(tags) not in older:
                        older[tuple(tags)] = before(tags, min(until, data.index.min()) if len(data) else until, after)
                    rows = older[tuple(tags)]
                return rows if after is None or rows is None or rows.empty else rows[rows.index >= after]

            self.last = last

    def read(self, tags: list[str], start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
        i, j = self.data.index.searchsorted(start), self.data.index.searchsorted(end, side="right")
        return self.data.iloc[i:j][tags]


class _Log(EventLog):
    """An event log that keeps each alert it would have sent: when, and how long the trouble it was about lasted. An alarm
    that goes off again soon after is one event with several alerts, and each has its own stretch here."""

    def __init__(self) -> None:
        super().__init__(_memory())
        self.now = pd.Timestamp(0, tz="UTC")
        self.times: list[dict[str, Any]] = []

    @property
    def open(self) -> bool:
        return bool(self.times) and self.times[-1]["end"] is None

    def record(self, asset: str, monitor: Any, events: pd.DataFrame | None, *args: Any, plan: bool = False, **kw: Any) -> Any:
        known = {r.id for r in self.all()}
        out = super().record(asset, monitor, events, *args, **kw)
        spans = [] if events is None or events.empty else events.sort_values("start")[["start", "end"]].values.tolist()
        for i, (transition, rec) in enumerate(out):
            if transition == "open":
                # the newest stretch is what opens it, unless it began and ended in this one run
                over = i + 1 < len(out) and out[i + 1][0] == "close" and out[i + 1][1] is rec and rec.id not in known
                start = utc(rec.start if over or not spans else spans[-1][0])
                if self.times:
                    start = max(start, utc(self.times[-1]["end"] or start))
                self.times.append({"at": self.now.isoformat(), "start": start.isoformat(), "end": None})
                known.add(rec.id)
            elif transition == "close" and self.times:
                again = any(t == "open" and r is rec for t, r in out[i + 1 :])
                self.times[-1]["end"] = utc(spans[-2][1] if again and len(spans) > 1 else rec.end).isoformat()
        return None if plan else out  # it is in memory and recorded already, so a monitor has nothing to owe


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


def _steady(values: pd.Series, limit: dict[str, Any], start: pd.Timestamp, runs: list[pd.Timestamp], step: pd.Timedelta
            ) -> np.ndarray:  # fmt: skip
    """The runs in which every reading is past the limit since the run before the last, and none is late."""
    low, high = limit.get("low"), limit.get("high")
    if limit.get("silent_after") or limit.get("holds") or len(values) < 2:
        return np.zeros(len(runs), bool)
    v, at = values.to_numpy(), values.index
    fine = np.ones(len(v), bool)  # what isn't a number is never past a limit
    fine &= v >= low if low is not None else fine
    fine &= v <= high if high is not None else fine
    fine |= ~np.isfinite(v)
    late = np.append(False, (at[1:] - at[:-1]) > min(step, 2 * (at[1:] - at[:-1]).median()))
    broken = np.append(0, np.cumsum(fine | late))
    now = pd.DatetimeIndex(runs)
    before = pd.DatetimeIndex([start, start]).append(now)[: len(now)]
    i, j = at.searchsorted(before), at.searchsorted(now, side="right")
    return np.asarray((j > i) & (broken[j] == broken[i]) & (at[np.maximum(j - 1, 0)] > now - step))


def _met(asset: Asset, data: pd.DataFrame, start: pd.Timestamp, runs: list[pd.Timestamp]) -> tuple[np.ndarray, np.ndarray]:
    """For joined conditions, what :func:`_busy` and :func:`_steady` say of a limit: the runs since the run before the last in
    which they were met at some time, and those in which they were met all along."""
    spans, _ = conditions.judge(asset.conditions or {}, {}, data, runs[-1])
    now = pd.DatetimeIndex(runs)
    before = pd.DatetimeIndex([start, start]).append(now)[: len(now)]
    some, whole = np.zeros(len(now), bool), np.zeros(len(now), bool)
    for s in spans:
        some |= (now >= s["start"]) & (before <= s["end"])
        whole |= (before >= s["start"]) & (now < s["end"])
    return some, whole


def utc(t: Any) -> pd.Timestamp:
    ts = pd.Timestamp(t)
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


def drawn(values: pd.Series, since: pd.Timestamp, until: pd.Timestamp, points: int = POINTS, last: bool = False
          ) -> list[list[Any]]:  # fmt: skip
    """The readings as ``[time, lowest, highest]`` per bucket, so a short spike still shows. ``last`` adds the bucket's last one,
    which is what a door that opened and shut in it was left at."""
    values = values[(values.index >= since) & (values.index <= until)].replace([np.inf, -np.inf], np.nan).dropna()
    if values.empty:
        return []
    got = values.groupby(values.index.floor((until - since) / points)).agg(["min", "max", *(["last"] if last else [])])
    return [[t.isoformat(), *map(float, row)] for t, *row in got.itertuples()]


def span_of(since: Any) -> pd.Timedelta:
    """A duration such as ``7D``, how far back to look; ``ValueError`` when it isn't one, or is too short or long."""
    try:
        span = pd.Timedelta(str(since))
        ok = SHORTEST <= span <= LONGEST and not str(since).strip().replace(".", "").isdigit()
    except ValueError:
        ok = False
    if not ok:
        raise ValueError(f"since must be a duration such as 7D, from an hour to {LONGEST.days} days, not {since!r}")
    return span


def times_off(asset: Asset, store: StateStore, source: DataSource, since: Any, until: Any = None, every: str = "15min"
              ) -> dict[str, Any]:  # fmt: skip
    """When an asset with one alarm would have gone off, had it been watched from ``since`` (a duration such as ``7D``) to
    ``until`` (now). ``store`` has its fitted monitors, and is changed. ``ConnectionError`` when the historian can't be
    read, ``LookupError`` when another alarm is still being tried."""
    span = span_of(since)
    if not _turn.acquire(timeout=WAIT):
        raise LookupError("another alarm is being tried on the past: try this one again in a minute")
    try:
        return _run(asset, store, source, span, until, pd.Timedelta(every))
    finally:
        _turn.release()


def _run(asset: Asset, store: StateStore, source: DataSource, span: pd.Timedelta, until: Any, every: pd.Timedelta
         ) -> dict[str, Any]:  # fmt: skip
    end = utc(until) if until is not None else pd.Timestamp.now(tz="UTC")
    start = end - span
    asset.watched_since = asset.created = start.timestamp()
    lookback = pd.Timedelta("7D") if asset.carried() else pd.Timedelta("1D")  # what a runner first reads
    limits = {**asset.setpoints, **(asset.source.get("forecast") or {})}
    tags = asset.carried() if asset.conditions else sorted({t for r, t in asset.tags.items() if r in limits})
    tag = tags[0]
    try:
        data = read_history(source, tags, since=str(span + lookback), until=end)
    except Exception as e:  # any source error
        raise ConnectionError(f"the historian can't be read: {type(e).__name__}: {e}"[:300]) from e
    data = data.reindex(columns=tags).astype(float)
    data.index = pd.DatetimeIndex(data.index, tz="UTC") if data.empty else data.index
    asset.tags = {r: t for r, t in asset.tags.items() if t in tags}
    fitted, past = {k: store.get(k) for k in store.keys()}, _Past(source, data)
    trend = bool(asset.source.get("forecast"))
    whole = data
    if asset.conditions:
        last, first = getattr(past, "last", None), data.index.min() if len(data) else end
        older = [x for t in tags if last is not None and (x := last([t], first)) is not None and not x.empty]
        whole = pd.concat([*older, data]).sort_index() if older else data
    [limit] = asset.setpoints.values() if not trend and not asset.conditions else [{}]

    def plan(step: pd.Timedelta) -> tuple[list[pd.Timestamp], np.ndarray, np.ndarray]:
        """The runs ``step`` apart, on the clock as live, with what :func:`_busy` and :func:`_steady` say of each."""
        runs = [t for t in pd.date_range(start.ceil(every), end, freq=step) if t > start]
        if not runs or runs[-1] < end:
            runs.append(end)
        if asset.conditions:
            return runs, *_met(asset, whole, start, runs)
        busy = np.ones(len(runs), bool) if trend else _busy(data[tag].dropna(), limit, start, runs)
        return runs, busy, ~busy if trend else _steady(data[tag].dropna(), limit, start, runs, step)

    def through(step: pd.Timedelta, most: int | None) -> _Log | None:
        """What a runner told, going through the runs ``step`` apart. None when more than ``most`` can't be skipped."""
        runs, busy, steady = plan(step)
        if most is not None and np.count_nonzero(busy & ~steady) > most:
            return None  # seen before it starts
        told, registry, kept = _Log(), AssetRegistry(_memory()), _memory()
        for k, v in fitted.items():
            if v is not None:
                kept.put(k, v)
        registry.put(copy.deepcopy(asset))
        r = Runner(registry, kept, past, events=told, workers=1, retries=0, run_log=_memory(), keep_runs=1)
        ran, n = start, 0
        for i, now in enumerate(runs):
            same = steady if told.open else ~busy
            if i > 0 and i + 1 < len(runs) and same[i] and same[i + 1] and runs[i + 1] - ran < pd.Timedelta("20h"):
                continue
            n += 1
            if most is not None and n > most:
                return None
            ran = told.now = now
            rep = r.run_once(now=now)
            if bad := rep.failed:
                row = next(x for x in rep.rows if x["asset"] in bad)
                why = row.get("read_error") or row.get("run_error") or row.get("held_error") or asset.id
                raise ConnectionError(f"it couldn't be tried: {why}")
        return told

    step, wide = every, every * int(np.ceil(max(1.0, span / every / (MOST_TRENDS if trend else MOST_RUNS))))
    told = through(step, None if wide == every else MOST_LIVE)
    if told is None:
        told = through(step := wide, None)
    assert told is not None

    def readings(tag: str) -> dict[str, Any]:
        seen = data[tag][data.index >= start].dropna()
        return {
            "count": int(len(seen)),
            "first": seen.index[0].isoformat() if len(seen) else None,
            "last": seen.index[-1].isoformat() if len(seen) else None,
            "unit": asset.units.get(tag),
            "drawn": drawn(data[tag], start, end),
        }

    joined: dict[str, Any] = {}
    if asset.conditions:
        joined["conditions"] = [{k: v for k, v in c.items() if k != "tag"} | {"readings": readings(str(c["tag"]))}
                                for c in conditions.leaves(asset.conditions)]  # fmt: skip
    return {
        "since": start.isoformat(),
        "until": end.isoformat(),
        "every_s": step.total_seconds(),
        "times": told.times,
        "readings": readings(tag),
        **joined,
    }


def _memory() -> StateStore:
    from .state import MemoryStore

    return MemoryStore()
