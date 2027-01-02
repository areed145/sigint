"""Assets from Lattice: Sigint's asset hierarchy read from the identity layer, not kept by hand (Ops OS, issue #78).

Lattice owns what things are and how they connect; Sigint owns how they behave. Here an asset is a Lattice entity
(a Home Assistant device, a pump), and its tags are the entities that are ``part_of`` it, named by the identifier the
historian uses for them. Sigint keeps only what it owns: which assets to watch, and their limits. A YAML file says
so (``SIGINT_LATTICE_ASSETS``)::

    lattice: {url: http://lattice:8095, namespace: home, token_env: LATTICE_TOKEN}
    tag_scheme: ha_entity            # the identifier that names a tag in the historian (lake/sensor.x)
    refresh: 1h                      # sync again this often while serving
    assets:
      - entity: ha_device=lake/d0f1e2a3b4c5d6e7f8091a2b3c4d5e6f      # any Lattice reference, or an lt- id
        id: lake-chest-freezer                                      # Sigint's id (default: from the Lattice name)
        site: lake                                                  # its Relay site (default: its tags' <site>/ prefix)
        limits:
          temperature: {high: -10, on_delay: 10m}                   # role: low, high, on_delay

An asset is named one of three ways, so a changed register needs no change here (relay#101)::

    assets:
      - entity: af_element=northfield/GLC             # one thing: its tags are the entities ``part_of`` it
      - entity: ha_entity=lake/sensor.outdoor_temperature   # or one tag of a thing that has several alike
      - place: ha_area=lake/bedroom                   # a room: for each limit, the one sensor there with that role
        limits: {temperature: {low: 60, on_delay: 15m}}
      - select: {kind: well, lift_gas_from: af_element=northfield/GLC}   # every entity of a kind, with these relations
        id: "{name}"                                  # each one's id, from its Lattice name
        limits: {casing_p: {low: 920}}

A place's sensor is the one Lattice says ``measures`` it, else the one ``located_in`` it (itself, or through the thing
it is ``part_of``). Swap the sensor and the asset stays, with its Lattice id and history. Sigint never guesses: with two
that fit and neither watched already, the asset waits in review and says which they are. ``where`` narrows them by
attribute (``where: {platform: zha}``).

A tag's role is its ``role_attribute`` in Lattice (``device_class`` unless the file says otherwise), else the last part
of its entity id. Each limit becomes a
``limits:<role>`` range monitor that alerts as soon as the value has been outside for ``on_delay``, with no history
to learn from. ``silent_after: 6h`` on a limit also alerts, as ``silent:<role>``, when its sensor has sent nothing for
that long. ``holds: true`` is for a tag that reports only when it changes, such as a door or a lock: its last reading
lasts until the next one, so a door left open alerts after ``on_delay`` though it says nothing more.

``forecast`` watches the trend rather than the value, so a slow problem is seen while there is time to act
(relay#114)::

        limits:   {gas_rate: {low: 300, on_delay: 30m}}
        forecast: {gas_rate: {horizon: 6h, on_delay: 45m}}      # low and high default to the limit's

Each becomes a ``forecast:<role>`` monitor (:class:`sigint.forecast.TrendForecaster`) that alerts when the last
``window`` of readings (default a quarter of the horizon) are on course to cross within ``horizon``. It needs no history
either. A limit and its forecast are one problem: whichever alerts second is marked as the other's consequence.

Every alert carries the asset's Lattice id, so Dispatch's case, Conn's panel and Seer's answer all name the same thing.

Each asset also keeps what is upstream of it (Lattice's ``/entities/<id>/impact``, along the relations its ontology
marks with ``impact``), read at sync and kept, so an alarm can be marked as the consequence of one upstream even while
Lattice is out of reach (:func:`sigint.events.root_of`).

Sync is idempotent: an asset whose tags and limits are unchanged keeps its monitors' state; a change refits them.
Assets Lattice no longer knows are paused, never deleted, so their history stays, and their open alerts close with the reason
``retired``. When Lattice says on Relay that something was retired, or is back, ``sigint serve`` reads the assets again within
seconds and not at the next ``refresh`` (relay#381).

    sigint lattice-sync assets.yaml            # once, and print what changed
    sigint serve --source ... --lattice-assets assets.yaml    # at start, then every ``refresh``
"""

from __future__ import annotations

import http.client
import itertools
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from . import conditions
from .alarm_records import ALARM
from .assets import Asset, AssetRegistry, MonitorEntry
from .site_alarms import Changes, Watched, own_of
from .state import Monitor, StateStore

log = logging.getLogger("sigint.lattice")

Fetch = Callable[[str], Any]


@dataclass
class LatticeAssetConfig:
    url: str
    namespace: str = "home"
    token: str | None = None
    tag_scheme: str = "ha_entity"
    role_attribute: str = "device_class"
    refresh: float = 3600.0
    assets: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def load(cls, path: str) -> LatticeAssetConfig:
        import yaml

        with open(path) as f:
            raw = yaml.safe_load(f) or {}
        lat = raw.get("lattice") or {}
        url = os.path.expandvars(str(lat.get("url") or os.environ.get("LATTICE_URL") or ""))
        if not url:
            raise ValueError(f"{path}: lattice.url (or LATTICE_URL) is needed")
        return cls.parse(raw, path, url, os.environ.get(str(lat.get("token_env") or "LATTICE_TOKEN")), lat.get("namespace"))

    @classmethod
    def parse(cls, raw: dict[str, Any], path: str, url: str, token: str | None, namespace: Any = None) -> LatticeAssetConfig:
        """What to watch, from a file or a site's setup (``path`` names it in errors), read from the Lattice at ``url``."""
        assets = raw.get("assets") or []
        for i, a in enumerate(assets):
            if not isinstance(a, dict) or sum(bool(a.get(k)) for k in ("entity", "place", "select")) != 1:
                raise ValueError(f"{path}: assets[{i}] needs one of entity, place (a Lattice reference or id) or select")
            if a.get("select") and not (isinstance(a["select"], dict) and a["select"].get("kind")):
                raise ValueError(f"{path}: assets[{i}].select needs a kind")
            if a.get("select") and a.get("id") and "{name}" not in str(a["id"]):
                raise ValueError(f"{path}: assets[{i}].id needs {{name}}: one id can't name every entity selected")
        return cls(
            url=url.rstrip("/"),
            namespace=str(namespace or "home"),
            token=token,
            tag_scheme=str(raw.get("tag_scheme") or "ha_entity"),
            role_attribute=str(raw.get("role_attribute") or "device_class"),
            refresh=pd.Timedelta(str(raw.get("refresh") or "1h")).total_seconds(),
            assets=assets,
        )

    def __post_init__(self) -> None:
        for a in self.assets:
            forecasts_of(a)
            if a.get("conditions") is not None:
                conditions.checked(a["conditions"])
                if beside := [k for k in ("select", "limits", "forecast") if a.get(k)]:  # whose reading would a limit mean?
                    raise ValueError(f"conditions need an asset of their own, without {' or '.join(beside)}")
            for role, lim in (a.get("limits") or {}).items():
                if not isinstance((lim or {}).get("holds", False), bool):
                    raise ValueError(f"limits.{role}.holds must be true or false, not {lim['holds']!r}")
                if (delay := (lim or {}).get("on_delay")) is not None:
                    try:
                        ok = pd.Timedelta(str(delay)) >= pd.Timedelta(0)
                        if lim.get("holds") and re.fullmatch(r"[\d.\s]*[1-9][\d.\s]*", str(delay)):
                            ok = False  # a bare number would be read as nanoseconds
                    except ValueError:
                        ok = False
                    if not ok:
                        raise ValueError(f"limits.{role}.on_delay must be a duration such as 10min, not {delay!r}")
                if (lim or {}).get("silent_after"):
                    try:
                        ok = pd.Timedelta(str(lim["silent_after"])) > pd.Timedelta(0)
                    except ValueError:
                        ok = False
                    if not ok:
                        raise ValueError(f"limits.{role}.silent_after must be a duration such as 6h, not {lim['silent_after']!r}")


def forecasts_of(spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """An entry's forecasts by role, each with its thresholds (its own, else its limit's); ValueError if one can't work."""
    out: dict[str, dict[str, Any]] = {}
    for role, given in (spec.get("forecast") or {}).items():
        where = f"forecast.{role}"
        if not isinstance(given, dict):
            raise ValueError(f"{where} needs a horizon and the like, such as {{horizon: 6h}}, not {given!r}")
        fc = dict(given)
        unknown = sorted(set(fc) - {"low", "high", "horizon", "window", "on_delay"})
        if unknown:
            raise ValueError(f"{where} has no {', '.join(unknown)}: it takes low, high, horizon, window and on_delay")
        if fc.get("low") is None and fc.get("high") is None:
            lim = (spec.get("limits") or {}).get(role) or {}
            fc |= {k: lim[k] for k in ("low", "high") if lim.get(k) is not None}
        if fc.get("low") is None and fc.get("high") is None:
            raise ValueError(f"{where} needs a low or a high, of its own or in limits.{role}")
        if fc.get("horizon") is None:
            raise ValueError(f"{where} needs a horizon, such as 6h")
        for k in ("horizon", "window", "on_delay"):
            if fc.get(k) is None:
                continue
            try:
                # a bare number would be read as nanoseconds
                took, none = pd.Timedelta(str(fc[k])), pd.Timedelta(0)
                ok = not re.fullmatch(r"[\d.\s]+", str(fc[k])) and (took > none or (k == "on_delay" and took == none))
            except ValueError:
                ok = False
            if not ok:
                raise ValueError(f"{where}.{k} must be a duration such as 6h, not {fc[k]!r}")
        out[str(role)] = fc
    return out


BUSY = "being run now"
HELD = "paused by a person"
NO_TAG = "no tag for"
NOTHING = "nothing could be monitored"
FOUND_HERE = (NO_TAG, NOTHING)  # how the reasons that are found while registering an asset start


class Claimed(ValueError):
    """An asset id someone else has: another entry, another site, or this Sigint itself."""


def ref_of(spec: dict[str, Any]) -> str:
    """What an entry names in Lattice, in one string: it is kept on the assets that come of it."""
    sel = spec.get("select") or {}
    return str(spec.get("entity") or spec.get("place") or ", ".join(f"{k}: {v}" for k, v in sel.items()))


def names(specs: list[dict[str, Any]], a: Asset) -> bool:
    """Whether one of these entries is what an asset came from, or asks for its id."""
    return any(ref_of(s) == a.source.get("ref") or (not s.get("select") and s.get("id") == a.id) for s in specs)


AWAY = 20.0  # seconds a Lattice that doesn't answer is taken to be away, so a sync waits for it once and not for each asset
_away: dict[str, tuple[float, str]] = {}  # address -> when it didn't answer, and why


def _answers(base: str) -> bool:
    """Whether anything answers there at all: one slow question is no reason to leave the others unasked."""
    try:
        with urllib.request.urlopen(urllib.request.Request(f"{base}/healthz"), timeout=3.0):  # noqa: S310 - as below
            return True
    except (urllib.error.HTTPError, http.client.HTTPException):
        return True
    except OSError:
        return False


def http_fetch(token: str | None = None, timeout: float = 15.0, what: str = "Lattice") -> Fetch:
    """GET a URL of Lattice, or of ``what`` else it is, as JSON. Each asset waiting out the timeout of a Lattice that is cut
    off would keep every alarm from being looked at for minutes, at start and at each sync (relay#355)."""

    def get(url: str) -> Any:
        base = "{0.scheme}://{0.netloc}".format(urllib.parse.urlsplit(url))
        at, why = _away.get(base, (float("-inf"), ""))
        began = time.monotonic()
        if began - at < AWAY:
            raise ConnectionError(f"{what} couldn't be reached a moment ago: {why}")
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - the configured Lattice URL
                got = json.loads(r.read())
        except urllib.error.HTTPError:  # it is there, and says no
            raise
        except OSError as e:
            if time.monotonic() - began > 1 and not _answers(base):  # a refusal at once costs no wait
                _away[base] = time.monotonic(), str(e)
            raise
        return got

    return get


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def limits_pipeline(tag: str, low: float | None, high: float | None, on_delay: str | None) -> dict[str, Any]:
    """A range monitor on one tag: alerts once it has been outside ``[low, high]`` for ``on_delay``."""
    return {
        "detector": {"name": "range", "params": {"low": low, "high": high}},
        "columns": [tag],
        "threshold": 0.5,
        "alerts_per_day": None,
        "min_history_days": 0,
        "screen": False,
        "events": {"min_duration": on_delay} if on_delay else {},
    }


def forecast_pipeline(tag: str, fc: dict[str, Any]) -> dict[str, Any]:
    """A trend monitor on one tag: alerts once its trend has pointed past a threshold within the horizon for ``on_delay``."""
    window = str(fc["window"]) if fc.get("window") is not None else None
    params = {"low": fc.get("low"), "high": fc.get("high"), "horizon": str(fc["horizon"]), "window": window}
    return {
        **limits_pipeline(tag, None, None, str(fc["on_delay"]) if fc.get("on_delay") is not None else None),
        "detector": {"name": "trend_forecast", "params": params},
    }


class LatticeAssets:
    """Reads the configured assets from Lattice and keeps Sigint's registry in step with them."""

    def __init__(
        self,
        cfg: LatticeAssetConfig,
        registry: AssetRegistry,
        monitor_store: StateStore,
        fetch: Fetch | None = None,
        setup: str | None = None,
        holder: Callable[[Asset], str | None] | None = None,
        changes: Callable[[str], Changes] | None = None,
        practice: Callable[[str, Iterable[str], bool], list[str]] | None = None,
    ) -> None:
        self.cfg, self.registry, self.store = cfg, registry, monitor_store
        self.fetch = fetch or http_fetch(cfg.token)
        self.setup = setup  # the site whose setup these came with, or None for the assets file's
        self.holder = holder or self._holder  # who else an asset belongs to, in words, or None when it is free
        self.changes = changes or (lambda asset_id: {})  # what a person changed about an asset's alarms (sigint.site_alarms)
        self.practice = practice  # for an exercise's setup: which tags aren't its own (sigint.setups.Setups._strange)
        self.wait = 20.0  # seconds a sync waits, in all, for assets that are being run
        self._until = 0.0
        self.again = False  # something was left to do, so the next sync is due before ``refresh``
        self.tries = 0  # syncs in a row that couldn't read an entry: each waits longer than the last to try again
        self.waits = 0  # the same for a select's asset that another setup still has
        self.last_sync: float | None = None
        self.last: list[dict[str, Any]] = []
        self._hierarchies: list[str] | None = None  # their names, read once a sync
        self._units: dict[str, str] = {}  # tag -> its unit, as Lattice last gave it

    @classmethod
    def from_file(cls, path: str, state_url: str | None) -> LatticeAssets:
        from .setups import Setups
        from .state import make_store

        registry, store = AssetRegistry.from_url(state_url), make_store(state_url)
        setups = Setups(state_url, registry, store)  # a setup keeps an asset only while it is there and names it
        return cls(LatticeAssetConfig.load(path), registry, store, holder=lambda a: setups.holder(a, None),
                   changes=setups.changes_to)  # fmt: skip

    # -- Lattice reads --------------------------------------------------------------------------------------
    def _api(self, path: str, **q: Any) -> Any:
        qs = urllib.parse.urlencode({k: v for k, v in q.items() if v is not None})
        return self.fetch(
            f"{self.cfg.url}/api/ns/{urllib.parse.quote(self.cfg.namespace, safe='')}{path}" + (f"?{qs}" if qs else "")
        )

    def resolve(self, ref: str) -> str | None:
        if ref.startswith("lt-"):
            return ref
        hits = self._api("/lookup", ref=ref).get("entities") or []
        return hits[0] if len(hits) == 1 else None

    def gone(self, entity_id: str) -> bool:
        """Whether Lattice says that it retired an id. One it never had isn't gone: that is another Lattice, or one restored
        from before, and pausing for it would end every alarm at once. Nor is one it can't be asked about."""
        return self._whether(entity_id) == "retired"

    def _whether(self, entity_id: str) -> str | None:
        """``there``, ``retired``, or ``unknown`` for an id that Lattice never had. None when it can't be asked."""
        try:
            self._api(f"/entities/{urllib.parse.quote(entity_id)}")  # one that was merged is what it was merged into
            return "there"
        except urllib.error.HTTPError as e:
            if e.code == 404:
                why = e.read().decode(errors="replace")
                if f"{entity_id} was retired" in why:
                    return "retired"
                return "unknown" if f"no entity {entity_id}" in why else None
            log.warning("Lattice didn't say whether %s is still there: %s", entity_id, e)
        except Exception as e:
            log.warning("Lattice didn't say whether %s is still there: %s", entity_id, e)
        return None

    def _lost(self, old: Asset | None, roles: list[str]) -> list[str]:
        """Of the roles that have no sensor now, those whose sensor Lattice no longer has, not only elsewhere."""
        if old is None:
            return []

        def gone(tag: str) -> bool:  # when Lattice can't say, the asset stays as it was until the next sync
            return not self._api("/lookup", ref=f"{self.cfg.tag_scheme}={tag}")["entities"]

        return [r for r in roles if r in old.lost or (r in old.tags and gone(old.tags[r]))]

    def _tag(self, full: dict[str, Any]) -> str | None:
        """The name the historian uses for an entity, if it has one."""
        ids = (x for m in full.get("members") or [] for x in m.get("identifiers") or [])
        return next((str(v) for s, v in ids if s == self.cfg.tag_scheme), None)

    def _has_unit(self, tag: str, attrs: dict[str, Any]) -> None:
        """Remember the unit an entity's readings are in, or that Lattice no longer has one."""
        self._units.pop(tag, None)
        if attrs.get("unit"):
            self._units[tag] = str(attrs["unit"])

    def tags_of(self, entity_id: str) -> tuple[dict[str, Any], dict[str, str]]:
        """``(entity, {role: tag})``: the entity, and the tags of the entities that are part of it. One that is a tag
        itself (a single sensor of a device that has many) is its own."""
        ent = self._api(f"/entities/{urllib.parse.quote(entity_id)}")
        nb = self._api(f"/entities/{urllib.parse.quote(entity_id)}/neighbors", type="part_of", direction="in")
        tags: dict[str, str] = {}
        for child in [ent, *(x for x in nb.get("entities") or [] if x.get("id") != ent.get("id"))]:
            tag = self._tag(ent if child is ent else self._api(f"/entities/{urllib.parse.quote(child['id'])}"))
            if not tag:
                continue
            attrs = child.get("attributes") or {}
            base = tag.rsplit("/", 1)[-1].split(".", 1)[-1]
            role = str(attrs.get(self.cfg.role_attribute) or base)
            if role in tags:  # two temperatures on one device: name them by their entity
                role = base
            tags[role] = tag
            self._has_unit(tag, attrs)
        return ent, tags

    def tags_at(
        self, place_id: str, roles: list[str], where: dict[str, Any], known: dict[str, str]
    ) -> tuple[dict[str, Any], dict[str, str], list[str]]:
        """``(place, {role: tag}, notes)``: the place, the one sensor there for each role, and why a role has none.

        ``known`` (what the asset reads now) is kept while it still fits, so a second sensor in a room changes nothing
        until Lattice says that it is the one that ``measures`` the room."""
        ent = self._api(f"/entities/{urllib.parse.quote(place_id)}")
        pid = ent["id"]
        nb = self._api(
            f"/entities/{urllib.parse.quote(pid)}/neighbors", type="measures,located_in,part_of", direction="in", depth=2
        )
        rels = nb.get("relations") or []
        here = {x["from_entity"] for x in rels if x["type"] == "located_in" and x["to_entity"] == pid}
        measures = {x["from_entity"] for x in rels if x["type"] == "measures" and x["to_entity"] == pid}
        holder = {x["from_entity"]: x["to_entity"] for x in rels if x["type"] == "part_of" and x["to_entity"] in here}
        tags: dict[str, str] = {}
        notes: list[str] = []
        for role in roles:
            fits: dict[str, str] = {}  # tag -> the thing it is part of, or itself
            named: dict[str, str] = {}
            for e in nb.get("entities") or []:
                eid, attrs = e["id"], e.get("attributes") or {}
                if str(attrs.get(self.cfg.role_attribute) or "") != role:
                    continue
                if eid not in measures and (
                    not (eid in here or eid in holder) or any(attrs.get(k) != v for k, v in where.items())
                ):
                    continue
                full = self._api(f"/entities/{urllib.parse.quote(eid)}")
                tag = self._tag(full)
                if not tag:
                    continue
                self._has_unit(tag, attrs)
                if eid in measures:
                    named[tag] = holder.get(eid, eid)
                elif eid in here or not any(  # its own place wins over the place of the thing it is part of
                    x["type"] == "located_in" and x["from_entity"] == eid for x in full.get("relations") or []
                ):
                    fits[tag] = holder.get(eid, eid)
            fits = named or fits
            if known.get(role) in fits:
                tags[role] = known[role]
            elif len(set(fits.values())) == 1:  # one thing, even if two integrations report it
                tags[role] = min(fits)
            elif fits:
                notes.append(
                    f"{len(fits)} sensors there give {role} ({', '.join(sorted(fits))}): say in Lattice which one "
                    f"measures {ent.get('name') or pid}, or narrow them with where"
                )
        return ent, tags, notes

    def joined(self, spec: dict[str, Any], old: Asset | None = None) -> tuple[dict[str, Any], list[str]]:
        """``(conditions, notes)``: an entry's conditions, each with the thing in Lattice it is a reading of and its ``tag``, and
        why any has none. A place's sensor stays the one that ``old`` reads while it still fits."""
        node = conditions.checked(spec["conditions"])
        was = conditions.leaves(old.conditions) if old is not None and old.conditions else []
        done, notes, read = [], [], {}
        for i, leaf in enumerate(conditions.leaves(node)):
            ref, role = str(leaf.get("entity") or leaf["place"]), leaf["role"]
            eid = self.resolve(ref)
            if eid is None:
                notes.append(f"Lattice has no single entity for {ref}")
                done.append(leaf)
                continue
            try:
                if leaf.get("place"):
                    known = {role: was[i]["tag"]} if i < len(was) and was[i].get("tag") else {}
                    ent, tags, why = self.tags_at(eid, [role], dict(leaf.get("where") or {}), known)
                else:
                    if eid not in read:  # several conditions may be about one thing
                        read[eid] = self.tags_of(eid)
                    (ent, tags), why = read[eid], []
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
                notes.append(f"Lattice has no {ref}")
                done.append(leaf)
                continue
            new = {k: v for k, v in leaf.items() if k not in ("place", "where")}
            new |= {"entity": str(ent.get("id") or eid), "name": str(ent.get("name") or eid).split("/", 1)[-1]}
            if role in tags:
                new["tag"] = tags[role]
            else:
                has = f"it has {', '.join(sorted(tags))}" if tags else "no reading of it is known to the historian"
                notes.append(f"{ref} has no {role} to watch: {'; '.join(why) or has}")
            done.append(new)
        return conditions.replaced(node, iter(done)), notes

    def select(self, sel: dict[str, Any]) -> list[str]:
        """The entities of ``kind`` with every relation given (``lift_gas_from: <reference>``), by name."""
        found: list[str] = []
        while True:
            page = self._api("/entities", kind=sel["kind"], limit=1000, offset=len(found))
            rows = page.get("entities") or []
            found += [str(e["id"]) for e in rows]
            if not rows or len(found) >= int(page.get("total") or 0):
                break
        for rtype, ref in sel.items():
            if rtype == "kind":
                continue
            target = self.resolve(str(ref))
            if target is None:
                raise LookupError(f"Lattice has no single entity for {ref}")
            rels = self._api("/relations", entity=target, type=rtype, limit=100000).get("relations") or []
            linked = {x["from_entity"] for x in rels if x["to_entity"] == target}
            found = [e for e in found if e in linked]
        return found

    def upstream_of(self, entity_id: str, known: list[str]) -> list[str]:
        """The entities whose failure reaches this one, nearest first. ``known`` (what the last sync read) is kept when
        Lattice doesn't answer; a Lattice without the route has none."""
        try:
            got = self._api(f"/entities/{urllib.parse.quote(entity_id)}/impact", direction="upstream")
            return [str(e["id"]) for e in got["entities"]]
        except urllib.error.HTTPError as e:
            if e.code == 404:  # the entity was just read, so it is the route that isn't there
                return []
            log.warning("what is upstream of %s could not be read, keeping what was known: %s", entity_id, e)
        except Exception as e:
            log.warning("what is upstream of %s could not be read, keeping what was known: %s", entity_id, e)
        return known

    def within(self, entity_id: str, known: list[dict[str, str]]) -> list[dict[str, str]]:
        """What an entity is part of, nearest first, by every hierarchy Lattice has, but not
        by one whose ontology says that it doesn't contain, such as what flows to what: ids and names, those as near as each other
        together. ``known`` is kept when Lattice doesn't answer; a Lattice without hierarchies has none."""
        try:
            if self._hierarchies is None:
                self._hierarchies = [
                    str(h["name"]) for h in self._api("/hierarchies")["hierarchies"] if h.get("contains") is not False
                ]
            found: list[tuple[int, str, str]] = []
            for h in self._hierarchies:
                for path in self._api(f"/hierarchies/{urllib.parse.quote(h, safe='')}/path", ref=entity_id)["paths"]:
                    found += [(i, str(n["id"]), str(n.get("name") or n["id"])) for i, n in enumerate(reversed(path)) if i]
            out: dict[int, dict[str, str]] = {}
            seen = {entity_id}
            for far, eid, name in sorted(found):
                if eid not in seen:
                    out.setdefault(far, {})[eid] = name
                    seen.add(eid)
            return list(out.values())
        except urllib.error.HTTPError as e:
            if e.code == 404:  # the entity was just read, so it is the route that isn't there
                return []
            log.warning("what %s is part of could not be read, keeping what was known: %s", entity_id, e)
        except Exception as e:
            log.warning("what %s is part of could not be read, keeping what was known: %s", entity_id, e)
        return known

    # -- the registry ---------------------------------------------------------------------------------------
    def sync(self) -> list[dict[str, Any]]:
        """Bring the registry in step with Lattice. Returns one row per configured asset: what happened."""
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        retry = False
        failed = False  # an entry couldn't be read, so nobody can say what is gone
        self.again = False
        self._hierarchies = None
        self._until = time.monotonic() + self.wait
        listed: set[str] = set()  # entities named on their own: a select leaves them to their own entry
        for spec in sorted(self.cfg.assets, key=lambda s: bool(s.get("select"))):
            sel = spec.get("select")
            ref = ref_of(spec)
            try:
                found = [e for e in self.select(sel) if e not in listed] if sel else [self.resolve(ref)]
            except Exception as e:
                rows.append({"entity": ref, "result": "error", "note": f"{type(e).__name__}: {e}"[:300]})
                failed = True
                continue
            if not found or found[0] is None:
                note = "Lattice has nothing that fits" if sel else "Lattice has no single entity for it"
                rows.append({"entity": ref, "result": "not found", "note": note})
                continue
            for eid in found:
                try:
                    row = self._read(spec, ref, str(eid), seen)
                    rows.append(row)
                    seen.add(row["asset"])
                    listed.add(row["entity"])
                except Exception as e:  # one asset that can't be read must not stop the rest
                    if isinstance(e, urllib.error.HTTPError) and e.code == 404 and self.gone(str(eid)):
                        note = "Lattice no longer has it"
                        rows.append({"entity": str(eid) if sel else ref, "result": "not found", "note": note})
                        continue
                    busy = isinstance(e, TimeoutError) and str(e).startswith(BUSY)
                    rows.append(
                        {
                            "entity": str(eid) if sel else ref,
                            "result": "waiting" if busy else "error",
                            "note": f"{type(e).__name__}: {e}"[:300],
                        }
                    )
                    if busy:
                        self.again = True
                        continue
                    if not isinstance(e, Claimed):
                        failed = True
                    elif sel:  # it may have moved here from another site's select, which hasn't let go of it
                        retry = True
        whole = not failed and not self.again  # every entry was read and applied, so what is missing is gone
        asked = {ref_of(s) for s in self.cfg.assets}
        read = {t for i in seen if (x := self.registry.get(i)) is not None for t in x.tags.values()}
        for a in self.registry.all():  # Lattice dropped it, or it left the config: pause, keep its history
            if self._mine(a) and a.id not in seen and not a.dropped and whole:
                state = self._whether(str(a.entity)) if a.entity else None
                if a.entity and state in (None, "unknown") and a.source.get("ref") in asked \
                        and not (a.tags and set(a.tags.values()) <= read):
                    # Lattice was rebuilt and may not have it yet, or can't be asked. Unless others read all of its tags now
                    why = "never had it: was it rebuilt, or restored from before?" if state else "didn't say whether it is gone"
                    note = f"still watched, though Lattice has nothing that fits. It {why}"
                    rows.append({"asset": a.id, "entity": a.entity, "result": "error", "note": note})
                    failed = True
                    continue
                retired = state == "retired"
                self.registry.set_status(a.id, "paused", dropped=True, retired=retired)
                note = "retired in Lattice" if retired else "no longer in Lattice or the config"
                rows.append({"asset": a.id, "entity": a.entity, "result": "paused", "note": note})
        self.tries = self.tries + 1 if failed else 0
        self.waits = self.waits + 1 if retry else 0
        self.last_sync, self.last = time.time(), rows
        return rows

    def _mine(self, a: Asset) -> bool:
        """Whether this reader registered an asset, so may pause it: a setup's are its own, whatever their namespace."""
        if self.setup is not None or a.source.get("setup") is not None:
            return bool(a.source.get("setup") == self.setup)
        return bool(a.source.get("lattice") == self.cfg.namespace)

    def _holder(self, a: Asset) -> str | None:
        other = a.source.get("setup")
        return f"{other}'s setup" if other != self.setup and other is not None and not a.dropped else None

    def due(self) -> bool:
        # after a failure in a minute, then two, four ... up to ``refresh``: reading a Lattice that is down is slow
        n = self.tries or self.waits
        wait = min(self.cfg.refresh, 60.0 * 2 ** min(n - 1, 20)) if n else self.cfg.refresh
        return self.again or self.last_sync is None or time.time() - self.last_sync >= wait

    def _read(self, spec: dict[str, Any], ref: str, eid: str, taken: set[str]) -> dict[str, Any]:
        """Read one asset from Lattice and apply it."""

        def asset_id(ent: dict[str, Any]) -> str:
            full = str(ent.get("name") or eid)
            if spec.get("select") and spec.get("id"):
                got = _slug(str(spec["id"]).replace("{name}", full.split("/", 1)[-1]))
            else:
                got = str(spec.get("id") or _slug(full))
            if got in taken:
                raise Claimed(f"asset id {got!r} is already used by another entry")
            return got

        notes: list[str] = []
        joined = None
        if spec.get("conditions"):
            ent = self._api(f"/entities/{urllib.parse.quote(eid)}")
            joined, notes = self.joined(spec, self.registry.get(asset_id(ent)))
            tags: dict[str, str] = {}
            for c in conditions.leaves(joined):
                if c.get("tag") and c["tag"] not in tags.values():
                    names = (c["role"] if n == 1 else f"{c['role']} {n}" for n in itertools.count(1))
                    tags[next(k for k in names if k not in tags)] = c["tag"]
        elif spec.get("place"):
            roles = list(dict.fromkeys(str(r) for k in ("limits", "forecast") for r in spec.get(k) or {}))
            old = self.registry.get(asset_id(self._api(f"/entities/{urllib.parse.quote(eid)}")))
            ent, tags, notes = self.tags_at(eid, roles, dict(spec.get("where") or {}), old.tags if old is not None else {})
        else:
            ent, tags = self.tags_of(eid)
        # a merged id resolves to the winner
        return self._apply(spec, ref, ent, str(ent.get("id") or eid), tags, asset_id(ent), notes, joined)

    def _apply(
        self,
        spec: dict[str, Any],
        ref: str,
        ent: dict[str, Any],
        eid: str,
        tags: dict[str, str],
        asset_id: str,
        notes: list[str],
        joined: dict[str, Any] | None = None,
        upstream: list[str] | None = None,
        within: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Register an asset as its entry has it, with what a person changed about its alarms. ``upstream`` and
        ``within`` are what is upstream of it and what it is part of, when that is known already; else Lattice is asked."""
        if self.practice and self.setup and (strange := self.practice(self.setup, tags.values(), joined is not None)):
            raise ValueError(f"{asset_id!r} is part of an exercise, and {', '.join(strange)} is another site's")
        name = str(ent.get("name") or eid).split("/", 1)[-1]
        limits = {str(r): dict(v or {}) for r, v in (spec.get("limits") or {}).items()}
        forecasts = {str(r): dict(v or {}) for r, v in (spec.get("forecast") or {}).items()}
        own: dict[str, Any] | None = None
        site = Watched(limits, forecasts, spec.get("conditions"))
        now = site.changed(self.changes(asset_id))
        if now.alarms() != site.alarms():
            own = {"limits": limits, "forecast": forecasts, "conditions": spec.get("conditions"), "joined": joined, "tags": tags,
                   "units": {t: self._units[t] for t in tags.values() if t in self._units}, "notes": notes}  # fmt: skip
            limits, forecasts = now.limits, forecasts_of({"forecast": now.forecast})
            if joined and not now.conditions:
                joined, tags, notes = None, {}, []
        else:
            forecasts = forecasts_of(spec)
        missing = sorted(set(limits) - set(tags))
        unread = sorted(set(forecasts) - set(tags) - set(missing))
        want: dict[str, Any] = {"ref": ref, "lattice": self.cfg.namespace, "limits": limits}
        if forecasts:
            want["forecast"] = forecasts
        if joined:
            want["conditions"] = spec["conditions"]
        if own:
            want["own"] = own
        if spec.get("site"):
            want["site"] = str(spec["site"])
        elif self.practice:  # also once its setup is gone, when its tags would be asked
            want["site"] = self.setup
        if self.setup is not None:
            want["setup"] = self.setup
        if spec.get("trial") and str(self.setup).startswith(ALARM):  # never a site's own asset: nobody would hear of it
            want["trial"] = True
        reasons = list(notes)
        if missing:
            reasons.append(f"{NO_TAG} limit(s) {', '.join(missing)} in Lattice")
        if unread:
            reasons.append(f"{NO_TAG} forecast(s) {', '.join(unread)} in Lattice")
        old = self.registry.get(asset_id)
        if old is not None and (had := self.holder(old)):
            if self.practice:
                log.warning("asset id %r of the exercise at %s is already in %s", asset_id, self.setup, had)
                raise Claimed(f"asset id {asset_id!r} is taken already")
            raise Claimed(f"asset id {asset_id!r} is already in {had}")
        was = old if old is not None and old.entity == eid else None  # what was known of another thing says nothing
        if upstream is None:
            upstream = self.upstream_of(eid, was.upstream if was is not None else [])
        if within is None:
            within = self.within(eid, was.within if was is not None else [])
        units = {t: self._units[t] for t in tags.values() if t in self._units}
        same = old is not None and old.tags == tags and old.source == want and old.entity == eid and old.name == name
        same = same and old is not None and old.conditions == joined
        if old is not None and same and old.reasons[: len(reasons)] == reasons:
            if (old.upstream, old.within, old.units) != (upstream, within, units):  # none changes a monitor: keep their state
                with self._alone(asset_id):
                    old = self.registry.get(asset_id) or old
                    old.upstream, old.within, old.units = upstream, within, units
                    self.registry.put(old)
                if old.status != "paused":
                    return {"asset": asset_id, "entity": eid, "result": "updated", "tags": len(tags)}
            old = self.registry.get(asset_id) or old  # a person may have paused or resumed it meanwhile
            whole = not missing and not unread
            note = {"note": "; ".join(old.reasons)} if old.reasons else {}  # still waiting for a person: keep saying so
            if old.held:
                if old.dropped:  # it is back, and still paused
                    self.registry.set_status(asset_id, "paused")
                row = {"asset": asset_id, "entity": eid, "result": "unchanged", "tags": len(tags)}
                return {**row, "status": "paused", "note": "; ".join([HELD, *old.reasons])}
            if old.status == "paused" and (whole or old.dropped):
                self.registry.set_status(asset_id, "active" if whole else "review")
                return {"asset": asset_id, "entity": eid, "result": "resumed", "tags": len(tags), **({} if whole else note)}
            return {"asset": asset_id, "entity": eid, "result": "unchanged", "tags": len(tags), **note}
        a = Asset(id=asset_id, tags=tags, entity=eid, name=name, source=want, setpoints=limits, upstream=upstream, within=within,
                  units=units, conditions=joined)  # fmt: skip
        with self._alone(asset_id):
            return self._register(a, limits, forecasts, reasons, missing, unread)

    def rework(self, a: Asset) -> dict[str, Any]:
        """Watch a registered asset by what its alarms are now, without asking Lattice: nothing there has changed."""
        had, src = a.source.get("own") or {}, own_of(a)
        self._until, self._units = time.monotonic() + self.wait, dict(had.get("units", a.units))
        notes = had.get("notes", [r for r in a.reasons if not r.startswith(FOUND_HERE)])
        spec = {"limits": src.limits, "forecast": src.forecast, "conditions": src.conditions, "site": a.source.get("site")}
        tags, joined = had.get("tags", a.tags), had.get("joined", a.conditions)
        ref, ent = str(a.source["ref"]), {"name": a.name}
        return self._apply(spec, ref, ent, str(a.entity), tags, a.id, notes, joined, upstream=a.upstream, within=a.within)

    def carry_seen(self, old: Asset, new_id: str) -> None:
        """Tell an alarm's new asset when its readings were last heard, as the one before it knew. A sensor that has been dead
        for days would count as silent only from now otherwise."""
        with self._alone(new_id):
            new = self.registry.get(new_id)
            since = str(pd.Timestamp(old.watched_since or old.created, unit="s", tz="UTC"))
            if new is not None and (know := {t: old.seen.get(t, since) for t in new.tags.values() if t in old.tags.values()}):
                new.seen = know | new.seen
                trends = new.source.get("forecast")
                only_silence = not (trends or new.conditions) and all(
                    set(lim) <= {"silent_after"} for lim in new.setpoints.values()
                )
                if only_silence and new.tags == old.tags and new.cursor is None:  # what it says must be since then: read on
                    new.cursor = old.cursor
                self.registry.put(new)

    @contextmanager
    def _alone(self, asset_id: str) -> Iterator[None]:
        """While nothing runs an asset: a run writes it back when it ends, so a change made meanwhile would be lost."""
        while True:
            with self.store.lease(f"asset/{asset_id}") as ok:
                if ok:
                    yield
                    return
            if time.monotonic() >= self._until:
                raise TimeoutError(f"{BUSY}: {asset_id} is changed at the next sync, or when this is sent again")
            time.sleep(0.2)

    def _register(
        self,
        a: Asset,
        limits: dict[str, dict[str, Any]],
        forecasts: dict[str, dict[str, Any]],
        reasons: list[str],
        missing: list[str],
        unread: list[str],
    ) -> dict[str, Any]:
        """Put a new or changed asset in the registry and fit its monitors, while nothing runs it."""
        asset_id, eid, tags = a.id, str(a.entity), a.tags
        old = self.registry.get(asset_id)
        a.watched_since = time.time()
        a.lost = self._lost(old, [*missing, *unread])
        if old is not None:
            if old.tags == tags:
                a.watched_since = old.watched_since
            a.seen = {t: at for t, at in old.seen.items() if t in tags.values()}
            a.holding = {t: h for t, h in old.holding.items() if t in tags.values()}
            if a.conditions and old.source.get("conditions") == a.source.get("conditions"):  # else it is judged afresh
                a.judged = old.judged | {"last": {t: r for t, r in (old.judged.get("last") or {}).items() if t in tags.values()}}
            a.created, a.cursor, a.last_data, a.last_run = old.created, old.cursor, old.last_data, old.last_run
            for m in old.monitors:
                self.store.delete(m.monitor_id)
        from .pipeline import Pipeline

        # forecasts first, so a limit crossed in the same run finds the forecast that foretold it
        watch = [("forecast", role, fc, forecast_pipeline(tags[role], fc)) for role, fc in forecasts.items() if role in tags]
        for role, lim in limits.items():
            off = f"limits:{role}" in own_of(a).alarms() and lim.get("low") is None and lim.get("high") is None
            if role in tags and not off:  # an alert that is open closes with the monitor
                cfg = limits_pipeline(tags[role], lim.get("low"), lim.get("high"), lim.get("on_delay"))
                watch.append(("limits", role, lim, cfg))
        for source, role, given, cfg in watch:
            low, high = given.get("low"), given.get("high")
            m = MonitorEntry(
                name=f"{source}:{role}",
                monitor_id=f"{asset_id}:{source}:{role}",
                source=source,
                detector=cfg["detector"]["name"],
                kind="univariate",
                columns=[tags[role]],
            )
            inside = next(
                v
                for v in (
                    (low + high) / 2 if low is not None and high is not None else None,
                    high - 1 if high is not None else None,
                    low + 1 if low is not None else None,
                    0.0,
                )
                if v is not None
            )
            # fitted "long ago", so no reading the historian holds counts as late
            idx = pd.date_range("2000-01-01", periods=2, freq="min")
            try:
                mon = Monitor(m.monitor_id, Pipeline.from_config(cfg), store=self.store, reset=True)
                mon.fit(pd.DataFrame({tags[role]: [inside, inside]}, index=idx))
                m.status, m.threshold = "fitted", 0.5
            except Exception as e:  # a bad limit must not stop the asset's other monitors
                m.status, m.error = "error", f"{type(e).__name__}: {e}"[:300]
            a.monitors.append(m)
        a.reasons += reasons
        off = bool(a.source.get("own")) and not a.monitors  # a person turned it off, but for a silence perhaps
        if not a.conditions and not off and not any(m.status == "fitted" for m in a.monitors):
            a.reasons.append(NOTHING)
        latest = self.registry.get(asset_id)  # a person may have paused or resumed it meanwhile
        a.held = latest is not None and latest.held
        a.status = "paused" if a.held else "review" if a.reasons else "active"
        if a.reasons and old is not None and old.status == "active":
            state = "only partly" if a.partly_watched else "no longer"
            log.warning("%s is %s watched: %s", asset_id, state, "; ".join(a.reasons))
        self.registry.put(a)
        return {
            "asset": asset_id,
            "entity": eid,
            "result": "added" if old is None else "updated",
            "tags": len(tags),
            "monitors": len(a.monitors),
            "status": a.status,
            **({"note": "; ".join([HELD] * a.held + a.reasons)} if a.held or a.reasons else {}),
        }
