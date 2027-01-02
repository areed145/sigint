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

One thing can have a mode of its own, such as a well in workover (areed145/relay#344); Relay says it as
``relay.<hub>.entity_mode.changed``. An alarm goes by the nearest mode there is: its own thing's, else that of what the thing is
part of in Lattice (``Asset.within``), else its site's. Each has its own names, so one that hasn't all the modes a record lists is
passed over, unless it is in one of them: a well's mode doesn't answer whether anyone is home.

When in doubt an alarm goes off. Nothing is held back by a mode that isn't known: none was heard, the source took it away, or
Relay, which says it again each day, hasn't for two. Nor is anything by a record that lists a mode the site doesn't have, since a
misspelled name would otherwise silence it for good.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable, Iterable
from typing import Any

import pandas as pd

from .state import StateStore, make_store

log = logging.getLogger("sigint.modes")


GOOD_FOR = pd.Timedelta("2D")  # a mode Relay has not said for this long isn't known any more
HEARS = pd.Timedelta("30min")  # for what comes after a gap: Relay's word of the modes, and then the readings since
UNKNOWN = "the mode of {} isn't known, so it applies in every mode"
KEEP = 200  # changes of mode, per site
STALE = pd.Timedelta("6h")  # what was last seen longer ago isn't taken as still so when a mode lets go of it


def _t(v: Any) -> pd.Timestamp:
    t = pd.Timestamp(v)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


Things = list[dict[str, str]]  # Lattice ids and names, nearest first: those in one dict are equally near


def things_of(asset: Any) -> Things:
    """Whose modes an asset's alarms go by before its site's: its own thing's, then those of what that is part of."""
    if asset is None or not asset.entity:
        return []
    return [{asset.entity: asset.name or asset.id}, *asset.within]


class Modes:
    """The operating modes of each site, and of each thing with its own, as Relay said them: the one now, and those before it.
    ``store`` keeps the sites' and ``things`` the things', each in a state store namespace."""

    def __init__(
        self, store: StateStore, now: Callable[[], pd.Timestamp] | None = None, things: StateStore | None = None
    ) -> None:
        self.store = store
        self.things = things if things is not None else make_store(None)
        self.now = now or (lambda: pd.Timestamp.now(tz="UTC"))
        self.asked: pd.Timestamp | None = None  # when it began to listen to Relay, which it may not have heard yet
        self._lock = threading.Lock()

    def not_heard_yet(self) -> bool:
        """Whether it has only just begun to listen, so that a mode which isn't known may still be said."""
        return self.asked is not None and self.now() - self.asked < HEARS

    def behind(self, wanted: tuple[str, ...], site: str | None, things: Things | None = None, read: Any = None) -> bool:
        """Whether word of a mode came only just now, long after it began. After a lost link it comes before the readings of
        that time, so what is known of the thing itself may be from before, unless it was ``read`` since the mode began."""
        now = self.now()
        near = [m for _, _, m in self._nearest(wanted, things, now, now)]
        for m in near or ([own] if site and (own := self.get(site)) is not None else []):
            if (heard := m.get("heard")) and now - _t(heard) < HEARS and _t(heard) - _t(m["since"]) > STALE:
                if read is None or _t(read) <= _t(m["since"]):
                    return True
        return False

    @classmethod
    def from_url(cls, url: str | None) -> Modes:
        return cls(make_store(url, namespace="modes"), things=make_store(url, namespace="thing_modes"))

    def put(self, data: dict[str, Any]) -> bool:
        """Keep what a ``relay.mode.changed`` or ``relay.entity_mode.changed`` says. True when the mode, or
        the names there are, changed. One that was said before what is kept changes nothing:
        Relay delivers a message again when it couldn't be handled."""
        site, mode, entity = str(data["site"]), data.get("mode"), data.get("entity")
        store, key = (self.things, str(entity)) if entity else (self.store, site)
        now = self.now()  # Relay's clock may be ahead, and what it says later must not be taken for older
        since, said = min(_t(data["since"]), now).isoformat(), min(_t(data["said"]), now).isoformat()
        names = [str(m) for m in data.get("modes") or []]
        with self._lock:
            old = self._read(store, key)
            if old is not None and _t(said) < _t(old["said"]):
                return False
            had = old is not None and not old.get("gone")
            if data.get("gone") and had and old is not None and old["site"] != site:
                return False  # another site has said its mode since
            if data.get("gone"):  # it has no mode of its own any more; kept, so that an older message can't bring it back
                store.put(key, json.dumps({"site": site, "said": said, "gone": True}).encode())
                return had
            old = old if had else None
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
            new |= {"entity": entity} if entity else {}
            new["heard"] = now.isoformat() if changed else (old or {}).get("heard")
            store.put(key, json.dumps(new).encode())
        return changed or (old is not None and old["modes"] != names)

    @staticmethod
    def _read(store: StateStore, key: str) -> dict[str, Any] | None:
        raw = store.get(key)
        return json.loads(raw) if raw is not None else None

    def get(self, site: str) -> dict[str, Any] | None:
        return self._read(self.store, site)

    def thing(self, entity: str) -> dict[str, Any] | None:
        """The modes of one thing, or None when it has none of its own."""
        m = self._read(self.things, entity)
        return m if m is not None and not m.get("gone") else None

    def all(self) -> list[dict[str, Any]]:
        """Each site's mode now. One that Relay hasn't said for too long is null."""
        return [self._now(json.loads(raw)) for _, raw in sorted(self.store.items().items())]

    def all_things(self) -> list[dict[str, Any]]:
        """The same of each thing with a mode of its own; ``entity`` is its Lattice id."""
        found = ((k, json.loads(raw)) for k, raw in sorted(self.things.items().items()))
        return [{"entity": k} | self._now(m) for k, m in found if not m.get("gone")]

    def nearest_to(self, things: Things) -> list[dict[str, Any]]:
        """The same of the nearest of ``things`` (:func:`things_of`) that has modes to name, with its ``name``. More than one
        when they are as near as each other."""
        for near in things:
            found = [(e, name, m) for e, name in near.items() if (m := self.thing(e)) is not None and m["modes"]]
            if found:
                return [{"entity": e, "name": name} | self._now(m) for e, name, m in found]
        return []

    def _now(self, m: dict[str, Any]) -> dict[str, Any]:
        fresh = self.now() <= _t(m["said"]) + GOOD_FOR
        return {**{x: m[x] for x in ("site", "since", "modes", "said")}, "mode": m["mode"] if fresh else None}

    def _nearest(
        self, wanted: Iterable[str], things: Things | None, first: pd.Timestamp, last: pd.Timestamp
    ) -> list[tuple[str, str, dict[str, Any]]]:
        """The nearest things whose own mode answers for ``wanted`` from ``first`` to ``last``, each with its id, its name and its
        modes."""
        for near in things or []:
            found = [(e, name, m) for e, name in near.items() if (m := self.thing(e)) is not None]
            if said := [x for x in found if self._answers(set(wanted), x[2], first, last)]:
                return said
        return []

    def _answers(self, wanted: set[str], m: dict[str, Any], first: pd.Timestamp, last: pd.Timestamp) -> bool:
        """Whether a thing's modes can tell if an alarm for ``wanted`` applied: they have all those names, or it was in one of
        them. One whose mode wasn't known then may have been, if it has any of them. A source that doesn't say its names can't
        hold back, since who knows if one is new, but it may let go."""
        names, during = set(m["modes"]), self._during(m, first, last)
        unknown = last > _t(m["said"]) + GOOD_FOR or any(not p["mode"] for p in during)
        return wanted <= names or any(p["mode"] in wanted for p in during) or (unknown and (not names or bool(wanted & names)))

    def judged(
        self,
        wanted: tuple[str, ...],
        site: str | None,
        start: Any = None,
        end: Any = None,
        things: Things | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """``(what holds an alarm back, why nothing can)``: the mode and since when, for an alarm that applied in none of the
        modes its site was in from ``start`` to ``end`` (both now, when left out); or a note, when that can't be told. The mode of
        one of ``things`` (:func:`things_of`) that answers goes before the site's, and what is held back says whose it is. Of two
        as near as each other, such as both routes a well is on, neither may hold back what the other doesn't."""
        if not wanted:
            return None, ""
        first, last = self.span(start, end)
        if near := self._nearest(wanted, things, first, last):
            found = [(self._held(wanted, m, first, last, name), {"entity": e, "of": name}) for e, name, m in near]
            goes = next((f for f, _ in found if f[0] is None), None)
            return goes if goes is not None else ((found[0][0][0] or {}) | found[0][1], "")
        kept = self.get(site) if site else None
        theirs = [(name, m["modes"]) for level in things or [] for e, name in level.items() if (m := self.thing(e)) is not None]
        own = [name for name, _ in theirs]
        # a site that doesn't say its names may have them all, but so may a thing that doesn't
        silent = kept is not None and not kept["modes"] and all(names for _, names in theirs)
        if own and not silent and (kept is None or any(m not in kept["modes"] for m in wanted)):
            places = " nor ".join([*own, site or "its site"])
            return None, f"neither {places} has every mode it lists, so it applies in every mode"
        if kept is None:
            return None, UNKNOWN.format(site or "its site")
        if kept["modes"] and (wrong := [m for m in wanted if m not in kept["modes"]]) and last <= _t(kept["said"]) + GOOD_FOR:
            return None, f"{site} has no mode {' or '.join(wrong)}, so it applies in every mode"
        return self._held(wanted, kept, first, last, str(site))

    def _held(
        self, wanted: tuple[str, ...], kept: dict[str, Any], first: pd.Timestamp, last: pd.Timestamp, name: str
    ) -> tuple[dict[str, Any] | None, str]:
        """:meth:`judged` by the modes of one site or thing."""
        if last > _t(kept["said"]) + GOOD_FOR or first < _t(kept["past"][0]["since"]):
            return None, UNKNOWN.format(name)
        during = self._during(kept, first, last)
        if any(not p["mode"] for p in during):
            return None, UNKNOWN.format(name)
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

    def applied(self, site: str | None, spans: list[tuple[str, str, list[str]]], things: Things | None = None) -> bool:
        """Whether, by what is known now, an alarm applied during one of ``spans``, or may have: each has its start, its end and
        the modes the alarm was for. What was before the oldest mode kept says nothing new."""
        for s, e, wanted in spans:
            # one whose mode wasn't heard until after says nothing of it, so the next is asked
            known = [
                {x: n for x, n in level.items() if (m := self.thing(x)) and _t(m["past"][0]["since"]) <= _t(e)}
                for level in things or []
            ]
            near = [m for _, _, m in self._nearest(wanted, known, _t(s), _t(e))]
            for kept in near or ([own] if site and (own := self.get(site)) is not None else []):
                if any(not p["mode"] or p["mode"] in wanted for p in self._during(kept, _t(s), _t(e))):
                    return True
        return False


class Holding:
    """What holds back what an event did: its alarm record's modes (``only``), against those it goes by in the ``span`` it was
    judged for. Given to :class:`~sigint.events.EventLog`."""

    def __init__(self, modes: Modes, registry: Any, record_of: Any, stale_after: pd.Timedelta = STALE) -> None:
        self.modes, self.registry, self.record_of, self.stale_after = modes, registry, record_of, stale_after

    def __call__(self, event: Any, start: Any = None, end: Any = None) -> dict[str, Any] | None:
        try:
            rec = self.record_of(event)
            if rec is None or not rec.modes:
                return None
            why = self.modes.judged(rec.modes, self._site(event), start, end, self._things(event))[0]
            return why and why | {"only": list(rec.modes), "span": [t.isoformat() for t in self.modes.span(start, end)]}
        except Exception as e:  # nothing here may keep an alarm from going off
            log.warning("could not tell whether %s applies in this mode, so it does: %s", event.id, e)
            return None

    def _site(self, event: Any) -> str | None:
        from .headless import site_of

        return site_of(event, self.registry.get(event.asset))

    def _things(self, event: Any) -> Things:
        return things_of(self.registry.get(event.asset))

    def old_news(self, event: Any) -> bool:
        """Whether ``event`` was last seen long ago, in a mode that held it back, and the mode that lets go of it began since.
        After a lost link the word of the mode comes before the readings of that time, and it may be long over (#191). The run
        that reads them tells, if it isn't. A mode that isn't known now is no reason to wait."""
        end = _t(event.end)
        if self.modes.now() - end <= self.stale_after or self(event, end, end) is None:
            return False
        rec = self.record_of(event)
        return not self.modes.judged(rec.modes, self._site(event), None, None, self._things(event))[1]

    def waits(self, event: Any, read: Any = None) -> bool:
        """Whether an ``event`` that was held back stays so for now: the mode isn't known yet, or word of it came late and the
        readings since are still to come. A limit that ``holds`` would else judge by a reading from before the gap (#203).
        For :data:`HEARS` at the most, since its tag may have had nothing new to say,
        and not once it was ``read`` in that mode."""
        try:
            rec = self.record_of(event)
            if rec is None or not rec.modes:
                return False
            site, things = self._site(event), self._things(event)
            if self.modes.not_heard_yet() and self.modes.judged(rec.modes, site, None, None, things)[1]:
                return True
            return self.modes.behind(rec.modes, site, things, read)
        except Exception as e:  # nothing here may keep an alarm from going off
            log.warning("could not tell whether %s waits for its readings, so it doesn't: %s", event.id, e)
            return False

    def wrongly(self, event: Any) -> bool:
        """Whether ``event`` was held back by a mode that turns out not to have been on all along."""
        why = event.suppressed or {}
        spans = [(s[0], s[1], (s[2] if len(s) > 2 else why.get("only")) or []) for s in why.get("spans") or []]
        return self.modes.applied(self._site(event), spans, self._things(event))
