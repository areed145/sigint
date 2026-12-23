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
home before the next run doesn't silence what happened while they were away. The word of a change can come after the run it
mattered to, so what was held back is judged again whenever more is known, also when it is over by then.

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
        now = self.now()  # Relay's clock may be ahead, and what it says later must not be taken for older
        since, said = min(_t(data["since"]), now).isoformat(), min(_t(data["said"]), now).isoformat()
        names = [str(m) for m in data.get("modes") or []]
        with self._lock:
            old = self.get(site)
            if old is not None and _t(said) < _t(old["said"]):
                return False
            if old is not None and old["mode"] == mode and _t(data["since"]) > now:
                since = old["since"]
            past = old["past"] if old is not None else []
            changed = old is None or (old["mode"], old["since"]) != (mode, since)
            if changed:
                was = data.get("was")  # null with the same mode: Relay had forgotten it, and nothing says it was another,
                forgot = old is not None and was is None and old["mode"] == mode and _t(since) <= _t(old["said"]) + GOOD_FOR
                if old is not None and was not in (old["mode"], mode) and not forgot:  # unless it was silent for too long
                    # one in between was never heard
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
        first, last = self.span(start, end)
        if last > _t(kept["said"]) + GOOD_FOR:
            return None, unknown
        if kept["modes"] and (wrong := [m for m in wanted if m not in kept["modes"]]):
            return None, f"{site} has no mode {' or '.join(wrong)}, so it applies in every mode"
        if first < _t(kept["past"][0]["since"]):
            return None, unknown
        during = self._during(kept, first, last)
        if any(not p["mode"] for p in during):
            return None, unknown
        return (None if any(p["mode"] in wanted for p in during) else dict(during[-1])), ""

    def span(self, start: Any = None, end: Any = None) -> tuple[pd.Timestamp, pd.Timestamp]:
        """From ``start`` to ``end``, or now. A reading from a clock that is ahead is from now."""
        now = self.now()
        first = min(_t(start), now) if start is not None else now
        return first, max(first, min(_t(end), now)) if end is not None else now

    @staticmethod
    def _during(kept: dict[str, Any], first: pd.Timestamp, last: pd.Timestamp) -> list[dict[str, Any]]:
        past = kept["past"]
        ends = [_t(p["since"]) for p in past[1:]] + [None]
        return [p for p, until in zip(past, ends, strict=True) if _t(p["since"]) <= last and (until is None or first < until)]

    def applied(self, site: str | None, spans: list[tuple[str, str, list[str]]]) -> bool:
        """Whether, by what is known now, an alarm applied during one of ``spans``, or may have: each has its start, its end and
        the modes the alarm was for. What was before the oldest mode kept says nothing new."""
        kept = self.get(site) if site else None
        return kept is not None and any(
            not p["mode"] or p["mode"] in wanted for s, e, wanted in spans for p in self._during(kept, _t(s), _t(e))
        )


class Holding:
    """What holds back what an event did: its alarm record's modes (``only``), against its site's in the ``span`` it was judged
    for. Given to :class:`~sigint.events.EventLog`."""

    def __init__(self, modes: Modes, registry: Any, record_of: Any) -> None:
        self.modes, self.registry, self.record_of = modes, registry, record_of

    def __call__(self, event: Any, start: Any = None, end: Any = None) -> dict[str, Any] | None:
        try:
            rec = self.record_of(event)
            if rec is None or not rec.modes:
                return None
            why = self.modes.judged(rec.modes, self._site(event), start, end)[0]
            return why and why | {"only": list(rec.modes), "span": [t.isoformat() for t in self.modes.span(start, end)]}
        except Exception as e:  # nothing here may keep an alarm from going off
            log.warning("could not tell whether %s applies in this mode, so it does: %s", event.id, e)
            return None

    def _site(self, event: Any) -> str | None:
        from .headless import site_of

        return site_of(event, self.registry.get(event.asset))

    def wrongly(self, event: Any) -> bool:
        """Whether ``event`` was held back by a mode its site turns out not to have been in all along."""
        why = event.suppressed or {}
        spans = [(s[0], s[1], (s[2] if len(s) > 2 else why.get("only")) or []) for s in why.get("spans") or []]
        return self.modes.applied(self._site(event), spans)
