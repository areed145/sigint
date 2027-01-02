"""A thing in Lattice as a screen shows it: the readings of what is in it, how each is watched, and which stands out
(areed145/sigint#127).

``GET /ops/things?entity=...`` answers for several things at once with one read of the historian. A thing's readings are its
own, then those of what is part of it or located in it, two steps down: a room has those of the devices in it, a pad those of its
wells. A part that has none within those steps, such as a system of a platform, is looked into a step further. Each says what
watches it, the alert that is open about it, and whether it ``stands`` out: an alert is open, it is past its limit now, or it
moved, which is judged as in the story of an alert (:mod:`sigint.moves`). What to show first is for the screen to choose.
"""

from __future__ import annotations

import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Any

import pandas as pd

from . import conditions
from .alarm_records import AlarmBook
from .alerts import severity_rank
from .around import UP, Kept, Near, parents_of, said, short, site_of
from .assets import Asset
from .events import EventRecord
from .history import _numbers, _reading, about, limits_of, watched_by
from .lattice_assets import LatticeAssets
from .modes import Modes
from .moves import words
from .story import _look, _named, _read, alarm_tags
from .tryout import utc

MOST_THINGS = 24  # in one answer
MOST_IN = 200  # entities below one thing that are looked at: Lattice gives the tag of each on its own
MOST = 300  # readings in one answer
LATTICE_MOST = 500  # entities Lattice gives below a thing
LATELY = pd.Timedelta("6h")  # what moved in this time stands out, against the rest of the day
ORDER = ("alert", "past", "moved")


class Unknown(LookupError):
    """Lattice has no such thing."""


@dataclass(frozen=True)
class EntityReadings:
    """A thing and the readings of what is in it, its own first. ``cut`` when there is more in it than was looked at."""

    id: str
    name: str
    kind: str | None
    near: tuple[Near, ...]
    cut: bool = False


class EntityReader:
    """Things as Lattice has them, kept a while: every open screen asks each minute."""

    def __init__(self) -> None:
        self._kept: Kept[EntityReadings] = Kept(256)

    def find(self, reader: LatticeAssets, entities: list[str]) -> list[EntityReadings | str]:
        """Each thing, or why there is none. ``ConnectionError`` when Lattice can't be read."""
        entities = list(dict.fromkeys(entities))
        if len(entities) > MOST_THINGS:
            raise ValueError(f"at most {MOST_THINGS} things at a time, not {len(entities)}")
        cfg = reader.cfg

        def one(entity: str) -> EntityReadings | str:
            key = (cfg.namespace, entity, cfg.tag_scheme, cfg.role_attribute)
            try:
                return self._kept.get(key, lambda: _find(reader, entity))
            except Unknown as e:
                return str(e.args[0])

        return [one(e) for e in entities]


def _find(reader: LatticeAssets, ref: str) -> EntityReadings:
    try:
        eid = reader.resolve(ref)
        if eid is None:
            raise Unknown(f"Lattice has no single entity for {ref}")
        ent = reader._api(f"/entities/{urllib.parse.quote(eid)}")
        eid, name = str(ent.get("id") or eid), short(ent.get("name"))
        if reader._tag(ent):  # one that is a reading itself has nothing in it
            return _with_readings(reader, ent, eid, name, {}, MOST_IN)[0]
        at = pd.Timestamp.now(tz="UTC").isoformat()

        def below(i: str) -> dict[str, Any]:
            return dict(reader._api(f"/entities/{urllib.parse.quote(i)}/neighbors", type=UP, direction="in", depth=2, at=at))

        whole, bare, left = _with_readings(reader, ent, eid, name, below(eid), MOST_IN)
        near, cut = {n.tag: n for n in whole.near}, whole.cut
        for part in bare:
            if left <= 0:
                cut = True
                break
            i = str(part["id"])
            inner, _, left = _with_readings(reader, part, i, short(part.get("name")), below(i), left)
            near |= {n.tag: replace(n, of=name) for n in inner.near if n.tag not in near}
            cut = cut or inner.cut
        return replace(whole, near=tuple(_named(list(near.values()))), cut=cut)
    except urllib.error.HTTPError as e:
        if e.code in (400, 404):  # 400: it isn't a reference
            raise Unknown(f"Lattice has no {ref}") from e
        raise ConnectionError(f"Lattice can't be read: {e}") from e
    except OSError as e:
        raise ConnectionError(f"Lattice can't be read: {e}") from e


def _with_readings(
    reader: LatticeAssets, ent: dict[str, Any], eid: str, name: str, got: dict[str, Any], most: int
) -> tuple[EntityReadings, list[dict[str, Any]], int]:
    """A thing with the readings up to two steps down, its parts that have things in them and no reading within those steps, and
    how many more entities may be looked at."""
    rows = {str(e["id"]): e for e in got.get("entities") or []} | {eid: ent}
    parents, role_of = parents_of(got), reader.cfg.role_attribute

    holds = set(parents.values())

    def order(i: str) -> tuple[bool, bool, bool, str]:
        """Readings before the things they are in, which are looked at last: a device can have a reading of its own."""
        no_role = not (rows[i].get("attributes") or {}).get(role_of)
        return no_role and i in holds, parents.get(i) != eid, no_role, str(rows[i].get("name"))

    below = sorted((i for i in rows if i != eid), key=order)
    look = below[:most]
    with ThreadPoolExecutor(8) as pool:
        fulls = dict(zip(look, pool.map(lambda i: reader._api(f"/entities/{urllib.parse.quote(i)}"), look), strict=True))
    near = []
    for i in [eid, *look]:
        if not (tag := reader._tag(fulls.get(i, ent))):
            continue
        attrs, thing = rows[i].get("attributes") or {}, parents.get(i, eid)
        role = str(attrs.get(role_of) or tag.rsplit("/", 1)[-1].split(".", 1)[-1])
        why, called = ("same", name) if thing == eid else ("inside", short(rows.get(thing, {}).get("name")))
        mine = rows[i].get("name")
        near.append(
            Near(tag, role, attrs.get("unit"), thing, called, why, name, short(mine), site=site_of(mine), says=said(attrs))
        )
    cut = len(below) > most or len(rows) >= LATTICE_MOST
    found = EntityReadings(eid, name, ent.get("kind"), tuple(_named(list({n.tag: n for n in near}.values()))), cut)
    tagged = {i for i in look if reader._tag(fulls[i])}
    has = tagged | {parents.get(i) for i in tagged}
    bare = [rows[i] for i in below if parents.get(i) == eid and i in holds and i not in has]
    return found, bare, most - len(look)


def _tags(a: Asset) -> set[str]:
    joined = conditions.leaves(a.conditions) if a.conditions else []
    return {*a.tags.values(), *(str(x["tag"]) for x in joined if x.get("tag"))}


def _alerts(assets: list[Asset], events: list[EventRecord], book: AlarmBook) -> dict[str, dict[str, Any]]:
    """The alert that is open about each tag: the most severe, then the oldest."""
    by_id = {a.id: a for a in assets}
    out: dict[str, dict[str, Any]] = {}
    told = [e for e in events if e.open and e.sent and not e.held]
    for e in sorted(told, key=lambda e: (-severity_rank(e.severity), utc(e.start))):
        asset = by_id.get(e.asset)
        of_it = about(asset, e.monitor) if asset else {"asset": e.asset, "monitor": e.monitor, "entity": e.entity, "name": e.name}
        said = {
            "id": e.id,
            "severity": e.severity,
            "state": e.state,
            "start": utc(e.start).isoformat(),
            "summary": book.classify(**of_it)["summary"],
        }
        for tag in alarm_tags(e, asset):
            out.setdefault(tag, said)
    return out


def _past(value: Any, limits: list[dict[str, Any]]) -> bool:
    """Whether a value is past a limit that applies now, of an alarm that goes by that value alone."""
    return value is not None and any(
        (x["low"] is not None and value < x["low"]) or (x["high"] is not None and value > x["high"])
        for x in limits
        if x["kind"] == "limits" and not x["held"]
    )


def of(
    found: list[EntityReadings | str],
    source: Any,
    assets: list[Asset],
    events: list[EventRecord],
    book: AlarmBook,
    modes: Modes,
    now: Any = None,
) -> dict[str, Any]:
    """What to show of each thing. ``LookupError`` when too many others are reading the past."""
    end = utc(now) if now is not None else pd.Timestamp.now(tz="UTC")
    day, lately = end - pd.Timedelta("1D"), end - LATELY
    each = _shares([len(t.near) if isinstance(t, EntityReadings) else 0 for t in found])
    shown = [t.near[:n] if isinstance(t, EntityReadings) else () for t, n in zip(found, each, strict=True)]
    tags = list(dict.fromkeys(n.tag for near in shown for n in near))
    frame, older, note = _read(source, tags, day, end) if tags else (None, None, None)
    limits: dict[str, list[dict[str, Any]]] = {}
    watching: dict[str, list[dict[str, Any]]] = {}
    asked = set(tags)
    for a in assets:
        if not asked & _tags(a):  # a field has thousands
            continue
        its = limits_of(a, book, modes)
        for tag, limit in its:
            limits.setdefault(tag, []).append(limit)
        for tag, by in watched_by(a, book, modes, its):
            if by not in (mine := watching.setdefault(tag, [])):
                mine.append(by)
    alerts = _alerts(assets, events, book)
    told: dict[str, dict[str, Any]] = {}  # a reading can be in two of the things

    def now_of(n: Near) -> dict[str, Any]:
        seen = _numbers(frame, n.tag)
        seen = seen[(seen.index >= day) & (seen.index <= end)]
        look = _look(n, seen, _reading(_numbers(older, n.tag)), day, lately, end, end)
        newest = _reading(look.values) or look.before
        value = newest and newest["value"]
        move = look.move if look.move is not None and look.move.until is None else None  # one that went back is over
        has = limits.get(n.tag, [])
        stands = (n.tag in alerts, _past(value, has), move is not None)
        return {
            "now": value,
            "at": newest and newest["at"],
            "varied": bool(seen.nunique() > 1),
            "states": list(words(n.role)) if look.steps else None,
            "watched": watching.get(n.tag, []),
            "limits": has,
            "alert": alerts.get(n.tag),
            "moved": move and move.to_dict(),
            "stands": next((s for s, yes in zip(ORDER, stands, strict=True) if yes), None),
        }

    out: list[dict[str, Any]] = []
    for t, near in zip(found, shown, strict=True):
        if isinstance(t, str):
            out.append({"entity": None, "name": None, "kind": None, "readings": [], "note": t})
            continue
        for n in near:
            if n.tag not in told:
                told[n.tag] = now_of(n)
        more = "there is more in it than is looked at here" if t.cut or len(near) < len(t.near) else None
        rows = [
            {"tag": n.tag, "role": n.role, "label": n.label, "unit": n.unit, "entity": n.thing, "thing": n.name, **told[n.tag]}
            for n in near
        ]
        out.append({"entity": t.id, "name": t.name, "kind": t.kind, "readings": rows, "note": more})
    return {"at": end.isoformat(), "note": note, "things": out}


def _shares(sizes: list[int]) -> list[int]:
    """How many readings each thing gets when there are more than one answer holds: the small ones all of theirs."""
    left, out = MOST, [0] * len(sizes)
    for rank, i in enumerate(sorted(range(len(sizes)), key=lambda i: sizes[i])):
        out[i] = min(sizes[i], left // (len(sizes) - rank))
        left -= out[i]
    return out
