"""Which readings belong beside an alert, and in what order they moved, for a screen that explains it (areed145/sigint#129).

``GET /ops/events/<id>/story`` picks at most five tracks to draw on one time axis: the reading in alarm, then what else moved on
the same thing, on what it is part of or depends on, in the same place, and on what depends on it (:mod:`sigint.around`). Each
says why it is there, whether an alarm watches it and when it moved (:mod:`sigint.moves`). Many alike things, such as the wells on
one station, come as one band. ``says`` is one sentence on what moved first. It gives an order in time and never a cause: that is
for a person, or Seer, to judge.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from typing import Any

import pandas as pd

from . import conditions
from .alarm_records import AlarmBook
from .around import Near, Surroundings
from .assets import Asset
from .events import EventRecord
from .history import MOST_DAYS, WAIT, _numbers, _reading, _turns, limits_of
from .modes import Modes
from .moves import Move, moved, two_state, words
from .runner import read_history
from .tryout import drawn, utc

log = logging.getLogger("sigint.story")
TRACKS = 5  # more than this and nobody sees which came first
MOST_ALARM = 3  # of them, the alarm's own
BAND = 4  # this many alike readings are one track
LEAD = (pd.Timedelta("6h"), pd.Timedelta("1D"))  # what is drawn before the alert, at least and at most
EARLIER = pd.Timedelta("6h")  # before that, a move is still looked for
BEFORE = pd.Timedelta("1D")  # and before that is what is usual
LONGEST = pd.Timedelta("3D")  # of an alert, from its start
TAG_DAYS = MOST_DAYS  # what one answer may read
TIE = pd.Timedelta("2min")  # readings come this far apart or more, so nearer than this nobody can say which was first


@dataclass(frozen=True)
class _Look:
    near: Near
    values: pd.Series
    before: dict[str, Any] | None
    steps: bool
    move: Move | None
    start: pd.Timestamp  # the alert's

    @property
    def lasts(self) -> bool:
        """It hadn't gone back by the time the alert began, or moved after that."""
        return self.move is not None and (self.move.until is None or self.move.until >= self.start)


Track = _Look | list[_Look]


def window(rec: EventRecord, now: pd.Timestamp) -> tuple[pd.Timestamp, pd.Timestamp, bool]:
    """``(since, until, cut)``: what to draw around an alert. ``cut`` when it went on for longer than that."""
    start, end = utc(rec.start), now if rec.open else min(utc(rec.end), now)
    lasted = max(end - start, pd.Timedelta(0))
    cut = lasted > LONGEST
    lead = min(max(lasted / 2, LEAD[0]), LEAD[1])
    until = start + LONGEST if cut else end if rec.open else min(end + max(lasted / 4, pd.Timedelta("30min")), now)
    return start - lead, max(until, start), cut


def watching(a: Asset, book: AlarmBook, modes: Modes) -> set[str]:
    """The tags an asset is watched by: by a limit, a trend, a condition or a detector."""
    if a.dropped or a.trial or not (a.status == "active" or a.partly_watched):
        return set()
    tags = {tag for tag, _ in limits_of(a, book, modes)}
    if a.conditions:
        return tags | {leaf["tag"] for leaf in conditions.leaves(a.conditions) if leaf.get("tag")}
    for m in a.monitors:
        if m.status != "error" and ":" not in m.name:  # a detector's: a limit's and a forecast's are above
            tags |= set(a.tags.values()) if not m.columns else {a.tags.get(c, c) for c in m.columns} & set(a.tags.values())
    return tags


def of(
    rec: EventRecord,
    source: Any,
    assets: list[Asset],
    events: list[EventRecord],
    book: AlarmBook,
    modes: Modes,
    around: Callable[[Asset | None, set[str]], Surroundings],
    add: list[str] | None = None,
    now: Any = None,
    points: int = 200,
) -> dict[str, Any]:
    """What to draw to explain ``rec``. ``around`` reads what is around its asset from Lattice, ``add`` are tags a person wants
    to see too. ``LookupError`` when too many others are reading the past."""
    end = utc(now) if now is not None else pd.Timestamp.now(tz="UTC")
    since, until, cut = window(rec, end)
    start = utc(rec.start)
    asset = next((a for a in assets if a.id == rec.asset), None)
    notes = [f"it has gone on for longer than {LONGEST.days} days: these are the first"] if cut else []
    watched: set[str] = set().union(*(watching(a, book, modes) for a in assets))
    try:
        there = around(asset, watched)
        notes += there.notes
    except Exception as e:  # its own readings can still be drawn
        there = Surroundings()
        notes.append(f"what is around it isn't known: {e}"[:300])
    scan = since - EARLIER
    read = scan - BEFORE
    near = _named(_with_own(rec, asset, list(there.near), add or []))
    if len(near) > (most := int(TAG_DAYS / ((until - read) / pd.Timedelta("1D")))):
        near = near[:most]
        notes.append(f"only the nearest {most} readings are looked at over so long a time")
    rows = {n.tag for n in near}
    frame, older, note = _read(source, list(rows), read, until)
    if note:
        notes.append(note)
    limits: dict[str, list[dict[str, Any]]] = {}
    for a in assets:
        for tag, limit in limits_of(a, book, modes):
            if tag in rows:
                limits.setdefault(tag, []).append(limit)
    looked = [_look(n, _numbers(frame, n.tag), _reading(_numbers(older, n.tag)), read, scan, start, until) for n in near]
    silent = rec.monitor.startswith("silent:")
    if silent:
        looked = [replace(x, move=None) if x.near.why == "alarm" else x for x in looked]
    tracks, more = _pick(looked)
    # one that began before what is drawn is drawn from its beginning
    began = [x.move.at for t in tracks for x in _flat(t) if x.move is not None and x.lasts]
    began += [at for x in looked if silent and x.near.why == "alarm" and (at := _last_heard(x)) is not None]
    since = max(min([since, *(at - pd.Timedelta("30min") for at in began)]), read)

    def told(x: _Look, dots: int = points) -> dict[str, Any]:
        n = x.near
        newest = _reading(x.values[x.values.index <= until]) or x.before
        return {
            "tag": n.tag,
            "entity": n.thing,
            "thing": n.name,
            "role": n.role,
            "label": n.label,
            "unit": n.unit,
            "why": n.why,
            "because": n.because,
            "watched": n.tag in watched or n.why == "alarm",
            "states": list(words(n.role)) if x.steps else None,
            "now": newest and newest["value"],
            "at": newest and newest["at"],
            "before": _reading(x.values[x.values.index < since]) or x.before,
            "drawn": drawn(x.values[(x.values.index >= since) & (x.values.index <= until)], since, until, dots, last=True),
            "limits": limits.get(n.tag, []),
            "moved": x.move and x.move.to_dict(),
        }

    out = []
    for t in tracks:
        if isinstance(t, _Look):
            out.append({"kind": "reading", **told(t)})
            continue
        unit, role = t[0].near.unit, t[0].near.role
        out.append(
            {
                "kind": "band",
                "label": f"{len(t)} × {role.replace('_', ' ')}",
                "role": role,
                "unit": unit,
                "why": t[0].near.why,
                "because": t[0].near.because,
                "rows": [told(x, min(points, 80)) for x in t],
            }
        )
    others = [
        {
            "tag": x.near.tag,
            "label": x.near.label,
            "because": x.near.because,
            "unit": x.near.unit,
            "watched": x.near.tag in watched,
            "moved": x.move and x.move.to_dict(),
            "readings": bool(len(x.values)) or x.before is not None,
        }
        for x in more
    ]
    return {
        "event": rec.id,
        "asset": rec.asset,
        "entity": rec.entity,
        "namespace": (asset.source or {}).get("lattice") if asset is not None else None,
        "name": rec.name or rec.asset,
        "place": there.place,
        "state": rec.state,
        "start": start.isoformat(),
        "end": None if rec.open else utc(rec.end).isoformat(),
        "since": since.isoformat(),
        "until": until.isoformat(),
        "says": _says(looked, silent),
        "tracks": out,
        "events": _events(rec, tracks, events, since, until, silent),
        "others": others,
        "notes": notes,
    }


def alarm_tags(rec: EventRecord, asset: Asset | None, known: Collection[str] = ()) -> list[str]:
    """The tags an alert is about."""
    roles = {tag: role for role, tag in asset.tags.items()} if asset is not None else {}
    joined = [str(x["tag"]) for x in conditions.leaves(asset.conditions) if x.get("tag")] if asset and asset.conditions else []
    role = rec.monitor.partition(":")[2]
    return (
        [t for t in rec.tags if t in roles or t in known]
        or [t for t, r in roles.items() if r == role]
        or joined
        or list(rec.tags)
    )


def _with_own(rec: EventRecord, asset: Asset | None, near: list[Near], add: list[str]) -> list[Near]:
    """The reading in alarm first, then what a person asked for, then the rest, each once."""
    roles = {tag: role for role, tag in asset.tags.items()} if asset is not None else {}
    units, there = asset.units if asset is not None else {}, {n.tag: n for n in near}
    name = rec.name or rec.asset
    leaves = conditions.leaves(asset.conditions) if asset is not None and asset.conditions else []
    joined = {leaf["tag"]: leaf for leaf in leaves if leaf.get("tag")}
    alarm = alarm_tags(rec, asset, there)

    def own(tag: str, why: str) -> Near:
        if (n := there.get(tag)) is not None:
            return replace(n, why=why)
        if (leaf := joined.get(tag)) is not None:  # each of joined conditions is about a thing of its own
            return Near(tag, leaf["role"], units.get(tag), leaf.get("entity"), str(leaf.get("name") or name), why)
        if tag not in roles:  # nothing says what it is a reading of
            base = tag.rsplit("/", 1)[-1]
            return Near(tag, base, None, None, base, why)
        return Near(tag, roles[tag], units.get(tag), rec.entity, name, why)

    out = [own(t, "alarm") for t in dict.fromkeys(alarm)]
    out += [own(t, "asked") for t in dict.fromkeys(add) if t not in alarm]
    have = {n.tag for n in out}
    out += [own(t, "same") for t in roles if t not in have and t not in there and not joined]
    out += [n for n in near if n.tag not in have]
    return list({n.tag: n for n in out}.values())


def _named(near: list[Near]) -> list[Near]:
    """Those of the thing itself go by their role alone, unless they are readings of several things or have the same one."""
    plain = [n for n in near if n.plain]
    several = len({n.thing for n in plain if n.why == "alarm"}) > 1
    roles = [n.role for n in plain]
    return [replace(n, apart=True) if n.plain and (several or roles.count(n.role) > 1) else n for n in near]


def _read(
    source: Any, tags: list[str], start: pd.Timestamp, end: pd.Timestamp
) -> tuple[pd.DataFrame | None, pd.DataFrame | None, str | None]:
    if source is None:
        return None, None, "this Sigint reads no historian, so there are no readings to show"
    if not _turns.acquire(timeout=WAIT):
        raise LookupError("others are reading the past just now: try again in a minute")
    try:
        try:
            frame = read_history(source, tags, since=str(end - start), until=end)
        except Exception as e:  # any source error: what is around it is still known
            return None, None, f"the historian can't be read: {type(e).__name__}: {e}"[:300]
        last = getattr(source, "last", None)
        try:
            return frame, last(tags, start) if last is not None else None, None
        except Exception as e:  # what there is to draw still is
            log.warning("what the tags said before %s can't be read: %s", start, e)
            return frame, None, f"what was last read before {start:%Y-%m-%d %H:%M} UTC can't be: {type(e).__name__}: {e}"[:300]
    finally:
        _turns.release()


def _look(
    n: Near,
    s: pd.Series,
    before: dict[str, Any] | None,
    read: pd.Timestamp,
    scan: pd.Timestamp,
    start: pd.Timestamp,
    until: pd.Timestamp,
) -> _Look:
    s = s.dropna()
    seen = [*s.unique()[:3], *([before["value"]] if before else [])]
    steps = bool(seen) and not n.unit and all(v in (0, 1) for v in seen)
    was = before["value"] if before else None
    move = two_state(s, was, n.role, read, scan, start, until) if steps else moved(s, was, scan, start, until)
    return _Look(n, s, before, steps, move, start)


def _flat(t: Track) -> list[_Look]:
    return t if isinstance(t, list) else [t]


def _last_heard(x: _Look) -> pd.Timestamp | None:
    """When a sensor that then went silent last said something."""
    seen = x.values.index[x.values.index <= x.start]
    return utc(seen[-1]) if len(seen) else None


def _in_order(looked: list[_Look]) -> list[_Look]:
    """Those that moved and hadn't gone back by the time the alert began, the first to move first."""
    return sorted((x for x in looked if x.lasts), key=lambda x: (x.move.at if x.move else x.start, x.near.rank))


def _pick(looked: list[_Look]) -> tuple[list[Track], list[_Look]]:
    """The tracks to draw, and what is left. The alarm's own come first and what a person asked for is always there. Of the rest,
    the first to move always is, since the sentence names them, then the nearest."""
    alarm = [x for x in looked if x.near.why == "alarm"]
    if len(alarm) > MOST_ALARM:  # a detector's reads many: those that moved say the most
        alarm = sorted(alarm, key=lambda x: (not x.lasts, x.move is None, x.move.at if x.move else x.start))[:MOST_ALARM]
    asked = [x for x in looked if x.near.why == "asked"]
    first = {id(x) for x in [x for x in _in_order(looked) if x.near.why != "alarm"][:2]}
    alike: dict[tuple[str, str, str | None], list[_Look]] = {}
    for x in looked:
        if x.move is not None and x.near.why not in ("alarm", "asked"):
            alike.setdefault((x.near.why, x.near.role, x.near.unit), []).append(x)
    rest: list[Track] = []
    for (why, *_), xs in alike.items():
        xs.sort(key=lambda x: (not x.lasts, x.move.at if x.move else x.start, x.near.tag))
        rest += [xs] if len(xs) >= BAND and why != "same" else list(xs)

    def near(t: Track) -> tuple[Any, ...]:
        x = _flat(t)[0]
        return not any(y.lasts for y in _flat(t)), x.near.rank, x.move.at if x.move else x.start

    rest.sort(key=lambda t: (not any(id(x) in first for x in _flat(t)), *near(t)))
    tracks: list[Track] = [*alarm, *asked, *sorted(rest[: max(TRACKS - len(alarm), 0)], key=near)]
    shown = {id(x) for t in tracks for x in _flat(t)}
    left = [x for x in looked if id(x) not in shown]
    return tracks, sorted(left, key=lambda x: (x.move is None, x.near.rank))


def _the(x: _Look, start: bool = False) -> str:
    return f"{'The' if start else 'the'} {x.near.label}" if x.near.plain else x.near.label


def _seen_late(x: _Look) -> pd.Timedelta:
    """How long before it was seen to have moved it may have done so: one read every 15 minutes is seen late."""
    return x.move.slack if x.move else pd.Timedelta(0)


def _says(looked: list[_Look], silent: bool) -> str | None:
    """One sentence on what moved first, of what was read. None when that can't be told."""
    mine = [x for x in looked if x.near.why == "alarm"]
    if not any(len(x.values) or x.before for x in mine):
        return None
    if silent:
        return f"{_the(mine[0], True)} stopped reporting."
    order = _in_order(looked)
    if not order:
        return "No sudden change that lasted was found around this alarm."
    at = {id(x): x.move.at for x in order if x.move}
    slow = "" if any(x.near.why == "alarm" for x in order) else f" {_the(mine[0], True)} had no sudden change of its own."
    first, then = order[0], order[1:]
    late = {id(x): at[id(x)] - at[id(first)] for x in then}
    together = [first, *(x for x in then if late[id(x)] <= TIE)]
    unsure = [x for x in then if TIE < late[id(x)] <= _seen_late(x)]
    after = [x for x in then if late[id(x)] > max(TIE, _seen_late(x))]
    seldom = "it is" if len(unsure) == 1 else "they are"
    may = f" {_count(unsure, True)} may have moved before that: {seldom} read seldom." if unsure else ""
    did = first.move.did if first.move else ""
    if len(together) > 1:
        said = f"{_count(together, True)} moved first, at about the same time."
    elif not after and not unsure:
        return f"{_the(first, True)} {did}.{slow or ' Nothing else that was looked at had a sudden change that lasted.'}"
    else:
        said = f"{_the(first, True)} {did} first."
    if not after:
        return said + may + slow
    own = next((x for x in after if x.near.why == "alarm"), None)
    if own is None or any(x.near.why == "alarm" for x in together):
        return f"{said} {_count(after, True)} followed.{may}{slow}"
    between = [x for x in after if at[id(own)] - at[id(x)] > max(TIE, _seen_late(own))]
    return f"{said} {_the(own, True)} followed{f', after {_count(between)}' if between else ''}.{may}"


def _count(xs: list[_Look], start: bool = False) -> str:
    if len(xs) <= 2:
        return " and ".join(_the(x, start and i == 0) for i, x in enumerate(xs))
    return f"{_the(xs[0], start)} and {len(xs) - 1} more"


def _events(
    rec: EventRecord,
    tracks: list[Track],
    events: list[EventRecord],
    since: pd.Timestamp,
    until: pd.Timestamp,
    silent: bool,
) -> list[dict[str, Any]]:
    """What to number on the time axis, in order: the alert, each track's move, and the first other alert on each."""
    out: list[tuple[pd.Timestamp, dict[str, Any]]] = []

    def note(
        at: pd.Timestamp, kind: str, what: str, tag: str | None = None, event: str | None = None, end: pd.Timestamp | None = None
    ) -> None:
        if since <= at <= until:
            out.append(
                (
                    at,
                    {
                        "at": utc(at).isoformat(),
                        "until": None if end is None else utc(end).isoformat(),
                        "kind": kind,
                        "what": what,
                        "tag": tag,
                        "event": event,
                    },
                )
            )

    note(utc(rec.start), "alarm", "this alarm began", event=rec.id)
    heard = [
        e for e in events if e.id != rec.id and e.sent and not e.held and e.label != "false" and since <= utc(e.start) <= until
    ]
    for t in tracks:
        xs = _flat(t)
        first = xs[0]
        if silent and first.near.why == "alarm" and (heard_at := _last_heard(first)) is not None:
            note(heard_at, "moved", f"last reading of {_the(first)}", first.near.tag)
        elif first.move is not None:
            what = f"{_the(first)} {first.move.did}"
            if len(xs) > 1:
                what = f"{what}, the first of {len(xs)}"
            note(utc(first.move.at), "moved", what, first.near.tag, end=first.move.until)
        mine = [e for e in heard if any(x.near.tag in e.tags for x in xs)]
        if mine:
            e = min(mine, key=lambda e: utc(e.start))
            note(
                utc(e.start),
                "alert",
                f"alarm on {e.name or e.asset}" + (f", the first of {len(mine)}" if len(mine) > 1 else ""),
                event=e.id,
            )
    out.sort(key=lambda x: x[0])
    rows: dict[Any, dict[str, Any]] = {}
    for _, row in out:  # the same alert can be on two tracks
        rows.setdefault(row["event"] or (row["tag"], row["at"]), row)
    return [{"n": i + 1, **row} for i, row in enumerate(rows.values())]
