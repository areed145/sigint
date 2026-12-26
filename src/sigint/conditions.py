"""Alarms that join several conditions, on different things if need be (areed145/relay#197).

"The front door is open and it is freezing outside" is one alarm with two conditions::

    {"all": [{"entity": "ha_entity=lake/binary_sensor.front_door", "role": "door", "high": 0.5, "holds": true,
              "on_delay": "10min"},
             {"entity": "ha_entity=lake/sensor.outside", "role": "temperature", "low": 32},
             {"not": {"entity": "ha_entity=lake/switch.heat_tape", "role": "switch", "high": 0.5, "holds": true}}]}

A **condition** is a limit on one reading, true while the reading is past it. ``all``, ``any`` and ``not`` join conditions, or
what is joined already. Each of them, a condition or a join, can have an ``on_delay``: it is true once it has been true for that
long. So ``{"not": C, "on_delay": "30min"}`` says C has been false for half an hour. It is data, never a script.

**Readings that arrive at different times.** Nothing is averaged or lined up. Each reading stands from when it was read until
the next one of its own tag, and the whole is judged at every moment that any of it changes. One that arrives late counts toward
its own condition's ``on_delay`` from when it was read, but what was judged already isn't judged again.

**An input that is silent.** A reading stands for ``stale_after`` (2 hours when left out). After that its condition is neither
true nor false, but *unknown*. A tag that ``holds`` reports only when it changes, so what it last said stands until it says
otherwise, unless it has a ``stale_after`` of its own. Unknown spreads only as far as it matters: ``any`` with one true condition
is true, and ``all`` with one false is false. When the whole is unknown it opens no alert and closes none, and the alarm says
which input is silent. A sensor that must not go silent needs an alarm of its own for that, with ``silent_after``: what to do
about it is another matter. A silence neither starts an ``on_delay`` nor starts it over.
"""

from __future__ import annotations

import heapq
import math
import re
import sys
from bisect import bisect_right
from collections.abc import Iterator
from typing import Any

import pandas as pd

NAME = "conditions"  # the monitor its events name
JOINS = ("all", "any", "not")
READING = ("entity", "place", "where", "role", "low", "high", "holds", "stale_after", "on_delay")
STALE_AFTER = "2h"
MOST, DEEPEST = 12, 4


def checked(given: Any, what: str = "conditions") -> dict[str, Any]:
    """The conditions as they are kept, or ``ValueError`` saying what can't work."""
    if not isinstance(given, dict) or not any(k in given for k in JOINS):
        raise ValueError(f"{what} must be all, any or not, such as {{all: [...]}}, not {given!r}")
    out = _node(given, what, 1)
    if (n := len(leaves(out))) > MOST:
        raise ValueError(f"{what} can join {MOST} conditions at most, not {n}")
    return out


def _node(given: Any, what: str, depth: int) -> dict[str, Any]:
    if not isinstance(given, dict):
        raise ValueError(f"{what} must be a condition, such as {{entity: ..., role: temperature, low: 32}}, not {given!r}")
    if depth > DEEPEST:
        raise ValueError(f"{what}: conditions can't be joined more than {DEEPEST} deep")
    node = {k: v for k, v in given.items() if v is not None}
    joins = [k for k in JOINS if k in node]
    if unknown := sorted(set(node) - {"on_delay", *(joins or READING)}):
        raise ValueError(f"{what} has no {', '.join(map(str, unknown))}")
    if len(joins) > 1:
        raise ValueError(f"{what} takes one of {', '.join(JOINS)}, not {' and '.join(joins)}")
    for k in ("on_delay", "stale_after"):
        if k in node:
            _duration(f"{what}.{k}", node[k], zero=k == "on_delay")
    if not joins:
        return _reading(node, what)
    [join] = joins
    if join == "not":
        return node | {join: _node(node[join], f"{what}.not", depth + 1)}
    if not isinstance(node[join], list) or not node[join]:
        raise ValueError(f"{what}.{join} needs a list of conditions, not {node[join]!r}")
    return node | {join: [_node(x, f"{what}.{join}[{i}]", depth + 1) for i, x in enumerate(node[join])]}


def _reading(node: dict[str, Any], what: str) -> dict[str, Any]:
    for k in ("entity", "place", "role"):
        if not isinstance(node.get(k, "x"), str):
            raise ValueError(f"{what}.{k} must be text, not {node[k]!r}")
    if bool(node.get("entity")) == bool(node.get("place")):
        raise ValueError(f"{what} needs an entity or a place (a Lattice reference or id), and not both")
    if not node.get("role"):
        raise ValueError(f"{what} needs a role: which of its readings to look at, such as temperature")
    if not isinstance(node.get("where", {}), dict):
        raise ValueError(f"{what}.where takes attributes, such as {{platform: zha}}, not {node['where']!r}")
    if not isinstance(node.get("holds", False), bool):
        raise ValueError(f"{what}.holds must be true or false, not {node['holds']!r}")
    for k in ("low", "high"):
        v = node.get(k, 0)
        if isinstance(v, bool) or not isinstance(v, int | float) or not abs(v) <= sys.float_info.max:
            raise ValueError(f"{what}.{k} must be a number, not {str(v)[:40]}")
    if "low" not in node and "high" not in node:
        raise ValueError(f"{what} needs a low or a high")
    if "low" in node and "high" in node and node["low"] >= node["high"]:
        raise ValueError(f"{what} needs a low below its high, not {node['low']} and {node['high']}")
    return node


def _duration(what: str, given: Any, zero: bool) -> None:
    """Refuse a duration that isn't one. A bare number would be read as nanoseconds."""
    try:
        d = pd.Timedelta(given) if isinstance(given, str) and re.fullmatch(r"(\s*\d+(\.\d+)?\s*[A-Za-z]+\s*)+", given) else pd.NaT
    except ValueError:
        d = pd.NaT
    if not (d > pd.Timedelta(0) or (zero and d == pd.Timedelta(0))):
        raise ValueError(f"{what} must be a duration such as 10min, not {given!r}")


def leaves(node: dict[str, Any]) -> list[dict[str, Any]]:
    """The conditions on readings, in the order they are written."""
    return [leaf for _, leaf, _ in _walk(node)]


def wanted(node: dict[str, Any]) -> list[dict[str, Any]]:
    """Those of :func:`leaves` whose being met counts toward the alarm, so without what is under a ``not``."""
    return [leaf for _, leaf, negated in _walk(node) if not negated]


def _walk(node: dict[str, Any], path: str = "", negated: bool = False) -> Iterator[tuple[str, dict[str, Any], bool]]:
    if "not" in node:
        yield from _walk(node["not"], f"{path}n", not negated)
    elif kids := node.get("all") or node.get("any"):
        for i, x in enumerate(kids):
            yield from _walk(x, f"{path}{i}.", negated)
    else:
        yield path, node, negated


def replaced(node: dict[str, Any], new: Iterator[dict[str, Any]]) -> dict[str, Any]:
    """The same joins over other conditions, given in order."""
    if "not" in node:
        return node | {"not": replaced(node["not"], new)}
    for k in ("all", "any"):
        if k in node:
            return node | {k: [replaced(x, new) for x in node[k]]}
    return next(new)


# ---------------------------------------------------------------------------- judging
def _past(leaf: dict[str, Any], value: float) -> bool:
    return bool(("low" in leaf and value < leaf["low"]) or ("high" in leaf and value > leaf["high"]))


class _Held:
    """Something that is true once it has been true for ``delay``. A silence keeps the time it has."""

    def __init__(self, delay: Any, since: pd.Timestamp | None) -> None:
        self.delay, self.since = pd.Timedelta(delay or 0), since

    def hear(self, t: pd.Timestamp, truth: bool | None) -> pd.Timestamp | None:
        """Take what is true from ``t`` on. Returns when it will have lasted, if it is true."""
        if truth is None:
            return None
        self.since = (self.since or t) if truth else None
        return self.since + self.delay if self.since is not None else None


class _Leaf:
    """One condition: what it is over time, as ``(from, true | false | None)``, each different from the one before."""

    def __init__(self, leaf: dict[str, Any], readings: list[tuple[pd.Timestamp, float]], since: pd.Timestamp | None) -> None:
        self.at: list[pd.Timestamp] = []
        self.truth: list[bool | None] = []
        self.sinces: list[pd.Timestamp | None] = []
        held = _Held(leaf.get("on_delay"), since)
        stale = leaf.get("stale_after") or (None if leaf.get("holds") else STALE_AFTER)
        for i, (t, v) in enumerate(readings):
            until = readings[i + 1][0] if i + 1 < len(readings) else None
            lasted = held.hear(t, _past(leaf, v))
            self._add(t, lasted is not None and lasted <= t, held.since)
            silent = t + pd.Timedelta(stale) if stale else None
            ends = min((x for x in (until, silent) if x is not None), default=None)
            if lasted is not None and lasted > t and (ends is None or lasted < ends):
                self._add(lasted, True, held.since)
            if silent is not None and (until is None or silent < until):
                self._add(silent, None, held.since)
        self.since = held.since

    def _add(self, t: pd.Timestamp, truth: bool | None, since: pd.Timestamp | None) -> None:
        if not self.at or (self.truth[-1], self.sinces[-1]) != (truth, since):
            self.at.append(t)
            self.truth.append(truth)
            self.sinces.append(since)

    def when(self, t: pd.Timestamp) -> tuple[bool | None, pd.Timestamp | None]:
        i = bisect_right(self.at, t) - 1
        return (self.truth[i], self.sinces[i]) if i >= 0 else (None, None)


def judge(node: dict[str, Any], was: dict[str, Any], data: pd.DataFrame | None, now: pd.Timestamp
          ) -> tuple[list[dict[str, Any]], dict[str, Any]]:  # fmt: skip
    """When the conditions were met between the last time and ``now``, and what to remember for the next.

    ``node``'s conditions each name their ``tag``. ``data`` is what was read: rows it has had before change nothing, and so
    does one newer than ``now``. Returns the stretches in which the whole was true, the last of them still going on if what is
    remembered has a ``since``, each with every condition as it was when the whole was last seen to be true."""
    found = list(_walk(node))
    last: dict[str, Any] = dict(was.get("last") or {})
    readings: dict[str, list[tuple[pd.Timestamp, float]]] = {}
    news: list[pd.Timestamp] = []
    for tag in {leaf["tag"] for _, leaf, _ in found if leaf.get("tag")}:
        at = _utc(last[tag][0]) if tag in last else None
        rows = [(at, float(last[tag][1]))] if at is not None else []
        if data is not None and tag in data.columns:
            s = pd.to_numeric(data[tag], errors="coerce").dropna().sort_index(kind="stable")
            new = [(t, float(v)) for t, v in zip(map(_utc, s.index), s, strict=True)
                   if (at is None or t > at) and t <= now and math.isfinite(v)]  # fmt: skip
            news += [t for t, _ in new[:1]]
            rows += new
        readings[tag] = rows
        if rows:
            last[tag] = [str(rows[-1][0]), rows[-1][1]]
    sinces = {p: _utc(t) if t else None for p, t in (was.get("nodes") or {}).items()}
    lines = {p: _Leaf(leaf, readings.get(leaf.get("tag") or "", []), sinces.get(p)) for p, leaf, _ in found}
    joins = {p: _Held(n["on_delay"], sinces.get(p)) for p, n in _joins(node) if n.get("on_delay")}
    begin = _utc(was["through"]) if was.get("through") else min(news, default=now)
    now = max(now, begin)
    times = [begin, now, *(t for x in lines.values() for t in x.at if begin < t <= now)]
    heapq.heapify(times)

    def truth(n: dict[str, Any], p: str, t: pd.Timestamp) -> bool | None:
        got: bool | None
        if "not" in n:
            inner = truth(n["not"], f"{p}n", t)
            got = None if inner is None else not inner
        elif "all" in n or "any" in n:
            join = "all" if "all" in n else "any"
            each = [truth(x, f"{p}{i}.", t) for i, x in enumerate(n[join])]  # every one, since each keeps its own time
            settles = join == "any"  # one true settles any, and one false settles all
            got = settles if settles in each else None if None in each else not settles
        else:
            return lines[p].when(t)[0]
        if (held := joins.get(f"{p}={next(k for k in JOINS if k in n)}")) is None:
            return got
        lasted = held.hear(t, got)
        if lasted is not None and t < lasted <= now:
            heapq.heappush(times, lasted)
        return got if got is not True else lasted is not None and lasted <= t

    since = _utc(was["since"]) if was.get("since") else None
    runs: list[dict[str, Any]] = [_run(since, begin)] if since is not None else []
    whole: bool | None = None
    done: pd.Timestamp | None = None
    while times:
        t = heapq.heappop(times)
        if t == done:
            continue
        done, whole = t, truth(node, "", t)
        if since is not None:
            runs[-1]["end"] = t
        if whole is False:
            since = None
        elif whole:
            if since is None:
                since = t
                runs.append(_run(t, t))
            runs[-1]["conditions"] = _seen(found, lines, readings, t)
    held_since = {p: x.since for p, x in (lines | joins).items()}
    state = {"through": str(now), "since": str(since) if since is not None else None, "last": last, "met": whole,
             "nodes": {p: str(t) if t is not None else None for p, t in held_since.items()},
             "conditions": _seen(found, lines, readings, now)}  # fmt: skip
    return runs, state


def _joins(node: dict[str, Any], path: str = "") -> Iterator[tuple[str, dict[str, Any]]]:
    if "not" in node:
        yield f"{path}=not", node
        yield from _joins(node["not"], f"{path}n")
    for k in ("all", "any"):
        if k in node:
            yield f"{path}={k}", node
            for i, x in enumerate(node[k]):
                yield from _joins(x, f"{path}{i}.")


def _run(start: pd.Timestamp, end: pd.Timestamp) -> dict[str, Any]:
    return {"start": start, "end": end, "peak_score": 1.0, "peak_time": start, "n_points": 0, "conditions": None}


def _seen(found: list[tuple[str, dict[str, Any], bool]], lines: dict[str, _Leaf],
          readings: dict[str, list[tuple[pd.Timestamp, float]]], t: pd.Timestamp) -> list[dict[str, Any]]:  # fmt: skip
    """Each condition as it was at ``t``, for a person: ``met`` is whether it is as the alarm wants it, so for one under ``not``
    that it is false. None is unknown."""
    out = []
    for p, leaf, negated in found:
        is_true, since = lines[p].when(t)
        rows = readings.get(leaf.get("tag") or "", [])
        i = bisect_right(rows, (t, math.inf)) - 1
        row: dict[str, Any] = {k: leaf[k] for k in ("name", "tag", "unit", *READING)
                               if leaf.get(k) is not None and k not in ("where", "stale_after")}  # fmt: skip
        row |= {"not": True} if negated else {}
        row |= {"true": is_true, "met": None if is_true is None else is_true != negated}
        row |= {"value": rows[i][1], "at": rows[i][0].isoformat()} if i >= 0 else {}
        out.append(row | ({"since": since.isoformat()} if since is not None else {}))
    return out


def silent(judged: dict[str, Any]) -> list[dict[str, Any]]:
    """The conditions that nothing is known of, when that keeps the whole from being judged."""
    return [] if judged.get("met", True) is not None else [c for c in judged.get("conditions") or [] if c["true"] is None]


def _utc(v: Any) -> pd.Timestamp:
    t = pd.Timestamp(v)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
