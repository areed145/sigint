"""Which of the things that a failure took down are back to how they were before (areed145/relay#578).

``POST /ops/recovery`` answers for the things a case is about and those it affects. An alarm that has cleared says only that
its own cause is over: a pad has its power again, and its wells are still shut. So each thing is judged by the limits of its own
alarms, on what its readings say now, whether anybody was told of it or not:

- ``down``: a reading is past a limit;
- ``silent``: nothing says that it is well, because it stopped reporting: a limit's ``silent_after`` has passed, or one that
  reports all the time hasn't since the trouble began, and not for half an hour;
- ``fine``: neither.

``before`` says that it was past a limit already an hour before the trouble, so the trouble didn't take it down. A limit that
doesn't apply in the operating mode a thing is in is left out: a well that is worked on is meant to stand still. A thing that no
limit watches is listed in ``unwatched``, since nothing here can say how it is.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

import pandas as pd

from .alarm_records import AlarmBook
from .assets import Asset
from .historians import Historians
from .history import WAIT, _numbers, _reading, _turns, held, limits_of
from .modes import Modes
from .runner import read_history
from .tryout import utc
from .utils import no_readings

MOST = 1000  # things in one answer
LEAD = pd.Timedelta("1h")  # before the first alert: trouble starts some time before anybody is told
QUIET = pd.Timedelta("30min")  # a radio that is polled every ten minutes is late now and then
WORST = ("down", "silent", "fine")


@dataclass(frozen=True)
class _Watch:
    """One reading of a thing, and what says that it is well."""

    asset: Asset
    role: str
    tag: str
    low: float | None
    high: float | None
    silent_after: pd.Timedelta | None
    holds: bool

    def state(self, seen: dict[str, Any] | None, at: pd.Timestamp, began: pd.Timestamp | None = None) -> str:
        """How it was ``at`` a time, by its newest reading then."""
        if seen is None:
            return "silent"
        value, quiet = seen["value"], at - utc(seen["at"])
        if self.silent_after is not None and quiet > self.silent_after:
            return "silent"
        if (self.low is not None and value < self.low) or (self.high is not None and value > self.high):
            return "down"
        stopped = began is not None and utc(seen["at"]) < began and quiet > QUIET
        return "silent" if stopped and not self.holds and self.silent_after is None else "fine"


def _watches(a: Asset, book: AlarmBook, modes: Modes) -> list[_Watch]:
    """The limits of an asset that apply now. None of one that is off, paused or on trial."""
    if a.dropped or a.trial or not (a.status == "active" or a.partly_watched):
        return []
    on = {(tag, x["low"], x["high"]) for tag, x in limits_of(a, book, modes) if x["kind"] == "limits" and not x["held"]}
    out = []
    for role, lim in a.setpoints.items():
        if not isinstance(lim, dict) or (tag := a.tags.get(role)) is None:
            continue
        low, high = lim.get("low"), lim.get("high")
        if (tag, low, high) not in on:
            low = high = None
        after = lim.get("silent_after")
        if after and held(a, f"silent:{role}", tag, book, modes):
            after = None
        if low is not None or high is not None or after:
            out.append(_Watch(a, role, tag, low, high, pd.Timedelta(after) if after else None, bool(lim.get("holds"))))
    return out


def _last(source: Any, tags: list[str], at: pd.Timestamp) -> pd.DataFrame | None:
    """The newest reading of each tag up to a moment, however old when the historian can say."""
    if isinstance(source, Historians):  # one of them may not be able to
        return source.each(tags, lambda s, mine: f if (f := _last(s, mine, at)) is not None else no_readings(mine))
    if (last := getattr(source, "last", None)) is not None:
        found: pd.DataFrame | None = last(tags, at)
        return found
    return read_history(source, tags, since="1D", until=at)


def of(
    entities: Collection[str],
    since: Any,
    source: Any,
    assets: list[Asset],
    book: AlarmBook,
    modes: Modes,
    now: Any = None,
) -> dict[str, Any]:
    """How each thing is now, by its Lattice id. ``since`` is when the trouble began. ``ConnectionError`` when the historian
    can't be read, since then nobody can say, and ``LookupError`` when too many others are reading it."""
    wanted = dict.fromkeys(entities)
    if len(wanted) > MOST:
        raise ValueError(f"at most {MOST} things at a time, not {len(wanted)}")
    end = utc(now) if now is not None else pd.Timestamp.now(tz="UTC")
    began = utc(since)
    if began > end:
        raise ValueError(f"since is in the future: {began.isoformat()}")
    if source is None:
        raise ConnectionError("this Sigint reads no historian, so it can't say how things are")
    watched: dict[str, list[_Watch]] = {}
    for a in assets:
        if a.entity in wanted and (its := _watches(a, book, modes)):
            watched.setdefault(str(a.entity), []).extend(its)
    tags = sorted({w.tag for its in watched.values() for w in its})
    latest = earlier = None
    if tags:
        if not _turns.acquire(timeout=WAIT):
            raise LookupError("others are reading the past just now: try again in a minute")
        try:
            latest, earlier = _last(source, tags, end), _last(source, tags, began - LEAD)
        except Exception as e:  # any source error
            raise ConnectionError(f"the historian can't be read: {type(e).__name__}: {e}"[:300]) from e
        finally:
            _turns.release()

    def judged(w: _Watch) -> dict[str, Any]:
        seen, was = _reading(_numbers(latest, w.tag)), _reading(_numbers(earlier, w.tag))
        return {
            "tag": w.tag,
            "role": w.role,
            "state": w.state(seen, end, began),
            "now": seen["value"] if seen else None,
            "at": seen["at"] if seen else None,
            "low": w.low,
            "high": w.high,
            # with nothing from before, only one that says nothing now either was that way already
            "before": seen is None if was is None else w.state(was, began - LEAD) != "fine",
        }

    out = []
    for entity in wanted:
        if entity not in watched:
            continue
        rows = sorted((judged(w) for w in watched[entity]), key=lambda r: WORST.index(r["state"]))
        worst = [r for r in rows if r["state"] == rows[0]["state"]]
        out.append(
            {
                "entity": entity,
                "name": watched[entity][0].asset.name,
                "state": rows[0]["state"],
                "before": rows[0]["state"] != "fine" and all(r["before"] for r in worst),
                "readings": rows,
            }
        )
    unwatched = [e for e in wanted if e not in watched]
    return {"at": end.isoformat(), "since": began.isoformat(), "things": out, "unwatched": unwatched}
