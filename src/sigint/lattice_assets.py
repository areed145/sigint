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

A tag's role is its device class (``temperature``), else the last part of its entity id. Each limit becomes a
``limits:<role>`` range monitor that alerts as soon as the value has been outside for ``on_delay``, with no history
to learn from. Every alert carries the asset's Lattice id, so Dispatch's case, Conn's panel and Seer's answer all
name the same thing.

Each asset also keeps what is upstream of it (Lattice's ``/entities/<id>/impact``, along the relations its ontology
marks with ``impact``), read at sync and kept, so an alarm can be marked as the consequence of one upstream even while
Lattice is out of reach (:func:`sigint.events.root_of`).

Sync is idempotent: an asset whose tags and limits are unchanged keeps its monitors' state; a change refits them.
Assets Lattice no longer knows are paused, never deleted, so their history stays.

    sigint lattice-sync assets.yaml            # once, and print what changed
    sigint serve --source ... --lattice-assets assets.yaml    # at start, then every ``refresh``
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from .assets import Asset, AssetRegistry, MonitorEntry
from .state import Monitor, StateStore

log = logging.getLogger("sigint.lattice")

Fetch = Callable[[str], Any]


@dataclass
class LatticeAssetConfig:
    url: str
    namespace: str = "home"
    token: str | None = None
    tag_scheme: str = "ha_entity"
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
        token = os.environ.get(str(lat.get("token_env") or "LATTICE_TOKEN"))
        assets = raw.get("assets") or []
        for i, a in enumerate(assets):
            if not isinstance(a, dict) or not a.get("entity"):
                raise ValueError(f"{path}: assets[{i}] needs an entity (a Lattice reference or id)")
        return cls(
            url=url.rstrip("/"),
            namespace=str(lat.get("namespace") or "home"),
            token=token,
            tag_scheme=str(raw.get("tag_scheme") or "ha_entity"),
            refresh=pd.Timedelta(str(raw.get("refresh") or "1h")).total_seconds(),
            assets=assets,
        )


def http_fetch(token: str | None = None, timeout: float = 15.0) -> Fetch:
    """GET a Lattice URL as JSON."""

    def get(url: str) -> Any:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - the configured Lattice URL
            return json.loads(r.read())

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


class LatticeAssets:
    """Reads the configured assets from Lattice and keeps Sigint's registry in step with them."""

    def __init__(
        self, cfg: LatticeAssetConfig, registry: AssetRegistry, monitor_store: StateStore, fetch: Fetch | None = None
    ) -> None:
        self.cfg, self.registry, self.store = cfg, registry, monitor_store
        self.fetch = fetch or http_fetch(cfg.token)
        self.last_sync: float | None = None
        self.last: list[dict[str, Any]] = []

    @classmethod
    def from_file(cls, path: str, state_url: str | None) -> LatticeAssets:
        from .state import make_store

        return cls(LatticeAssetConfig.load(path), AssetRegistry.from_url(state_url), make_store(state_url))

    # -- Lattice reads --------------------------------------------------------------------------------------
    def _api(self, path: str, **q: Any) -> Any:
        qs = urllib.parse.urlencode({k: v for k, v in q.items() if v is not None})
        return self.fetch(f"{self.cfg.url}/api/ns/{self.cfg.namespace}{path}" + (f"?{qs}" if qs else ""))

    def resolve(self, ref: str) -> str | None:
        if ref.startswith("lt-"):
            return ref
        hits = self._api("/lookup", ref=ref).get("entities") or []
        return hits[0] if len(hits) == 1 else None

    def tags_of(self, entity_id: str) -> tuple[dict[str, Any], dict[str, str]]:
        """``(entity, {role: tag})``: the entity, and the tags of the entities that are part of it."""
        ent = self._api(f"/entities/{urllib.parse.quote(entity_id)}")
        nb = self._api(f"/entities/{urllib.parse.quote(entity_id)}/neighbors", type="part_of", direction="in")
        tags: dict[str, str] = {}
        for child in nb.get("entities") or []:
            if child.get("id") == ent.get("id"):
                continue
            full = self._api(f"/entities/{urllib.parse.quote(child['id'])}")
            tag = next(
                (v for m in full.get("members") or [] for s, v in m.get("identifiers") or [] if s == self.cfg.tag_scheme), None
            )
            if not tag:
                continue
            attrs = child.get("attributes") or {}
            base = str(tag).rsplit("/", 1)[-1].split(".", 1)[-1]
            role = str(attrs.get("device_class") or base)
            if role in tags:  # two temperatures on one device: name them by their entity
                role = base
            tags[role] = str(tag)
        return ent, tags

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

    # -- the registry ---------------------------------------------------------------------------------------
    def sync(self) -> list[dict[str, Any]]:
        """Bring the registry in step with Lattice. Returns one row per configured asset: what happened."""
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for spec in self.cfg.assets:
            ref = str(spec["entity"])
            try:
                eid = self.resolve(ref)
                if eid is None:
                    rows.append({"entity": ref, "result": "not found", "note": "Lattice has no single entity for it"})
                    continue
                ent, tags = self.tags_of(eid)
                eid = str(ent.get("id") or eid)  # a merged id resolves to the winner
                rows.append(self._apply(spec, ref, ent, eid, tags))
                seen.add(rows[-1]["asset"])
            except Exception as e:  # one asset that can't be read must not stop the rest
                rows.append({"entity": ref, "result": "error", "note": f"{type(e).__name__}: {e}"[:300]})
        for a in self.registry.all():  # Lattice dropped it, or it left the config: pause, keep its history
            if a.source.get("lattice") == self.cfg.namespace and a.id not in seen and a.status != "paused":
                errored = any(r.get("result") == "error" for r in rows)
                if not errored:
                    self.registry.set_status(a.id, "paused")
                    rows.append(
                        {"asset": a.id, "entity": a.entity, "result": "paused", "note": "no longer in Lattice or the config"}
                    )
        self.last_sync, self.last = time.time(), rows
        return rows

    def due(self) -> bool:
        return self.last_sync is None or time.time() - self.last_sync >= self.cfg.refresh

    def _apply(self, spec: dict[str, Any], ref: str, ent: dict[str, Any], eid: str, tags: dict[str, str]) -> dict[str, Any]:
        name = str(ent.get("name") or eid).split("/", 1)[-1]
        asset_id = str(spec.get("id") or _slug(str(ent.get("name") or eid)))
        limits = {str(r): dict(v or {}) for r, v in (spec.get("limits") or {}).items()}
        missing = sorted(set(limits) - set(tags))
        want: dict[str, Any] = {"ref": ref, "lattice": self.cfg.namespace, "limits": limits}
        if spec.get("site"):
            want["site"] = str(spec["site"])
        old = self.registry.get(asset_id)
        upstream = self.upstream_of(eid, old.upstream if old is not None else [])
        if old is not None and old.tags == tags and old.source == want and old.entity == eid and old.name == name:
            if old.upstream != upstream:  # what is upstream changes no monitor: keep their state
                old.upstream = upstream
                self.registry.put(old)
                if old.status != "paused":
                    return {"asset": asset_id, "entity": eid, "result": "updated", "tags": len(tags)}
            if old.status == "paused" and not missing:
                self.registry.set_status(asset_id, "active")
                return {"asset": asset_id, "entity": eid, "result": "resumed", "tags": len(tags)}
            return {"asset": asset_id, "entity": eid, "result": "unchanged", "tags": len(tags)}
        a = Asset(id=asset_id, tags=tags, entity=eid, name=name, source=want, setpoints=limits, upstream=upstream)
        if old is not None:
            a.created, a.cursor, a.last_data, a.last_run = old.created, old.cursor, old.last_data, old.last_run
            for m in old.monitors:
                self.store.delete(m.monitor_id)
        from .pipeline import Pipeline

        for role, lim in limits.items():
            if role not in tags:
                continue
            low, high = lim.get("low"), lim.get("high")
            cfg = limits_pipeline(tags[role], low, high, lim.get("on_delay"))
            m = MonitorEntry(
                name=f"limits:{role}",
                monitor_id=f"{asset_id}:limits:{role}",
                source="limits",
                detector="range",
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
        if missing:
            a.reasons.append(f"no tag for limit(s) {', '.join(missing)} in Lattice")
        if not a.monitors or not any(m.status == "fitted" for m in a.monitors):
            a.reasons.append("no limit could be monitored")
        a.status = "review" if a.reasons else "active"
        self.registry.put(a)
        return {
            "asset": asset_id,
            "entity": eid,
            "result": "added" if old is None else "updated",
            "tags": len(tags),
            "monitors": len(a.monitors),
            "status": a.status,
            **({"note": "; ".join(a.reasons)} if a.reasons else {}),
        }
