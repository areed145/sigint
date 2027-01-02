"""What Sigint says about one thing, as the cards that every piece offers in one shape (Relay's docs/reference/cards.md): the
alerts that are open about it and what is in it, its readings with what watches each, and its past alerts. Whoever shows them,
such as Conn, needs to know nothing about Sigint (areed145/sigint#225)."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from concurrent.futures import Executor, Future
from typing import TYPE_CHECKING, Any

from .alarm_records import AlarmBook
from .alerts import normalize_severity, severity_rank
from .events import EventRecord
from .people_first import PEOPLE_FIRST
from .things import _past
from .tryout import utc

if TYPE_CHECKING:
    from .assets import Asset

MOST = 200  # rows in one card
PAST = 50  # past alerts in one card
LAST = 600  # seconds that readings may still be shown while new ones are read: each says its own time
AGAIN = 2  # seconds until a screen should ask for a card that is still being read
Row = dict[str, Any]
Called = Callable[[EventRecord], str]

UNNAMED = {"limits": "past its limit", "forecast": "on its way to its limit", "silent": "has gone quiet"}
JUDGED = {"true": "a real problem", "false": "a false alarm", "known": "expected"}


class StillReading(Exception):
    """It takes longer than whoever asked can wait, and nothing recent is there to show instead."""


class Readings:
    """The readings of things, read apart from whoever asks. A read that takes too long goes on, and the next one to ask has it.
    Until then there is what the last one found."""

    def __init__(self, pool: Executor, most: int = 256) -> None:
        self._pool, self._lock, self.most = pool, threading.Lock(), most
        self._reading: dict[tuple[Any, ...], Future[dict[str, Any]]] = {}
        self._last: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}

    def get(self, key: tuple[Any, ...], read: Callable[[], dict[str, Any]], wait: float, patient: bool = False
    ) -> dict[str, Any]:  # fmt: skip
        """What ``read`` gives, and what it raises. :class:`StillReading` when there is nothing within ``wait`` seconds, unless
        ``patient``, which then waits for as long as it takes."""
        with self._lock:
            going = self._reading.get(key)
            if going is None:
                going = self._reading[key] = self._pool.submit(self._read, key, read)
        try:
            return going.result(timeout=wait)
        except TimeoutError:
            if going.done():  # just now, or it is its own
                return going.result()
        with self._lock:
            at, last = self._last.get(key, (0.0, None))
        if last is None or time.monotonic() - at > LAST:
            if patient:
                return going.result()
            raise StillReading
        return last

    def _read(self, key: tuple[Any, ...], read: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        try:
            with PEOPLE_FIRST.asked():
                got = read()
            with self._lock:
                self._last.pop(key, None)
                self._last[key] = (time.monotonic(), got)
                while len(self._last) > self.most:
                    self._last.pop(next(iter(self._last)))
            return got
        finally:
            with self._lock:
                self._reading.pop(key, None)


def _card(card: str, title: str, rank: str, rows: list[Row], most: int = MOST, total: int | None = None) -> list[Row]:
    """The card, or none when it has nothing to say."""
    full = [{k: v for k, v in r.items() if v is not None} for r in rows]
    return [{"id": card, "title": title, "rank": rank, "rows": full[:most], "total": total or len(full)}] if full else []


def number(value: float) -> str:
    """As a person reads it: 1,240 and 61.3 and 0.042."""
    if value == int(value) or abs(value) >= 1000:
        return f"{value:,.0f}"
    return f"{value:.1f}" if abs(value) >= 10 else f"{value:.3g}"


def _value(value: float, unit: str | None, states: list[str] | None = None) -> str:
    if states and value in (0, 1):
        return states[int(value)]
    return number(value) + (f" {unit}" if unit else "")


def called(book: AlarmBook, assets: list[Asset]) -> Called:
    """What each alert is called: what its alarm record says, else its thing and what its monitor found."""
    from .history import about

    by_id = {a.id: a for a in assets}

    def one(e: EventRecord) -> str:
        a = by_id.get(e.asset)
        its = about(a, e.monitor) if a else {"asset": e.asset, "monitor": e.monitor, "entity": e.entity, "name": e.name}
        if said := book.classify(**its)["summary"]:
            return str(said)
        kind, _, role = e.monitor.partition(":")
        what = f"{role.replace('_', ' ')} {UNNAMED[kind]}" if role and kind in UNNAMED else "isn't as it usually is"
        return f"{e.name or e.asset}: {what}"

    return one


def _open(e: EventRecord, name: Called) -> Row:
    severity = normalize_severity(e.severity)
    notes = [severity]
    if e.reading and e.reading.get("value") is not None:
        limit = e.reading.get("limit")
        notes.append(f"at {number(e.reading['value'])}" + (f", and its limit is {number(limit)}" if limit is not None else ""))
    if e.stale_since:
        notes.append("its site has gone quiet, so nobody knows if it still holds")
    return {"text": name(e), "note": ", ".join(notes), "at": utc(e.start).isoformat(), "tone": _tone(severity)}


def _ended(e: EventRecord, name: Called) -> Row:
    lasted = (utc(e.end) - utc(e.start)).total_seconds() / 60
    notes = [f"{normalize_severity(e.severity)}, lasted {_lasted(lasted)}"]
    if e.label in JUDGED:
        notes.append(JUDGED[e.label])
    return {"text": name(e), "note": ", ".join(notes), "at": utc(e.start).isoformat()}


def _lasted(minutes: float) -> str:
    for size, word in ((1440, "day"), (60, "hour")):
        if minutes >= size:
            n = round(minutes / size)
            return f"{n} {word}{'s' if n != 1 else ''}"
    return f"{max(1, round(minutes))} min"


def _watch(r: Row) -> str:
    """What watches a reading, in words."""
    unit, states, by = r["unit"], r["states"], {str(w["by"]) for w in r["watched"]}
    ends = []
    for x in r["limits"]:
        if x["kind"] == "limits":
            on = states and {0: x["low"] is not None and x["low"] > 0, 1: x["high"] is not None and x["high"] < 1}
            ways = (("low", "below"), ("high", "above"))
            sides = [f"{way} {_value(x[side], unit)}" for side, way in ways if x[side] is not None]
            if on:  # a limit of 0.5 on a switch is a way to say which of the two it is about
                sides = [f"when {states[i]}" for i, yes in on.items() if yes]
            said = f"alarm {' or '.join(sides)}" + (f", off in {x['held']}" if x["held"] else "")
            if sides and said not in ends:
                ends.append(said)
    if ends:
        return "; ".join(ends)
    return "watched" if by else "no alarm watches it"


def _tone(severity: Any) -> str:
    return "bad" if normalize_severity(severity) == "critical" else "warning"


def _reading(r: Row, entity: str) -> Row:
    alert, moved, past = r["alert"], r["moved"], _past(r["now"], r["limits"])
    notes = [_watch(r)]
    if past and not alert:
        notes.insert(0, "past its limit now")
    if moved:
        notes.insert(0, f"{moved['did']} lately")
    if alert:
        notes.insert(0, "an alert is open about it")
    elsewhere, thing = r["entity"] != entity, str(r["thing"] or "")
    named = not elsewhere or not thing or r["label"].lower().startswith(thing.lower())  # its label says whose it is already
    return {
        "label": r["label"] if named else f"{thing}: {r['label']}",
        "text": "nothing in the last day" if r["now"] is None else _value(r["now"], r["unit"], r["states"]),
        "note": ", ".join(notes),
        "at": r["at"],
        "tone": _tone(alert["severity"]) if alert else "warning" if past else None,
        "to": {"kind": "entity", "id": r["entity"]} if elsewhere else None,
    }  # fmt: skip


STANDS = {"alert": 0, "past": 1, "moved": 2, None: 3}


def about(entity: str, things: dict[str, Any] | str | None, told: list[EventRecord], ended: list[EventRecord], total: int,
          name: Called) -> list[Row]:  # fmt: skip
    """The cards about a thing. ``things`` is what :func:`sigint.things.of` found of it, why that can't be said, or
    None while it is being read.
    ``told`` are the open alerts about it and what is in it, and ``ended`` the newest of its ``total`` past ones."""
    first = sorted(told, key=lambda e: (-severity_rank(e.severity), utc(e.start)))
    said: list[Row]
    if things is None:
        wait = {"text": "Still reading them. They will be here in a moment."}
        said = [c | {"again": AGAIN} for c in _card("no-readings", "Readings", "know", [wait])]
    elif isinstance(things, str):
        # under an id of its own, so that a screen with values from elsewhere keeps those
        said = _card("no-readings", "Readings", "know", [{"text": things, "tone": "warning"}])
    else:
        found = [r for t in things["things"] for r in t["readings"]]
        ids = {e.id for e in told}  # these may be the readings of the last time, and an alert over since
        found = [r | {"alert": None, "stands": None} if r["alert"] and r["alert"]["id"] not in ids else r for r in found]
        # what stands out first, then what has a value, each as the thing has them: its own before those of what is in it
        found.sort(key=lambda r: (STANDS[r["stands"]], r["now"] is None))
        readings: list[Row] = [_reading(r, entity) for r in found]
        if found and things.get("note"):
            readings.insert(0, {"text": str(things["note"]), "tone": "warning"})
        said = _card("readings", "Readings", "know", readings)
    return [
        *_card("alerts", "Open alerts", "act", [_open(e, name) for e in first]),
        *said,
        *_card("past-alerts", "Past alerts", "reference", [_ended(e, name) for e in ended], PAST, total),
    ]


__all__ = ["about", "called", "number"]
