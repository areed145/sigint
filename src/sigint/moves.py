"""When a reading stopped being as it usually is (areed145/sigint#129).

Each is compared with its own past, up to 6 hours before what a screen draws, so one that failed some hours before the alert
is found too. A measured reading *moved* when it left the range it kept by a clear margin and stayed out, or when one that goes up
and down stopped doing so. A door or a switch moved when it isn't as it usually is.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from .tryout import utc

STAYS = pd.Timedelta("5min")  # out of its range for less than this is a spike
BACK = pd.Timedelta("15min")  # back in it for no longer than this is still the same move
FEW = 8  # readings that say what is usual
OFTEN = 10  # changes in the past of a switch that say it changes all the time
OPENS = {"door", "window", "garage_door", "opening"}  # roles whose 1 is open and 0 is shut, not on and off
Run = tuple[pd.Timestamp, pd.Timestamp | None, Any]


@dataclass(frozen=True)
class Move:
    """When a reading stopped being as it usually is, and when it was again. ``way`` is 1 for up (or on), -1 for down."""

    at: pd.Timestamp
    until: pd.Timestamp | None
    way: int
    did: str
    slack: pd.Timedelta = pd.Timedelta(0)  # how long before ``at`` it may really have been: it is only read now and then

    def to_dict(self) -> dict[str, Any]:
        until = None if self.until is None else utc(self.until).isoformat()
        return {"at": utc(self.at).isoformat(), "until": until, "way": "up" if self.way > 0 else "down", "did": self.did}


def words(role: str) -> tuple[str, str]:
    """What a reading that is only 0 or 1 is called at each."""
    return ("shut", "open") if role in OPENS else ("off", "on")


def _runs(flags: np.ndarray, index: Any) -> list[Run]:
    """Each stretch of the same value: ``(start, end, value)``. The last has no end: it still goes on."""
    if not len(flags):
        return []
    edges = [0, *(np.flatnonzero(flags[1:] != flags[:-1]) + 1), len(flags)]
    return [(index[a], index[b] if b < len(flags) else None, flags[a]) for a, b in zip(edges, edges[1:], strict=False)]


def _joined(runs: list[Run]) -> list[Run]:
    """With a short return to normal, such as a restart that didn't help, taken as part of the same move."""
    out: list[Run] = []
    for r in runs:
        if out and out[-1][2] == r[2] and (end := out[-1][1]) is not None and r[0] - end <= max(BACK, (end - out[-1][0]) / 10):
            out[-1] = (out[-1][0], r[1], r[2])
        else:
            out.append(r)
    return out


def _telling(runs: list[Run], start: pd.Timestamp, until: pd.Timestamp) -> Run | None:
    """The one that says most about an alert: that was so as it began, else that still is, else the longest."""
    return max(runs, key=lambda r: (r[0] <= start <= (r[1] or until), r[1] is None, (r[1] or until) - r[0]), default=None)


def _between(s: pd.Series, a: pd.Timestamp, b: pd.Timestamp | None) -> pd.Series:
    return s[(s.index >= a) & ((s.index < b) if b is not None else True)]


def two_state(
    s: pd.Series,
    before: float | None,
    role: str,
    read: pd.Timestamp,
    since: pd.Timestamp,
    start: pd.Timestamp,
    until: pd.Timestamp,
) -> Move | None:
    """When a door, a switch or a motion sensor wasn't as it usually is. ``before`` is what it was at ``read``, where the
    readings begin. What it was for most of the time up to ``since`` is usual. None for one that changes often."""
    s = s[(s.index >= read) & (s.index <= until)]
    if before is not None:
        s = pd.concat([pd.Series([before], index=pd.DatetimeIndex([read - pd.Timedelta("1s")])), s])
    if s.empty:
        return None
    if before is None and s.index[0] - read > pd.Timedelta("1h"):  # it reports only changes, so it was the other way until then
        s = pd.concat([pd.Series([1.0 - float(s.iloc[0])], index=pd.DatetimeIndex([read])), s])
    runs = _runs(s.to_numpy(), s.index)
    spent: dict[float, pd.Timedelta] = {}
    for a, b, v in runs:
        if a < since:
            spent[float(v)] = spent.get(float(v), pd.Timedelta(0)) + (min(b or since, since) - a)
    if not spent or sum(a < since for a, _, _ in runs) > OFTEN:
        return None
    usual = max(spent, key=lambda v: spent[v])
    odd = [r for r in runs if float(r[2]) != usual and (r[1] is None or r[1] > since)]
    if (run := _telling(odd, start, until)) is None:
        return None
    did = ("shut", "opened") if role in OPENS else ("turned off", "turned on")
    return Move(run[0], run[1], 1 if run[2] else -1, did[int(bool(run[2]))])


def moved(s: pd.Series, before: float | None, since: pd.Timestamp, start: pd.Timestamp, until: pd.Timestamp) -> Move | None:
    """When a measured reading left the range it kept before ``since`` and stayed out. With too little read before that, what
    is usual is what it was in the first half of the time before the alert's ``start``."""
    s = s[s.index <= until]
    old = s[s.index < since]
    if len(old) < FEW or old.index[-1] - old.index[0] < pd.Timedelta("1h"):
        steady = [*([before] if before is not None else []), *old]
        if steady and len(old) < FEW and (stop := _reported_zero(steady, s[s.index >= since], start, until)):
            return stop
        lead = s[s.index < start]
        if len(lead) < FEW:
            return None
        since = lead.index[0] + (start - lead.index[0]) / 2
        old = lead[lead.index < since]
        if len(old) < FEW // 2:
            return None
    new = s[s.index >= since]
    if new.empty:
        return None
    low, high, middle = (float(old.quantile(q)) for q in (0.02, 0.98, 0.5))
    margin = max(0.5 * (high - low), 6 * float(old.diff().abs().median()), 0.02 * abs(middle), 1e-9)
    side = np.where(s > high + margin, 1, np.where(s < low - margin, -1, 0))
    # one reading is a move when it held for longer than readings usually do: a source may report only what changes
    apart = pd.Timedelta(pd.Series(old.index).diff().median())
    held = max(STAYS, 2 * apart)
    runs = [
        r
        for r in _runs(side, s.index)
        if r[2] and (r[1] or until) > since and (r[1] or until) - r[0] >= (STAYS if len(_between(s, r[0], r[1])) > 1 else held)
    ]
    if run := _telling(_joined(runs), start, until):
        level = abs(float(_between(s, run[0], run[1]).median()))
        gone = run[2] < 0 and level <= 0.01 * max(abs(middle), abs(high))
        return Move(run[0], run[1], int(run[2]), "went to 0" if gone else "rose" if run[2] > 0 else "fell", apart)
    return _stopped(old, new, (low, high), since, start, until)


def _reported_zero(steady: list[float], new: pd.Series, start: pd.Timestamp, until: pd.Timestamp) -> Move | None:
    """When one that hardly ever reports, and never 0, went to 0. Nothing else can be said of so few readings."""
    least = min(abs(v) for v in steady)
    if not least or new.empty:
        return None
    runs = _joined(
        [r for r in _runs((new.abs() <= 0.01 * least).to_numpy(), new.index) if r[2] and (r[1] or until) - r[0] >= STAYS]
    )
    run = _telling(runs, start, until)
    return run and Move(run[0], run[1], -1, "went to 0")


def _stopped(
    old: pd.Series, new: pd.Series, ends: tuple[float, float], since: pd.Timestamp, start: pd.Timestamp, until: pd.Timestamp
) -> Move | None:
    """When one that goes up and down, such as a compressor's power, was at one end for twice as long as it ever was before."""
    low, high = ends
    third = (high - low) / 3
    if third <= 0 or len(old) < 4 * FEW or float(((old > low + third) & (old < high - third)).mean()) > 0.1:
        return None
    middle = (low + high) / 2
    runs = _runs((old > middle).to_numpy(), old.index)
    if len(runs) < 5:
        return None
    long = max(2 * max((b or since) - a for a, b, _ in runs[:-1]), 2 * STAYS)
    both = pd.concat([old, new])
    found = [
        r for r in _runs((both > middle).to_numpy(), both.index) if (r[1] or until) > since and (r[1] or until) - r[0] >= long
    ]
    if (run := _telling(_joined(found), start, until)) is None:
        return None
    a, b, up = run
    apart = pd.Timedelta(pd.Series(old.index).diff().median())
    gone = abs(float(_between(both, a, b).median())) <= 0.05 * abs(high)
    return Move(a, b, 1 if up else -1, "stayed high" if up else "went to 0" if gone else "stayed low", apart)
