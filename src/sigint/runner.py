"""Scheduled runs of registered assets against a historian: PI Web API, ADX / Fabric Eventhouse or files.

:class:`Runner` reads each asset's tags from a :class:`DataSource` since that asset's own cursor (the newest
timestamp it has read), feeds them to the asset's monitors and moves the cursor on. Every run is logged.

* **Overlap.** Each read starts ``overlap`` before the cursor, so values a historian delivers late (PI
  interface buffering, slow ingestion into ADX) are still seen. Monitors score each timestamp once, so
  re-reading is safe.
* **Catch-up.** After an outage the gap is read in windows of at most ``max_window``, oldest first, back to
  ``max_lookback`` at most.
* **Retries.** A failed read is retried with backoff. If it still fails, the asset's cursor stays where it
  was and the next run tries again; other assets carry on.
* **Unexpected errors.** Any other error in one asset's run is logged and kept on its row as ``run_error``. Its cursor
  stays where it was, and the other assets carry on. An error outside any one asset, such as a locked state store,
  fails that run: :meth:`Runner.loop` logs it and tries again at its next slot.
* **Staleness.** An asset whose source has returned nothing for ``stale_after`` is reported as stale, so a dead
  interface is not mistaken for a quiet plant.
* **Run log.** Every run is saved (time, duration, assets run, failed, stale, events) beside the registry, so a
  missed or failing schedule can be seen and alerted on.

Use :meth:`Runner.run_once` from cron or a Kubernetes CronJob, or :meth:`Runner.loop` (``sigint serve
--source``) as a long-running process.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, urlparse

import pandas as pd

from . import conditions
from .assets import (
    Asset,
    AssetRegistry,
    check_conditions,
    check_held,
    check_silence,
    conditions_report,
    held_report,
    run_asset,
    runnable,
    settle_owed,
    upstream_first,
)
from .modes import Holding, Modes
from .people_first import Patience
from .state import MemoryStore, StateStore, make_store
from .utils import no_readings

log = logging.getLogger("sigint.runner")


class DataSource(Protocol):
    """Anything that returns a wide frame (UTC timestamps, one column per tag) for tags and a time range.

    One that also has ``last(tags, before, after=None)``, each tag's newest reading before a time, lets a limit that
    ``holds`` know what a tag said before the first read. :class:`~sigint.connectors.influx.InfluxSource` has it."""

    name: str

    def read(self, tags: list[str], start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame: ...


class NoHistorian(LookupError):
    """Where an asset is read from isn't known to this Sigint, so asking again wouldn't help."""


# The old name, kept for code written against it. "Source" alone is who published a message on Relay (see the Ops OS
# glossary); a historian, file or frame that Sigint reads tags from is a data source.
Source = DataSource


class FrameSource:
    """An in-memory frame (tests, notebooks)."""

    name = "frame"

    def __init__(self, data: pd.DataFrame):
        self.data = data.sort_index()

    def read(self, tags, start, end):
        d = _utc(self.data)
        d = d.loc[(d.index >= start) & (d.index <= end), [t for t in tags if t in d.columns]]
        return d


class FileSource:
    """A CSV/Parquet file, or a directory of them, re-read every run (for exports dropped on a share)."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.name = f"file:{self.path}"
        self._cache: tuple[Any, pd.DataFrame] | None = None
        self._lock = threading.Lock()

    def _load(self) -> pd.DataFrame:
        from .connectors.files import read_timeseries

        files = sorted(p for p in self.path.iterdir() if p.suffix in (".csv", ".parquet", ".pq")) \
            if self.path.is_dir() else [self.path]
        key = tuple((str(p), p.stat().st_mtime_ns, p.stat().st_size) for p in files)
        with self._lock:  # re-read only when a file is added or changes
            if self._cache is not None and self._cache[0] == key:
                return self._cache[1]
            frame = self._read(files, read_timeseries)
            self._cache = (key, frame)
            return frame

    @staticmethod
    def _read(files, read_timeseries) -> pd.DataFrame:
        frames = [read_timeseries(p) for p in files]
        if not frames:
            return no_readings()
        d = pd.concat(frames).sort_index()
        return d[~d.index.duplicated(keep="last")]

    def read(self, tags, start, end):
        return FrameSource(self._load()).read(tags, start, end)


class PISource:
    """PI Web API: raw recorded values, tags given as PI point or AF attribute paths."""

    def __init__(self, client: Any = None, base_url: str | None = None, af: str | None = None, **client_kw):
        if client is None:
            from .connectors.pi_webapi import PIWebAPIClient

            client = PIWebAPIClient(base_url, **client_kw)
        self.client, self.af = client, af
        self.name = f"pi:{getattr(client, 'base', base_url)}"

    def read(self, tags, start, end):
        return _utc(self.client.recorded_frame(list(tags), start=start, end=end))

    def hierarchy(self, root: str | None = None) -> pd.DataFrame:
        """The AF element tree under ``root`` (``\\\\server\\database[\\element...]``, default the URL's ``af``)."""
        return self.client.af_hierarchy(root or self.af)


class KustoTimeSeries:
    """ADX / Fabric Eventhouse: raw values, or server-side bins when ``interval`` is set."""

    def __init__(self, source: Any = None, cluster: str | None = None, database: str | None = None,
                 interval: str | None = None, **kw):
        if source is None:
            from .connectors.kusto import KustoSource

            source = KustoSource(cluster, database, **kw)
        self.source = source
        self.interval = interval
        self.name = f"adx:{getattr(source, 'cluster', cluster)}/{getattr(source, 'database', database)}"

    def read(self, tags, start, end):
        if self.interval:
            return _utc(self.source.binned(list(tags), start, end, interval=self.interval))
        return _utc(self.source.raw(list(tags), start, end))

    def hierarchy(self, root: str | None = None) -> pd.DataFrame:
        return self.source.hierarchy(root)


def source_from_url(url: str, token: str | None = None, shared_token: bool = True) -> DataSource:
    """Build a source from a URL. ``token`` is InfluxDB's; without it, and unless ``shared_token`` is off, that is
    ``SIGINT_INFLUX_TOKEN``.

    * ``pi+https://server/piwebapi?auth=kerberos`` (``auth`` = kerberos, ntlm or basic; ``verify=false``;
      user and password from ``SIGINT_PI_USER`` / ``SIGINT_PI_PASSWORD``; ``af=\\\\server\\database`` for the AF
      hierarchy to onboard from)
    * ``adx://cluster.region.kusto.windows.net/database?auth=managed_identity&interval=1m`` (also
      ``table``, ``time``, ``tag``, ``value`` columns of the time-series table)
    * ``influx+http://influxdb:8086?org=home&bucket=readings`` (the home historian; token from
      ``SIGINT_INFLUX_TOKEN``; tags are ``<site>/<ref>``, see :mod:`sigint.connectors.influx`)
    * ``file:///path/to/export.csv`` or a plain path to a file or directory
    """
    import os

    u = urlparse(url)
    q = {k: v[-1] for k, v in parse_qs(u.query).items()}
    if u.scheme.startswith("pi+"):
        base = f"{u.scheme[3:]}://{u.netloc}{u.path}"
        kw: dict[str, Any] = {"auth": q.get("auth"), "af": q.get("af")}
        if q.get("verify", "").lower() in ("0", "false", "no"):
            kw["verify"] = False
        if os.environ.get("SIGINT_PI_USER"):
            kw.update(username=os.environ["SIGINT_PI_USER"], password=os.environ.get("SIGINT_PI_PASSWORD"))
        return PISource(base_url=base, **kw)
    if u.scheme.startswith("influx+"):
        from .connectors.influx import InfluxSource

        if token is None and shared_token:
            token = os.environ.get("SIGINT_INFLUX_TOKEN")
        return InfluxSource(f"{u.scheme[7:]}://{u.netloc}{u.path}", org=q.get("org", "home"),
                            bucket=q.get("bucket", "readings"), token=token,
                            field=q.get("field", "value"))
    if token is not None:
        raise ValueError("only an influx+http:// address takes a token")
    if u.scheme in ("adx", "kusto"):
        from .connectors.kusto import KustoSchema

        schema_kw = {k: q[k2] for k, k2 in (("ts_table", "table"), ("ts_time", "time"), ("ts_tag", "tag"),
                                              ("ts_value", "value")) if k2 in q}
        return KustoTimeSeries(cluster=f"https://{u.netloc}", database=u.path.strip("/"),
                               interval=q.get("interval"), auth=q.get("auth", "az_cli"),
                               schema=KustoSchema(**schema_kw) if schema_kw else None)
    if u.scheme == "file":
        return FileSource(u.path)
    if u.scheme in ("", None) or len(u.scheme) == 1:  # a path (or a Windows drive letter)
        return FileSource(url)
    raise ValueError(f"unknown source {url!r}: use pi+https://..., adx://cluster/database, influx+http://... "
                     "or a file path")


@dataclass
class RunReport:
    """What one scheduled run did."""

    started: str
    seconds: float
    source: str
    rows: list[dict[str, Any]] = field(default_factory=list)
    every: str | None = None
    historian: str | None = None  # its name in the node's file, or None for ``--source``

    @property
    def failed(self) -> list[str]:
        return [r["asset"] for r in self.rows if r.get("read_error") or r.get("run_error") or r.get("errors")]

    @property
    def stale(self) -> list[str]:
        return [r["asset"] for r in self.rows if r.get("stale")]

    @property
    def busy(self) -> list[str]:
        """Assets skipped because another process sharing the store was running them (not a failure)."""
        return [r["asset"] for r in self.rows if r.get("busy")]

    def unread(self) -> str | None:
        """What kept every asset from being read, by the names of the errors, or None when one could be. Names only,
        because a health check shows this to anyone, and a message may hold an address or a password."""
        rows = [r for r in self.rows if not r.get("busy") and r.get("status") != "removed"]
        why = [None if r.get("rows_read") else r.get("read_error") or r.get("run_error") for r in rows]  # some is not none
        return ", ".join(sorted({str(w).split(":", 1)[0] for w in why})) if rows and all(why) else None

    def summary(self) -> dict[str, Any]:
        return {"started": self.started, "seconds": round(self.seconds, 2), "source": self.source, "every": self.every,
                "assets": len(self.rows), "ran": sum(r.get("ran", 0) > 0 for r in self.rows),
                "events": sum(r.get("events", 0) for r in self.rows), "failed": self.failed, "stale": self.stale,
                "busy": self.busy, **({"historian": self.historian} if self.historian else {})}

    def to_dict(self) -> dict[str, Any]:
        return {**self.summary(), "rows": self.rows}


class Runner:
    """Run every active asset in a registry against a historian source, on demand or on a schedule.

    Parameters
    ----------
    overlap:       re-read this much before each asset's cursor (late-arriving data).
    first_lookback: how far back the first read of a newly registered asset goes.
    max_window:    largest time range read in one request; longer gaps are read in pieces.
    max_lookback:  never read further back than this (an asset dark for a month skips the gap).
    stale_after:   report an asset as stale when its source has returned nothing for this long.
    retries, backoff: read retries per window, with ``backoff * 2**attempt`` seconds between them.
    workers:       assets read and run in parallel (threads: the work is mostly waiting on the source).
    include_review: also run assets waiting for review.
    keep_runs:     run-log entries kept.
    events:        an :class:`~sigint.events.EventLog` to keep every event in (``from_url`` uses the state store's).
    every:         the cadence, recorded in the run log so the Runs tab can tell when a run is overdue.
    lease_ttl:     seconds an asset stays claimed while it runs. Each asset is claimed on the monitor store
                   before it is read, so two runners sharing a store (the console's scheduler and
                   ``sigint serve``, or two hosts on one Redis) never run the same asset at once and overwrite
                   each other's monitor state. An asset claimed elsewhere is skipped with ``busy`` set on its
                   row, which is not a failure. A crashed runner's claim lapses after ``lease_ttl``.
    lane, mine:    run only the assets that ``mine`` says are this runner's, those read from the historian called ``lane``
                   (:mod:`sigint.historians`). None: the default historian's, or without ``mine`` every asset.
    auto_shadow:   when a monitor's drift report says ``drift``, refit a candidate on the last
                   ``shadow_history`` of data and run it in shadow beside the live model (see
                   :meth:`~sigint.state.Monitor.start_shadow`). Nothing is promoted automatically: the row's
                   ``shadow`` entry and the monitor's shadow report say when a candidate looks better.
    """

    def __init__(self, registry: AssetRegistry, monitor_store: StateStore, source: DataSource, overlap: str = "1h",
                 first_lookback: str = "1D", max_window: str = "1D", max_lookback: str = "7D",
                 stale_after: str = "6h", retries: int = 2, backoff: float = 2.0, workers: int = 4,
                 include_review: bool = False, keep_runs: int = 500, run_log: StateStore | None = None,
                 sleep: Any = time.sleep, events: Any = None, every: str | None = None, lease_ttl: float = 900.0,
                 auto_shadow: bool = False, shadow_history: str = "7D", lane: str | None = None,
                 mine: Callable[[Asset], bool] | None = None):
        self.registry, self.store, self.source = registry, monitor_store, source
        self.overlap, self.first_lookback = pd.Timedelta(overlap), pd.Timedelta(first_lookback)
        self.max_window, self.max_lookback = pd.Timedelta(max_window), pd.Timedelta(max_lookback)
        self.stale_after = pd.Timedelta(stale_after)
        self.retries, self.backoff, self.workers = retries, backoff, max(1, int(workers))
        self.include_review, self.keep_runs = include_review, keep_runs
        self.runs = run_log if run_log is not None else MemoryStore()
        self._sleep = sleep
        self.events, self.every = events, every
        self.lease_ttl = float(lease_ttl)
        self.auto_shadow, self.shadow_history = auto_shadow, pd.Timedelta(shadow_history)
        self.lane, self.mine = lane, mine or (lambda a: True)
        self.modes: Modes | None = None
        self.failures = 0  # runs in a row that failed as a whole in ``loop``, and the last one's error
        self.error: str | None = None
        self.unread = 0  # runs in a row in ``loop`` in which no asset could be read, and what kept them from it
        self.unread_error: str | None = None

    @classmethod
    def from_url(cls, state_url: str | None, source: str | DataSource, sinks: list | None = None, **kw) -> Runner:
        from .events import EventLog

        src = source_from_url(source) if isinstance(source, str) else source
        kw.setdefault("events", EventLog.from_url(state_url, sinks=sinks))
        r = cls(AssetRegistry.from_url(state_url), make_store(state_url), src,
                run_log=make_store(state_url, namespace="runs"), **kw)
        if r.events is not None and r.events.hold is None:
            r.modes = Modes.from_url(state_url)
            r.events.hold = Holding(r.modes, r.registry, r.events.record_of, r.stale_after)
        return r

    def beside(self, lane: str, mine: Callable[[Asset], bool]) -> Runner:
        """Another runner like this one, with the same events, for the assets of the historian called ``lane``."""
        r = Runner(self.registry, self.store, self.source, run_log=self.runs, sleep=self._sleep, events=self.events,
                   every=self.every, retries=self.retries, backoff=self.backoff, workers=self.workers,
                   include_review=self.include_review, keep_runs=self.keep_runs, lease_ttl=self.lease_ttl,
                   auto_shadow=self.auto_shadow, lane=lane, mine=mine)  # fmt: skip
        for k in ("overlap", "first_lookback", "max_window", "max_lookback", "stale_after", "shadow_history", "modes"):
            setattr(r, k, getattr(self, k))
        return r

    @property
    def reads(self) -> str:
        """The name of the historian it reads."""
        source = getattr(self.source, "named", {}).get(self.lane, self.source)
        return str(getattr(source, "name", type(source).__name__))

    def _mine(self, asset_id: str) -> bool:
        """Whether an asset is this runner's; one that is gone is the default's."""
        a = self.registry.get(asset_id)
        return self.lane is None if a is None else self.mine(a)

    def release(self, read: bool = False) -> None:
        """Tell of the alerts that were held back by a mode and aren't any more: after a run, and with ``read`` when a mode
        changes. That reads the asset first, so nobody hears of what ended since the last run. An asset that is running
        elsewhere waits for the next run, and a paused one until it is watched again."""
        if self.events is None:
            return
        try:
            waiting = sorted({r.asset for r in self.events.releasable()})
        except Exception as e:  # never fail a run for it: the next one tries again
            log.warning("could not tell what was held back: %s", e)
            return
        for asset_id in filter(self._mine, waiting):
            try:
                self._release(asset_id, read)
            except Exception as e:  # nor keep the others waiting
                log.warning("could not tell of what was held back on %s: %s", asset_id, e)

    def _release(self, asset_id: str, read: bool) -> None:
        assert self.events is not None
        with self.store.lease(f"asset/{asset_id}", ttl=self.lease_ttl) as ok:
            a = self.registry.get(asset_id)
            if not ok or a is None or a.status == "paused":
                return
            if read and runnable(a, self.include_review):
                self._run_asset(asset_id, self.modes.now() if self.modes is not None else pd.Timestamp.now(tz="UTC"))
                a = self.registry.get(asset_id) or a
            if settle_owed(a, self.store, self.events):  # it may owe the end of one
                return
            for r in self.events.release(asset_id, a.watching()):
                log.info("%s on %s isn't held back by its site's mode any more", r.monitor, r.asset)

    # ------------------------------------------------------------------ one asset
    def _windows(self, a: Asset, now: pd.Timestamp) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
        floor = now - self.max_lookback
        # a tag that reports only changes may have last done so days ago, and that is what it still is
        first = self.max_lookback if a.carried() else self.first_lookback
        start = (pd.Timestamp(a.cursor) - self.overlap) if a.cursor else now - first
        start = max(_aware(start), floor)
        out = []
        while start < now:
            end = min(start + self.max_window, now)
            out.append((start, end))
            start = end
        return out

    def _source(self, a: Asset) -> DataSource:
        serving = getattr(self.source, "serving", None)
        return serving(a) if serving is not None else self.source

    def _read(self, a: Asset, tags: list[str], start, end) -> pd.DataFrame:
        source = self._source(a)
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                return source.read(tags, start, end)
            except NoHistorian:
                raise
            except Exception as e:  # any source error: retry, then give up on this asset for this run
                last = e
                if attempt < self.retries:
                    self._sleep(self.backoff * 2 ** attempt)
        raise last  # type: ignore[misc]

    def run_asset(self, asset_id: str, now: pd.Timestamp) -> dict[str, Any]:
        """Read and run one asset. Never raises: an error nothing else caught is the row's ``run_error``. Unless the asset
        had been saved by then, its cursor hasn't moved and the next run reads the same data again."""
        try:
            return self._claim_and_run(asset_id, now)
        except Exception as e:  # one asset's error must not stop the others being watched
            log.exception("the run of %s failed; will retry next run", asset_id)
            return {"asset": asset_id, "status": "error", "ran": 0, "events": 0, "alerts": 0, "errors": 1, "rows_read": 0,
                    "run_error": f"{type(e).__name__}: {e}"[:300], "note": "run failed; will retry next run"}

    def _claim_and_run(self, asset_id: str, now: pd.Timestamp) -> dict[str, Any]:
        with self.store.lease(f"asset/{asset_id}", ttl=self.lease_ttl) as ok:
            if not ok:
                holder = self.store.holder(f"asset/{asset_id}")
                return {"asset": asset_id, "status": "busy", "busy": True, "ran": 0, "events": 0, "alerts": 0,
                        "errors": 0, "rows_read": 0, "note": f"running elsewhere ({holder})" if holder
                        else "running elsewhere"}
            return self._run_asset(asset_id, now)

    def _run_asset(self, asset_id: str, now: pd.Timestamp) -> dict[str, Any]:
        a = self.registry.get(asset_id)
        if a is None:
            return {"asset": asset_id, "status": "removed", "ran": 0, "events": 0, "alerts": 0, "errors": 0,
                    "note": "removed during the run"}
        tags = list(a.tags.values())
        row: dict[str, Any] = {"asset": a.id, "status": a.status, "ran": 0, "events": 0, "alerts": 0, "errors": 0, "rows_read": 0,
               "note": ""}
        watched = pd.Timestamp(a.watched_since, unit="s", tz="UTC") if a.watched_since else None
        cursor, windows, held = a.cursor, self._windows(a, now), a.carried()
        heard: list[pd.DataFrame] = []  # what the tags that hold said, judged once when all of it is read
        for start, end in windows:
            try:
                data = self._read(a, tags, start, end)
            except Exception as e:
                row["read_error"] = f"{type(e).__name__}: {e}"[:300]
                row["note"] = "read failed; will retry next run"
                break
            if data is None or data.empty or not data.notna().any().any():
                continue
            data = _utc(data).dropna(how="all")
            r = run_asset(a, data, self.store, events=self.events, over_before=watched, judge_held=False,
                          more=end < windows[-1][1])
            if said := [t for t in held if t in data.columns]:
                heard.append(data[said])
            row["ran"] = max(row["ran"], r["ran"])  # monitors run, not monitor-windows
            for k in ("events", "alerts", "errors"):
                row[k] += r[k]
            row["rows_read"] += len(data)
            newest = data.index.max()
            a.cursor = str(max(newest, _aware(a.cursor)) if a.cursor else newest)
            a.last_data = a.cursor
        if self.events is not None and not row["rows_read"]:
            if owed := settle_owed(a, self.store, self.events):
                row["errors"] += len(owed)
                row["owed_error"] = "; ".join(f"{k}: {v}" for k, v in owed.items())[:300]
        if held and windows and not self._judge_held(a, now, row, cursor, held, windows, heard, watched):
            a.cursor = cursor  # so the next run reads it all again: monitors skip the rows they have seen
        if self.events is not None and not row.get("read_error"):  # a source that can't be read says nothing of its sensors
            try:
                silent = check_silence(a, now, self.events)
                if silent:
                    row["silent"] = silent
            except Exception as e:  # never fail the asset's other monitors for it
                row["silence_error"] = f"{type(e).__name__}: {e}"[:300]
        if self.auto_shadow and row["rows_read"] and not row.get("read_error"):
            try:
                started = self._start_shadows(a, now)
                if started:
                    row["shadow_started"] = started
            except Exception as e:  # shadows are advisory: never fail the asset for them
                row["shadow_error"] = f"{type(e).__name__}: {e}"[:300]
        if not row["rows_read"] and not row.get("read_error") and not row["errors"]:
            row["note"] = "no new data"
        last = _aware(a.last_data) if a.last_data else None
        row["stale"] = bool((last is None and a.cursor is None and a.created < (now - self.stale_after).timestamp())
                            or (last is not None and now - last > self.stale_after))
        row["stale"] = row["stale"] and not a.quiet_is_normal
        row["cursor"] = a.cursor
        latest = self.registry.get(a.id)  # keep a status change made while this asset was running
        if latest is not None:
            a.status, a.dropped, a.retired, a.held = latest.status, latest.dropped, latest.retired, latest.held
            set_to = {m.monitor_id: m.threshold for m in latest.monitors}
            for m in a.monitors:  # nor does a run change these
                m.threshold = set_to.get(m.monitor_id, m.threshold)
            self.registry.put(a)
        return row

    def _judge_held(self, a: Asset, now: pd.Timestamp, row: dict[str, Any], cursor: str | None, held: list[str],
                    windows: list[Any], heard: list[pd.DataFrame], watched: pd.Timestamp | None) -> bool:
        """Judge the limits that ``hold`` on everything this run read. Returns False when some of it has to be read
        again. A tag may last have said something before the first window (a door opened weeks ago), so the source is
        asked for that when nothing is known of the tag, when a gap was too long to read whole, and when another tag of
        the asset may have moved the cursor past a reading that came late."""
        failed: dict[str, str] = {}
        first = windows[0][0]
        last = None if row.get("read_error") else getattr(self._source(a), "last", None)
        skipped = cursor is not None and _aware(cursor) < first
        if last is not None and not row.get("read_error"):
            for t in held:
                known = a.last_heard(t)
                if known and not skipped and len(a.tags) == 1:
                    continue  # the cursor is this tag's own, so everything after it was read
                if known and known >= first:
                    continue  # whatever is newer is in what was just read
                try:
                    before = _utc(last([t], first, known))
                    before = before.dropna(how="all").tail(1)  # a tag can have several series, each with its last
                except Exception as e:
                    failed["last reading"] = f"{type(e).__name__}: {e}"[:300]
                    continue
                if not before.empty:
                    heard = [before, *heard]
                    a.seen.setdefault(t, str(before.index.max()))
                    if a.cursor is None:
                        a.cursor = a.last_data = str(before.index.max())
        data = pd.concat(heard).sort_index() if heard else None
        if row.get("read_error"):  # what came before the failure counts, but nothing is known of the time since
            if data is None:
                return not skipped
            now = data.index.max()
        found, bad = check_held(a, now, self.events, data, watched)
        failed |= bad
        n, why = check_conditions(a, now, self.events, data, watched)
        failed |= {conditions.NAME: why} if why else {}
        if data is not None:
            row["ran"] = row["ran"] + len(found) + int(a.conditions is not None and not why)
            row["events"] += sum(found.values()) + n
        if failed:
            row["errors"] += len(failed)
            row["held_error"] = "; ".join(f"{k}: {v}" for k, v in failed.items())[:300]
        if a.last_run is not None and (data is not None or failed):
            a.last_run["monitors"] = (a.last_run.get("monitors") or {}) | held_report(found, bad) | (
                conditions_report(n, why) if a.conditions else {})
            a.last_run["errors"] = row["errors"]
        return not failed and not (skipped and row.get("read_error"))

    def _start_shadows(self, a: Asset, now: pd.Timestamp) -> list[str]:
        """Start a refitted shadow for each of the asset's monitors whose drift report says ``drift``."""
        from .assets import align_tz
        from .state import Monitor
        from .templates import AssetMonitor

        todo = []
        for m in a.monitors:
            if m.status != "fitted" or self.store.get(m.monitor_id) is None:
                continue
            mon = Monitor(m.monitor_id, store=self.store)
            if mon.state.get("shadow") is None and mon.drift_report().get("status") == "drift":
                todo.append((m, mon))
        if not todo:
            return []
        hist = self._read(a, list(a.tags.values()), now - self.shadow_history, now)
        if hist is None or hist.empty:
            return []
        raw = align_tz(_utc(hist).dropna(how="all"), a.tz)
        frame = None
        if a.template and any(m.source != "discovered" for m, _ in todo):
            frame = AssetMonitor(a.id, a.template, a.tag_map, setpoints=a.setpoints, params=a.params,
                                 store=self.store).frame(raw)
        out = []
        for m, mon in todo:
            X = raw if (frame is None or m.source == "discovered") else frame
            mon.start_shadow(X, note=f"auto: drift on {now.isoformat(timespec='minutes')}")
            out.append(m.name)
        return out

    # ------------------------------------------------------------------ runs
    def run_once(self, now: Any = None, ids: list[str] | None = None) -> RunReport:
        """Read and run every runnable asset once, causes before consequences (:func:`~sigint.assets.upstream_first`).
        Never raises for a single asset's failure."""
        t0 = time.perf_counter()
        now = _aware(now) if now is not None else pd.Timestamp.now(tz="UTC")
        self.close_unwatched(ids)
        todo = [[a.id for a in level] for level in upstream_first(
            [a for a in self.registry.all()
             if (ids is None or a.id in ids) and runnable(a, self.include_review) and self.mine(a)])]
        rows: list[dict[str, Any]] = []
        n, patience = sum(map(len, todo)), Patience()

        def one(i: str) -> dict[str, Any]:
            patience.stand_aside()
            return self.run_asset(i, now)

        if self.workers > 1 and n > 1:
            with ThreadPoolExecutor(min(self.workers, n)) as ex:
                for level in todo:  # each level waits for the one upstream of it
                    rows += ex.map(one, level)
        else:
            rows = [one(i) for level in todo for i in level]
        if self.events is not None and ids is None:  # an asset waiting in review isn't read, but its limits can be silent
            for a in self.registry.all():
                if a.status == "review" and not runnable(a, self.include_review) and self.mine(a):
                    try:
                        check_silence(a, now, self.events)
                    except Exception as e:
                        log.warning("silence check failed for %s: %s", a.id, e)
        self.release()
        rep = RunReport(started=now.isoformat(timespec="seconds"), seconds=time.perf_counter() - t0,
                        source=self.reads, rows=rows,
                        every=self.every, historian=self.lane)
        self._log(rep)
        return rep

    def close_unwatched(self, ids: list[str] | None = None) -> None:
        """Close the open events of monitors that are gone: removed from their asset, or with it, or on an asset that
        left Lattice or the config. One that a person paused keeps its events. Done here, not where a monitor is
        removed, because the runner has the sinks, and whatever removed it (a sync, the API, the console, another
        process) may not."""
        if self.events is None:
            return
        try:
            for asset_id in sorted({r.asset for r in self.events.open_now() if (ids is None or r.asset in ids)}):
                if not self._mine(asset_id):
                    continue
                with self.store.lease(f"asset/{asset_id}", ttl=self.lease_ttl) as ok:
                    if not ok:  # it is running elsewhere, maybe with the monitor still there: next run
                        continue
                    a = self.registry.get(asset_id)
                    watching, gone = (a.watching(), a.was_retired) if a is not None else (set(), lambda monitor: False)
                    for r in self.events.close_unwatched(asset_id, watching, gone):
                        why = f"lost what {r.monitor} watched" if gone(r.monitor) else f"no longer has the monitor {r.monitor}"
                        log.info("closed %s: %s %s", r.id, r.asset, why)
        except Exception as e:  # never fail the run for it
            log.warning("could not close the events of removed monitors: %s", e)

    def _log(self, rep: RunReport) -> None:
        key = f"{rep.started}|{time.time_ns()}" + (f"|{self.lane}" if self.lane else "")
        self.runs.put(key, json.dumps(rep.to_dict(), default=str).encode())
        keys = sorted(k for k in self.runs.keys() if k.split("|")[2:] == ([self.lane] if self.lane else []))
        for k in keys[: max(0, len(keys) - self.keep_runs)]:
            self.runs.delete(k)

    def history(self, n: int = 20) -> list[dict[str, Any]]:
        """The last ``n`` runs, newest first."""
        keys = sorted(self.runs.keys())[-n:][::-1]
        return [json.loads(raw) for k in keys if (raw := self.runs.get(k)) is not None]

    def loop(self, every: str = "15min", max_runs: int | None = None, stop: threading.Event | None = None,
             on_run: Any = None, clock: Any = None, wait: Any = None) -> int:
        """Run on a fixed cadence aligned to the clock (every 15 minutes = :00, :15, :30, :45).

        Stops after ``max_runs`` or when ``stop`` is set. A run that overruns its slot is followed straight
        away by the next one, not by a burst of missed ones. A run that fails as a whole (or whose ``on_run`` does) is
        logged and counted in ``failures``, and the next slot tries again. A run that could read no asset is counted in
        ``unread``. Returns the number of runs made.
        """
        step = pd.Timedelta(every)
        self.every = every
        stop = stop or threading.Event()
        clock = clock or (lambda: pd.Timestamp.now(tz="UTC"))
        wait = wait or stop.wait
        n = 0
        while not stop.is_set() and (max_runs is None or n < max_runs):
            n += 1
            try:
                rep = self.run_once(now=clock())
                if (why := rep.unread()) is not None:
                    self.unread, self.unread_error = self.unread + 1, why
                elif len(rep.busy) < len(rep.rows) or not rep.rows:  # all claimed elsewhere says nothing either way
                    self.unread, self.unread_error = 0, None
                if on_run is not None:
                    on_run(rep)
                self.failures, self.error = 0, None
            except Exception as e:  # the store may be back by the next slot: never stop watching for it
                self.failures, self.error = self.failures + 1, f"{type(e).__name__}: {e}"[:300]
                log.exception("the run failed as a whole; will retry at the next slot")
            if max_runs is not None and n >= max_runs:
                break
            now = clock()
            nxt = now.floor(step) + step
            wait(max(0.0, (nxt - now).total_seconds()))
        return n


def read_history(source: DataSource, tags: list[str], since: str = "30D", until: Any = None,
                 window: str = "1D") -> pd.DataFrame:
    """Read ``since`` of history for ``tags`` in windows of ``window`` (for onboarding from a historian)."""
    end = _aware(until) if until is not None else pd.Timestamp.now(tz="UTC")
    start = end - pd.Timedelta(since)
    parts = []
    while start < end:
        stop = min(start + pd.Timedelta(window), end)
        d = source.read(list(tags), start, stop)
        if d is not None and not d.empty:
            parts.append(_utc(d))
        start = stop
    if not parts:
        return no_readings(tags)
    d = pd.concat(parts).sort_index()
    return d[~d.index.duplicated(keep="last")]


def onboarding_history(source: str, hierarchy: str | pd.DataFrame | None = None, since: str = "30D",
                       root: str | None = None) -> tuple[pd.DataFrame, pd.DataFrame | None, dict[str, Any]]:
    """History to onboard from: ``(data, hierarchy, source_ref)``.

    The tags come from ``hierarchy`` (an AF-style CSV path or frame), else the source's own AF (PI Web API, ADX)
    under ``root``. A hierarchy given as an AF path (``\\\\server\\database[\\element...]``) is taken as ``root``.
    A file or folder source without either gives every column it has, and assets are found from the tag names."""
    if isinstance(hierarchy, str) and hierarchy.startswith("\\\\"):
        hierarchy, root = None, hierarchy
    hier = pd.read_csv(hierarchy) if isinstance(hierarchy, (str, Path)) and str(hierarchy) else hierarchy
    src = source_from_url(source)
    if hier is None and hasattr(src, "hierarchy"):
        hier = src.hierarchy(root)
    if hier is not None:
        df = read_history(src, list(hier["tag"].astype(str).unique()), since=since)
    elif isinstance(src, FileSource):
        d = _utc(src._load())
        df = d.loc[d.index >= (d.index.max() - pd.Timedelta(since))] if len(d) else d
    else:
        raise ValueError("this source has no AF table: give an AF hierarchy CSV with the tags to onboard")
    return df, hier, {"kind": "historian", "ref": src.name}


def last_runs(state_url: str | None, n: int = 20) -> list[dict[str, Any]]:
    store = make_store(state_url, namespace="runs")
    keys = sorted(store.keys())[-n:][::-1]
    return [json.loads(raw) for k in keys if (raw := store.get(k)) is not None]


# ---------------------------------------------------------------------------- helpers
def _aware(t: Any) -> pd.Timestamp:
    ts = pd.Timestamp(t)
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


def _utc(df: pd.DataFrame) -> pd.DataFrame:
    if df is None:
        return no_readings()
    if not isinstance(df.index, pd.DatetimeIndex):
        return df if len(df) else no_readings(df.columns)
    idx = df.index.tz_localize("UTC") if df.index.tz is None else df.index.tz_convert("UTC")
    return df.set_axis(idx).sort_index()
