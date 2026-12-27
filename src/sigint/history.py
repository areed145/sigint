"""The past of a reading, for a screen that charts it, with the limits that alarms have on it now (areed145/sigint#122).

``GET /ops/history?tag=lake/sensor.x&since=1D`` answers for several tags at once, read together. The readings
come as the lowest and highest per stretch of time, so a week of them is small and a short spike still shows. ``before`` is
what a tag last said before that, because one that reports only changes, such as a door, is still what it last was.

The limits are those of the alarms that are on. One that doesn't apply in its site's operating mode says so (``held``), since
nobody is told then. When the historian can't be read they still come, with ``note`` saying why there is nothing to draw.
Any tag can be asked for, not only what is watched, as with the rest of ``/ops``.
"""

from __future__ import annotations

import logging
import math
import threading
from typing import Any

import pandas as pd

from . import conditions
from .alarm_records import ALARM, AlarmBook
from .assets import Asset
from .modes import Modes, things_of
from .runner import read_history
from .tryout import POINTS, drawn, span_of, utc

log = logging.getLogger("sigint.history")
MOST = 24  # tags in one answer
MOST_DAYS = 200  # of one tag: every reading is read, however few are drawn
WAIT = 20.0  # seconds to wait for a turn
_turns = threading.BoundedSemaphore(2)  # several open screens mustn't crowd the runs out of the historian


def of(tags: list[str], source: Any, assets: list[Asset], book: AlarmBook, modes: Modes, since: Any = "1D",
       until: Any = None, points: int = POINTS) -> dict[str, Any]:  # fmt: skip
    """Each tag's readings from ``since`` (a duration such as ``1D``) to ``until`` (now), and its limits. ``LookupError`` when
    too many others are being read."""
    tags = list(dict.fromkeys(tags))
    if len(tags) > MOST:
        raise ValueError(f"at most {MOST} tags at a time, not {len(tags)}")
    span = span_of(since)
    if (days := span / pd.Timedelta("1D")) * len(tags) > MOST_DAYS:
        raise ValueError(f"{len(tags)} tags over {days:.0f} days is too much at a time: ask for fewer, or a shorter time")
    end = utc(until) if until is not None else pd.Timestamp.now(tz="UTC")
    start = end - span
    blank = {"unit": None, "now": None, "at": None, "before": None}
    rows: dict[str, dict[str, Any]] = {t: {"tag": t, **blank, "drawn": [], "limits": []} for t in tags}
    for a in assets:
        for tag in set(a.tags.values()) & rows.keys():
            rows[tag]["unit"] = rows[tag]["unit"] or a.units.get(tag)
        for tag, limit in limits_of(a, book, modes):
            if tag in rows:
                rows[tag]["limits"].append(limit)
    note = "this Sigint reads no historian, so there is no past to show" if source is None else None
    if source is not None:
        if not _turns.acquire(timeout=WAIT):
            raise LookupError("others are reading the past just now: try again in a minute")
        try:
            note = _read(rows, source, start, end, points)
        finally:
            _turns.release()
    return {"since": start.isoformat(), "until": end.isoformat(), "note": note, "tags": list(rows.values())}


def _read(rows: dict[str, dict[str, Any]], source: Any, start: pd.Timestamp, end: pd.Timestamp, points: int) -> str | None:
    """Fill in each tag's readings. Gives why there are none, when the historian can't be read."""
    try:
        frame = read_history(source, list(rows), since=str(end - start), until=end)
    except Exception as e:  # any source error: the limits are still known
        return f"the historian can't be read: {type(e).__name__}: {e}"[:300]
    older = None
    if (last := getattr(source, "last", None)) is not None:
        try:
            older = last(list(rows), start)
        except Exception as e:  # what there is to draw still is
            log.warning("what the tags said before %s can't be read: %s", start, e)
    for tag, row in rows.items():
        seen = _numbers(frame, tag)
        seen = seen[(seen.index >= start) & (seen.index <= end)]
        row["before"] = _reading(_numbers(older, tag))
        row["drawn"] = drawn(seen, start, end, points, last=True)
        if newest := _reading(seen) or row["before"]:
            row |= {"now": newest["value"], "at": newest["at"]}
    return None


def limits_of(a: Asset, book: AlarmBook, modes: Modes) -> list[tuple[str, dict[str, Any]]]:
    """The thresholds an asset's alarms have on its tags, each with its alarm's id and what a page about it says. None for
    one that is paused or on trial. A condition that must *not* be met has none: there, past it is fine."""
    if a.dropped or a.trial or not (a.status == "active" or a.partly_watched):
        return []
    setup = str(a.source.get("setup") or "")
    runs = {m.name for m in a.monitors if m.status != "error"}
    found: list[tuple[str, str, dict[str, Any]]] = []
    for role, lim in a.setpoints.items():
        if isinstance(lim, dict) and role in a.tags:
            found.append((a.tags[role], f"limits:{role}", lim))
            if role not in (a.source.get("forecast") or {}):  # a template's: it goes by the outer limits too
                ends = {"low": lim.get("low_low", lim.get("low")), "high": lim.get("high_high", lim.get("high"))}
                found.append((a.tags[role], f"forecast:{role}", ends))
    for role, lim in (a.source.get("forecast") or {}).items():
        if role in a.tags:
            found.append((a.tags[role], f"forecast:{role}", lim))
    for leaf in conditions.wanted(a.conditions) if a.conditions else []:
        if leaf.get("tag"):
            found.append((leaf["tag"], conditions.NAME, leaf))
    out = []
    for tag, monitor, lim in found:
        low, high = lim.get("low"), lim.get("high")
        if (low is None and high is None) or not (monitor in runs or monitor == conditions.NAME):
            continue
        said = book.classify(**about(a, monitor))
        out.append((tag, {
            "alarm": setup.removeprefix(ALARM) if setup.startswith(ALARM) else f"{a.id}:{monitor}",
            "kind": monitor.partition(":")[0], "low": low, "high": high, "summary": said["summary"],
            "held": held(a, monitor, tag, book, modes),
        }))  # fmt: skip
    return out


def about(a: Asset, monitor: str) -> dict[str, Any]:
    return {"asset": a.id, "monitor": monitor, "entity": a.entity, "kind": "", "name": a.name}


def held(a: Asset, monitor: str, tag: str, book: AlarmBook, modes: Modes) -> str | None:
    """The operating mode that holds an asset's alarm back now."""
    record = book.find(**about(a, monitor))
    site = str(a.source.get("site") or (tag.partition("/")[0] if "/" in tag else "")) or None
    why = modes.judged(record.modes, site, things=things_of(a))[0] if record else None
    return why["mode"] if why else None


def _numbers(frame: pd.DataFrame | None, tag: str) -> pd.Series:
    if frame is None or tag not in frame:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([], tz="UTC"))
    s = pd.to_numeric(frame[tag], errors="coerce")
    s = s[s.abs() < math.inf].sort_index()
    s.index = pd.DatetimeIndex(s.index).tz_localize("UTC") if s.index.tz is None else s.index
    return s


def _reading(s: pd.Series) -> dict[str, Any] | None:
    return {"value": float(s.iloc[-1]), "at": utc(s.index[-1]).isoformat()} if len(s) else None


def watched_by(
    a: Asset, book: AlarmBook, modes: Modes, limits: list[tuple[str, dict[str, Any]]] | None = None
) -> list[tuple[str, dict[str, Any]]]:
    """What watches each of an asset's tags: ``limits``, ``silent``, ``forecast``, ``conditions`` or ``detector``, with the
    operating mode that holds it back now. None for one that is off, paused, a draft or on trial, nor for a detector that
    is still learning and tells nobody. ``limits`` are the asset's, when they are known."""
    if a.dropped or a.trial or not (a.status == "active" or a.partly_watched):
        return []
    out = [(tag, {"by": x["kind"], "held": x["held"]}) for tag, x in (limits_of(a, book, modes) if limits is None else limits)]
    for role, lim in a.setpoints.items():
        if isinstance(lim, dict) and lim.get("silent_after") and (tag := a.tags.get(role)):
            out.append((tag, {"by": "silent", "held": held(a, f"silent:{role}", tag, book, modes)}))
    if a.conditions:
        have = {tag for tag, _ in out}
        tags = [str(x["tag"]) for x in conditions.leaves(a.conditions) if x.get("tag")]
        return out + [(t, {"by": "conditions", "held": held(a, conditions.NAME, t, book, modes)}) for t in tags if t not in have]
    ran = (a.last_run or {}).get("monitors") or {}
    for m in a.monitors:
        if (
            m.status == "error"
            or m.name.partition(":")[0] in ("limits", "forecast")
            or (ran.get(m.name) or {}).get("provisional")
        ):
            continue
        tags = [a.tags.get(c, c) for c in m.columns] if m.columns else list(a.tags.values())
        out += [(t, {"by": "detector", "held": held(a, m.name, t, book, modes)}) for t in tags]
    return out
