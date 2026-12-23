"""Alarms that only apply in some operating modes, such as motion while a house is empty (areed145/relay#48).

A site's mode is its control layer's: at home, a helper in Home Assistant. Relay's hub says when it changes
(``relay.<hub>.mode.changed``), and Sigint keeps the last one it heard for each site. An alarm record lists the modes it
applies in::

    - id: motion-inside
      match: {monitor: "limits:motion"}
      summary: "Something moved in {name}"
      modes: [away, vacation]

In any other mode what it finds is still an event, with ``suppressed`` saying which mode held it back, but nobody is told
(ISA-18.2 calls this suppression by design). If it is still going on when the mode changes to one the record lists, it is told
then. An alert somebody was already told of isn't taken back.

What an alarm finds is judged by the modes its site was in while that went on, not by the mode when Sigint looks, so whoever comes
home before the next run doesn't silence what happened while they were away.

When in doubt an alarm goes off. Nothing is held back by a mode that isn't known: none was heard, the source took it away, or
Relay, which says it again each day, hasn't for two. Nor is anything by a record that lists a mode the site doesn't have, since a
misspelled name would otherwise silence it for good.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from typing import Any

import pandas as pd

from .state import StateStore, make_store

log = logging.getLogger("sigint.modes")


GOOD_FOR = pd.Timedelta("2D")  # a mode Relay has not said for this long isn't known any more
KEEP = 200  # changes of mode, per site


def _t(v: Any) -> pd.Timestamp:
    t = pd.Timestamp(v)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


class Modes:
    """Each site's operating modes as Relay said them, in a state store namespace: the one now, and those before it."""

    def __init__(self, store: StateStore, now: Callable[[], pd.Timestamp] | None = None) -> None:
        self.store = store
        self.now = now or (lambda: pd.Timestamp.now(tz="UTC"))
        self._lock = threading.Lock()

    @classmethod
    def from_url(cls, url: str | None) -> Modes:
        return cls(make_store(url, namespace="modes"))

    def put(self, data: dict[str, Any]) -> bool:
        """Keep what a ``relay.mode.changed`` says. True when the site's mode, or the names it has, changed. One that was
        said before what is kept changes nothing: Relay delivers a message again when it couldn't be handled."""
        site, mode = str(data["site"]), data.get("mode")
        since, said = _t(data["since"]).isoformat(), _t(data["said"]).isoformat()
        names = [str(m) for m in data.get("modes") or []]
        with self._lock:
            old = self.get(site)
            if old is not None and _t(said) < _t(old["said"]):
                return False
            past = old["past"] if old is not None else []
            changed = old is None or (old["mode"], old["since"]) != (mode, since)
            if changed:
                if old is not None and data.get("was") not in (old["mode"], mode):  # one in between was never heard
                    past = [*past, {"mode": None, "since": old["said"]}]
                past = [p for p in past if _t(p["since"]) < _t(since)][-KEEP:] + [{"mode": mode, "since": since}]
            new = {"site": site, "mode": mode, "since": since, "modes": names, "said": said, "past": past}
            self.store.put(site, json.dumps(new).encode())
        return changed or (old is not None and old["modes"] != names)

    def get(self, site: str) -> dict[str, Any] | None:
        raw = self.store.get(site)
        return json.loads(raw) if raw is not None else None

    def all(self) -> list[dict[str, Any]]:
        """Each site's mode now. One that Relay hasn't said for too long is null."""
        out = []
        for k in sorted(self.store.keys()):
            if (m := self.get(k)) is not None:
                fresh = self.now() <= _t(m["said"]) + GOOD_FOR
                out.append({**{x: m[x] for x in ("site", "since", "modes", "said")}, "mode": m["mode"] if fresh else None})
        return out

    def judged(
        self, wanted: tuple[str, ...], site: str | None, start: Any = None, end: Any = None
    ) -> tuple[dict[str, Any] | None, str]:
        """``(what holds an alarm back, why nothing can)``: the mode and since when, for an alarm that applied in none of the
        modes its site was in from ``start`` to ``end`` (both now, when left out); or a note, when that can't be told."""
        if not wanted:
            return None, ""
        kept = self.get(site) if site else None
        unknown = f"the mode of {site or 'its site'} isn't known, so it applies in every mode"
        if kept is None:
            return None, unknown
        now = self.now()
        first = min(_t(start), now) if start is not None else now  # a reading from a clock that is ahead is from now
        last = max(first, min(_t(end), now)) if end is not None else now
        if last > _t(kept["said"]) + GOOD_FOR:
            return None, unknown
        if kept["modes"] and (wrong := [m for m in wanted if m not in kept["modes"]]):
            return None, f"{site} has no mode {' or '.join(wrong)}, so it applies in every mode"
        past = kept["past"]
        if first < _t(past[0]["since"]):
            return None, unknown
        ends = [_t(p["since"]) for p in past[1:]] + [None]
        during = [p for p, until in zip(past, ends, strict=True) if _t(p["since"]) <= last and (until is None or first < until)]
        if any(not p["mode"] for p in during):
            return None, unknown
        return (None if any(p["mode"] in wanted for p in during) else dict(during[-1])), ""


class Holding:
    """What holds back what an event did: its alarm record's modes, against its site's then. Given to
    :class:`~sigint.events.EventLog`."""

    def __init__(self, modes: Modes, registry: Any, record_of: Any) -> None:
        self.modes, self.registry, self.record_of = modes, registry, record_of

    def __call__(self, event: Any, start: Any = None, end: Any = None) -> dict[str, Any] | None:
        from .headless import site_of

        try:
            rec = self.record_of(event)
            if rec is None or not rec.modes:
                return None
            return self.modes.judged(rec.modes, site_of(event, self.registry.get(event.asset)), start, end)[0]
        except Exception as e:  # nothing here may keep an alarm from going off
            log.warning("could not tell whether %s applies in this mode, so it does: %s", event.id, e)
            return None
