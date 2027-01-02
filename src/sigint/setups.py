"""Setups: what each site adds to this Sigint, given over the API instead of files (areed145/relay#115).

``PUT /ops/setups/<site>`` takes a site's assets and alarm records, in the shapes of the ``SIGINT_LATTICE_ASSETS`` and
``SIGINT_ALARMS`` files, keeps them in the state store, reads the assets from Lattice there and then, and needs no
restart. Sending a site's setup again replaces it whole: an asset that was left out is paused, never deleted, and
sending the same one twice changes nothing::

    {"namespace": "house", "tag_scheme": "tag",
     "assets": [{"entity": "element=hewie/freezer", "id": "freezer", "limits": {"temp_f": {"high": 15}}}],
     "records": [{"id": "freezer-warm", "match": {"monitor": "limits:temp_f"}, "response": "..."}]}

The files still work, and their alarm records come first. A setup's records judge only that site's own assets, so two
sites can each say what ``limits:temperature`` means. Where Lattice is, and the token for it, stay on this side
(``LATTICE_URL`` and ``LATTICE_TOKEN``, or the assets file's): a setup can't send the token somewhere else.

A setup may list the alarms that it takes two people to turn off (``second_person``, :mod:`sigint.second_person`).

An alarm that a person makes on its own (:mod:`sigint.single_alarms`) is kept beside the setups, never in one, so sending
a site's setup again leaves it as it is.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields, replace
from typing import Any

import pandas as pd

from . import conditions, story, things
from .alarm_records import ALARM, AlarmBook, AlarmRecord, check_one_unit, current
from .alarm_records import check_duration as _duration
from .around import Around, Near, Surroundings
from .assets import Asset, AssetRegistry
from .events import EventRecord
from .historians import named_in
from .lattice_assets import Fetch, LatticeAssetConfig, LatticeAssets, forecasts_of, names, ref_of
from .modes import Modes, things_of
from .second_person import (
    LONG,
    SLACK,
    Listed,
    Say,
    SecondPerson,
    Waiting,
    WaitingChange,
    new_id,
    now_iso,
    over,
    person,
    time_of,
    weaker,
)
from .single_alarms import STAGE, check_stage, key_of, known, lasting, same_news, setup_of, stage_of, tidy, until_of, whose
from .site_alarms import Changes, Kept, Watched, came_with, own_of, settings_in, still, words_of
from .site_alarms import tidy as tidy_change
from .state import MemoryStore, StateStore, make_store

log = logging.getLogger("sigint.setups")
TWO = "second_person"
FILE = "records-file"  # the key that its list is remembered by
LOOKS = ("namespace", "tag_scheme", "role_attribute", "historian", "exercise")  # what every asset of a setup is read by
CHANGE_WAIT = 5.0  # seconds a change to an alarm waits for the run that has its asset
_SITE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_MATCH = ("asset", "monitor", "entity", "detection", "kind", "name")  # what an alarm record can match on, and its summary name
_RECORD_KEYS = {f.name for f in fields(AlarmRecord)} - {"klass", "setup"} | {"class"}


@dataclass
class Setup:
    """A site's setup as it is kept, or an alarm's: then ``site`` is ``alarm:<id>`` and ``alarm`` is what was sent."""

    site: str
    setup: dict[str, Any]
    at: str
    seq: int
    version: int = 1
    alarm: dict[str, Any] | None = None
    by: str | None = None  # who saved it, when it says

    def to_dict(self) -> dict[str, Any]:
        return {"site": self.site, "at": self.at, "by": self.by, "setup": self.setup}


def records_of(site: str, setup: dict[str, Any]) -> list[AlarmRecord]:
    """A setup's alarm records, or ``ValueError`` naming the one that can't work: it would otherwise fail only when its
    alarm goes off."""
    out: list[AlarmRecord] = []
    for i, r in enumerate(setup.get("records") or []):
        if not isinstance(r, dict) or not r.get("id") or not isinstance(r["id"], str):
            raise ValueError(f"records[{i}] needs an id")
        r = current(r)
        if unknown := sorted(set(r) - _RECORD_KEYS):
            raise ValueError(f"alarm record {r['id']!r} has no {', '.join(unknown)}")
        what, match = f"alarm record {r['id']!r}", r.get("match")
        if not isinstance(match, dict) or not match or not all(
            isinstance(v, str) and v for k, v in match.items() if not (k == "monitor" and isinstance(v, list))
        ):
            raise ValueError(f"{what} needs a match, such as {{monitor: 'limits:temperature'}}")
        if unknown := sorted(set(match) - set(_MATCH)):
            raise ValueError(f"{what} can't match on {', '.join(unknown)}: it takes {', '.join(_MATCH)}")
        if r.get("modes") is not None and not isinstance(r["modes"], list):
            raise ValueError(f"{what}: modes must be a list of names, such as [away], not {r['modes']!r}")
        rec = AlarmRecord.from_dict(r)
        rec.setup = site
        out.append(rec)
    ids = [r.id for r in out]
    if len(ids) != len(set(ids)):
        raise ValueError("alarm record ids must be unique")
    check_one_unit(out)
    return out


def _ids(assets: list[dict[str, Any]]) -> list[str]:
    """The asset ids that entries give outright; a select's is a pattern."""
    return [a["id"] for a in assets if a.get("id") and not a.get("select")]


def _check_assets(assets: list[dict[str, Any]]) -> None:
    """What Sigint finds out only once it fits the monitors, which is too late: the old ones are gone by then."""
    ids = _ids(assets)
    if bad := [i for i in ids if not isinstance(i, str)]:
        raise ValueError(f"an asset's id must be text, not {bad[0]!r}")
    if len(ids) != len(set(ids)):
        raise ValueError("asset ids must be unique")
    for a in assets:
        for what in ("limits", "forecast"):
            for role, given in (a.get(what) or {}).items():
                where, lim = f"{what}.{role}", given or {}
                if what == "limits" and (unknown := sorted(set(lim) - {"low", "high", "on_delay", "silent_after", "holds"})):
                    keys = "low, high, on_delay, silent_after and holds"
                    raise ValueError(f"{where} has no {', '.join(unknown)}: it takes {keys}")
                for k in ("low", "high"):
                    v = lim.get(k)
                    if v is not None and (isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v)):
                        raise ValueError(f"{where}.{k} must be a number, not {v!r}")
                if lim.get("on_delay"):
                    _duration(f"{where}.on_delay", lim["on_delay"], least=0)
                if lim.get("silent_after"):
                    _duration(f"{where}.silent_after", lim["silent_after"])


def _check_change(monitor: str, own: Watched, changes: Changes, change: dict[str, Any]) -> None:
    """Refuse a change that leaves an alarm nobody could judge by, one that is off too: it may be on again later."""
    kind, _, role = monitor.partition(":")
    for k in ("on_delay", "silent_after"):
        if k in change:
            _duration(k, change[k], least=0 if k == "on_delay" else 1e-3)
    now = own.changed(changes | {monitor: change})
    if not role:
        return
    others = own.changed({m: c for m, c in changes.items() if m != monitor}).alarms()
    given = (others.get(monitor) or {}) | settings_in(change)
    _check_assets([{"forecast" if kind == "forecast" else "limits": {role: given}}])
    low, high = given.get("low"), given.get("high")
    if low is not None and high is not None and low >= high:
        raise ValueError(f"low must be below high, not {low} and {high}")
    if kind == "forecast":
        forecasts_of({"forecast": {role: given}})
    forecasts_of({"forecast": now.forecast})


def _lately(source: Any, tags: list[str], now: Any) -> dict[str, dict[str, Any]]:
    """Each tag's newest reading, its range in the last day, and whether it was ``only`` 0 or 1. One that said nothing in
    the last day has only its newest reading, if the source can say what that was."""
    from .runner import read_history

    end = pd.Timestamp(now) if now is not None else pd.Timestamp.now(tz="UTC")

    def of(frame: pd.DataFrame, tag: str) -> pd.Series:
        s = pd.to_numeric(frame[tag], errors="coerce") if tag in frame else pd.Series(dtype=float)
        return s[s.abs() < math.inf].dropna().sort_index()

    day = read_history(source, tags, since="1D", until=end)
    out: dict[str, dict[str, Any]] = {}
    for tag in tags:
        if len(s := of(day, tag)):
            out[tag] = {"now": float(s.iloc[-1]), "at": pd.Timestamp(s.index[-1]).isoformat(), "low": float(s.min()),
                        "high": float(s.max()), "only": bool(s.isin([0, 1]).all())}  # fmt: skip
    last, quiet = getattr(source, "last", None), [t for t in tags if t not in out]
    if last is not None and quiet:
        older = last(quiet, end)
        for tag in quiet:
            if len(s := of(older, tag)):
                v = float(s.iloc[-1])
                out[tag] = {"now": v, "at": pd.Timestamp(s.index[-1]).isoformat(), "only": v in (0, 1)}
    return out


def _stored(store: StateStore) -> list[Setup]:
    raws = list(store.items().values())
    return sorted((_read(raw) for raw in raws), key=lambda s: s.seq)


def _read(raw: bytes) -> Setup:
    """What was kept, without anything a newer Sigint added, so that going back to this one doesn't lose the rest."""
    names = {f.name for f in fields(Setup)}
    kept = Setup(**{k: v for k, v in json.loads(raw).items() if k in names})
    if kept.alarm and isinstance(kept.alarm.get("limit"), dict):  # one saved before a limit held (areed145/conn#62)
        for asset in kept.setup.get("assets") or []:
            asset["limits"] = {role: lasting(lim) for role, lim in asset["limits"].items()}
    kept.setup = _current(kept.setup)
    if kept.alarm:
        kept.alarm = current(kept.alarm)
    return kept


def _current(setup: dict[str, Any]) -> dict[str, Any]:
    """A setup with the names used now in its records. One that isn't a record is left for :func:`records_of` to refuse."""
    records = setup.get("records")
    if not isinstance(records, list):
        return setup
    return setup | {"records": [current(r) if isinstance(r, dict) else r for r in records]}


def _edited(alarm: dict[str, Any], was: dict[str, Any] | None) -> dict[str, Any]:
    """An alarm sent back with both names of its level, as :func:`_shown_alarm` gives it, where only one was changed: without
    the one that is still as it ``was``."""
    new, old, kept = alarm.get("consequence_level"), alarm.get("severity"), (was or {}).get("consequence_level")
    if None in (new, old, kept) or new == old or kept not in (new, old):
        return alarm
    return {k: v for k, v in alarm.items() if k != ("severity" if old == kept else "consequence_level")}


def _shown_alarm(alarm: dict[str, Any] | None) -> dict[str, Any] | None:
    """An alarm as the API gives it, with ``severity`` beside ``consequence_level`` until no caller reads the old name: a
    screen that found neither would send the alarm back with another one."""
    return alarm | {"severity": alarm["consequence_level"]} if alarm and "consequence_level" in alarm else alarm


def _is_agent(by: str | None) -> bool:
    return (by or "").strip().lower().partition(":")[0].strip() == "agent"


def _not_an_agent(by: str | None) -> None:
    if _is_agent(by):
        raise PermissionError(f"{by} is an agent, and what a site watches is a person's to change")


def _drafts_only(by: str | None, only_drafts: bool, *alarms: dict[str, Any] | None) -> None:
    """Refuse a change by someone who may only draft, when the alarm isn't a draft before it and after it."""
    if (only_drafts or _is_agent(by)) and any(a is not None and stage_of(a) != "draft" for a in alarms):
        raise PermissionError(f"{by} may only change a draft: turning an alarm on, or changing one that runs, is for a person "
                              "who may set alarms up")


class Stale(LookupError):
    """A change to a version that isn't the current one: someone else changed it first."""


def alarm_book(state_url: str | None, path: str | None = None) -> AlarmBook:
    """The alarm records of the file (``path`` or ``$SIGINT_ALARMS``), then those of every stored setup and alarm."""
    kept = [s for ns in ("setups", "alarms") for s in _stored(make_store(state_url, namespace=ns))]
    changes = _changes(make_store(state_url, namespace="alarm_changes"))
    return _extend(AlarmBook.load(path), kept, AssetRegistry.from_url(state_url), changes)


def _stored_changes(store: StateStore) -> list[Kept]:
    """What people changed about the alarms a site came with, as it is kept, without anything a newer Sigint added."""
    names = {f.name for f in fields(Kept)}
    raws = [raw for _, raw in sorted(store.items().items())]
    return [Kept(**{k: v for k, v in json.loads(raw).items() if k in names}) for raw in raws]


def _changes(store: StateStore) -> list[Kept]:
    """The same as it counts now: a change whose time is up is taken back."""
    return [replace(k, change=None) if over(k.until) else k for k in _stored_changes(store)]


def _watched_by(entry: dict[str, Any]) -> Watched:
    """What an entry of a setup has its asset watched by."""
    limits, forecast = ({str(r): dict(v or {}) for r, v in (entry.get(k) or {}).items()} for k in ("limits", "forecast"))
    return Watched(limits, forecast, entry.get("conditions"))


def _entry_of(setup: dict[str, Any], asset_id: str) -> dict[str, Any] | None:
    entries = setup.get("assets") or []
    if str(setup.get("id") or "").startswith(ALARM):
        return entries[0] if entries else None
    return next((e for e in entries if e.get("id") == asset_id and not e.get("select")), None)


def _follows(monitor: str, changed: str) -> bool:
    """Whether a change to one alarm is one to the other: a forecast can take its limit from the limit's alarm."""
    return monitor == changed or f"limits:{monitor.removeprefix('forecast:')}" == changed


def _digest(setup: dict[str, Any] | None) -> str:
    return hashlib.sha256(json.dumps(setup, sort_keys=True, default=str).encode()).hexdigest()


class _Lists:
    """Which alarms take two people: by the records file's list, and that of each site's setup."""

    def __init__(self, book: AlarmBook, sites: dict[str, SecondPerson], guessed: bool = False) -> None:
        self.book, self.sites, self.guessed = book, sites, guessed  # guessed: the file had a list, and can't be read now
        self.file: SecondPerson = book.second_person or SecondPerson()

    def __bool__(self) -> bool:
        return bool(self.file.alarms or any(s.alarms for s in self.sites.values()))

    def site_of(self, a: Asset) -> str | None:
        return self.book.site(a.id, self._tags(a)) if self.book.site else a.source.get("setup")

    @staticmethod
    def _tags(a: Asset) -> list[str]:
        return list(a.tags.values()) or list(((a.source.get("own") or {}).get("tags") or {}).values())

    def longest(self, a: Asset, monitor: str) -> str | None:
        """How long this alarm may be off or looser before it is agreed again. None when one person may do it. The setup it came
        with has a say, and the site it is about, and the one that its tags name."""
        if not self:
            return None
        record = self.book.find(**_about(a, monitor))
        names = (record.id if record else None, f"{a.id}:{monitor}")
        where = {a.source.get("setup"), self.site_of(a), *(t.partition("/")[0] for t in self._tags(a) if "/" in t)}
        said = [s for s in (self.file, *(x for site, x in self.sites.items() if site in where)) if s.lists(*names)]
        return min((s.longest for s in said), key=pd.Timedelta, default=None)


def _about(a: Asset, monitor: str) -> dict[str, Any]:
    return {"asset": a.id, "monitor": monitor, "entity": a.entity, "detection": "", "name": a.name}


def _extend(book: AlarmBook, setups: list[Setup], registry: AssetRegistry, changes: list[Kept]) -> AlarmBook:
    def owner(asset_id: str) -> str | None:
        a = registry.get(asset_id)
        return a.source.get("setup") if a is not None else None

    sites = {s.site for s in setups if not s.site.startswith(ALARM)}

    def site(asset_id: str, tags: list[str]) -> str | None:
        """The asset's own site, else the one whose setup it came with, else the one its tags name (``<site>/<ref>``). That
        one must have a setup, since other historians have a slash in their tags too."""
        a = registry.get(asset_id)
        if a is not None and (mine := a.source.get("site") or (own if (own := a.source.get("setup")) in sites else None)):
            return str(mine)
        named = {t.partition("/")[0] for t in tags if "/" in t}
        return named.pop() if len(named) == 1 and named <= sites else None

    records = [r for r in book.records if r.setup is None]
    for s in setups:
        try:
            records += records_of(s.site, s.setup)
        except (TypeError, ValueError) as e:  # kept by another version: the other sites' alarms still have to go out
            log.error("the alarm records of %s are left out: %s", whose(s.site), e)
    book.owner, book.records, book.words, book.site = owner, records, words_of(changes, owner), site
    return book


class Setups:
    """Every site's setup and every alarm made on its own: their assets kept in step with Lattice, and their records in
    the books alarms are judged by."""

    def __init__(self, state_url: str | None, registry: AssetRegistry, monitor_store: StateStore, fetch: Fetch | None = None):
        self.registry, self.monitors, self.fetch = registry, monitor_store, fetch
        self.store = make_store(state_url, namespace="setups")
        self.alarm_store = make_store(state_url, namespace="alarms")
        self.change_store = make_store(state_url, namespace="alarm_changes")  # to the alarms a site came with
        self.modes = Modes.from_url(state_url)
        self.waiting = Waiting(make_store(state_url, namespace="waiting_changes"))  # for a second person
        self.say: Say | None = None  # publishes what became of an alarm or a change, in the process that can
        self.file_list = make_store(state_url, namespace="second_person")  # how long the records file's list lets one be off
        self.gone = make_store(state_url, namespace="alarms_gone")  # the last version of each alarm taken away
        # the books in use in this process, brought up to date with each change
        self.books: Callable[[], list[AlarmBook]] = lambda: []
        self.historians: set[str] = set()  # those a setup can name, beside the one that everything else is read from
        self.on_change: Callable[[], None] = lambda: None  # called when a setup was sent or taken away
        self.lattice: LatticeAssetConfig | None = None  # the assets file's, for where Lattice is
        self._readers: dict[str, tuple[dict[str, Any], LatticeAssets]] = {}
        self._around = Around()
        self._things = things.EntityReader()
        self._lock = threading.RLock()

    def all(self) -> list[Setup]:
        return _stored(self.store)

    def _kept(self) -> list[Setup]:
        """Each site's setup, then each alarm made on its own."""
        return self.all() + _stored(self.alarm_store)

    def get(self, site: str, only: Iterable[str] | None = None) -> Setup:
        """A site's setup. ``only`` has the sites of a caller for exercises, who gets that of an exercise there."""
        raw = self.store.get(site)
        kept = _read(raw) if raw is not None else None
        if kept is None or (only is not None and (site not in only or kept.setup.get("exercise") is not True)):
            raise KeyError(f"no setup for site {site!r}")
        return kept

    def _for_exercise(self, site: str, only: Iterable[str], setup: dict[str, Any], others: list[Setup]) -> None:
        """Refuse whoever is for exercises, ``only`` at some sites, anything but the setup of an exercise at one of those, in a
        project of its own and with readings of its own."""
        old = next((s for s in others if s.site == site), None)
        if site not in only:
            raise PermissionError(f"this token is for the exercises at {', '.join(only)}, not for {site}")
        if setup.get("exercise") is not True or (old is not None and old.setup.get("exercise") is not True):
            raise PermissionError(f"this token is for exercises, and this setup of {site} isn't one's")
        own = self.lattice.namespace if self.lattice else os.environ.get("LATTICE_NAMESPACE", "home")
        real = [s for s in others if s.site not in only or s.setup.get("exercise") is not True]
        taken = {str(s.setup.get("namespace") or "home") for s in real if not s.site.startswith(ALARM)}
        space = str(setup.get("namespace") or "home")
        if old is None or space != old.setup.get("namespace"):  # else an alarm that a person made is about this exercise
            taken |= {str(s.setup.get("namespace") or "home") for s in real}
        if space in {"home", own, *taken}:
            raise PermissionError(f"this token is for exercises, and {space} is another site's project")
        said = {str(a["site"]) for a in setup.get("assets") or [] if a.get("site")}  # the site its alerts are about
        if away := sorted(said - (set(only) - {s.site for s in real})):
            raise PermissionError(f"this token is for exercises, and {', '.join(away)} isn't one it may speak for")
        historian = named_in(setup)
        if historian is None:
            raise PermissionError(f"this token is for exercises, so {site}'s setup says which historian has its readings")
        if historian not in self.historians or any(historian == named_in(s.setup) for s in real):
            raise PermissionError(f"this token is for exercises, and {historian} isn't a historian of one")

    def read_from(self) -> dict[str, str | None]:
        """Each site that has a setup, and the historian it names."""
        return {s.site: named_in(s.setup) for s in self.all()}

    def _check_historian(self, setup: dict[str, Any]) -> None:
        name = named_in(setup)
        if name is not None and name not in self.historians:
            has = f"it has {', '.join(sorted(self.historians))}" if self.historians else "it has none beside its own"
            raise ValueError(f"this Sigint's file names no historian {name!r}: {has}")

    def _reader(self, site: str, setup: dict[str, Any]) -> LatticeAssets:
        """What reads a site's assets. It is kept while the setup stays the same, so it knows when it last did."""
        kept = self._readers.get(site)
        if kept is None or kept[0] != setup:
            url = self.lattice.url if self.lattice else os.environ.get("LATTICE_URL")
            if not url and setup.get("assets"):
                raise LookupError("this Sigint doesn't know where Lattice is: set LATTICE_URL")
            token = self.lattice.token if self.lattice else os.environ.get("LATTICE_TOKEN")
            try:
                cfg = LatticeAssetConfig.parse(setup, whose(site), url or "", token, namespace=setup.get("namespace"))
            except (AttributeError, TypeError) as e:  # something in it is not the shape it should be
                raise ValueError(f"{whose(site)} has the wrong shape: {e}") from e
            _check_assets(cfg.assets)
            if setup.get("refresh"):
                _duration("refresh", setup["refresh"])
            reader = LatticeAssets(cfg, self.registry, self.monitors, fetch=self.fetch, setup=site,
                                   holder=lambda a: self.holder(a, site), changes=lambda a: self.changes_to(a, site),
                                   practice=self._strange if setup.get("exercise") is True else None)  # fmt: skip
            kept = (setup, reader)
        return kept[1]

    def _strange(self, site: str, tags: Iterable[str], joined: bool) -> list[str]:
        """The tags that an exercise at ``site`` may not watch: those of another site. Where an asset joins conditions, each tag
        says which historian it is read from, so all of them name this one."""
        others = {s.site for s in self.all()} - {site}
        return [t for t in tags if (t.partition("/")[0] != site if joined else "/" in t and t.partition("/")[0] in others)]

    def _practices(self, site: str | None) -> bool:
        return site is not None and (raw := self.store.get(site)) is not None and _read(raw).setup.get("exercise") is True

    def holder(self, a: Asset, site: str | None, practice: bool | None = None) -> str | None:
        """Who else has an asset, or None when ``site`` (None: the assets file) may take it: it is new, its own,
        or whoever it came from no longer names it. One that didn't come from Lattice is a person's, paused or not. An
        exercise (``practice``) never takes over another's, whose history would be lost."""
        other = a.source.get("setup")
        if other == site:
            return None
        if self._practices(site) if practice is None else practice:
            return whose(other) if other else "this Sigint's own assets"
        if other is not None:
            entries = [e for s in self._kept() if s.site == other for e in s.setup.get("assets") or []]
            if a.dropped:  # its select no longer finds it: it may have moved to another site's
                entries = [e for e in entries if not e.get("select")]
            named = names(entries, a)
            return whose(other) if named else None
        if a.source.get("lattice") and not (self.lattice and names(self.lattice.assets, a)):
            return None  # from an assets file that no longer names it
        return "this Sigint's own assets"

    def _taken(self, site: str, setup: dict[str, Any], records: list[str], others: list[Setup]) -> None:
        """Refuse an id that someone else has: ``LookupError`` says who."""
        ids = {i: "this Sigint's own assets" for i in _ids(self.lattice.assets if self.lattice else [])}
        ids |= {i: whose(s.site) for s in others if s.site != site for i in _ids(s.setup.get("assets") or [])}
        for i in _ids(setup.get("assets") or []):
            old = self.registry.get(i)
            if had := ids.get(i) or (self.holder(old, site, setup.get("exercise") is True) if old is not None else None):
                raise LookupError(f"asset {i!r} is already in {had}")
        try:
            books = self.books() or [AlarmBook.load()]
        except Exception as e:  # not there, or not YAML
            raise LookupError(f"this Sigint can't read its alarm records file: {e}") from e
        taken = {r.id: "the alarm records file" for b in books for r in b.records if not r.setup}
        taken |= {r["id"]: whose(s.site) for s in others if s.site != site for r in s.setup.get("records") or []}
        for r in records:
            if r in taken:
                raise LookupError(f"alarm record {r!r} is already in {taken[r]}")

    @contextmanager
    def _turn(self, wait: float) -> Iterator[bool]:
        """One change at a time. The scheduler doesn't wait for one: monitoring goes first."""
        got = self._lock.acquire(timeout=wait)
        try:
            yield got
        finally:
            if got:
                self._lock.release()

    def put(self, site: str, setup: dict[str, Any], dry_run: bool = False, by: str | None = None,
            only: Iterable[str] | None = None, why: str = "", agreed: WaitingChange | None = None) -> dict[str, Any]:  # fmt: skip
        """Use this setup for a site, in place of the one it had, and read its assets. ``dry_run`` only checks it. ``only``
        has the sites of a caller for exercises. One that weakens an alarm on a list waits for a second person, unless it is
        what was ``agreed``."""
        _not_an_agent(by)
        if not _SITE.fullmatch(site):
            raise ValueError(f"site {site!r} must be lowercase letters, digits, '-' or '_'")
        setup = _current(setup)
        with self._lock:
            others = self._kept()
            if only is not None:
                self._for_exercise(site, only, setup, others)
            self._check_historian(setup)
            SecondPerson.parse(setup.get(TWO))
            reader, records = self._reader(site, setup), records_of(site, setup)
            try:
                self._taken(site, setup, [r.id for r in records], others)
            except LookupError as e:
                if only is None:
                    raise
                log.warning("%s's setup of %s was refused: %s", by, site, e)  # it can name another site's
                raise LookupError("an id in it is taken already. Sigint's log says which") from e
            for b in self.books() or [AlarmBook.load()]:  # the file's records are for every site's assets
                check_one_unit([*(r for r in b.records if not r.setup), *records])
            old = next((s for s in others if s.site == site), None)
            changed = old is None or old.setup != setup
            out: dict[str, Any] = {"site": site, "changed": changed, "records": [r.id for r in records], "assets": [],
                                   "warnings": []}  # fmt: skip
            hit = self._loosened(site, old.setup, setup) if old and changed and agreed is None else []
            if hit:
                out["warnings"].append(f"it waits for a second person, since it weakens {', '.join(x['name'] for x in hit)}")
            if dry_run:
                return out | ({"waits": True} if hit else {})
            if hit and old:
                asked = self._ask("setup", site, setup, hit, by, why, None, site=site, was=_digest(old.setup))
                return out | {"changed": False, "asked": True, "waiting": asked.to_dict()}
            if changed:
                self._keep(self.store, site, setup, old, others, reader, by=by)
            self._readers.setdefault(site, (setup, reader))
            out |= self._read_now(reader)
            out["warnings"] += self._unknown(site, SecondPerson.parse(setup.get(TWO)))
            return out

    def _unknown(self, site: str, given: SecondPerson) -> list[str]:
        """A name on a site's list that no alarm has protects nothing, so it is said."""
        if not given.alarms:
            return []
        book = self._lists().book
        mine = [(a, m) for a in self.registry.all() if a.source.get("lattice") and not a.dropped for m in own_of(a).alarms()]
        lists = {p: _Lists(book, {site: SecondPerson((p,), given.longest)}) for p in given.alarms}
        return [f"second_person lists {p!r}, and no alarm here is called that" for p, x in lists.items()
                if not any(x.longest(a, m) for a, m in mine)]  # fmt: skip

    def _keep(self, store: StateStore, site: str, setup: dict[str, Any], old: Setup | None, others: list[Setup],
              reader: LatticeAssets, **more: Any) -> None:  # fmt: skip
        """Store a setup and put its records to use."""
        seq = old.seq if old else max((s.seq for s in others), default=0) + 1
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        store.put(site, json.dumps({"site": site, "setup": setup, "at": at, "seq": seq, **more}).encode())
        self._readers[site] = (setup, reader)
        self.on_change()
        self.refresh()

    def _read_now(self, reader: LatticeAssets) -> dict[str, Any]:
        """Bring a reader's assets in, and say what is wrong with any."""
        rows = reader.sync()
        warnings = [f"{r.get('asset') or r['entity']}: {r['note']}" for r in rows if r.get("note") and r["result"] != "paused"]
        return {"assets": rows, "warnings": warnings}

    def remove(self, site: str, by: str | None = None, only: Iterable[str] | None = None, why: str = "",
               agreed: WaitingChange | None = None) -> dict[str, Any]:  # fmt: skip
        """Take a site's setup away: its records go, and its assets are paused with their history kept. With an alarm on a list
        in it, that waits for a second person."""
        _not_an_agent(by)
        with self._lock:
            gone = self.get(site, only)
            if agreed is None and (hit := self._loosened(site, gone.setup, None)):
                asked = self._ask("setup", site, None, hit, by, why, None, site=site, was=_digest(gone.setup))
                return gone.to_dict() | {"asked": True, "waiting": asked.to_dict()}
            self._drop(self.store, site)
            return gone.to_dict()

    def _drop(self, store: StateStore, site: str) -> None:
        store.delete(site)
        self.on_change()
        self._readers.pop(site, None)
        for a in self.registry.all():
            if a.source.get("setup") == site and not a.dropped:
                self.registry.set_status(a.id, "paused", dropped=True)
        self.refresh()

    # -- one alarm on its own -------------------------------------------------------------------------------
    def alarms(self) -> list[dict[str, Any]]:
        """Every alarm made on its own, whether it is being watched, and whether it takes two people to weaken it."""
        lists = self._lists()
        return [self._listed(self._shown(s), lists) for s in _stored(self.alarm_store)]

    def alarm(self, alarm_id: str) -> dict[str, Any]:
        return self._listed(self._shown(self._alarm(alarm_id)), self._lists())

    def _listed(self, row: dict[str, Any], lists: _Lists) -> dict[str, Any]:
        a = self.registry.get(row["asset"]) if row["asset"] else None
        longest = next((t for m in own_of(a).alarms() if (t := lists.longest(a, m))), None) if a is not None else None
        waits = self.waiting.on("alarm", row["id"])
        return row | {"second_person": longest is not None, "waiting": waits.to_dict() if waits else None}

    def _alarm(self, alarm_id: str) -> Setup:
        raw = self.alarm_store.get(key_of(alarm_id))
        if raw is None:
            raise KeyError(f"no alarm {alarm_id!r}")
        return _read(raw)

    def _shown(self, s: Setup) -> dict[str, Any]:
        sent = s.alarm or {}
        head = {"id": s.site.removeprefix(ALARM), "version": s.version, "at": s.at, "by": s.by, "alarm": _shown_alarm(s.alarm),
                "stage": stage_of(sent)}
        if not s.setup["assets"]:
            blank = dict.fromkeys(("class", "priority", "asset", "entity", "name", "tag", "unit"))
            return head | blank | {"site": sent.get("site"), "status": "draft", "note": self._needs(head["id"], sent)}
        [entry], [record] = s.setup["assets"], records_of(s.site, s.setup)
        a = self.registry.get(entry["id"])
        why = ["what it watches is no longer in Lattice"] if a is not None and a.dropped else []
        if a is None:
            blank = dict.fromkeys(("entity", "name", "tag", "unit", "site"))
            watched = blank | {"status": "review", "note": "not read from Lattice"}
        else:
            tag = next(iter(a.tags.values()), "") if a.conditions else a.tags.get(sent.get("role"), "")
            watched = {"status": a.status, "entity": a.entity, "name": a.name, "tag": None if a.conditions else tag or None,
                       "unit": None if a.conditions else a.units.get(tag),
                       "site": a.source.get("site") or (tag.split("/", 1)[0] if "/" in tag else None),
                       "note": "; ".join(why + a.reasons)}  # fmt: skip
        if a is not None and a.conditions:
            stopped = a.status == "review" and not a.partly_watched  # what it last saw isn't so any more
            seen = (None if stopped else a.judged.get("conditions")) or conditions.leaves(a.conditions)
            watched["conditions"] = [c | ({"unit": a.units[c["tag"]]} if c.get("tag") in a.units else {}) for c in seen]
            if (a.status == "active" or a.partly_watched) and (quiet := conditions.silent(a.judged)):
                gone = []
                for c in quiet:
                    name = str(c.get("name") or c.get("entity") or c.get("place"))
                    what = name if c["role"].lower() in name.lower() else f"{name} {c['role']}"
                    gone.append(f"{what} since {c['at']}" if c.get("at") else what)
                note = "; ".join([*a.reasons, f"it can't tell: no reading of {', '.join(gone)}"])
                watched |= {"note": note, "unsure": True}
        if record.modes:
            back, doubt = self.modes.judged(record.modes, watched["site"], things=things_of(a))
            watched["suppressed"] = back
            if doubt:
                watched["note"] = "; ".join(x for x in (watched["note"], doubt) if x)
        if head["stage"] == "trial":
            end = until_of(sent)
            head["over"] = end is None or end <= pd.Timestamp.now(tz="UTC")
        return head | {"class": record.cls, "priority": record.priority, "asset": entry["id"], **watched}

    def _needs(self, alarm_id: str, alarm: dict[str, Any]) -> str:
        """What a draft still needs before it can be turned on, as far as anyone can say without asking Lattice."""
        try:
            setup = setup_of(alarm_id, alarm, self._where(), "draft")
            _check_assets(setup["assets"])
            records_of(key_of(alarm_id), setup)
        except (ArithmeticError, AttributeError, LookupError, TypeError, ValueError) as e:  # one draft can't hide the others
            return str(e)
        return ""

    def put_alarm(self, alarm_id: str, alarm: dict[str, Any], version: int | None = None, dry_run: bool = False,
                  by: str | None = None, only_drafts: bool = False, why: str = "", agreed: WaitingChange | None = None
                  ) -> dict[str, Any]:  # fmt: skip
        """Add an alarm, or change ``version`` of it. The same one again changes nothing. Lattice has to have what it
        watches: an alarm that watches nothing would look like one that never goes off. A draft is kept as it is, and says
        what it still needs. ``dry_run`` only checks it. An agent, or anyone who may keep ``only_drafts``, can neither
        turn one on nor touch one that a person did. A change that weakens one on a list waits for a second person, unless it
        is what was ``agreed``."""
        if not _SITE.fullmatch(alarm_id):
            raise ValueError(f"alarm {alarm_id!r} must be lowercase letters, digits, '-' or '_'")
        key = key_of(alarm_id)
        with self._lock:
            others = self._kept()
            old = next((s for s in others if s.site == key), None)
            last = old.version if old else int(self.gone.get(key) or 0)  # a new one never takes a version that was used
            was = old.alarm if old else None
            sent = tidy(_edited(alarm, was))
            _drafts_only(by, only_drafts, sent, was)
            check_stage(f"alarm {alarm_id!r}", sent, was)
            draft, had = stage_of(sent) == "draft", old.setup["assets"][0]["id"] if old and old.setup["assets"] else None
            if draft:
                known(alarm_id, sent)
                setup = {"assets": [], "records": []}  # it watches nothing
            else:
                setup = setup_of(alarm_id, sent, self._where(), had or f"alarm-{alarm_id}")
                if last and not (old and same_news(old.setup, setup)):
                    setup["assets"][0]["id"] = f"alarm-{alarm_id}.{last + 1}"
            records = records_of(key, setup)
            reader = self._reader(key, setup)
            changed = old is None or old.setup != setup or (stage_of(sent) != "on" and was != sent)
            if changed:
                self._current(alarm_id, old, version)
            self._taken(key, setup, [alarm_id], others)
            if draft:
                if changed and not dry_run:
                    self._keep(self.alarm_store, key, setup, old, others, reader, version=last + 1, alarm=sent, by=by)
                    reader.sync()  # a trial's asset goes
                shown = self._shown(Setup(key, setup, "", 0, last, sent)) if dry_run else self.alarm(alarm_id)
                return {**shown, "changed": changed, "warnings": []}
            if changed:
                self._found(reader, setup["assets"][0])
            hit = self._loosened(key, old.setup, setup) if old and changed and agreed is None else []
            if dry_run:
                r = records[0]
                return {"id": alarm_id, "changed": changed, "class": r.cls, "priority": r.priority, "warnings": []} | (
                    {"waits": True} if hit else {})  # fmt: skip
            if hit and old:
                self._ask("alarm", alarm_id, sent, hit, by, why, None, version=old.version, site=hit[0]["site"])
                return {"changed": False, "asked": True, **self.alarm(alarm_id), "warnings": []}
            if changed:
                self._keep(self.alarm_store, key, setup, old, others, reader, version=last + 1, alarm=sent, by=by)
            self._readers.setdefault(key, (setup, reader))
            held = self.registry.get(had) if had else None
            warnings = self._read_now(reader)["warnings"]
            new = self.registry.get(setup["assets"][0]["id"])
            if held is not None and new is not None and new.id != held.id:
                # a person who paused it still wants that, unless it was a trial and they now turn it on
                if held.held and not new.held and held.trial == new.trial:
                    self.registry.set_status(new.id, "paused")
                try:
                    reader.carry_seen(held, new.id)
                except TimeoutError:  # a run has it
                    warnings.append("a sensor that is silent now counts as silent from now on")
            return {"changed": changed, **self.alarm(alarm_id), "warnings": warnings}

    def try_alarm(self, alarm: dict[str, Any], source: Any, since: str = "7D", until: Any = None, every: str = "15min"
                  ) -> dict[str, Any]:  # fmt: skip
        """When an alarm that isn't saved would have gone off in the past (:mod:`sigint.tryout`). It saves nothing, here or
        anywhere, and sends nothing."""
        from .tryout import times_off

        key, name = key_of("try"), "try"
        setup = setup_of(name, {k: v for k, v in tidy(alarm).items() if k not in STAGE}, self._where(), name)
        [record], reader = records_of(key, setup), self._reader(key, setup)
        self._found(reader, setup["assets"][0])
        registry, store = AssetRegistry(MemoryStore()), MemoryStore()
        [row] = LatticeAssets(reader.cfg, registry, store, fetch=reader.fetch, setup=key, holder=lambda a: None).sync()
        asset = registry.get(name)
        if asset is None or asset.status != "active":
            why = [f"{m.name}: {m.error}" for m in asset.monitors if m.error] if asset is not None else []
            if why:  # Lattice was read, so it is the alarm that can't work
                raise ValueError(f"this alarm can't be watched: {'; '.join(why)}")
            raise ConnectionError(f"it couldn't be tried: {row.get('note') or row['result']}")
        return {"class": record.cls, "priority": record.priority, **times_off(asset, store, source, since, until, every)}

    def readings(self, entity: str, source: Any = None, now: Any = None, **where: str | None) -> dict[str, Any]:
        """What a thing in Lattice has to watch: each of its readings by the role an alarm names it by, with what it is now
        and was in the last day when the historian (``source``) can say. ``steps`` says it was only 0 or 1, as a door is.
        ``series`` is the name its past goes by in :meth:`history`.
        ``where`` is where in Lattice to look (``namespace``, ``tag_scheme``, ``role_attribute``); what it leaves out is as
        the site's setup in that namespace has it, else as the assets file does. An alarm on it needs the same."""
        reader = self._looks({**where}, entity)
        eid, name, tags = self._one(reader, entity)
        blank = dict.fromkeys(("now", "at", "low", "high", "steps"))
        series = self._series(name, reader.cfg.namespace, tags.values())
        rows = [{"role": role, "tag": tag, "series": series[tag], "unit": reader._units.get(tag), **blank}
                for role, tag in sorted(tags.items())]  # fmt: skip
        note = None
        try:
            lately = _lately(source, sorted(set(series.values())), now) if source is not None and tags else {}
            for row in rows:
                row |= lately.get(str(row["series"]), {})
                row["steps"] = None if row["now"] is None else bool(row.pop("only", False)) and not row["unit"]
        except Exception as e:  # any source error: what there is to watch is still known
            note = f"the historian can't be read: {type(e).__name__}: {e}"[:300]
        sites = {t.split("/", 1)[0] for t in tags.values() if "/" in t}
        return {"entity": eid, "name": name, "namespace": reader.cfg.namespace,
                "tag_scheme": reader.cfg.tag_scheme, "role_attribute": reader.cfg.role_attribute,
                "site": sites.pop() if len(sites) == 1 else None, "readings": rows, "note": note}  # fmt: skip

    def _series(self, name: str, namespace: str, tags: Iterable[str]) -> dict[str, str]:
        """What each tag of a thing is called when it is read. A site with a historian of its own can name its tags without the
        site in front. Then only the thing's own name, or a namespace
        with that one site, says which historian has them."""
        here = {s.site: named_in(s.setup) for s in self.all() if (s.setup.get("namespace") or "home") == namespace}
        front = name.partition("/")[0]
        site = front if front in here else next(iter(here)) if len(here) == 1 else None
        if not here.get(site or ""):
            site = None  # the default historian has them, as Lattice names them
        return {t: f"{site}/{t}" if site and "/" not in t else t for t in tags}

    def _near(self, near: Iterable[Near], namespace: str, assets: list[Asset] | None = None) -> tuple[Near, ...]:
        """Readings by the tags they can be read by: as in :meth:`_series`, unless an asset of their own site has the tag. Then
        the asset says which historian it is in, and the alarms on it go by the tag as it is."""
        mine: dict[str, list[str]] = {}
        for n in (rows := list(near)):
            mine.setdefault(n.site, []).append(n.tag)
        said = {site: self._series(f"{site}/", namespace, tags) for site, tags in mine.items()}
        names = {n: series for n in rows if (series := said[n.site][n.tag]) != n.tag}
        if not names:
            return tuple(rows)
        sites = self.read_from()
        held: set[tuple[str, str]] = set()
        for a in self.registry.all() if assets is None else assets:
            source = a.source or {}
            site = source.get("setup") if source.get("setup") in sites else source.get("site")
            held |= {(str(site), tag) for tag in a.tags.values()}
        return tuple(
            replace(n, tag=names[n]) if n in names and (names[n].partition("/")[0], n.tag) not in held else n for n in rows
        )

    def modes_near(self, entity: str, **where: str | None) -> list[dict[str, Any]]:
        """The modes an alarm on a thing in Lattice goes by before its site's: the thing's own, else those of the nearest it is
        part of. ``where`` is as in :meth:`readings`."""
        reader = self._looks({**where}, entity)
        eid, name, _ = self._one(reader, entity)
        return self.modes.nearest_to([{eid: name}, *reader.within(eid, [])])

    @staticmethod
    def _one(reader: LatticeAssets, entity: str) -> tuple[str, str, dict[str, str]]:
        """The id, the name and the tags by role of a thing that a person names."""
        try:
            eid = reader.resolve(entity)
            if eid is None:
                raise KeyError(f"Lattice has no single entity for {entity}")
            ent, tags = reader.tags_of(eid)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise KeyError(f"Lattice has no {entity}") from e
            raise ConnectionError(f"Lattice can't be read: {e}") from e
        except OSError as e:
            raise ConnectionError(f"Lattice can't be read: {e}") from e
        eid = str(ent.get("id") or eid)
        return eid, str(ent.get("name") or eid), tags

    def _looks(self, where: dict[str, str | None], entity: str) -> LatticeAssets:
        """What reads a thing that a person names. ``where`` is as in :meth:`readings`."""
        looks = self.looks_in(**where)
        return self._reader(key_of("readings"), {**looks, "assets": [{"entity": entity, "id": "readings"}]})

    def looks_in(self, namespace: str | None = None, **where: str | None) -> dict[str, str]:
        """How a namespace in Lattice is read, as a site's setup there has it, else as the assets file does. ``where`` is as in
        :meth:`readings`."""
        given = {k: v for k, v in {"namespace": namespace, **where}.items() if v}
        looks = self._where() | given
        same = [s.setup for s in self.all() if (s.setup.get("namespace") or "home") == looks.get("namespace", "home")]
        if same and (self.lattice is None or looks["namespace"] != self.lattice.namespace):
            looks |= {k: str(same[0][k]) for k in ("tag_scheme", "role_attribute") if same[0].get(k) and k not in given}
        return looks

    def things(self, entities: list[str], events: list[EventRecord], source: Any = None, now: Any = None,
               **where: str | None) -> dict[str, Any]:  # fmt: skip
        """Things in Lattice with the readings of what is in them, how each is watched and which stands out
        (:mod:`sigint.things`). ``where`` is as in :meth:`readings`."""
        if not entities:
            raise ValueError("name a thing")
        reader, assets = self._looks(where, entities[0]), self.registry.all()
        found = [t if isinstance(t, str) else replace(t, near=self._near(t.near, reader.cfg.namespace, assets))
                 for t in self._things.find(reader, entities)]  # fmt: skip
        return things.of(found, source, assets, events, self._book(), self.modes, now)

    def called(self) -> Callable[[EventRecord], str]:
        """What to call an alert on a card about its thing (:mod:`sigint.cards`)."""
        from . import cards

        return cards.called(self._book(), self.registry.all())

    def recovery(self, entities: list[str], since: Any, source: Any = None, now: Any = None) -> dict[str, Any]:
        """Which things are back to how they were before some trouble (:mod:`sigint.recovery`)."""
        from . import recovery

        return recovery.of(entities, since, source, self.registry.all(), self._book(), self.modes, now)

    def history(self, tags: list[str], source: Any = None, since: str = "1D", until: Any = None, points: int = 300
                ) -> dict[str, Any]:  # fmt: skip
        """Each tag's past, and the limits that alarms have on it (:mod:`sigint.history`)."""
        from . import history

        return history.of(tags, source, self.registry.all(), self._book(), self.modes, since, until, points)

    def story(self, rec: EventRecord, events: list[EventRecord], source: Any = None, add: list[str] | None = None,
              now: Any = None, points: int = 200) -> dict[str, Any]:  # fmt: skip
        """The readings that belong beside an alert, and in what order they moved (:mod:`sigint.story`)."""
        assets = self.registry.all()

        def around(asset: Asset | None, watched: set[str]) -> Surroundings:
            if asset is None or not rec.entity or not (space := (asset.source or {}).get("lattice")):
                raise LookupError("it isn't tied to a thing in Lattice")
            site = asset.source.get("setup")
            kept = next((s.setup for s in self._kept() if s.site == site), None) if site else None
            looks = self._where() if kept is None else {k: kept[k] for k in ("tag_scheme", "role_attribute") if kept.get(k)}
            got = self._around.of(self._reader(key_of("readings"), {**looks, "namespace": space}), rec.entity, assets, watched)
            return replace(got, near=self._near(got.near, space, assets))

        return story.of(rec, source, assets, events, self._book(), self.modes, around, add, now, points)

    def _where(self) -> dict[str, str]:
        """Where in Lattice an alarm looks when it doesn't say: where the assets file does."""
        lat = self.lattice
        return {"namespace": lat.namespace, "tag_scheme": lat.tag_scheme, "role_attribute": lat.role_attribute} if lat else {}

    def remove_alarm(self, alarm_id: str, version: int, by: str | None = None, only_drafts: bool = False, why: str = "",
                     agreed: WaitingChange | None = None) -> dict[str, Any]:  # fmt: skip
        """Take ``version`` of an alarm away. Its asset is paused with its history kept, and an open alert closes at the
        next run. One on a list waits for a second person, unless that is what was ``agreed``."""
        with self._lock:
            old = self._alarm(alarm_id)
            _drafts_only(by, only_drafts, old.alarm or {})
            self._current(alarm_id, old, version)
            if agreed is None and (hit := self._loosened(old.site, old.setup, None)):
                self._ask("alarm", alarm_id, None, hit, by, why, None, version=old.version, site=hit[0]["site"])
                return {"asked": True, **self.alarm(alarm_id)}
            gone = self._shown(old)
            self.gone.put(old.site, str(old.version).encode())
            self._drop(self.alarm_store, old.site)
            return gone

    # -- the alarms a site came with ------------------------------------------------------------------------
    def changes_to(self, asset_id: str, setup: str | None = None) -> Changes:
        """What people changed about the alarms of a setup's asset, or the assets file's, by monitor."""
        kept = _changes(self.change_store)
        return {k.monitor: k.change for k in kept if (k.asset, k.setup) == (asset_id, setup) and k.change}

    def site_alarms(self) -> list[dict[str, Any]]:
        """Every alarm that the assets file and the setups bring, as the site has it and as it is now."""
        self._book()  # a records file that is wrong is said here
        kept, lists = _changes(self.change_store), self._lists()
        waits = {w.target: w for w in self.waiting.all() if w.what == "site-alarm"}
        mine = [a for a in self.registry.all() if came_with(a)]
        return [self._site_alarm(a, m, kept, lists, waits) for a in mine for m in own_of(a).alarms()]

    def site_alarm(self, alarm_id: str) -> dict[str, Any]:
        a, monitor = self._came_with(alarm_id)
        waits = {w.target: w for w in self.waiting.all() if w.what == "site-alarm"}
        return self._site_alarm(a, monitor, _changes(self.change_store), self._lists(), waits)

    def _book(self) -> AlarmBook:
        """The records that alarms are judged by, brought up to date."""
        books = self.books()
        return books[0] if books else _extend(AlarmBook.load(), self._kept(), self.registry, _changes(self.change_store))

    def _came_with(self, alarm_id: str) -> tuple[Asset, str]:
        for a in self.registry.all():
            monitor = alarm_id.removeprefix(f"{a.id}:")
            if monitor != alarm_id and came_with(a) and monitor in own_of(a).alarms():
                return a, monitor
        raise KeyError(f"no site has the alarm {alarm_id!r}")

    def _lists(self) -> _Lists:
        """Which alarms take two people now. A list that can't be read is another version's, and says so in the log. So does a
        records file that isn't there: what doesn't need it goes on without."""
        sites = {}
        for s in self.all():
            try:
                sites[s.site] = SecondPerson.parse(s.setup.get(TWO))
            except ValueError as e:
                log.error("the alarms that take two people at %s can't be read: %s", s.site, e)
        try:
            book = self._book()
        except Exception as e:  # not there, or not YAML
            log.error("the alarm records file can't be read, so only the setups say which alarms take two people: %s", e)
            had = self.file_list.get(FILE)  # which alarms it named can't be told without its records, so it is all of them
            every = SecondPerson(("*",), had.decode()) if had else None
            book = _extend(AlarmBook(second_person=every), self._kept(), self.registry, _changes(self.change_store))
            return _Lists(book, sites, guessed=every is not None)
        return _Lists(book, sites)

    def takes_two(self, alarm_id: str) -> bool:
        """Whether it takes two people to weaken one of a site's alarms. One that isn't there takes none."""
        try:
            return self._lists().longest(*self._came_with(alarm_id)) is not None
        except KeyError:
            return False

    def _site_alarm(self, a: Asset, monitor: str, kept: list[Kept], lists: _Lists, waits: dict[str, WaitingChange]
                    ) -> dict[str, Any]:  # fmt: skip
        book = lists.book
        k = next((k for k in kept if k.id == f"{a.id}:{monitor}"), None)
        change, own = (k.change if k and still(k, a) else None) or {}, own_of(a)
        role = monitor.partition(":")[2]
        about = _about(a, monitor)
        record, says = book.find(**about), book.classify(**about)
        site_says = record.describe(about)["summary"] if record else ""
        now = own.changed({k.monitor: k.change for k in kept if k.asset == a.id and k.change and still(k, a)})
        tag = a.tags.get(role) or ((a.source.get("own") or {}).get("tags") or {}).get(role, "")
        settings = now.alarms().get(monitor, own.alarms()[monitor] | settings_in(change))  # what it would be, when it is off
        misfit = any(settings.get(k) != v for k, v in settings_in(change).items())
        unused = ["what a person set no longer fits what the site says, so the site's is used"] if misfit else []
        # a forecast without a limit of its own is as loose as its limit, which somebody changed
        cause = k if change else next((x for x in kept if x.id == f"{a.id}:limits:{role}" and x.change and still(x, a)), None)
        was, is_now = own.alarms()[monitor], now.alarms().get(monitor)
        weak = None
        if cause and weaker(monitor, was, is_now):
            weak = {"how": "off" if is_now is None else "looser", "by": cause.by, "why": cause.why, "at": cause.at,
                    "until": cause.until, "agreed_by": cause.agreed_by}  # fmt: skip
        longest, asked = lists.longest(a, monitor), waits.get(f"{a.id}:{monitor}")
        broken = next((m.error for m in a.monitors if m.name == monitor and m.error), None)
        return {
            "id": f"{a.id}:{monitor}", "asset": a.id, "monitor": monitor, "role": role or None, "entity": a.entity,
            "name": a.name, "tag": tag or None, "unit": a.units.get(tag),
            "site": a.source.get("site") or (tag.split("/", 1)[0] if "/" in tag else None),
            "from": a.source.get("setup"), "on": change.get("on", True), "own": own.alarms()[monitor] | {"summary": site_says},
            "settings": settings | {"summary": change.get("summary") or site_says},
            "holds": bool((own.limits.get(role) or {}).get("holds")) and monitor.startswith("limits:"),
            "conditions": own.conditions if monitor == conditions.NAME else None,
            "readings": [{k: c.get(k) for k in ("name", "entity", "role", "tag")} | {"unit": a.units.get(c.get("tag") or "")}
                         for c in conditions.leaves(a.conditions)] if monitor == conditions.NAME and a.conditions else None,
            "change": change or None, "version": k.version if k else 0, "at": k.at if k and change else None,
            "by": k.by if k and change else None, "weakened": weak, "second_person": longest is not None, "longest": longest,
            "waiting": asked.to_dict() if asked else None,
            "record": says["record"], "class": says["class"], "priority": says["priority"],
            "cause": says["cause"], "consequence": says["consequence"], "response": says["response"],
            "respond_within_s": says["respond_within_s"], "modes": list(record.modes) if record else [], "status": a.status,
            "note": "; ".join([*unused, *a.reasons, *([broken] if broken else [])]), "pending": now.alarms() != self._watched(a),
        }  # fmt: skip

    @staticmethod
    def _watched(a: Asset) -> dict[str, dict[str, Any]]:
        """The alarms an asset is watched by at this moment."""
        return Watched(a.source.get("limits") or {}, a.source.get("forecast") or {}, a.source.get("conditions")).alarms()

    def change_alarm(self, alarm_id: str, change: dict[str, Any], version: int, dry_run: bool = False,
                     by: str | None = None, only_ask: bool = False, agreed: WaitingChange | None = None
                     ) -> dict[str, Any]:  # fmt: skip
        """Change ``version`` (0: nobody has changed it) of an alarm that a site came with, in place of any change before. The
        same one again changes nothing. ``dry_run`` only checks it. ``change`` may say ``why``, ``until`` when it holds, and
        ``override``, for an alarm on a list that somebody else turned off.

        A change that weakens an alarm on a list waits for a second person, unless it is what was ``agreed``. An agent, or
        whoever may ``only_ask``, can do nothing else."""
        said = {k: change[k] for k in ("why", "until", "override") if change.get(k) is not None}
        with self._lock:
            a, monitor = self._came_with(alarm_id)
            own = own_of(a)
            sent = tidy_change(monitor, own.alarms()[monitor], {k: v for k, v in change.items() if k not in said})
            _check_change(monitor, own, self.changes_to(a.id, a.source.get("setup")), sent)
            return self._change(a, monitor, sent or None, version, dry_run, by, only_ask, agreed, **said)

    def restore_alarm(self, alarm_id: str, version: int, by: str | None = None, why: str = "", override: bool = False
                      ) -> dict[str, Any]:  # fmt: skip
        """Take a person's change to an alarm back: it is as the site has it. ``override`` and ``why`` are for an alarm on a list
        that somebody else turned off."""
        with self._lock:
            return self._change(*self._came_with(alarm_id), None, version, False, by, why=why, override=override)

    def _change(self, a: Asset, monitor: str, change: dict[str, Any] | None, version: int, dry_run: bool, by: str | None,
                only_ask: bool = False, agreed: WaitingChange | None = None, why: str = "", until: str | None = None,
                override: bool = False) -> dict[str, Any]:  # fmt: skip
        key = f"{a.id}:{monitor}"
        kept = [k for k in _changes(self.change_store) if k.asset == a.id and still(k, a)]
        old = next((k for k in _changes(self.change_store) if k.id == key), None)
        was = old if old and old.change and still(old, a) else None
        why, until = str(why).strip(), time_of(until) if until is not None else None
        if len(why) > LONG:
            raise ValueError(f"why is longer than {LONG} characters")
        changed = change != (was.change if was else None) or bool(change and was and until and until != was.until)
        if changed and version != (had := old.version if old else 0):
            raise Stale(f"alarm {key!r} was changed since: it is at version {had}, not {version}")
        own, lists = own_of(a), self._lists()
        mine = {k.monitor: k.change for k in kept if k.change}
        before = own.changed(mine).alarms()
        after = own.changed({m: c for m, c in (mine | {monitor: change}).items() if c}).alarms()
        longest = {m: t for m in own.alarms() if (t := lists.longest(a, m))}
        # a forecast that follows a limit goes with it
        mine_too = [m for m in longest if m == monitor or f"limits:{m.removeprefix('forecast:')}" == monitor]
        later = was is not None and was.until is not None and until is not None and until > was.until
        hit = [m for m in longest if weaker(m, own.alarms()[m], after.get(m))
               and (weaker(m, before.get(m), after.get(m)) or (m in mine_too and later))]  # fmt: skip
        if changed and was and until is None and change and any(weaker(m, own.alarms()[m], after.get(m)) for m in longest):
            until = was.until  # a tighter change keeps the end that was agreed
        asks = changed and bool(hit) and agreed is None
        if not hit and agreed is None:
            _not_an_agent(by)
            if only_ask:
                raise PermissionError(f"{by} may not change what is watched, only ask to weaken an alarm that takes two people")
        elif asks:
            most = min((longest[m] for m in hit), key=pd.Timedelta)
            until = time_of(until, most)
            if not dry_run:
                rows = [self._named(a, m, lists) for m in hit]
                self._ask("site-alarm", key, change, rows, by, why, until, version=version, site=lists.site_of(a))
        weak = [m for m in mine_too if was is not None and weaker(m, own.alarms()[m], before.get(m))]
        others = was is not None and person(was.by) != person(by)
        taken_off = bool(weak) and others and changed and not hit and agreed is None
        if taken_off and was and not (override and why) and not dry_run:
            raise PermissionError(f"{was.by} turned this off or made it looser, and turns it on again. To do it for them, say "
                                  "override, and why")
        if changed and not dry_run and not asks:
            new = Kept(key, a.id, monitor, version + 1, change, now_iso(), by, a.source.get("setup"), why,
                       until if change else None, agreed.agreed if agreed else [])  # fmt: skip
            self._keep_change(a, new)
            for m in mine_too:
                row = self.site_alarm(f"{a.id}:{m}")
                if row["weakened"]:
                    self._tell("weakened", row, row["weakened"])
                elif was and m in weak:
                    how = "overridden" if taken_off else "restored"
                    self._tell("restored", row, {"how": how, "by": by, "why": why, "weakened_by": was.by})
        then = {("waits" if dry_run else "asked"): True} if asks else {}
        return {"changed": changed and (dry_run or not asks), **self.site_alarm(key), **then}

    def _keep_change(self, a: Asset, new: Kept) -> None:
        self.change_store.put(new.id, json.dumps(asdict(new)).encode())
        self.refresh()
        try:
            self._rework(a)
        except Exception as e:  # it is kept, so the next sync puts it to work
            log.warning("a change to %s isn't in use yet: %s", new.id, e)

    def _tell(self, event: str, row: dict[str, Any], more: dict[str, Any]) -> None:
        """Publish that an alarm that takes two people was weakened, or is back."""
        about = {k: row[k] for k in ("id", "asset", "monitor", "name", "site", "record", "priority") if row.get(k)}
        self._say(f"sigint.alarm.{event}", about | {k: v for k, v in more.items() if v}, [row["entity"]], row["id"])

    def _say(self, kind: str, data: dict[str, Any], entities: Iterable[str | None], chain: str) -> None:
        """Publish it, if this process can. The change is made by now, so a failure only goes to the log."""
        try:
            if self.say is not None:
                self.say(kind, data, list(dict.fromkeys(e for e in entities if e)), chain)
        except Exception as e:
            log.warning("%s about %s wasn't published: %s", kind, chain, e)

    # -- a second person ------------------------------------------------------------------------------------
    def _named(self, a: Asset, monitor: str, lists: _Lists) -> dict[str, Any]:
        says = lists.book.classify(**_about(a, monitor))
        return {"id": f"{a.id}:{monitor}", "name": says["summary"] or f"{a.name or a.id}: {monitor}", "entity": a.entity,
                "site": lists.site_of(a), "priority": says["priority"]}  # fmt: skip

    def _loosened(self, key: str, old: dict[str, Any], new: dict[str, Any] | None) -> list[dict[str, Any]]:
        """The alarms on a list that a setup, a site's or an alarm's, would weaken by being ``new`` and not ``old``. What can't
        be compared counts as weaker: a select that changed, or another record."""
        lists = self._lists()
        if not lists:
            return []
        then = lists
        if not key.startswith(ALARM):
            given = SecondPerson.parse(new.get(TWO)) if new else SecondPerson()
            then = _Lists(lists.book, lists.sites | {key: given}, lists.guessed)
        out = []
        for a in self.registry.all():
            if a.dropped or not a.source.get("lattice"):
                continue
            for m in own_of(a).alarms():
                if (most := lists.longest(a, m)) is None:
                    continue
                free = then.longest(a, m)
                less = free is None or pd.Timedelta(free) > pd.Timedelta(most)
                if less or (a.source.get("setup") == key and (new is None or self._less(key, a, m, old, new, lists.book))):
                    out.append(self._named(a, m, lists))
        return out

    @staticmethod
    def _less(key: str, a: Asset, monitor: str, old: dict[str, Any], new: dict[str, Any], book: AlarmBook) -> bool:
        if any(old.get(k) != new.get(k) for k in LOOKS):
            return True
        before, after = (_entry_of(s | ({"id": key} if key.startswith(ALARM) else {}), a.id) for s in (old, new))
        # an entry that is new, or changed, may take the asset over: a select's goes to any entry that names its thing, and one
        # with an id to an entry that is given the same one by its name
        added = [] if key.startswith(ALARM) else [e for e in new.get("assets") or [] if e not in (old.get("assets") or [])]
        selects = any(e.get("select") for e in old.get("assets") or [])
        if any(e.get("select") or not e.get("id") or (before is None and (selects or e["id"] == a.id)) for e in added):
            return True
        if before is None:  # a select, or an entry without an id, has it
            broad = [e for e in old.get("assets") or [] if e.get("select") or not e.get("id")]
            if any(e not in (new.get("assets") or []) for e in broad):
                return True
        elif after is None:
            return True
        else:
            rest = [{k: v for k, v in e.items() if k not in ("limits", "forecast", "conditions")} for e in (before, after)]
            w, n = _watched_by(before), _watched_by(after)
            kind, _, role = monitor.partition(":")
            if rest[0] != rest[1] or weaker(monitor, w.alarms().get(monitor), n.alarms().get(monitor)):
                return True
            if kind == conditions.NAME and w.conditions != n.conditions:
                return True
            judged_by = ("low", "high", "on_delay", "silent_after", "horizon")  # by weaker(); the rest has to be the same
            for x, y in ((w.limits.get(role), n.limits.get(role)), (w.forecast.get(role), n.forecast.get(role))):
                if any((x or {}).get(k) != (y or {}).get(k) for k in {*(x or {}), *(y or {})} - set(judged_by)):
                    return True

        def judged(setup: dict[str, Any]) -> tuple[Any, ...] | None:
            mine = [] if key.startswith(ALARM) else [r for r in book.records if r.setup is None]
            r = next((r for r in [*mine, *records_of(key, setup)] if r.matches(_about(a, monitor))), None)
            return (r.id, r.cls, r.priority, r.modes) if r else None

        return judged(old) != judged(new)

    def refuse_listed(self, asset_id: str) -> None:
        """Refuse what would silence an alarm on a list by way of its asset."""
        a = self.registry.get(asset_id)
        if a is None or not (lists := self._lists()):
            return
        for m in own_of(a).alarms():
            if lists.longest(a, m):
                raise Listed(f"{self._named(a, m, lists)['name']!r} takes two people to turn off, so its asset can't be paused, "
                             f"tuned or removed by itself: change the alarm {asset_id}:{m}")

    def refuse_monitor(self, series_id: str) -> None:
        """The same by way of one of its monitors."""
        for a in self.registry.all():
            if any(m.monitor_id == series_id for m in a.monitors):
                self.refuse_listed(a.id)

    def _ask(self, what: str, target: str, change: dict[str, Any] | None, alarms: list[dict[str, Any]], by: str | None,
             why: str, until: str | None, version: int | None = None, site: str | None = None, was: str | None = None
             ) -> WaitingChange:  # fmt: skip
        """Keep a change until enough people want it. The same one again is still the one that waits."""
        if not (by or "").strip() or by == "api":
            raise ValueError("this takes two people, so say who asks for it")
        if what != "setup" and not why.strip():
            raise ValueError("say why: whoever agrees has to know")
        said = why.strip()[:LONG]
        new = WaitingChange(new_id(), what, target, change, str(by), now_iso(), alarms, said, until, version, was, site)
        if (had := self.waiting.on(what, target)) is not None:
            if had.by != new.by:
                raise Stale(f"{had.by} asked for a change to {target!r} already: answer that one first ({had.id})")
            if (had.change, had.version, had.was, had.until, had.why) == (change, version, was, until, said):
                return had
            self.waiting.drop(had)
        self.waiting.put(replace(new, told=self.say is not None))
        self._tell_change("asked", new, by=new.by, why=new.why)
        return new

    def _tell_change(self, event: str, w: WaitingChange, **more: Any) -> None:
        data = {"change_id": w.id, "what": w.what, "target": w.target, "site": w.site, "until": w.until, "asked_by": w.by,
                "needs": w.needs, "lapses": w.lapses, "takes_away": w.change is None and w.what != "site-alarm",
                "alarms": [{k: v for k, v in a.items() if v} for a in w.alarms]}  # fmt: skip
        self._say(f"sigint.alarm_change.{event}", {k: v for k, v in (data | more).items() if v not in (None, "")},
                  [a["entity"] for a in w.alarms], w.id)  # fmt: skip

    def waiting_changes(self) -> list[dict[str, Any]]:
        """What waits for a second person, the oldest first."""
        return [w.to_dict() for w in self.waiting.all()]

    def agree(self, change_id: str, by: str | None) -> dict[str, Any]:
        """Want a change that waits too. It is made once two people do, and what it would be made to must not have changed."""
        if person(by) is None:
            raise PermissionError(f"{by or 'whoever asks'} isn't a person, and only people agree to weaken an alarm")
        with self._lock:
            w = self.waiting.get(change_id)
            if person(by) in map(person, [w.by, *w.agreed]):
                raise PermissionError(f"{by} wants this already: it takes somebody else")
            w = replace(w, agreed=[*w.agreed, str(by)])
            if w.needs > 0:
                self.waiting.put(w)
                self._tell_change("agreed", w, by=by)
                return {"made": False, "waiting": w.to_dict()}
            try:
                got = self._make(w)
            except (KeyError, Stale) as e:
                self.waiting.drop(w)
                self._tell_change("lapsed", w, why=str(e.args[0] if e.args else e))
                raise Stale(f"it can't be made any more, so ask for it again: {e.args[0] if e.args else e}") from e
            self.waiting.drop(w)
            self._tell_change("agreed", w, by=by)
            return {"made": True, "waiting": None, "result": got}

    def _make(self, w: WaitingChange) -> dict[str, Any]:
        if w.what == "site-alarm":
            sent = (w.change or {}) | {"why": w.why, "until": w.until}
            return self.change_alarm(w.target, sent, w.version or 0, by=w.by, agreed=w)
        if w.what == "alarm":
            if w.change is None:
                return self.remove_alarm(w.target, w.version or 0, by=w.by, agreed=w)
            return self.put_alarm(w.target, w.change, version=w.version, by=w.by, agreed=w)
        if _digest(self.get(w.target).setup) != w.was:
            raise Stale(f"{w.target}'s setup was changed since")
        if w.change is None:
            return self.remove(w.target, by=w.by, agreed=w)
        return self.put(w.target, w.change, by=w.by, agreed=w)

    def turn_down(self, change_id: str, by: str | None, why: str = "") -> dict[str, Any]:
        """Say no to a change that waits, or take back one's own. The alarm stays as it was."""
        with self._lock:
            w = self.waiting.get(change_id)
            own = (by or "").strip().casefold() == w.by.strip().casefold()
            if not own and person(by) is None:
                raise PermissionError(f"{by or 'whoever asks'} isn't a person, and may only take back what it asked for itself")
            if not own and not why.strip():
                raise ValueError("say why: whoever asked has to know")
            self.waiting.drop(w)
            self._tell_change("withdrawn" if own else "turned_down", w, by=by, why=why.strip()[:LONG])
            return w.to_dict()

    def _rework(self, a: Asset) -> None:
        """Watch an asset by what its alarms are now. While a run has it, it waits for the next one (``pending``)."""
        setup = a.source.get("setup")
        cfg = LatticeAssetConfig(url="", namespace=str(a.source["lattice"]))
        reader = LatticeAssets(cfg, self.registry, self.monitors, fetch=self.fetch, setup=setup,
                               holder=lambda x: self.holder(x, setup), changes=lambda x: self.changes_to(x, setup),
                               practice=self._strange if self._practices(setup) else None)  # fmt: skip
        reader.wait = CHANGE_WAIT
        try:
            reader.rework(a)
        except TimeoutError as e:
            log.info("a change to %s waits for the run that has it: %s", a.id, e)

    def _settle_changes(self, due_only: bool = False) -> None:
        """Put to work the changes that came while a run had their asset, and take back those whose time is up."""
        for w in self.waiting.kept():
            if over(w.lapses):
                self.waiting.drop(w)
                self._tell_change("lapsed", w, why="nobody else agreed in time")
            elif not w.told and self.say is not None:  # it was asked for in another process, such as the MCP server's
                self.waiting.put(replace(w, told=True))
                self._tell_change("asked", w, by=w.by, why=w.why)
        kept = _stored_changes(self.change_store)  # with those taken back, whose asset may still have to hear of it
        if due_only and not kept:  # this comes by every few seconds, and the lists take a read of every setup
            return
        lists = self._lists()
        if not lists.guessed:
            self._keep_file_list(lists.file)
        for k in kept:
            try:
                self._end(k, lists)
            except Exception as e:  # the others don't wait for this one
                log.warning("whether the change to %s is over couldn't be settled: %s", k.id, e)
        for asset_id in {k.asset for k in _changes(self.change_store)}:
            a = self.registry.get(asset_id)
            if a is None or not came_with(a):
                continue
            try:
                if own_of(a).changed(self.changes_to(a.id, a.source.get("setup"))).alarms() != self._watched(a):
                    self._rework(a)
            except Exception as e:  # the others don't wait for this one
                log.warning("what a person changed about %s isn't in use yet: %s", asset_id, e)

    def _keep_file_list(self, of_file: SecondPerson) -> None:
        """Remember that the records file has a list, for when it can't be read."""
        had, now = self.file_list.get(FILE), of_file.longest.encode() if of_file.alarms else None
        if now is None and had is not None:
            self.file_list.delete(FILE)
        elif now is not None and now != had:
            self.file_list.put(FILE, now)

    def _most(self, a: Asset, k: Kept, lists: _Lists) -> str | None:
        """How long a change may last by the alarms on a list that it weakens: its own, and a forecast that follows its limit."""
        rows = [self._site_alarm(a, m, [replace(k, until=None)], lists, {}) for m in own_of(a).alarms() if _follows(m, k.monitor)]
        return min((r["longest"] for r in rows if r["weakened"] and r["longest"]), key=pd.Timedelta, default=None)

    def _end(self, k: Kept, lists: _Lists) -> None:
        """Take a change back when its time is up. One that weakens an alarm on a list gets an end if it has none."""
        a = self.registry.get(k.asset)
        if not k.change or a is None or not came_with(a) or not still(k, a) or k.monitor not in own_of(a).alarms():
            return
        most = None if lists.guessed else self._most(a, k, lists)
        if most and (k.until is None or pd.Timestamp(k.until) > pd.Timestamp.now(tz="UTC") + pd.Timedelta(most) + SLACK):
            self.change_store.put(k.id, json.dumps(asdict(replace(k, until=time_of(None, most)))).encode())
            return
        if not over(k.until):
            return
        self._keep_change(a, replace(k, change=None, version=k.version + 1, at=now_iso(), by=None, until=None, agreed_by=[]))
        for m in own_of(a).alarms():
            back = self._site_alarm(a, m, [replace(k, until=None)], lists, {})
            if _follows(m, k.monitor) and back["weakened"] and back["second_person"]:
                self._tell("restored", back, {"how": "expired", "weakened_by": k.by})

    @staticmethod
    def _current(alarm_id: str, old: Setup | None, version: int | None) -> None:
        """Refuse a change to anything but the version that is there, so nobody's change is lost unseen."""
        if old is None and version is not None:
            raise Stale(f"alarm {alarm_id!r} isn't there any more")
        if old is not None and version is None:
            raise Stale(f"alarm {alarm_id!r} is already there: to change it, say which version (it is at {old.version})")
        if old is not None and version != old.version:
            raise Stale(f"alarm {alarm_id!r} was changed since: it is at version {old.version}, not {version}")

    def _found(self, reader: LatticeAssets, spec: dict[str, Any]) -> None:
        """Refuse an alarm on something Lattice doesn't have: ``ConnectionError`` when it can't be asked."""
        ref, joined = ref_of(spec), spec.get("conditions")
        role = "" if joined else next(iter(spec.get("limits") or spec["forecast"]))
        try:
            eid = reader.resolve(ref)
            if eid is None:
                raise ValueError(f"Lattice has no single entity for {ref}")
            notes: list[str] = []
            if joined:
                reader._api(f"/entities/{urllib.parse.quote(eid)}")  # what it is about has to be there too
                if notes := reader.joined(spec, self.registry.get(spec["id"]))[1]:
                    raise ValueError("; ".join(notes))
                return
            if spec.get("place"):
                a = self.registry.get(spec["id"])
                _, tags, notes = reader.tags_at(eid, [role], dict(spec.get("where") or {}), a.tags if a is not None else {})
            else:
                _, tags = reader.tags_of(eid)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise ValueError(f"Lattice has no {ref}") from e
            raise ConnectionError(f"Lattice can't be read: {e}") from e
        except OSError as e:
            raise ConnectionError(f"Lattice can't be read: {e}") from e
        if role not in tags:
            has = f"it has {', '.join(sorted(tags))}" if tags else "no reading of it is known to the historian"
            raise ValueError(f"{ref} has no {role} to watch: {'; '.join(notes) or has}")

    def refresh(self) -> None:
        """Bring the books in use up to date with what is stored."""
        for book in self.books():
            _extend(book, self._kept(), self.registry, _changes(self.change_store))

    def sync(self, due_only: bool = False) -> dict[str, list[dict[str, Any]]]:
        """Read each site's assets from Lattice again, or only those that are due. One site can't stop another."""
        out: dict[str, list[dict[str, Any]]] = {}
        with self._turn(1.0 if due_only else -1) as mine:
            for s in self._kept() if mine else []:
                try:
                    reader = self._reader(s.site, s.setup)
                    self._readers[s.site] = (s.setup, reader)
                    if not due_only or reader.due():
                        out[s.site] = reader.sync()
                except Exception as e:
                    out[s.site] = [{"entity": "", "result": "error", "note": f"{type(e).__name__}: {e}"[:300]}]
            if mine:
                try:
                    self._settle_changes(due_only)
                except Exception as e:
                    log.warning("the changes to a site's alarms could not all be put to work: %s", e)
        return out

    def read(self, site: str) -> dict[str, Any]:
        """What became of a site's assets when they were last read from Lattice, in this process."""
        kept = self._readers.get(site)
        return {"last_sync": kept[1].last_sync, "assets": kept[1].last} if kept else {"last_sync": None, "assets": []}

    @staticmethod
    def failed(key: str, row: dict[str, Any]) -> bool:
        """Whether a read is worth a warning. An alarm whose thing is gone isn't watched, and nobody else would say so."""
        if row["result"] == "error" or not key.startswith(ALARM):
            return bool(row["result"] == "error")
        if row["result"] in ("waiting", "paused"):  # it is running, and read again soon; or it is counted as not found
            return False
        return row["result"] == "not found" or (bool(row.get("note")) and row.get("status") != "paused")

    def status(self) -> dict[str, Any]:
        """For the health check, which asks for no key: how many sites and alarms, and how many assets couldn't be read."""
        readers = [r for _, r in list(self._readers.values())]
        if not readers:
            return {}
        single = [r for r in readers if str(r.setup).startswith(ALARM)]
        alarms = sum(bool(r.cfg.assets) for r in single)  # a draft watches nothing
        errors = sum(self.failed(str(r.setup), x) for r in readers for x in list(r.last))
        return {"sites": len(readers) - len(single), **({"alarms": alarms} if alarms else {}), "errors": errors}
