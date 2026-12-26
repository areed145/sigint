"""The past of a reading, for a screen that charts it, with the limits that alarms have on it now (areed145/sigint#122).

``GET /ops/history?tag=lake/sensor.x&since=1D`` answers for several tags at once, in one read of the historian. The readings
come as the lowest and highest per stretch of time, so a week of them is small and a short spike still shows. ``before`` is
what a tag last said before that, because one that reports only changes, such as a door, is still what it last was.

The limits are those of the alarms that are on: what a person would be told about. When the historian can't be read they
still come, with ``note`` saying why there is nothing to draw.
"""

from __future__ import annotations

import math
from typing import Any

import pandas as pd

from . import conditions
from .alarm_records import ALARM, AlarmBook
from .assets import Asset
from .runner import read_history
from .tryout import POINTS, drawn, span_of, utc

MOST = 24  # tags in one answer


def of(tags: list[str], source: Any, assets: list[Asset], book: AlarmBook, since: Any = "1D", until: Any = None,
       points: int = POINTS) -> dict[str, Any]:  # fmt: skip
    """Each tag's readings from ``since`` (a duration such as ``1D``) to ``until`` (now), and its limits."""
    tags = list(dict.fromkeys(tags))
    if len(tags) > MOST:
        raise ValueError(f"at most {MOST} tags at a time, not {len(tags)}")
    span = span_of(since)
    end = utc(until) if until is not None else pd.Timestamp.now(tz="UTC")
    start = end - span
    blank = {"unit": None, "now": None, "at": None, "before": None}
    rows: dict[str, dict[str, Any]] = {t: {"tag": t, **blank, "drawn": [], "limits": []} for t in tags}
    for a in assets:
        for tag in set(a.tags.values()) & rows.keys():
            rows[tag]["unit"] = rows[tag]["unit"] or a.units.get(tag)
        for tag, limit in limits_of(a, book):
            if tag in rows:
                rows[tag]["limits"].append(limit)
    note = None
    try:
        if source is None:
            raise LookupError("this Sigint reads no historian, so there is no past to show")
        frame = read_history(source, tags, since=str(span), until=end)
        last = getattr(source, "last", None)
        older = last(tags, start) if last is not None else None
        for tag, row in rows.items():
            seen, first = _numbers(frame, tag), _numbers(older, tag)
            seen = seen[(seen.index >= start) & (seen.index <= end)]
            row["before"] = _reading(first)
            row["drawn"] = drawn(seen, start, end, points)
            newest = _reading(seen) or row["before"]
            if newest:
                row |= {"now": newest["value"], "at": newest["at"]}
    except LookupError as e:
        note = str(e)
    except Exception as e:  # any source error: the limits are still known
        note = f"the historian can't be read: {type(e).__name__}: {e}"[:300]
    return {"since": start.isoformat(), "until": end.isoformat(), "note": note, "tags": list(rows.values())}


def limits_of(a: Asset, book: AlarmBook) -> list[tuple[str, dict[str, Any]]]:
    """The thresholds an asset's alarms have on its tags, each with its alarm's id and what a page about it says. None for
    one that is paused or on trial. A condition that must *not* be met has none: there, past it is fine."""
    if a.dropped or a.trial or not (a.status == "active" or a.partly_watched):
        return []
    setup = str(a.source.get("setup") or "")
    found: list[tuple[str, str, dict[str, Any]]] = []
    for role, lim in a.setpoints.items():
        if isinstance(lim, dict) and role in a.tags:
            found.append((a.tags[role], f"limits:{role}", lim))
    for role, lim in (a.source.get("forecast") or {}).items():
        if role in a.tags:
            found.append((a.tags[role], f"forecast:{role}", lim))
    for leaf in conditions.wanted(a.conditions) if a.conditions else []:
        if leaf.get("tag"):
            found.append((leaf["tag"], conditions.NAME, leaf))
    out = []
    for tag, monitor, lim in found:
        low, high = lim.get("low"), lim.get("high")
        if low is None and high is None:
            continue
        said = book.classify(asset=a.id, monitor=monitor, entity=a.entity, kind="", name=a.name)
        out.append((tag, {
            "alarm": setup.removeprefix(ALARM) if setup.startswith(ALARM) else f"{a.id}:{monitor}",
            "kind": monitor.partition(":")[0], "low": low, "high": high, "summary": said["summary"],
        }))  # fmt: skip
    return out


def _numbers(frame: pd.DataFrame | None, tag: str) -> pd.Series:
    if frame is None or tag not in frame:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([], tz="UTC"))
    s = pd.to_numeric(frame[tag], errors="coerce")
    s = s[s.abs() < math.inf].sort_index()
    s.index = pd.DatetimeIndex(s.index).tz_localize("UTC") if s.index.tz is None else s.index
    return s


def _reading(s: pd.Series) -> dict[str, Any] | None:
    return {"value": float(s.iloc[-1]), "at": utc(s.index[-1]).isoformat()} if len(s) else None
