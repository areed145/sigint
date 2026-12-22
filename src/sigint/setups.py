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
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, fields
from typing import Any

import pandas as pd

from .alarm_records import AlarmBook, AlarmRecord
from .assets import Asset, AssetRegistry
from .lattice_assets import Fetch, LatticeAssetConfig, LatticeAssets, names
from .state import StateStore, make_store

log = logging.getLogger("sigint.setups")
_SITE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_MATCH = ("asset", "monitor", "entity", "kind", "name")  # what an alarm record can match on, and its summary name
_RECORD_KEYS = {f.name for f in fields(AlarmRecord)} - {"klass", "setup"} | {"class"}


@dataclass
class Setup:
    """A site's setup as it is kept."""

    site: str
    setup: dict[str, Any]
    at: str
    seq: int

    def to_dict(self) -> dict[str, Any]:
        return {"site": self.site, "at": self.at, "setup": self.setup}


def records_of(site: str, setup: dict[str, Any]) -> list[AlarmRecord]:
    """A setup's alarm records, or ``ValueError`` naming the one that can't work: it would otherwise fail only when its
    alarm goes off."""
    out: list[AlarmRecord] = []
    for i, r in enumerate(setup.get("records") or []):
        if not isinstance(r, dict) or not r.get("id") or not isinstance(r["id"], str):
            raise ValueError(f"records[{i}] needs an id")
        if unknown := sorted(set(r) - _RECORD_KEYS):
            raise ValueError(f"alarm record {r['id']!r} has no {', '.join(unknown)}")
        what, match = f"alarm record {r['id']!r}", r.get("match")
        if not isinstance(match, dict) or not match or not all(isinstance(v, str) and v for v in match.values()):
            raise ValueError(f"{what} needs a match, such as {{monitor: 'limits:temperature'}}")
        if unknown := sorted(set(match) - set(_MATCH)):
            raise ValueError(f"{what} can't match on {', '.join(unknown)}: it takes {', '.join(_MATCH)}")
        for k in ("summary", "cause", "consequence", "response"):
            if not isinstance(r.get(k) or "", str):
                raise ValueError(f"{what}: {k} must be text, not {r[k]!r}")
        rec = AlarmRecord.from_dict(r)
        if r.get("respond_within") is not None:
            _duration(f"{what}: respond_within", r["respond_within"])
        try:
            rec.describe(dict.fromkeys(_MATCH, "x"))
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as e:
            raise ValueError(f"{what}: summary can't be filled in: {e}") from e
        rec.setup = site
        out.append(rec)
    ids = [r.id for r in out]
    if len(ids) != len(set(ids)):
        raise ValueError("alarm record ids must be unique")
    return out


def _ids(assets: list[dict[str, Any]]) -> list[str]:
    """The asset ids that entries give outright; a select's is a pattern."""
    return [a["id"] for a in assets if a.get("id") and not a.get("select")]


def _duration(what: str, given: Any, least: float = 1e-3) -> None:
    """Refuse a duration that isn't one. A bare number would be read as nanoseconds."""
    try:
        ok = not re.fullmatch(r"[\d.\s]+", str(given)) and pd.Timedelta(str(given)).total_seconds() >= least
    except ValueError:
        ok = False
    if not ok:
        raise ValueError(f"{what} must be a duration such as 10min, not {given!r}")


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


def _stored(store: StateStore) -> list[Setup]:
    raws = [raw for k in store.keys() if (raw := store.get(k)) is not None]
    return sorted((Setup(**json.loads(raw)) for raw in raws), key=lambda s: s.seq)


def alarm_book(state_url: str | None, path: str | None = None) -> AlarmBook:
    """The alarm records of the file (``path`` or ``$SIGINT_ALARMS``), then those of every stored setup."""
    registry = AssetRegistry.from_url(state_url)
    return _extend(AlarmBook.load(path), _stored(make_store(state_url, namespace="setups")), registry)


def _extend(book: AlarmBook, setups: list[Setup], registry: AssetRegistry) -> AlarmBook:
    def owner(asset_id: str) -> str | None:
        a = registry.get(asset_id)
        return a.source.get("setup") if a is not None else None

    records = [r for r in book.records if r.setup is None]
    for s in setups:
        try:
            records += records_of(s.site, s.setup)
        except (TypeError, ValueError) as e:  # kept by another version: the other sites' alarms still have to go out
            log.error("%s's alarm records are left out: %s", s.site, e)
    book.owner, book.records = owner, records
    return book


class Setups:
    """Every site's setup, its assets kept in step with Lattice, and its records in the books alarms are judged by."""

    def __init__(self, state_url: str | None, registry: AssetRegistry, monitor_store: StateStore, fetch: Fetch | None = None):
        self.registry, self.monitors, self.fetch = registry, monitor_store, fetch
        self.store = make_store(state_url, namespace="setups")
        # the books in use in this process, brought up to date with each change
        self.books: Callable[[], list[AlarmBook]] = lambda: []
        self.lattice: LatticeAssetConfig | None = None  # the assets file's, for where Lattice is
        self._readers: dict[str, tuple[dict[str, Any], LatticeAssets]] = {}
        self._lock = threading.RLock()

    def all(self) -> list[Setup]:
        return _stored(self.store)

    def get(self, site: str) -> Setup:
        raw = self.store.get(site)
        if raw is None:
            raise KeyError(f"no setup for site {site!r}")
        return Setup(**json.loads(raw))

    def _reader(self, site: str, setup: dict[str, Any]) -> LatticeAssets:
        """What reads a site's assets. It is kept while the setup stays the same, so it knows when it last did."""
        kept = self._readers.get(site)
        if kept is None or kept[0] != setup:
            url = self.lattice.url if self.lattice else os.environ.get("LATTICE_URL")
            if not url and setup.get("assets"):
                raise LookupError("this Sigint doesn't know where Lattice is: set LATTICE_URL")
            token = self.lattice.token if self.lattice else os.environ.get("LATTICE_TOKEN")
            try:
                cfg = LatticeAssetConfig.parse(setup, f"{site}'s setup", url or "", token, namespace=setup.get("namespace"))
            except (AttributeError, TypeError) as e:  # something in it is not the shape it should be
                raise ValueError(f"{site}'s setup has the wrong shape: {e}") from e
            _check_assets(cfg.assets)
            if setup.get("refresh"):
                _duration("refresh", setup["refresh"])
            reader = LatticeAssets(cfg, self.registry, self.monitors, fetch=self.fetch, setup=site,
                                   holder=lambda a: self.holder(a, site))  # fmt: skip
            kept = (setup, reader)
        return kept[1]

    def holder(self, a: Asset, site: str | None) -> str | None:
        """Who else has an asset, or None when ``site`` (None: the assets file) may take it: it is new, its own,
        or whoever it came from no longer names it. One that didn't come from Lattice is a person's, paused or not."""
        other = a.source.get("setup")
        if other == site:
            return None
        if other is not None:
            entries = [e for s in self.all() if s.site == other for e in s.setup.get("assets") or []]
            if a.dropped:  # its select no longer finds it: it may have moved to another site's
                entries = [e for e in entries if not e.get("select")]
            named = names(entries, a)
            return f"{other}'s setup" if named else None
        if a.source.get("lattice") and not (self.lattice and names(self.lattice.assets, a)):
            return None  # from an assets file that no longer names it
        return "this Sigint's own assets"

    def _taken(self, site: str, setup: dict[str, Any], records: list[AlarmRecord], others: list[Setup]) -> None:
        """Refuse an id that someone else has: ``LookupError`` says who."""
        ids = {i: "this Sigint's own assets" for i in _ids(self.lattice.assets if self.lattice else [])}
        ids |= {i: f"{s.site}'s setup" for s in others if s.site != site for i in _ids(s.setup.get("assets") or [])}
        for i in _ids(setup.get("assets") or []):
            old = self.registry.get(i)
            if had := ids.get(i) or (self.holder(old, site) if old is not None else None):
                raise LookupError(f"asset {i!r} is already in {had}")
        try:
            books = self.books() or [AlarmBook.load()]
        except Exception as e:  # not there, or not YAML
            raise LookupError(f"this Sigint can't read its alarm records file: {e}") from e
        taken = {r.id: "the alarm records file" for b in books for r in b.records if not r.setup}
        taken |= {r["id"]: f"{s.site}'s setup" for s in others if s.site != site for r in s.setup.get("records") or []}
        for r in records:
            if r.id in taken:
                raise LookupError(f"alarm record {r.id!r} is already in {taken[r.id]}")

    @contextmanager
    def _turn(self, wait: float) -> Iterator[bool]:
        """One change at a time. The scheduler doesn't wait for one: monitoring goes first."""
        got = self._lock.acquire(timeout=wait)
        try:
            yield got
        finally:
            if got:
                self._lock.release()

    def put(self, site: str, setup: dict[str, Any], dry_run: bool = False) -> dict[str, Any]:
        """Use this setup for a site, in place of the one it had, and read its assets. ``dry_run`` only checks it."""
        if not _SITE.fullmatch(site):
            raise ValueError(f"site {site!r} must be lowercase letters, digits, '-' or '_'")
        with self._lock:
            reader, records = self._reader(site, setup), records_of(site, setup)
            others = self.all()
            self._taken(site, setup, records, others)
            old = next((s for s in others if s.site == site), None)
            changed = old is None or old.setup != setup
            out: dict[str, Any] = {"site": site, "changed": changed, "records": [r.id for r in records], "assets": [],
                                   "warnings": []}  # fmt: skip
            if dry_run:
                return out
            if changed:
                seq = old.seq if old else max((s.seq for s in others), default=0) + 1
                at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                self.store.put(site, json.dumps({"site": site, "setup": setup, "at": at, "seq": seq}).encode())
                self._readers[site] = (setup, reader)
                self.refresh()
            self._readers.setdefault(site, (setup, reader))
            out["assets"] = reader.sync()
            out["warnings"] = [f"{r.get('asset') or r['entity']}: {r['note']}" for r in out["assets"]
                               if r.get("note") and r["result"] != "paused"]  # fmt: skip
            return out

    def remove(self, site: str) -> Setup:
        """Take a site's setup away: its records go, and its assets are paused with their history kept."""
        with self._lock:
            gone = self.get(site)
            self.store.delete(site)
            self._readers.pop(site, None)
            for a in self.registry.all():
                if a.source.get("setup") == site and not a.dropped:
                    self.registry.set_status(a.id, "paused", dropped=True)
            self.refresh()
            return gone

    def refresh(self) -> None:
        """Bring the books in use up to date with what is stored."""
        for book in self.books():
            _extend(book, self.all(), self.registry)

    def sync(self, due_only: bool = False) -> dict[str, list[dict[str, Any]]]:
        """Read each site's assets from Lattice again, or only those that are due. One site can't stop another."""
        out: dict[str, list[dict[str, Any]]] = {}
        with self._turn(1.0 if due_only else -1) as mine:
            for s in self.all() if mine else []:
                try:
                    reader = self._reader(s.site, s.setup)
                    self._readers[s.site] = (s.setup, reader)
                    if not due_only or reader.due():
                        out[s.site] = reader.sync()
                except Exception as e:
                    out[s.site] = [{"entity": "", "result": "error", "note": f"{type(e).__name__}: {e}"[:300]}]
        return out

    def read(self, site: str) -> dict[str, Any]:
        """What became of a site's assets when they were last read from Lattice, in this process."""
        kept = self._readers.get(site)
        return {"last_sync": kept[1].last_sync, "assets": kept[1].last} if kept else {"last_sync": None, "assets": []}

    def status(self) -> dict[str, Any]:
        """For the health check, which asks for no key: how many sites, and how many assets couldn't be read."""
        readers = [r for _, r in list(self._readers.values())]
        return (
            {"sites": len(readers), "errors": sum(x["result"] == "error" for r in readers for x in list(r.last))}
            if readers
            else {}
        )
