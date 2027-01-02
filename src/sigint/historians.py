"""More than one historian for one Sigint, each read on its own (areed145/relay#471).

``sigint serve --source`` names the historian that everything is read from. A second field, or a site that is only an
exercise, often has one of its own. The node's file says which there are (``--historians`` or ``SIGINT_HISTORIANS``)::

    historians:
      fields: {url: "influx+http://fields-db:8086?org=fields&bucket=readings", token_env: FIELDS_INFLUX_TOKEN}

and a site's setup says which of them its readings are in, with ``historian: fields``. A setup can only name one that the
file has, so it can't send Sigint, or a token, somewhere else. Everything else is read from ``--source``.

``sigint serve`` reads each historian in a thread of its own, so one that is slow or away leaves the alarms of the other
sites on time. :class:`Historians` is the :class:`~sigint.runner.DataSource` that finds the right one for each tag, for
what isn't read on a schedule: a chart, a story, a try-out.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections.abc import Callable, Iterable
from typing import Any

import pandas as pd

from .assets import Asset, AssetRegistry
from .runner import DataSource, NoHistorian, source_from_url
from .utils import no_readings

_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
SOON = 0.5  # seconds before a tag that no asset had is looked for again
KEEP = 5.0  # seconds what each site's setup says is kept: a screen asks for many tags at once


def load(path: str | None) -> dict[str, DataSource]:
    """The historians in the node's file, by name."""
    if not path:
        return {}
    import yaml

    with open(path) as f:
        raw = yaml.safe_load(f) or {}
    given = raw.get("historians") if isinstance(raw, dict) else None
    if not isinstance(given, dict) or set(raw) != {"historians"}:
        raise ValueError(f"{path}: it needs historians, each with a name and a url, and nothing else")
    out: dict[str, DataSource] = {}
    for name, spec in given.items():
        what = f"{path}: historian {name!r}"
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise ValueError(f"{what} must be lowercase letters, digits, '-' or '_'")
        if not isinstance(spec, dict) or not spec.get("url") or set(spec) - {"url", "token_env"}:
            raise ValueError(f"{what} needs a url, and takes only a token_env beside it")
        token = None
        if env := spec.get("token_env"):
            if not (token := os.environ.get(str(env))):
                raise ValueError(f"{what}: {env} is not set")
        try:
            out[name] = source_from_url(os.path.expandvars(str(spec["url"])), token=token, shared_token=False)
        except ValueError as e:
            raise ValueError(f"{what}: {e}") from e
    return out


class Historians:
    """Every historian this Sigint reads, as one data source: each tag is read from its own site's."""

    def __init__(self, default: DataSource, named: dict[str, DataSource], sites: Callable[[], dict[str, str | None]],
                 registry: AssetRegistry):  # fmt: skip
        self.default, self.named, self.registry = default, named, registry
        self._sites = sites  # each site that has a setup, and the historian it names
        self.name = default.name
        self._kept: tuple[float, dict[str, str | None]] | None = None
        self._tags: tuple[float, dict[str, str | None]] = (float("-inf"), {})
        self._lock = threading.Lock()

    def sites(self) -> dict[str, str | None]:
        with self._lock:
            if self._kept is None or time.monotonic() - self._kept[0] > KEEP:
                self._kept = time.monotonic(), self._sites()
            return self._kept[1]

    def changed(self) -> None:
        """A site's setup was sent or taken away."""
        with self._lock:
            self._kept, self._tags = None, (float("-inf"), {})

    def of(self, asset: Asset) -> str | None:
        """The name of the historian an asset is read from, or None for the default one. An asset whose tags are in several
        goes with one that is not the default, so that only the others can keep it waiting."""
        return next((n for n in self._names(asset) if n), None)

    def _names(self, asset: Asset) -> list[str | None]:
        """Which historians have an asset's tags: its own site's, else each tag's."""
        sites, source = self.sites(), asset.source or {}
        site = source.get("setup") if source.get("setup") in sites else source.get("site")
        if site and not asset.conditions:  # joined conditions can be about things at several sites
            return [sites.get(str(site))]
        return list(dict.fromkeys(sites.get(t.partition("/")[0]) for t in asset.tags.values())) or [None]

    def serving(self, asset: Asset) -> DataSource:
        """What to read an asset from: one historian, or this when its tags are in several."""
        names = self._names(asset)
        return self.get(names[0]) if len(names) == 1 else self

    def get(self, name: str | None) -> DataSource:
        if name is None:
            return self.default
        if name not in self.named:
            raise NoHistorian(f"this Sigint has no historian called {name!r}: it is in a site's setup and not in its file")
        return self.named[name]

    def read(self, tags: list[str], start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
        return self.each(tags, lambda s, mine: s.read(mine, start, end))

    def last(self, tags: list[str], before: pd.Timestamp, after: pd.Timestamp | None = None) -> pd.DataFrame:
        def newest(source: DataSource, mine: list[str]) -> pd.DataFrame:
            last = getattr(source, "last", None)
            return no_readings(mine) if last is None else last(mine, before, after)

        return self.each(tags, newest)

    def each(self, tags: list[str], read: Callable[[DataSource, list[str]], pd.DataFrame]) -> pd.DataFrame:
        by: dict[str | None, list[str]] = {}
        for tag, name in self._where(tags):
            by.setdefault(name, []).append(tag)
        frames = [f for name, mine in by.items() if not (f := read(self.get(name), mine)).empty]
        if not frames:
            return no_readings(tags)
        return frames[0] if len(frames) == 1 else pd.concat(frames, axis=1).sort_index()

    def _where(self, tags: list[str]) -> Iterable[tuple[str, str | None]]:
        """Each tag with its historian: that of the site it names (``<site>/<ref>``), else of the asset that has it."""
        sites = self.sites()
        rest = [t for t in tags if t.partition("/")[0] not in sites]
        held = self._of_tags(rest) if rest and any(sites.values()) else {}
        return [(t, sites[s] if (s := t.partition("/")[0]) in sites else held.get(t)) for t in tags]

    def _of_tags(self, tags: list[str]) -> dict[str, str | None]:
        """The historian of each tag that an asset has. Kept as long as the sites, since one answer asks twice, but looked up
        again for a tag that isn't there: its asset can be new."""
        with self._lock:
            at, held = self._tags
        age = time.monotonic() - at
        if age > KEEP or (age > SOON and any(t not in held for t in tags)):
            held = {t: of for a in self.registry.all() for of in [self.of(a)] for t in a.tags.values()}
            with self._lock:
                self._tags = time.monotonic(), held
        return held


def named_in(setup: dict[str, Any]) -> str | None:
    """The historian a setup names; ``ValueError`` when it is no name."""
    name = setup.get("historian")
    if name is not None and not isinstance(name, str):
        raise ValueError(f"historian must be the name of one, not {name!r}")
    return name or None
