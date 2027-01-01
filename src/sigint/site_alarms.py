"""The alarms a site came with, and what a person changed about one (areed145/sigint#105).

The assets file and each site's setup say what to watch: every limit, silence, forecast and set of joined conditions there
is an alarm that can reach a person. ``GET /ops/site-alarms`` lists them, each as the site has it (``own``) and as it is now
(``settings``). A person who wants one quieter, later or off says so here instead of editing the site's::

    PUT /ops/site-alarms/lake-front-door:limits:door?version=0
    {"on_delay": "20min"}                                          # or {"on": false}

What a change doesn't say stays the site's. It is kept beside the setups, so sending a setup again, or starting with the
file again, leaves it. Taking it back (``DELETE``) restores the site's. One that is off isn't watched at all: an alert it
has open closes at the next run.

A change can say ``why``, and ``until`` when it holds: then it is taken back by itself. For an alarm that the site lists under
``second_person`` both are needed, and somebody else has to agree first (:mod:`sigint.second_person`).

An alarm is named by its asset and the monitor its events carry: ``<asset>:limits:<role>``, ``<asset>:silent:<role>``,
``<asset>:forecast:<role>`` or ``<asset>:conditions``. An alarm that a person made on its own (:mod:`sigint.single_alarms`)
isn't one of them: it is changed as itself.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import conditions
from .alarm_records import ALARM
from .assets import Asset

#: What can be set about each kind of alarm, besides ``on`` and ``summary``.
SETTINGS: dict[str, tuple[str, ...]] = {
    "limits": ("low", "high", "on_delay"),
    "silent": ("silent_after",),
    "forecast": ("low", "high", "horizon", "on_delay"),
    conditions.NAME: (),
}
LONGEST_SUMMARY = 200

Changes = dict[str, dict[str, Any]]  # a monitor's name -> what a person changed about it


@dataclass
class Kept:
    """A person's change to one alarm as it is stored. ``change`` is None once it was taken back: the version stays, so a new
    change never takes one that somebody may still hold."""

    id: str
    asset: str
    monitor: str
    version: int
    change: dict[str, Any] | None
    at: str
    by: str | None = None
    setup: str | None = None  # whose alarm it was, None for the assets file's: another site's of the same id isn't this one
    why: str = ""
    until: str | None = None  # when it is taken back by itself
    agreed_by: list[str] = field(default_factory=list)  # who else wanted it, where the site asks for that


@dataclass
class Watched:
    """What an asset is watched by: its limits and forecasts by role, and its joined conditions."""

    limits: dict[str, dict[str, Any]] = field(default_factory=dict)
    forecast: dict[str, dict[str, Any]] = field(default_factory=dict)
    conditions: dict[str, Any] | None = None

    def alarms(self) -> dict[str, dict[str, Any]]:
        """Each alarm there is in it, by its monitor's name, with its settings."""
        out: dict[str, dict[str, Any]] = {}
        for role, lim in self.limits.items():
            if lim.get("low") is not None or lim.get("high") is not None:
                out[f"limits:{role}"] = _only(lim, "limits")
            if lim.get("silent_after"):
                out[f"silent:{role}"] = _only(lim, "silent")
        for role, fc in self.forecast.items():
            out[f"forecast:{role}"] = _only(_aimed(fc, self.limits.get(role)), "forecast")
        return out | ({conditions.NAME: {}} if self.conditions else {})

    def changed(self, changes: Changes) -> Watched:
        """This with a person's changes. A forecast without a threshold of its own goes by its limit's, changed or not, and by
        the site's when that limit is off. A change to an alarm that the site no longer has does nothing, and neither do
        settings that no longer fit the site's."""
        mine = self.alarms()
        changes = {m: c for m, c in changes.items() if m in mine}
        limits, forecast, bounds = {}, {}, {}
        for role, lim in self.limits.items():
            now, bounds[role] = dict(lim), lim
            for monitor in (f"limits:{role}", f"silent:{role}"):
                if (c := changes.get(monitor)) is None:
                    continue
                if c.get("on") is False:
                    gone = ("low", "high", "on_delay", "holds") if monitor.startswith("limits:") else ("silent_after",)
                    now = {k: v for k, v in now.items() if k not in gone}
                    continue
                now = _laid(now, c)
                if monitor.startswith("limits:"):
                    bounds[role] = now
            if now or not lim:
                limits[role] = now
        for role, fc in self.forecast.items():
            c = changes.get(f"forecast:{role}") or {}
            if c.get("on", True):
                forecast[role] = _laid(_aimed(fc, bounds.get(role)), c)
        off = (changes.get(conditions.NAME) or {}).get("on") is False
        return Watched(limits, forecast, None if off else self.conditions)


def _laid(given: dict[str, Any], change: dict[str, Any]) -> dict[str, Any]:
    """An alarm's settings with a change laid over them, or as they were when the two make a range that nothing is in."""
    now = given | settings_in(change)
    low, high = now.get("low"), now.get("high")
    return given if low is not None and high is not None and low >= high else now


def _aimed(fc: dict[str, Any], limit: dict[str, Any] | None) -> dict[str, Any]:
    """A forecast with its thresholds: its own, else its limit's."""
    if fc.get("low") is not None or fc.get("high") is not None:
        return fc
    return fc | {k: v for k in ("low", "high") if (v := (limit or {}).get(k)) is not None}


def _only(given: dict[str, Any], kind: str) -> dict[str, Any]:
    return {k: given[k] for k in SETTINGS[kind] if given.get(k) is not None}


def settings_in(change: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in change.items() if k not in ("on", "summary")}


def own_of(a: Asset) -> Watched:
    """How the site has an asset, whatever a person changed about it."""
    if had := a.source.get("own"):
        return Watched(had["limits"], had["forecast"], had["conditions"])
    limits, forecast = a.source.get("limits") or {}, {}
    for role, fc in (a.source.get("forecast") or {}).items():
        lim = limits.get(role) or {}
        same = all(fc.get(k) == lim.get(k) for k in ("low", "high"))  # they came from the limit, so they follow it
        forecast[role] = {k: v for k, v in fc.items() if not (same and k in ("low", "high"))}
    return Watched(limits, forecast, a.source.get("conditions"))


def came_with(a: Asset) -> bool:
    """Whether an asset is a site's own, read from Lattice and still there. An alarm made on its own has one too."""
    return bool(a.source.get("lattice")) and not a.dropped and not str(a.source.get("setup") or "").startswith(ALARM)


def still(k: Kept, a: Asset | None) -> bool:
    """Whether a change is about this asset, not one that another site gave the same id later."""
    return a is None or a.source.get("setup") == k.setup


def tidy(monitor: str, own: dict[str, Any], change: dict[str, Any]) -> dict[str, Any]:
    """A change as it is kept: without what is as the site has it. ``ValueError`` when this alarm has no such setting."""
    kind = monitor.partition(":")[0]
    sent = {k: v.strip() if isinstance(v, str) else v for k, v in change.items() if v is not None}
    known = ("on", "summary", *SETTINGS[kind])
    if unknown := sorted(set(sent) - set(known)):
        raise ValueError(f"{monitor} has no {', '.join(unknown)} to change: it takes {', '.join(known)}")
    if not isinstance(sent.get("on", True), bool):
        raise ValueError(f"on must be true or false, not {sent['on']!r}")
    if len(sent.get("summary") or "") > LONGEST_SUMMARY:
        raise ValueError(f"summary is longer than {LONGEST_SUMMARY} characters")
    as_it_is = own | {"on": True, "summary": ""}
    return {k: v for k, v in sent.items() if v != as_it_is.get(k)}


def words_of(kept: list[Kept], owner: Callable[[str], str | None]) -> Callable[[str, str], str | None]:
    """What a person said a page about an alarm should start with, by its asset and monitor. ``owner`` says whose setup an
    asset is of when the page goes out: another site may have taken the id since."""
    said = {(k.asset, k.monitor): (k.setup, str(k.change["summary"])) for k in kept if k.change and k.change.get("summary")}

    def words(asset: str, monitor: str) -> str | None:
        setup, summary = said.get((asset, monitor), (None, None))
        return summary if summary and owner(asset) == setup else None

    return words
