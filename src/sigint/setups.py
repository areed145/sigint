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
import os
import re
import threading
import time
from dataclasses import dataclass, fields
from typing import Any

from .alarm_records import AlarmBook, AlarmRecord
from .assets import AssetRegistry
from .lattice_assets import Fetch, LatticeAssetConfig, LatticeAssets
from .state import StateStore, make_store

_SITE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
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
    """A setup's alarm records, or ``ValueError`` naming the one that can't work."""
    out: list[AlarmRecord] = []
    for i, r in enumerate(setup.get("records") or []):
        if not isinstance(r, dict) or not r.get("id"):
            raise ValueError(f"records[{i}] needs an id")
        if unknown := sorted(set(r) - _RECORD_KEYS):
            raise ValueError(f"alarm record {r['id']!r} has no {', '.join(unknown)}")
        if not r.get("match"):
            raise ValueError(f"alarm record {r['id']!r} matches nothing: say what it is for in match")
        rec = AlarmRecord.from_dict(r)
        _ = rec.priority  # reads respond_within
        rec.setup = site
        out.append(rec)
    ids = [r.id for r in out]
    if len(ids) != len(set(ids)):
        raise ValueError("alarm record ids must be unique")
    return out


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

    book.owner = owner
    book.records = [r for r in book.records if r.setup is None] + [r for s in setups for r in records_of(s.site, s.setup)]
    return book


class Setups:
    """Every site's setup, its assets kept in step with Lattice, and its records in the books alarms are judged by."""

    def __init__(self, state_url: str | None, registry: AssetRegistry, monitor_store: StateStore, fetch: Fetch | None = None):
        self.registry, self.monitors, self.fetch = registry, monitor_store, fetch
        self.store = make_store(state_url, namespace="setups")
        self.books: list[AlarmBook] = []  # the books in use in this process, brought up to date with each change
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
            kept = (setup, LatticeAssets(cfg, self.registry, self.monitors, fetch=self.fetch, setup=site))
        return kept[1]

    def put(self, site: str, setup: dict[str, Any], dry_run: bool = False) -> dict[str, Any]:
        """Use this setup for a site, in place of the one it had, and read its assets. ``dry_run`` only checks it."""
        if not _SITE.match(site):
            raise ValueError(f"site {site!r} must be lowercase letters, digits, '-' or '_'")
        with self._lock:
            reader, records = self._reader(site, setup), records_of(site, setup)
            taken = {r.id: "the alarm records file" for b in self.books or [AlarmBook.load()] for r in b.records if not r.setup}
            others = self.all()
            taken |= {r["id"]: f"{s.site}'s setup" for s in others if s.site != site for r in s.setup.get("records") or []}
            for r in records:
                if r.id in taken:
                    raise LookupError(f"alarm record {r.id!r} is already in {taken[r.id]}")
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
                if a.source.get("setup") == site and a.status != "paused":
                    self.registry.set_status(a.id, "paused")
            self.refresh()
            return gone

    def refresh(self) -> None:
        """Bring the books in use up to date with what is stored."""
        for book in self.books:
            _extend(book, self.all(), self.registry)

    def sync(self, due_only: bool = False) -> dict[str, list[dict[str, Any]]]:
        """Read each site's assets from Lattice again, or only those that are due. One site can't stop another."""
        out: dict[str, list[dict[str, Any]]] = {}
        with self._lock:
            for s in self.all():
                try:
                    reader = self._reader(s.site, s.setup)
                    self._readers[s.site] = (s.setup, reader)
                    if not due_only or reader.due():
                        out[s.site] = reader.sync()
                except Exception as e:
                    out[s.site] = [{"entity": "", "result": "error", "note": f"{type(e).__name__}: {e}"[:300]}]
        return out

    def status(self) -> dict[str, dict[str, Any]]:
        return {site: {"last_sync": r.last_sync, "assets": r.last} for site, (_, r) in self._readers.items()}
