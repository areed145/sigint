"""The event log: every event Sigint's scheduled monitors found, kept between runs.

A monitor's state keeps only what it needs to score the next batch, so without this the events of a run are counted
and forgotten. :class:`EventLog` keeps them at the same store URL as the assets (table ``events``), one record per
event and monitor:

* an event that is still flagged at the end of a run stays **open**, and the next run extends it instead of starting
  a new one (so a fault that spans two runs is one event). If its monitor is removed meanwhile, the next run closes it
  with the reason ``monitor_removed``, or ``retired`` when the thing itself is gone from Lattice
  (:meth:`EventLog.close_unwatched`);
* each record carries its peak score, threshold, severity, the asset's tags and the monitor that found it;
* people can **label** an event ``true`` (a real problem), ``false`` (a false alarm) or ``known`` (expected, e.g.
  planned work). The label is also written to the monitor's own feedback, where
  :meth:`~sigint.state.Monitor.tune_threshold` and the console's Tune tab use it.

An event that opens while an alert is active on something upstream of its asset (``Asset.upstream``, read from Lattice)
is marked as its consequence: ``consequence_of`` names the first alert of the chain and ``root_entity`` what that one is
about. It is marked, never dropped: whoever reads the alert decides what to do with it. A limit and the
asset's own forecast of it (``limits:<role>`` and ``forecast:<role>``) are one problem, so whichever alerts second is
marked the same way.

One alarm can be seen in two ways, such as by a limit here and by the site's control system, whose alarm is a tag. Its alarm
record lists both, and whichever alerts second carries ``same_as``, the first one's id (:func:`twin_of`).

What Sigint does not keep here, by design: who was told, who acknowledged, tickets. Those belong downstream (see
*The boundary*); the sinks hand each opened, escalated and closed event over to them.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from .alerts import Alert, log, normalize_severity, severity_of, severity_rank
from .state import StateStore, make_store

LABELS = ("true", "false", "known", "consequential")
_SAME = pd.Timedelta("5min")  # what an open event does this soon after the last run went on in between
_SPANS = 200  # times an event was held back that are kept, to judge again
REMOVED = "monitor_removed"  # the close_reason of an event whose monitor was taken away while it was open
RETIRED = "retired"  # and of one whose thing Lattice no longer has
# What a monitor's own feedback (threshold tuning) makes of each label: a consequential alarm was real, but caused by
# another one, so it is not a false alarm.
_MONITOR_LABEL = {"true": "true", "false": "false", "known": "known", "consequential": "true"}


_LOCKS: dict[str, threading.Lock] = {}  # by state store: whoever labels an event and whoever runs have a log each


@dataclass
class EventRecord:
    id: str
    asset: str
    monitor: str
    monitor_id: str
    start: str
    end: str
    peak_score: float
    peak_time: str | None = None
    threshold: float | None = None
    severity: str = "warning"
    detector: str | None = None
    kind: str | None = None
    tags: list[str] = field(default_factory=list)
    points: int = 0
    open: bool = False
    first_seen: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)
    label: str | None = None
    label_note: str = ""
    labelled_at: float | None = None
    entity: str | None = None  # the asset's Lattice id, when it has one
    name: str | None = None  # the asset's display name
    consequence_of: str | None = None  # the event at the root of the chain this one is a knock-on of
    root_entity: str | None = None  # the Lattice id that event is about
    same_as: str | None = None  # the event that is this same alarm, seen another way
    sent: bool = True  # False: a provisional monitor's event or a trial's, kept but not sent to the sinks
    catching_up: bool = False  # on where a read of the past was cut, before anyone watched: told only if it lasted
    stale_since: str | None = None  # while open: its site has been quiet since then, so nobody knows if it still holds

    time_to_threshold_s: float | None = None  # a forecast's, as of the last run that extended it
    reading: dict[str, Any] | None = None  # a limit's: the newest reading past it, as of the last run that extended it
    # the mode that held it back and since when; the modes its alarm is for (``only``), and when it went on (``spans``), each
    # with those modes, to judge it again by; when it opened ``again``, if it had closed; ``until`` once it was told
    suppressed: dict[str, Any] | None = None
    conditions: list[dict[str, Any]] | None = None  # of joined conditions, each as it was when the whole was last seen true
    close_reason: str | None = None  # why it closed, when that isn't because the readings cleared: REMOVED or RETIRED

    @property
    def state(self) -> str:
        """``open``, ``stale`` (open, but its site has gone quiet, so nobody knows) or ``closed``."""
        return ("stale" if self.stale_since else "open") if self.open else "closed"

    @property
    def held(self) -> bool:
        """What it is now, nobody was told: its alarm doesn't apply in the site's operating mode (:mod:`sigint.modes`)."""
        return self.suppressed is not None and "until" not in self.suppressed

    def told(self, now: str) -> None:
        """It isn't held back any more. Whoever would have been told of it is, unless its monitor tells nobody."""
        assert self.suppressed is not None
        self.sent = self.sent or not self.suppressed.pop("silent", False)
        self.suppressed.pop("spans", None)
        self.suppressed.pop("again", None)
        self.suppressed["until"] = now

    @property
    def duration(self) -> pd.Timedelta:
        try:
            return pd.Timestamp(self.end) - pd.Timestamp(self.start)
        except (TypeError, ValueError):
            return pd.Timedelta(0)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> EventRecord:
        from dataclasses import fields

        known = {f.name for f in fields(cls)}
        rec = cls(**{k: v for k, v in d.items() if k in known})
        rec.severity = normalize_severity(rec.severity)  # records kept before the scale changed say low, medium, high
        return rec

    def to_alert(self, transition: str) -> Alert:
        what = f"{self.asset} / {self.monitor}"
        msg = (f"{'cleared' if transition == 'close' else 'anomaly'} on {what}: peak score {self.peak_score:.2f}"
               + (f" (threshold {self.threshold:.2f})" if self.threshold is not None else ""))
        if self.time_to_threshold_s is not None and transition != "close":
            left = self.time_to_threshold_s / 3600
            msg = f"forecast on {what}: " + (f"crosses its threshold in {left:.1f} h" if left else "threshold crossed")
        if transition == "close" and self.close_reason == REMOVED:
            msg = f"no longer watched: {what} was removed while its alert was open"
        if transition == "close" and self.close_reason == RETIRED:
            msg = f"no longer watched: {self.name or self.asset}, or its sensor, was retired with its {self.monitor} open"
        return Alert(id=self.id, asset=self.asset, detection=_family(self.monitor), transition=transition, severity=self.severity,
                     start=self.start, end=None if self.open else self.end, peak_score=float(self.peak_score),
                     threshold=self.threshold, message=msg,
                     details={"asset": self.asset, "monitor": self.monitor, "tags": self.tags, "label": self.label,
                              "entities": [self.entity] if self.entity else [], "name": self.name or self.asset,
                              "peak_time": self.peak_time, "consequence_of": self.consequence_of,
                              "root_entity": self.root_entity, "same_as": self.same_as,
                              "time_to_threshold_s": self.time_to_threshold_s,
                              "reading": self.reading, "conditions": self.conditions,
                              "close_reason": self.close_reason})


def _family(monitor: str) -> str:
    return "forecast" if monitor.startswith("forecast:") else "anomaly"


def _key(asset: str, monitor: str, start: Any) -> str:
    return hashlib.sha1(f"{asset}|{monitor}|{start}".encode()).hexdigest()[:10]


def _continued(reading: dict[str, Any] | None, before: dict[str, Any] | None, start: pd.Timestamp) -> dict[str, Any] | None:
    """A limit's reading, with since when it has been past the limit. When all of this run's readings are, that is since
    ``before`` (the last run's, if it ended past the same side), or since the event began."""
    if reading is None:
        return None
    out = {k: v for k, v in reading.items() if k != "whole"}
    if reading.get("whole"):
        if before and before.get("since"):  # past the other side, it has crossed over between the runs
            out["since"] = before["since"] if before["side"] == out["side"] else out["since"]
        else:
            out["since"] = min(pd.Timestamp(out["since"]), start).isoformat()
    return out


def _now() -> str:
    return pd.Timestamp.now(tz="UTC").isoformat(timespec="seconds")


def _ts(v: Any) -> pd.Timestamp | None:
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return None
    t = pd.Timestamp(v)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def root_of(rec: EventRecord, events: list[EventRecord], upstream: list[str],
            raised: Callable[[EventRecord], bool] = lambda e: True, paired: str | None = None) -> tuple[str, str | None] | None:
    """The ``(event id, entity)`` at the root of the chain ``rec`` is a knock-on of, or None when nothing upstream of it
    was alerting when it started.

    Upstream alerts are compared by when they were active, not by whether they are open now, so a backlog scored in one
    go gives the same answer as live data. Of several, the latest to start is the likeliest cause (one that has been
    open for days caused nothing new), and its own mark is followed, so every alert in a chain names the first-out.
    ``paired`` is the asset's other monitor of the same threshold (a limit's forecast, a forecast's limit): whichever
    was sent first is the cause if the two overlap, since they are one problem.
    An event nobody was told about can't be a cause: a provisional monitor's, one a person called false, or one
    ``raised`` says no to."""
    up, start = set(upstream) - {rec.entity}, _ts(rec.start)

    def active_at(e: EventRecord, t: pd.Timestamp) -> bool:
        began, ended = _ts(e.start), _ts(e.end)
        return began is not None and began <= t and (e.open or (ended is not None and ended >= t))

    def overlaps(e: EventRecord) -> bool:
        return _ts(e.start) <= _ts(rec.end) and (e.open or _ts(e.end) >= start)

    active = [e for e in events if start is not None and e.id != rec.id and e.sent and not e.held and e.label != "false"
              and ((e.entity in up and active_at(e, start))
                   or (paired is not None and e.asset == rec.asset and e.monitor == paired and overlaps(e))) and raised(e)]
    if not active:
        return None
    cause = max(active, key=lambda e: (_ts(e.start), e.id))
    if cause.consequence_of == rec.id:
        return None
    return (cause.consequence_of, cause.root_entity) if cause.consequence_of else (cause.id, cause.entity)


def twin_of(rec: EventRecord, events: list[EventRecord], same: Callable[[EventRecord], bool],
            since: Any = None) -> EventRecord | None:
    """The first event that is the same alarm as ``rec``, seen another way: on the same asset, at the same time, and ``same``
    says that one alarm record lists both monitors. One nobody was told about doesn't count, nor one a person called false.
    ``since`` is when an event that had closed began again: what came and went before that isn't at the same time."""
    start, end = _ts(rec.start if since is None else since), _ts(rec.end)
    twins = [e for e in events if e.id != rec.id and e.asset == rec.asset and e.monitor != rec.monitor and e.sent and not e.held
             and e.label != "false" and (rec.open or _ts(e.start) <= end) and (e.open or _ts(e.end) >= start) and same(e)]
    return min(twins, key=lambda e: (e.first_seen, _ts(e.start), e.id), default=None)


def wants_a_person(e: Any) -> bool:
    """Whether an open event is one to look at: not one held back, nor one nobody is told of (a trial's), nor one a person has
    said is no problem."""
    return not e.held and e.sent and e.label not in ("false", "known")


@dataclass(frozen=True)
class _Brief:
    """What decides whether an event can matter to a run, without reading its record."""

    asset: str
    monitor: str
    entity: str | None
    end: pd.Timestamp
    open: bool
    held: bool


class _Index:
    """What this process last saw of every event, so that a run reads only the records that can matter to it (#172).

    It is never the answer, only what to read. Another process may have written since. It can carry on the last event of a
    monitor, so that one is always read again (:meth:`last_of`), and once more when a newer one turns up. To the ones before
    it, all that can happen is a label or a release."""

    def __init__(self) -> None:
        self.lock = threading.RLock()  # held while a record is written and noted, or read and noted
        self.briefs: dict[str, _Brief] | None = None  # none until every record was read once
        self._of: dict[str, dict[str, set[str]]] = {"asset": {}, "entity": {}}

    def clear(self) -> None:
        """Know that there is nothing yet."""
        self.briefs, self._of = {}, {"asset": {}, "entity": {}}

    def note(self, rec: EventRecord) -> None:
        if self.briefs is None:
            return
        self.forget(rec.id)
        self.briefs[rec.id] = b = _Brief(rec.asset, rec.monitor, rec.entity, _ts(rec.end) or _ts(rec.start), rec.open, rec.held)
        self._of["asset"].setdefault(b.asset, set()).add(rec.id)
        if b.entity:
            self._of["entity"].setdefault(b.entity, set()).add(rec.id)

    def forget(self, event_id: str) -> None:
        b = self.briefs.pop(event_id, None) if self.briefs is not None else None
        for by, key in (("asset", b.asset), ("entity", b.entity)) if b is not None else ():
            ids = self._of[by].get(key or "", set())
            ids.discard(event_id)
            if not ids:
                self._of[by].pop(key or "", None)

    def about(self, asset: str, entities: set[str]) -> dict[str, _Brief]:
        """The events of an asset, and those about any of ``entities``."""
        ids = set(self._of["asset"].get(asset, ())).union(*(self._of["entity"].get(e, ()) for e in entities))
        return {i: (self.briefs or {})[i] for i in sorted(ids)}

    @staticmethod
    def last_of(briefs: dict[str, _Brief]) -> set[str]:
        """The last event of each monitor among them."""
        last: dict[tuple[str, str], str] = {}
        for i, b in briefs.items():
            was = last.get((b.asset, b.monitor))
            if was is None or b.end > briefs[was].end:
                last[b.asset, b.monitor] = i
        return set(last.values())


class EventLog:
    """Events per asset and monitor, at a state store URL (``EventLog.from_url("sqlite:///state.db")``).

    Parameters
    ----------
    merge_gap: a new event that starts within this long of the end of the same monitor's last event extends it.
               One that had closed is opened again, and sent as ``open``, if it is still going.
    keep:      records kept; the oldest are dropped beyond this.
    sinks:     where opened, escalated and closed events are sent (see :func:`sigint.alerts.sink_from_url`).
    marks:     a store for the ids of the open events, so that :meth:`open_now` needn't read the closed ones. It is only an
               index: :meth:`all` puts it right from the records. Without it every record is read.
    """

    def __init__(self, store: StateStore, merge_gap: str = "1h", keep: int = 20000, sinks: list | None = None,
                 marks: StateStore | None = None):
        self.store, self.merge_gap, self.keep = store, pd.Timedelta(merge_gap), keep
        self.marks, self._marked = marks, False  # whether the marks have been held against the records since the start
        self._index = _Index()
        self.sinks = list(sinks or [])
        self._lock = threading.Lock()
        self.url: str | None = None  # the state store it was opened from, where setups are too
        # the mode that holds back what an event did from one time to another, if one does (sigint.modes.Holding)
        self.hold: Callable[[EventRecord, Any, Any], dict[str, Any] | None] | None = None
        self._book: Any = None  # the alarm records, read the first time something may be a knock-on

    @classmethod
    def from_url(cls, url: str | None, **kw) -> EventLog:
        log = cls(make_store(url, namespace="events"), marks=make_store(url, namespace="events_open"), **kw)
        log.url = url
        if url is not None:
            log._lock = _LOCKS.setdefault(url, log._lock)
        return log

    # ------------------------------------------------------------------ reading
    def all(self) -> list[EventRecord]:
        out = []
        for k in self.store.keys():
            raw = self.store.get(k)
            if raw is not None:
                out.append(EventRecord.from_dict(json.loads(raw)))
        self._check_marks({r.id for r in out if r.open})
        return out

    def open_now(self) -> list[EventRecord]:
        """The open events, without reading the closed ones. The first time, every record is read all the same: an older
        Sigint, which marks nothing, may have written some of them."""
        if self.marks is None or not self._marked:
            return [r for r in self.all() if r.open]
        raws = [self.store.get(k) for k in self.marks.keys()]
        return [r for r in (EventRecord.from_dict(json.loads(raw)) for raw in raws if raw is not None) if r.open]

    def get(self, event_id: str) -> EventRecord | None:
        """One record by id, or by a unique prefix of it (as short as git's)."""
        raw = self.store.get(event_id)
        if raw is not None:
            return EventRecord.from_dict(json.loads(raw))
        hits = [k for k in self.store.keys() if k.startswith(event_id)] if len(event_id) >= 4 else []
        if len(hits) == 1:
            return self.get(hits[0])
        return None

    def query(self, asset: str | list[str] | None = None, since: Any = None, severity: str | None = None,
              label: str | None = None, open_only: bool = False, monitor: str | None = None,
              limit: int | None = None) -> list[EventRecord]:
        """Events, newest first. ``since`` is a timestamp or a duration back from now (``"7D"``);
        ``label="none"`` keeps the unlabelled ones; ``severity`` is a minimum."""
        recs = self.open_now() if open_only else self.all()
        if asset:
            ids = {asset} if isinstance(asset, str) else set(asset)
            recs = [r for r in recs if r.asset in ids]
        if monitor:
            recs = [r for r in recs if r.monitor == monitor]
        if since is not None:
            try:
                cut = pd.Timestamp.now(tz="UTC") - pd.Timedelta(since)
            except ValueError:
                cut = _ts(since)
            recs = [r for r in recs if (_ts(r.end) or _ts(r.start)) >= cut]
        if severity:
            recs = [r for r in recs if severity_rank(r.severity) >= severity_rank(severity)]
        if label:
            recs = [r for r in recs if (r.label or "none") == label]
        recs.sort(key=lambda r: (_ts(r.start), r.peak_score), reverse=True)
        return recs[:limit] if limit else recs

    def frame(self, recs: list[EventRecord] | None = None) -> pd.DataFrame:
        recs = self.all() if recs is None else recs
        return pd.DataFrame([r.to_dict() for r in recs])

    def ended(self, entities: set[str], limit: int = 50) -> tuple[list[EventRecord], int]:
        """The newest events about any of ``entities`` that are over and that people were told of, and how many are over."""
        with self._index.lock:
            self._fresh_index()
            briefs = self._index.about("", entities)
            over = sorted((i for i, b in briefs.items() if not b.open), key=lambda i: briefs[i].end, reverse=True)
            out: list[EventRecord] = []
            left = len(over)
            for i in over:
                if len(out) == limit:
                    break
                got = [r for r in self._read([i]) if not r.open and r.sent and not r.held and not r.same_as]
                out += got
                left -= not got
        return out, left

    def _fresh_index(self) -> dict[str, _Brief]:
        """What is known of every event, with those another process added or dropped. Every record is read the first time."""
        ix = self._index
        if ix.briefs is None:
            recs = self.all()
            ix.clear()
            assert ix.briefs is not None
            for r in recs:
                ix.note(r)
            return ix.briefs
        keys = set(self.store.keys())
        for i in ix.briefs.keys() - keys:
            ix.forget(i)
        if new := keys - ix.briefs.keys():
            last = {i: (ix.briefs[i].asset, ix.briefs[i].monitor) for i in ix.last_of(ix.briefs)}
            try:
                grown = {(r.asset, r.monitor) for r in self._read(new)}
                # each monitor's last one until then may have been carried on before the new one began
                self._read(i for i, whose in last.items() if whose in grown)
            except Exception:
                ix.briefs = None  # or the next one to ask takes the new ones as known: it reads them all instead
                raise
        return ix.briefs

    def _read(self, event_ids: Iterable[str]) -> list[EventRecord]:
        """These records as they are now, but for those that are gone."""
        out = []
        with self._index.lock:
            for i in sorted(event_ids):
                raw = self.store.get(i)
                if raw is None:
                    self._index.forget(i)
                else:
                    out.append(EventRecord.from_dict(json.loads(raw)))
                    self._index.note(out[-1])
        return out

    def _relevant(self, asset: str, monitor: str, upstream: list[str], since: pd.Timestamp | None) -> list[EventRecord]:
        """The events that can matter to what ``monitor`` found from ``since`` on: its own last one, and those of the asset and
        of what is ``upstream`` that were active at some time after that event began or ``since``. Without ``since`` it found
        nothing, and only its last one matters."""
        with self._index.lock:
            self._fresh_index()
            about = self._index.about(asset, set(upstream) if since is not None else set())
            own = {i: b for i, b in about.items() if b.asset == asset and b.monitor == monitor}
            out = self._read(self._index.last_of(own))
            if since is None:
                return out
            since = min([since, *(_ts(r.start) for r in out)])  # what is found may extend it
            others = {i: b for i, b in about.items() if i not in own}
            last = self._index.last_of(others)
            return out + self._read(i for i, b in others.items() if b.open or b.end >= since or i in last)

    # ------------------------------------------------------------------ writing
    def put(self, rec: EventRecord) -> None:
        rec.updated = time.time()
        if rec.open:  # marked first, so that one cut short leaves a mark too many and never an open event without one
            self._settle_mark(rec.id, True)
        with self._index.lock:
            self.store.put(rec.id, json.dumps(rec.to_dict(), default=str).encode())
            if rec.id in (self._index.briefs or {}):  # else it may be another process's, for _fresh_index to find
                self._index.note(rec)
        self._settle_mark(rec.id, rec.open)

    def _mark(self, event_id: str) -> None:
        if self.marks is not None and self.marks.get(event_id) is None:
            self.marks.put(event_id, b"1")

    def _unmark(self, event_id: str) -> None:
        """Take away the mark of an event that isn't open, and put it back if another process has opened it meanwhile."""
        if self.marks is None or self.marks.get(event_id) is None or self._is_open(event_id):
            return
        self.marks.delete(event_id)
        if self._is_open(event_id):
            self._mark(event_id)

    def _is_open(self, event_id: str) -> bool:
        raw = self.store.get(event_id)
        return raw is not None and bool(json.loads(raw).get("open"))

    def _settle_mark(self, event_id: str, is_open: bool) -> None:
        """Mark an event as its record now says. An open one is looked at again, since whoever closed it at the same time may
        have taken its mark away. Never raises: the alert matters more than the list, so the record is saved and the sinks told
        all the same."""
        try:
            self._mark(event_id) if is_open else self._unmark(event_id)
        except Exception as e:
            self._marked = False  # so the next one who asks reads every record
            log.warning("could not note whether event %s is open: %s", event_id, e)

    def _check_marks(self, open_ids: set[str]) -> None:
        """Put the marks right, given the ids of every open record. Never raises: whoever reads the records has them."""
        if self.marks is None:
            return
        try:
            marked = set(self.marks.keys())
            for i in open_ids - marked:
                self._mark(i)
            for i in marked - open_ids:
                self._unmark(i)
            self._marked = True
        except Exception as e:
            self._marked = False
            log.warning("could not note which events are open: %s", e)

    def record(self, asset: str, monitor: Any, events: pd.DataFrame | None, threshold: Any = None,
               tags: list[str] | None = None, through: Any = None, notify: bool = True,
               entity: str | None = None, asset_name: str | None = None,
               upstream: list[str] | None = None,
               time_to_threshold: float | None = None, paired: str | None = None,
               over_before: Any = None, heard: Any = None,
               reading: dict[str, Any] | None = None, more: bool = False, plan: bool = False) -> Any:
        """Add one monitor's events from one run. ``through`` is the last timestamp scored: an event that reaches
        it is left open. ``upstream`` is the Lattice ids whose failure reaches this asset: an event that opens while
        one of them is alerting is marked as its consequence (:func:`root_of`). ``time_to_threshold`` is a forecast's
        seconds left at ``through``, kept on the event while it is open. ``paired`` is the asset's other monitor of the
        same threshold, a limit's forecast or a forecast's limit. A new event that ended before ``over_before`` (when
        the asset was first watched) is kept but not sent: nobody has to hear of what was over by then. With
        ``more`` of the past still to read, one that is on at ``through`` before then waits to be told. ``heard`` is the
        last reading, for an event that is carried on past it: only a newer one ends its staleness. ``reading`` is a limit's
        newest reading, when that is past it, kept on the event while it is open. Returns the transitions,
        ``("open" | "escalate" | "close", record)``, already sent to the sinks (unless ``notify`` is False: a
        provisional monitor's events and a trial's are kept but not sent). With ``plan`` nothing is written or sent: what
        would be is returned, for :meth:`commit`, or None when nothing would."""
        name, mid = getattr(monitor, "name", str(monitor)), getattr(monitor, "monitor_id", str(monitor))
        thr = float(threshold) if isinstance(threshold, (int, float, np.floating)) and np.isfinite(threshold) else None
        through_t, over_t = _ts(through), _ts(over_before)
        out: list[tuple[str, EventRecord]] = []
        changed: dict[str, EventRecord] = {}
        saved: set[str] = set()
        try:
            with self._lock:
                rows = [] if events is None or len(events) == 0 else events.sort_values("start").to_dict("records")
                every = self._relevant(asset, name, upstream or [], _ts(rows[0]["start"]) if rows else None)
                last = next((r for r in every if r.asset == asset and r.monitor == name), None)
                before_run = {last.id: last.to_dict()} if last is not None else {}
                for e in rows:
                    start, end = _ts(e["start"]), _ts(e["end"])
                    peak = float(e.get("peak_score", np.nan))
                    peak = 0.0 if not np.isfinite(peak) else peak
                    seen = e["conditions"] if isinstance(e.get("conditions"), list) else None
                    still = through_t is not None and end >= through_t
                    old = over_t is not None and end < over_t and (more or not still)
                    if last is not None and (last.open or start - _ts(last.end) <= self.merge_gap) \
                            and start >= _ts(last.start):
                        rec, before = last, last.severity
                        rec.end = str(max(end, _ts(rec.end)))
                        rec.points += int(e.get("n_points", 0) or 0)
                        if peak > rec.peak_score:
                            rec.peak_score, rec.peak_time = peak, str(e.get("peak_time"))
                        rec.severity = severity_of(rec.peak_score, thr if thr is not None else rec.threshold)
                        rec.threshold = thr if thr is not None else rec.threshold
                        was_open, rec.open, rec.close_reason = rec.open, still, None
                        rec.conditions = seen or rec.conditions  # none when an input has been silent since
                        if still:
                            rec.time_to_threshold_s = time_to_threshold
                        rec.reading = _continued(reading, rec.reading if was_open else None, start) if still else None
                        if rec.stale_since and (end if heard is None else _ts(heard)) > _ts(rec.stale_since):
                            rec.stale_since = None  # newer readings arrived, whatever the site's Relay says
                        waited, rec.catching_up = rec.catching_up, False
                        if old and notify and not rec.sent and not rec.held:  # nobody was told, and it still isn't news
                            rec.catching_up = still
                            changed[rec.id] = rec
                            continue
                        if waited:
                            rec.suppressed = self._held_by(rec, _ts(rec.start), end, notify, heard=heard)
                            if rec.suppressed is None:
                                self._mark_twin(rec, every)
                                out += [("open", rec)] if still else [("open", rec), ("close", rec)]
                                rec.sent = notify
                            changed[rec.id] = rec
                            continue
                        if rec.held:
                            why = self._held_by(rec, start, end, notify, was_open, heard)
                            if why is not None:  # and so nobody hears what became of it
                                rec.suppressed = why | ({} if was_open else {"again": str(start)})
                            else:
                                self._mark_twin(rec, every, None if was_open else start)
                                rec.suppressed = {**(rec.suppressed or {}), "silent": not notify}
                                rec.told(_now())
                                out += [("open", rec)] if still else [("open", rec), ("close", rec)]
                            changed[rec.id] = rec
                            continue
                        if still and not was_open:
                            rec.suppressed = self._held_by(rec, start, end, notify, heard=heard)
                            if rec.suppressed is None:
                                self._mark_twin(rec, every, start)  # the other may have opened while this one was closed
                                out.append(("open", rec))  # whoever was told it closed has to hear that it is back
                            else:
                                rec.suppressed["again"] = str(start)
                        elif severity_rank(rec.severity) > severity_rank(before):
                            out.append(("escalate", rec))
                        if was_open and not still:
                            out.append(("close", rec))
                    else:
                        if last is not None and last.open:  # it ended in a gap we did not see flagged
                            last.open, last.stale_since = False, None
                            changed[last.id] = last
                            if not last.held:
                                out.append(("close", last))
                        rec = EventRecord(id=_key(asset, name, start), asset=asset, monitor=name, monitor_id=mid,
                                          start=str(start), end=str(end), peak_score=peak,
                                          peak_time=str(e.get("peak_time")), threshold=thr,
                                          severity=severity_of(peak, thr), detector=getattr(monitor, "detector", None),
                                          kind=getattr(monitor, "kind", None), tags=list(tags or []),
                                          points=int(e.get("n_points", 0) or 0), open=still, entity=entity,
                                          name=asset_name, sent=notify, conditions=seen,
                                          time_to_threshold_s=time_to_threshold if still else None,
                                          reading=_continued(reading, None, start) if still else None)
                        if (root := root_of(rec, every, upstream or [], self._raised, paired)) is not None:
                            rec.consequence_of, rec.root_entity = root
                        self._mark_twin(rec, every)
                        if old and not still:
                            rec.sent = False
                        elif (why := self._held_by(rec, start, end, notify, heard=heard)) is not None:
                            rec.suppressed, rec.sent = why, False
                        elif old:
                            rec.catching_up, rec.sent = notify, False
                        else:
                            out.append(("open", rec))
                            if not still:
                                out.append(("close", rec))
                    if notify and out and out[-1][1] is rec:
                        rec.sent = True  # the sinks hear of it now, even if it began while its monitor was provisional
                    changed[rec.id] = rec
                    last = rec
                if not rows and last is not None and last.open and through_t is not None:
                    last.open, last.stale_since, last.reading = False, None, None  # a whole run without flags closes it
                    waited, last.catching_up = last.catching_up, False
                    changed[last.id] = last
                    if not last.held and not waited:
                        out.append(("close", last))
                if plan:
                    return json.dumps({"records": [r.to_dict() for r in changed.values()],
                                       "before": {i: before_run[i] for i in changed if i in before_run},
                                       "send": [(tr, r.id) for tr, r in out] if notify else []}, default=str) if changed else None
                for r in changed.values():
                    self.put(r)
                    saved.add(r.id)
                if changed:
                    self._prune()
        finally:  # the next run finds what was saved and takes it as told, so tell it even when the rest fails
            if notify and saved:  # not under the lock: a sink can be slow, and may be waiting for someone who needs it
                self._emit([(tr, r) for tr, r in out if r.id in saved])
        return out

    def commit(self, plan: str) -> list[tuple[str, EventRecord]]:
        """Write what :meth:`record` planned. Doing it again changes nothing, so a commit that failed partway is simply
        repeated. Returns the transitions for :meth:`send`, once the plan is known to be done with. What a person or a
        quiet site changed on a record since it was planned is kept."""
        p = json.loads(plan)
        recs = {}
        with self._lock:
            for d in p["records"]:
                raw = self.store.get(d["id"])
                if raw is not None:
                    now, then = json.loads(raw), p["before"].get(d["id"], {})
                    d |= {k: now.get(k) for k in ("label", "label_note", "labelled_at", "stale_since")
                          if now.get(k) != then.get(k)}
                recs[d["id"]] = rec = EventRecord.from_dict(d)
                self.put(rec)
        return [(tr, recs[i]) for tr, i in p["send"]]

    def send(self, transitions: list[tuple[str, EventRecord]]) -> None:
        """Tell the sinks of what :meth:`commit` wrote, and drop the oldest records beyond ``keep``. Never raises."""
        self._emit(transitions)
        try:
            with self._lock:
                self._prune()
        except Exception as e:  # housekeeping: the next one does it
            log.warning("could not drop old events: %s", e)

    def close_unwatched(self, asset: str, watching: set[str],
                         retired: Callable[[str], bool] = lambda monitor: False) -> list[EventRecord]:
        """Close an asset's open events whose monitor is not in ``watching`` (the names it has now), and tell the
        sinks. Nothing will ever score those again, so no run would close them. ``retired`` says of a monitor's name
        that what it watched is gone from Lattice. ``end`` stays the last time it was flagged: nobody knows what
        happened after. Returns the events closed."""
        out = []
        with self._lock:
            for r in self.open_now():
                if r.asset == asset and r.monitor not in watching:
                    r.open, r.stale_since, r.close_reason = False, None, RETIRED if retired(r.monitor) else REMOVED
                    self.put(r)
                    out.append(r)
        self._emit([("close", r) for r in out if r.sent and not r.held])
        return out

    def _waits(self, rec: EventRecord, read: Any = None) -> bool:
        waits = getattr(self.hold, "waits", None)
        return rec.held and waits is not None and waits(rec, read)

    def _held_by(self, rec: EventRecord, start: Any, end: Any, notify: bool, was_open: bool = False,
                 heard: Any = None) -> dict[str, Any] | None:
        """What holds back what ``rec`` did from ``start`` to ``end``, with all the times it was held back since it was last
        told. ``silent`` says nobody would have been told anyway. Past the reading that was last ``heard`` nothing is known,
        so that isn't among those times: the mode may turn out to have been another by then."""
        why = self.hold(rec, start, end) if self.hold is not None else None
        if why is None:
            read = None if rec.monitor.startswith("silent:") else end if heard is None else heard  # a silence ends at now
            return dict(rec.suppressed or {}) if self._waits(rec, read) else None
        was = (rec.suppressed or {}) if rec.held else {}
        # each with the modes its alarm was for then: changing those tells nothing of the past, nor hides what is owed
        spans = [[s[0], s[1], s[2] if len(s) > 2 else was.get("only")] for s in was.get("spans") or []]
        if span := why.pop("span", None):
            only = why.get("only")
            first, last, known = (pd.Timestamp(_ts(x)) for x in (*span, heard if heard is not None else span[1]))
            if known < last:
                span = [span[0], max(first, known).isoformat()]
            began = _ts(span[0]) - (_SAME if was_open else pd.Timedelta(0))
            if spans and spans[-1][2] == only and began <= _ts(spans[-1][1]) and _ts(span[1]) >= _ts(spans[-1][0]):  # it went on
                spans[-1] = [min(spans[-1][0], span[0], key=_ts), max(spans[-1][1], span[1], key=_ts), only]
            else:
                spans = [*spans[-_SPANS + 1:], [*span, only]]
        kept = {k: v for k, v in (("spans", spans), ("again", was.get("again"))) if v}
        return why | kept | ({} if notify else {"silent": True})

    def releasable(self) -> list[EventRecord]:
        """The events that were held back and shouldn't be: open ones whose alarm applies now, because the mode changed or the
        alarm did, and any that went on in a mode it does apply in, which wasn't known then. And those still on when all there
        is of the past was read."""
        with self._index.lock:
            briefs = self._fresh_index()
            last = self._index.last_of(briefs)
            recs = self._read([i for i, b in briefs.items() if b.held or b.open or i in last])
        return [r for r in recs if (r.catching_up and r.open)
                or (r.held and (self._applies_now(r) or self._wrongly_held(r)) and not self._waits(r))]

    def _applies_now(self, r: EventRecord) -> bool:
        if not r.open or self.hold is None:
            return r.open
        old_news = getattr(self.hold, "old_news", None)
        return self.hold(r, None, None) is None and not (old_news is not None and old_news(r))

    def _wrongly_held(self, r: EventRecord) -> bool:
        wrongly = getattr(self.hold, "wrongly", None)
        return wrongly is not None and wrongly(r)

    def release(self, asset: str, watching: set[str] | None = None) -> list[EventRecord]:
        """Tell the sinks of an asset's :meth:`releasable` events, and of the end of those that are over. Those of a monitor
        that isn't in ``watching`` any more wait to be closed. Whoever calls it holds the asset's lease, so no run closes one
        of them meanwhile. Each is told as it is saved, so a store that fails on one leaves the others for next time.
        Returns those that aren't held any more."""
        out = []
        for r in self.releasable():
            if r.asset != asset or (watching is not None and r.monitor not in watching):
                continue
            with self._lock:
                rec = self.get(r.id)  # a person may have labeled it meanwhile
                if rec is None:
                    continue
                # the other may have been held back too, and told just before
                self._mark_twin(rec, self._relevant(rec.asset, rec.monitor, [], _ts(rec.start)))
                if rec.catching_up:
                    rec.catching_up = False
                    rec.suppressed = self._held_by(rec, _ts(rec.start), _ts(rec.end), True)
                    rec.sent = rec.suppressed is None
                else:
                    rec.told(_now())
                self.put(rec)
            out.append(rec)
            if rec.sent:
                self._emit([("open", rec)] if rec.open else [("open", rec), ("close", rec)])
        return out

    def set_stale(self, since: str | None, at: Callable[[EventRecord], bool]) -> list[str]:
        """Mark the open events that ``at`` picks (those at a site that went quiet) stale since then, or fresh again
        with ``None``. Returns the ids that changed. Nothing is sent to the sinks: the behavior didn't change, only
        how much is known about it."""
        out = []
        with self._lock:
            for r in self.open_now():
                if r.stale_since != since and at(r):
                    r.stale_since = since
                    self.put(r)
                    out.append(r.id)
        return out

    def set_label(self, event_id: str, label: str | None, note: str = "", monitor_store: StateStore | None = None
                  ) -> EventRecord:
        """Label an event ``true``, ``false``, ``known`` or ``consequential`` (``None`` clears it). With
        ``monitor_store`` the label is also given to the monitor, for threshold tuning."""
        if label is not None and label not in LABELS:
            raise ValueError(f"label must be one of {LABELS}")
        with self._lock:  # or it undoes what a run saves meanwhile
            rec = self.get(event_id)
            if rec is None:
                raise KeyError(event_id)
            rec.label, rec.label_note, rec.labelled_at = label, note, time.time() if label else None
            self.put(rec)
        if label and monitor_store is not None and monitor_store.get(rec.monitor_id) is not None:
            from .state import Monitor

            Monitor(rec.monitor_id, store=monitor_store).label(rec.start, rec.end, _MONITOR_LABEL[label], note,
                                                               peak=rec.peak_score)
        return rec

    def similar(self, rec: EventRecord, n: int = 5, signatures: dict[str, dict[str, float]] | None = None
                ) -> list[tuple[EventRecord, float]]:
        """Past events most like ``rec``: the same asset first, then the same monitor elsewhere.

        With ``signatures`` (event id -> {tag: z}), similarity is the cosine of the tag-deviation patterns;
        otherwise it compares monitor, peak and duration."""
        others = [r for r in self.all() if r.id != rec.id and _ts(r.start) < _ts(rec.start)
                  and (r.asset == rec.asset or r.monitor == rec.monitor)]
        out = []
        for r in others:
            if signatures and rec.id in signatures and r.id in signatures:
                a, b = signatures[rec.id], signatures[r.id]
                keys = sorted(set(a) | set(b))
                va, vb = np.array([a.get(k, 0.0) for k in keys]), np.array([b.get(k, 0.0) for k in keys])
                den = np.linalg.norm(va) * np.linalg.norm(vb)
                s = float(va @ vb / den) if den else 0.0
            else:
                s = 0.5 * (r.monitor == rec.monitor) + 0.2 * (r.asset == rec.asset)
                if rec.peak_score and r.peak_score:
                    s += 0.15 * min(r.peak_score, rec.peak_score) / max(r.peak_score, rec.peak_score)
                d0, d1 = rec.duration.total_seconds(), r.duration.total_seconds()
                s += 0.15 * (min(d0, d1) / max(d0, d1) if max(d0, d1) > 0 else 1.0)
            out.append((r, round(s, 3)))
        out.sort(key=lambda x: x[1], reverse=True)
        return out[:n]

    def books(self) -> list[Any]:
        """The alarm records read so far: its sinks', and its own once it needed them."""
        return list({id(b): b for b in [self._book, *(getattr(s, "book", None) for s in self.sinks)] if b is not None}.values())

    def load_book(self) -> Any:
        """The alarm records. Read at start too, so that a file that is wrong stops Sigint there and not at the first alert."""
        if self._book is None:
            from .setups import alarm_book

            # the sink that publishes the alerts knows the records it classes them by
            books = (getattr(s, "book", None) for s in self.sinks)
            self._book = next((b for b in books if b is not None), None) or alarm_book(self.url)
        return self._book

    def _mark_twin(self, rec: EventRecord, events: list[EventRecord], since: Any = None) -> None:
        """Mark an event that is about to be told as the same alarm as one that was. What set that one off set this one
        off, whatever has failed upstream since. One that opens again (``since``) is judged afresh."""
        if rec.same_as is not None:
            if rec.consequence_of == rec.same_as:  # else both were set off by something further upstream, and still are
                rec.consequence_of = rec.root_entity = None
            rec.same_as = None
        if rec.held:
            since = since or (rec.suppressed or {}).get("again")

        def same(e: EventRecord) -> bool:
            record = self.record_of(rec)  # read only when there is something to compare
            return record is not None and record.same_alarm(rec.monitor, e.monitor) and self.record_of(e) is record

        twin = twin_of(rec, events, same, since)
        if twin is None or twin.same_as == rec.id:
            return
        rec.same_as = twin.id
        if twin.consequence_of == rec.id:  # one that opens again can be what set the other off: it isn't set off by itself
            return
        rec.consequence_of, rec.root_entity = ((twin.consequence_of, twin.root_entity) if twin.consequence_of
                                               else (twin.id, twin.entity))

    def _raised(self, rec: EventRecord) -> bool:
        """Whether an event has an alarm record of class ``alarm`` or ``notice``. One without a record is class
        ``log``: kept, but nobody sees it, so nothing may be called its consequence."""
        got = self.load_book().classify(asset=rec.asset, monitor=rec.monitor, entity=rec.entity, detection=_family(rec.monitor),
                                  name=rec.name or rec.asset)
        return got["class"] != "log"

    def record_of(self, rec: EventRecord) -> Any:
        """The alarm record an event is judged by, or None."""
        return self.load_book().find(asset=rec.asset, monitor=rec.monitor, entity=rec.entity, detection=_family(rec.monitor),
                                      name=rec.name or rec.asset)

    def _prune(self) -> None:
        with self._index.lock:
            if len(self.store.keys()) <= self.keep:
                return
            briefs = self._fresh_index()
            while len(briefs) > self.keep:
                oldest = sorted(briefs, key=lambda i: (briefs[i].end, i))[: len(briefs) - self.keep]
                known = {i: briefs[i].end for i in oldest}
                for r in self._read(oldest):
                    if not briefs[r.id].end > known[r.id]:  # else another process has carried it on
                        self.store.delete(r.id)
                        self._index.forget(r.id)
                        self._settle_mark(r.id, False)

    def _emit(self, transitions: list[tuple[str, EventRecord]]) -> None:
        for tr, rec in transitions:
            a = rec.to_alert(tr)
            for sink in self.sinks:
                try:
                    sink.send(a)
                except Exception as e:  # a broken sink must never stop monitoring
                    log.warning("sink %s failed: %s", type(sink).__name__, e)
