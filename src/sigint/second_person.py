"""A second person before an important alarm is turned off (areed145/relay#748).

The quickest way around a protection is a setting. So a site lists the alarms that one person can't turn off, in its setup or in
the alarm records file::

    second_person:
      alarms: [gas-high, "lightning-*"]    # alarm records, or alarms as GET /ops/site-alarms names them, with wildcards
      longest: 24h                         # how long one may be off, or have a looser limit, before it is agreed again

Nothing is listed unless a site says so. Then:

* **A change that weakens a listed alarm waits.** Two people have to want it: whoever asked, and someone else who may set alarms
  up. An agent or a service may ask, and then two people agree. Until then the alarm is as it was. A change that doesn't weaken
  it is made at once.
* **It says who, why and until when.** ``weakened`` has that on the alarm for as long as it is off or looser than the site has it.
* **It comes back by itself** at ``until``. To keep it off for longer, somebody asks again, and somebody else agrees again.
* **Whoever turned it off turns it on again.** Anyone else says ``override`` and why, and the first person is named in the event.

What goes around an alarm's own settings is held to the same: a setup that leaves a listed alarm out, loosens it or takes it off
the list waits too, and its asset and monitors can't be paused, tuned or removed by themselves. Whoever can edit the files on the
server, or its state store, isn't stopped. This is no physical lock, and it never replaces a site's own lockout/tagout.
"""

from __future__ import annotations

import fnmatch
import json
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from typing import Any

import pandas as pd

from .alarm_records import check_duration
from .state import StateStore

LONGEST = "24h"
WAITS = pd.Timedelta("24h")  # a change that nobody answered for this long lapses
SLACK = pd.Timedelta("5min")  # the clock of whoever asks may be off
LONG = 500  # characters in a reason


@dataclass(frozen=True)
class SecondPerson:
    """The alarms that it takes two people to weaken, and for how long at most."""

    alarms: tuple[str, ...] = ()
    longest: str = LONGEST

    @classmethod
    def parse(cls, given: Any, what: str = "second_person") -> SecondPerson:
        if given is None:
            return cls()
        if not isinstance(given, dict) or set(given) - {"alarms", "longest"}:
            raise ValueError(f"{what} takes alarms and longest, such as {{alarms: [gas-high], longest: 24h}}, not {given!r}")
        alarms, longest = given.get("alarms") or [], given.get("longest") or LONGEST
        if not isinstance(alarms, list) or not all(isinstance(x, str) and x.strip() for x in alarms):
            raise ValueError(f"{what}.alarms must be a list of names, such as [gas-high], not {alarms!r}")
        check_duration(f"{what}.longest", longest)
        return cls(tuple(alarms), str(longest))

    def lists(self, *names: str | None) -> bool:
        return any(n is not None and fnmatch.fnmatchcase(n, p) for n in names for p in self.alarms)


class Listed(LookupError):
    """Something that one person can't do by themselves to what an alarm on the list is watched with."""


def person(name: str | None) -> str | None:
    """A person by the name they are compared by, or None for an agent, a service or nobody in particular."""
    said = (name or "").strip().casefold()
    return None if said in ("", "api") or said.partition(":")[0].strip() in ("agent", "service") else said


def weaker(monitor: str, was: dict[str, Any] | None, now: dict[str, Any] | None) -> bool:
    """Whether an alarm with the settings ``now`` would miss something that it told of as it ``was``. None is off."""
    if was is None or now is None:
        return was is not None

    def time(given: dict[str, Any], k: str) -> pd.Timedelta:
        return pd.Timedelta(str(given[k])) if given.get(k) else pd.Timedelta(0)

    low, high = (was.get("low"), now.get("low")), (was.get("high"), now.get("high"))
    return bool(
        (low[0] is not None and (low[1] is None or low[1] < low[0]))
        or (high[0] is not None and (high[1] is None or high[1] > high[0]))
        or time(now, "on_delay") > time(was, "on_delay")
        or time(now, "silent_after") > time(was, "silent_after")
        or (monitor.startswith("forecast:") and time(now, "horizon") < time(was, "horizon"))
    )


def time_of(until: Any, longest: str | None = None, now: pd.Timestamp | None = None) -> str | None:
    """When a change is over, as it is kept. ``ValueError`` when nobody could tell, when it is past, or when it is further off
    than ``longest``. Without an ``until`` it is as long as it may be."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC")
    most = now + pd.Timedelta(longest) if longest else None
    if until is None:
        return _iso(most) if most is not None else None
    try:
        end = pd.Timestamp(until)
    except (TypeError, ValueError):
        end = pd.NaT
    if end is pd.NaT or end.tzinfo is None:
        raise ValueError(f"until must be a time with its zone, such as 2026-12-29T18:00:00Z, not {until!r}")
    if end <= now:
        raise ValueError(f"until is in the past: {until}")
    if most is not None and end > most + SLACK:
        raise ValueError(f"this alarm can be off, or looser, for {longest} at most, and then it is agreed again")
    return _iso(end)


def _iso(t: pd.Timestamp) -> str:
    return str(t.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ"))


def now_iso() -> str:
    return _iso(pd.Timestamp.now(tz="UTC"))


def over(until: str | None, now: pd.Timestamp | None = None) -> bool:
    return until is not None and pd.Timestamp(until) <= (now if now is not None else pd.Timestamp.now(tz="UTC"))


@dataclass
class WaitingChange:
    """A change that weakens a listed alarm, until enough people want it."""

    id: str
    what: str  # site-alarm, alarm or setup: what ``target`` is the id of
    target: str
    change: dict[str, Any] | None  # what was sent; None takes it away
    by: str
    at: str
    alarms: list[dict[str, Any]] = field(default_factory=list)  # the listed ones it weakens
    why: str = ""
    until: str | None = None  # when the alarm comes back. None for an alarm or a setup that is changed for good
    version: int | None = None  # of the target, which mustn't have changed since
    was: str | None = None  # a setup has no version: what it was, in short
    site: str | None = None
    agreed: list[str] = field(default_factory=list)
    told: bool = False  # whether Relay was told that it waits

    @property
    def lapses(self) -> str:
        end = pd.Timestamp(self.at) + WAITS
        return _iso(min(end, pd.Timestamp(self.until)) if self.until else end)

    @property
    def needs(self) -> int:
        """How many more people have to agree."""
        return 2 - len({p for p in map(person, [self.by, *self.agreed]) if p})

    def to_dict(self) -> dict[str, Any]:
        """What a screen needs. A setup is too long to read there, and is another's to see, so only its alarms are named."""
        d = {k: v for k, v in asdict(self).items() if k not in ("was", "told")}
        if self.what == "setup":
            d["change"] = None if self.change is None else {}
        return d | {"takes_away": self.change is None and self.what != "site-alarm", "lapses": self.lapses, "needs": self.needs}


class Waiting:
    """The changes that wait, in a state store namespace."""

    def __init__(self, store: StateStore) -> None:
        self.store = store

    def kept(self) -> list[WaitingChange]:
        names = {f.name for f in fields(WaitingChange)}
        raws = [raw for k in self.store.keys() if (raw := self.store.get(k)) is not None]
        rows = [WaitingChange(**{k: v for k, v in json.loads(raw).items() if k in names}) for raw in raws]
        return sorted(rows, key=lambda w: (w.at, w.id))

    def all(self) -> list[WaitingChange]:
        return [w for w in self.kept() if not over(w.lapses)]

    def get(self, change_id: str) -> WaitingChange:
        found = next((w for w in self.all() if w.id == change_id), None)
        if found is None:
            raise KeyError(f"no change {change_id!r} is waiting: it was answered, or it lapsed")
        return found

    def on(self, what: str, target: str) -> WaitingChange | None:
        return next((w for w in self.all() if (w.what, w.target) == (what, target)), None)

    def put(self, w: WaitingChange) -> None:
        self.store.put(w.id, json.dumps(asdict(w)).encode())

    def drop(self, w: WaitingChange) -> None:
        self.store.delete(w.id)


def new_id() -> str:
    return f"change_{uuid.uuid4().hex[:12]}"


Say = Callable[[str, dict[str, Any], list[str], str], None]  # a kind, its data, the Lattice ids, and what ties it to others
