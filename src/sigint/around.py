"""What is around a thing in Lattice, as readings that could explain an alert on it (areed145/sigint#129).

The relations are those Sigint already reads (``part_of``, ``located_in``, ``measures``) and those that Lattice says a failure
travels along (``impact``). Each reading says why it is there, for :mod:`sigint.story`.
"""

from __future__ import annotations

import logging
import threading
import time
import urllib.error
import urllib.parse
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

import pandas as pd

from .assets import Asset
from .lattice_assets import LatticeAssets
from .tryout import utc

T = TypeVar("T")
log = logging.getLogger("sigint.around")
MOST = 48  # readings looked at for one alert
MOST_BESIDE = 12  # other parts of the same whole: when there are more, none is looked at
MOST_UP = 24  # things that one depends on, the nearest first
KEEP = 600.0  # seconds what is around a thing is kept
RETRY = 60.0  # and when Lattice didn't answer everything
WORDS = 60  # characters of what people call a reading
UP = "measures,located_in,part_of"


@dataclass(frozen=True)
class Near:
    """A reading that may belong beside an alert, and why."""

    tag: str
    role: str
    unit: str | None
    thing: str | None  # the Lattice id of what it is a reading of
    name: str  # that thing's name
    why: str  # alarm, same, inside, whole, depends_on, place, beside, dependent or asked
    of: str = ""  # who the why is about
    called: str = ""  # the reading's own name, when Lattice has one
    apart: bool = False  # another here has the same role, so its label names the thing too
    site: str = ""  # the one its name in Lattice begins with
    words: str = ""  # what people call it, where Lattice has a label for it

    @property
    def rank(self) -> int:
        return ("alarm", "asked", "same", "inside", "whole", "depends_on", "place", "beside", "dependent").index(self.why)

    @property
    def plain(self) -> bool:
        """Its role alone says which it is."""
        return self.why in ("alarm", "same") and not self.apart

    @property
    def label(self) -> str:
        role = self.role.replace("_", " ")
        if self.plain:
            return self.words or role
        if self.words:
            return f"{self.name.replace('_', ' ')}: {self.words}" if self.name else self.words
        if self.called:
            return self.called.replace("_", " ").replace(".", " ")
        words = self.name.replace("_", " ")
        return words if role.lower() in words.lower() else f"{words} {role}"

    @property
    def because(self) -> str:
        return {
            "alarm": "in alarm",
            "asked": "added",
            "same": "same thing",
            "inside": f"in {self.of}",
            "whole": f"{self.of} is part of it",
            "depends_on": f"{self.of} depends on it",
            "place": f"also in {self.of}",
            "beside": f"also part of {self.of}",
            "dependent": f"depends on {self.of}",
        }[self.why]


def short(name: Any) -> str:
    return str(name or "").split("/", 1)[-1]


def said(attributes: dict[str, Any]) -> str:
    """What people call a reading, as Lattice has it in ``label``: one line, and no longer than a screen has room for."""
    words = attributes.get("label")
    return " ".join(words.split())[:WORDS] if isinstance(words, str) else ""


def site_of(name: Any) -> str:
    """The site a name in Lattice begins with, as ``field`` in ``field/G1``."""
    return str(name or "").rpartition("/")[0].partition("/")[0]


def parents_of(got: dict[str, Any]) -> dict[str, str]:
    """What each thing is in, of what Lattice says is below one. What it is part of wins over where it is."""
    parents: dict[str, str] = {}
    for r in got.get("relations") or []:
        a, b = str(r["from_entity"]), str(r["to_entity"])
        if a != b and (r["type"] == "part_of" or a not in parents):
            parents[a] = b
    return parents


@dataclass(frozen=True)
class Surroundings:
    """Where a thing is, and the readings of what is around it, nearest first. ``notes`` say what isn't known or was left out."""

    place: str | None = None
    near: tuple[Near, ...] = ()
    notes: tuple[str, ...] = ()
    whole: bool = True  # Lattice answered everything


class Kept(Generic[T]):
    """What Lattice said, kept a while: a screen asks the same again and again."""

    def __init__(self, most: int = 64) -> None:
        self._kept: dict[tuple[Any, ...], tuple[float, T]] = {}
        self._lock, self.most = threading.Lock(), most

    def get(self, key: tuple[Any, ...], ask: Callable[[], T], whole: Callable[[T], bool] = lambda _: True) -> T:
        """What is kept under ``key``, else what ``ask`` gives. One that isn't ``whole`` is asked again sooner."""
        with self._lock:
            kept = self._kept.get(key)
        if kept and time.monotonic() - kept[0] < KEEP:
            return kept[1]
        got = ask()
        with self._lock:
            self._kept.pop(key, None)
            self._kept[key] = (time.monotonic() - (0 if whole(got) else KEEP - RETRY), got)
            while len(self._kept) > self.most:
                self._kept.pop(next(iter(self._kept)))
        return got


class Around:
    """What is around things in Lattice."""

    def __init__(self) -> None:
        self._kept: Kept[Surroundings] = Kept()

    def of(self, reader: LatticeAssets, entity: str, assets: list[Asset], watched: set[str]) -> Surroundings:
        """What is around ``entity``. ``watched`` are the tags that alarms read: only those of what depends on it."""
        cfg = reader.cfg
        ours = [(a.entity, a.name, tuple(a.tags.items())) for a in assets if a.entity and watched & set(a.tags.values())]
        key = (cfg.namespace, entity, cfg.tag_scheme, cfg.role_attribute, frozenset(watched), hash(tuple(sorted(ours, key=str))))
        return self._kept.get(key, lambda: _Walk(reader, assets, watched).go(entity), lambda got: got.whole)


class _Walk:
    def __init__(self, reader: LatticeAssets, assets: list[Asset], watched: set[str]) -> None:
        self.reader, self.watched = reader, watched
        self.now = pd.Timestamp.now(tz="UTC")
        self.ours: dict[str, list[Asset]] = {}
        for a in assets:
            if a.entity and not a.conditions and (a.source or {}).get("lattice") == reader.cfg.namespace:
                self.ours.setdefault(a.entity, []).append(a)
        self.leaves: dict[str, tuple[dict[str, Any], str | None, str, str, str]] = {}  # row, thing, its name, why, of
        self.things: set[str] = set()
        self.known: dict[str, Near] = {}  # by tag: those whose tag needs no asking
        self.failed: Exception | None = None

    def _get(self, eid: str, what: str = "", **q: Any) -> dict[str, Any]:
        got = self.reader._api(f"/entities/{urllib.parse.quote(eid)}{what}", **q)
        return got if isinstance(got, dict) else {}

    def _impact(self, eid: str, direction: str) -> list[dict[str, Any]]:
        try:
            return list(self._get(eid, "/impact", direction=direction).get("entities") or [])
        except Exception as e:  # what is around it by place still helps
            if not (isinstance(e, urllib.error.HTTPError) and e.code == 404):  # that is an older Lattice, without the route
                log.warning("what is %s of %s can't be read: %s", direction, eid, e)
                self.failed = e
            return []

    def _out(self, ent: dict[str, Any], kind: str) -> list[tuple[str, str]]:
        """What an entity has a ``kind`` relation to now, with its name."""
        of, found = str(ent.get("id")), {}
        for r in ent.get("relations") or []:
            there = r.get("to_entity")
            if r["type"] != kind or str(r.get("from_entity")) != of or not there or str(there) == of:
                continue  # one that points at a record that isn't loaded has no entity
            if (r.get("valid_to") and utc(r["valid_to"]) <= self.now) or (
                r.get("valid_from") and utc(r["valid_from"]) > self.now
            ):
                continue
            found[str(there)] = short(r.get("to_name"))
        return [(i, name or short(self._get(i).get("name"))) for i, name in found.items()]

    def _under(self, eid: str, name: str, why: str, of: str, direct: str = "", limit: int | None = None, depth: int = 2) -> None:
        """Note the readings below ``eid``. Those of its own have the why ``direct``, else ``why`` too. When more than ``limit``
        things are there, only its own are noted."""
        types = UP if depth > 1 else "part_of"
        got = self._get(eid, "/neighbors", type=types, direction="in", depth=depth, at=self.now.isoformat())
        rows = {str(e["id"]): e for e in got.get("entities") or []}
        parents = parents_of(got)
        leaves = {i: e for i, e in rows.items() if i != eid and self._is_reading(e)}
        things = {parents.get(i, eid) for i in leaves} - {eid} - self.things
        crowded = limit is not None and len(things) > limit
        for i, e in leaves.items():
            thing = parents.get(i, eid)
            own = thing == eid
            if i in self.leaves or (not own and (crowded or thing in self.things)):
                continue
            called = name if own else short(rows.get(thing, {}).get("name"))
            self.leaves[i] = (e, thing, called, (direct or why) if own else why, of)
        self.things |= {eid} if crowded else things | {eid}

    def _is_reading(self, row: dict[str, Any]) -> bool:
        return bool((row.get("attributes") or {}).get(self.reader.cfg.role_attribute))

    def go(self, entity: str) -> Surroundings:
        ent = self._get(entity)
        ent.setdefault("id", entity)
        places = []
        if self.reader._tag(ent) and (up := self._out(ent, "part_of")):  # one sensor: the thing it is part of
            places = self._out(ent, "located_in")
            ent = self._get(up[0][0])
        eid, name = str(ent.get("id")), short(ent.get("name"))
        places = places or self._out(ent, "located_in")
        holds = any(r["type"] in ("located_in", "measures") and r.get("to_entity") == eid for r in ent.get("relations") or [])
        self._under(eid, name, "inside", name, direct="same")
        for pid, pname in [] if holds else self._out(ent, "part_of"):  # the other rooms of a house say little about this one
            self._under(pid, pname, "beside", pname, direct="whole", limit=MOST_BESIDE)
            for i, (e, thing, n, why, _) in list(self.leaves.items()):
                if why == "whole" and thing == pid:
                    self.leaves[i] = (e, thing, n, why, name)  # it says what is part of it, not what it is part of
        asked = 0
        for row in self._impact(eid, "upstream"):
            i = str(row["id"])
            if self._is_reading(row):
                self.leaves.setdefault(i, (row, None, short(row.get("name")), "depends_on", name))
            elif i not in self.things and (asked := asked + 1) <= MOST_UP:
                self._under(i, short(row.get("name")), "depends_on", name, depth=1)
        for pid, pname in places[:1]:
            self._under(pid, pname, "place", pname)
        self._dependents(eid, name)
        order = sorted(self.leaves.items(), key=lambda kv: Near("", "", None, None, "", kv[1][3]).rank)
        room = MOST - min(len(self.known), MOST // 2)
        near = self._tagged(order[:room])
        near = (near + [n for n in self.known.values() if n.tag not in {x.tag for x in near}])[:MOST]
        notes = []
        if asked > MOST_UP or len(order) > room or len(self.known) > MOST - min(len(order), room):
            notes.append("there is more around it than is looked at here")
        if self.failed:
            notes.append(f"what it depends on, and what depends on it, isn't known: {self.failed}"[:300])
        return Surroundings(places[0][1] if places else None, tuple(near), tuple(notes), self.failed is None)

    def _dependents(self, eid: str, name: str) -> None:
        """What a failure here reaches: only the readings an alarm watches there, since there can be a great many."""
        for row in self._impact(eid, "downstream"):
            i = str(row["id"])
            if i in self.things:
                continue
            for a in self.ours.get(i, []):
                for role, tag in a.tags.items():
                    if tag in self.watched:
                        called = a.name or short(row.get("name"))
                        self.known.setdefault(tag, Near(tag, role, a.units.get(tag), i, called, "dependent", name))

    def _tagged(self, leaves: list[tuple[str, tuple[dict[str, Any], str | None, str, str, str]]]) -> list[Near]:
        """Those that have a tag in the historian. Lattice gives an entity's identifiers one at a time."""
        with ThreadPoolExecutor(8) as pool:
            fulls = list(pool.map(lambda leaf: self._get(leaf[0]), leaves))
        out = []
        for (_, (row, thing, name, why, of)), full in zip(leaves, fulls, strict=True):
            if tag := self.reader._tag(full):
                attrs = row.get("attributes") or {}
                role = str(attrs[self.reader.cfg.role_attribute])
                called = row.get("name")
                at, words = site_of(called), said(attrs)
                out.append(Near(tag, role, attrs.get("unit"), thing, name, why, of, short(called), site=at, words=words))
        return out
