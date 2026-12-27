"""How many alarms Sigint raises, and whether they ask too much of whoever hears them (areed145/relay#64).

The numbers are ISA-18.2's, worked out from Sigint's own events rather than from a journal somebody hands it
(:func:`sigint.alarms.alarm_kpis`). Only alerts of class ``alarm`` that were sent count: those ask somebody to do something.
What a good number is isn't said here. That is the site's own alarm philosophy.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from typing import Any

import pandas as pd

from .alarm_floods import find_floods
from .alarm_records import PRIORITIES
from .events import EventRecord, _family, _ts

MOST_DAYS = 90
STANDING = pd.Timedelta("1D")  # one that has been on for longer than this tells nobody anything new
AGAIN, WITHIN = 3, pd.Timedelta("1D")  # one that goes off this often in that long comes and goes
FLOOD = pd.Timedelta("10min")  # the least that one lasts
MOST = 10  # rows in a list


def told_at(e: EventRecord) -> pd.Timestamp:
    """When somebody could first hear of it: once the mode that held it back was over, else when it began."""
    return _ts((e.suppressed or {}).get("until")) or _ts(e.start)


def _seen_before(e: EventRecord, by_id: dict[str, EventRecord]) -> list[EventRecord]:
    """The events that are the same alarm as ``e``, seen another way before it, as far as they are still kept."""
    out: list[EventRecord] = []
    while (e_before := by_id.get(e.same_as or "")) is not None and e_before not in out:
        out.append(e := e_before)
    return out


def measure(events: Iterable[EventRecord], classify: Callable[..., dict[str, Any]], *, site: str | None = None,
            site_of: Callable[[EventRecord], str | None] = lambda e: None, days: int = 7, now: Any = None) -> dict[str, Any]:
    """The alarms of the last ``days``. ``classify`` is an :class:`~sigint.alarm_records.AlarmBook`'s: an event is judged by
    the record that covers it now, whatever covered it then. ``site`` keeps one site's, as ``site_of`` says."""
    if not 1 <= days <= MOST_DAYS:
        raise ValueError(f"days is from 1 to {MOST_DAYS}")
    until = _ts(now) if now is not None else pd.Timestamp.now(tz="UTC")
    since = until - pd.Timedelta(days=days)
    alarms: list[tuple[pd.Timestamp, EventRecord, dict[str, Any]]] = []
    standing: list[tuple[pd.Timestamp, EventRecord, dict[str, Any]]] = []
    held = on_now = 0
    events = list(events)
    by_id = {e.id: e for e in events}
    for e in events:
        t = told_at(e)
        if not (e.sent or e.held) or t > until or (t < since and not e.open):
            continue
        others = [] if e.label else _seen_before(e, by_id)
        if any(o.open and not o.held for o in others):  # an alarm that counts already, seen another way
            continue
        if site is not None and site_of(e) != site:
            continue
        says = classify(asset=e.asset, monitor=e.monitor, entity=e.entity, detection=_family(e.monitor), name=e.name or e.asset)
        if says["class"] != "alarm":
            continue
        if e.held:
            held += (e.suppressed or {}).get("silent") is not True and t >= since
            continue
        t = min([t, *(told_at(o) for o in others)])  # the first has cleared, and this one tells that the alarm still stands
        if e.open:
            on_now += 1
            if until - t > STANDING:
                standing.append((t, e, says))
        if t >= since and not others:
            alarms.append((t, e, says))

    def row(e: EventRecord, says: dict[str, Any]) -> dict[str, Any]:
        return {"asset": e.asset, "monitor": e.monitor, "entity": e.entity, "name": e.name or e.asset,
                "summary": says["summary"], "priority": says["priority"], "record": says["record"]}

    by_source: dict[tuple[str, str], list[tuple[pd.Timestamp, EventRecord, dict[str, Any]]]] = {}
    for a in sorted(alarms, key=lambda a: a[0]):
        by_source.setdefault((a[1].asset, a[1].monitor), []).append(a)
    repeating = {k for k, of in by_source.items()
                 if any(later[0] - first[0] <= WITHIN for first, later in zip(of, of[AGAIN - 1:], strict=False))}
    frequent = sorted(by_source.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    # find_floods wants plain times; these are all UTC
    log = pd.DataFrame([(t.tz_localize(None), f"{e.asset}/{e.monitor}") for t, e, _ in alarms], columns=["timestamp", "tag"])
    floods, most = find_floods(log), find_floods(log, threshold=0)
    # a burst that is over in a second still takes somebody those ten minutes
    in_flood = sum((max(f["end"] - f["start"], FLOOD) for _, f in floods.iterrows()), pd.Timedelta(0))
    n, priorities = len(alarms), Counter(says["priority"] for *_, says in alarms)
    return {
        "site": site,
        "days": days,
        "since": since.isoformat(),
        "until": until.isoformat(),
        "alarms": n,
        "per_day": round(n / days, 2),
        # a person's word for it wins over Sigint's
        "knock_ons": sum(e.label == "consequential" or (not e.label and e.consequence_of is not None) for _, e, _ in alarms),
        "false": sum(e.label == "false" for _, e, _ in alarms),
        "held": held,
        "by_priority": {p: priorities[p] for p in PRIORITIES},
        "most_in_10min": int(most["peak_per_window"].max()) if n else 0,
        "floods": len(floods),
        "in_flood_pct": round(min(100.0, 100 * in_flood / (until - since)), 3),
        "on_now": on_now,
        "standing": len(standing),
        "longest_standing": [row(e, says) | {"since": t.isoformat(), "stale": e.stale_since is not None}
                             for t, e, says in sorted(standing, key=lambda a: a[0])[:MOST]],
        "most_frequent": [row(*of[-1][1:]) | {"alarms": len(of), "share_pct": round(100 * len(of) / n, 1),
                                              "repeating": k in repeating} for k, of in frequent[:MOST]],
        "repeating": len(repeating),
    }
