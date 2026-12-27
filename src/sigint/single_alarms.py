"""One alarm on its own: what a person makes on a screen, beside the assets file and each site's setup (areed145/relay#199).

``PUT /ops/alarms/<id>`` takes the whole of one alarm: the one reading it watches, the one thing that is wrong with it,
and what that means::

    {"entity": "ha_entity=lake/binary_sensor.front_door", "role": "door",
     "limit": {"high": 0.5, "on_delay": "10min", "holds": true},
     "summary": "The front door has been open for 10 minutes", "consequence": "The heat gets out",
     "response": "Close it, or ask who is there", "respond_within": "30min", "consequence_level": "major"}

A ``limit`` ``holds`` unless it says ``false``: the last reading stands until the next, so a room that goes cold and then stays at
56 is cold for 15 minutes though it says so once. Whoever makes one alarm can't know which sensors report only changes.

``limit`` says a value is out of range, ``silent_after`` that a sensor stopped reporting, and ``forecast`` that a trend is
heading past a threshold. ``conditions`` joins several limits, on different things if need be (:mod:`sigint.conditions`), and the
alarm is about the first thing they name unless it has an ``entity`` or a ``place`` of its own. An alarm has exactly one of the
four, since it has one record: what to do about a cold room isn't what to do about a dead sensor.

An alarm is kept as a setup with one asset and one record (:mod:`sigint.setups`), so it is read from Lattice, run, judged
and taken away the way a site's are. It has an asset of its own, ``alarm-<id>``, so changing it never touches another
alarm's state, and its record comes before any other, so a general record in the file can't speak for it. Made to watch
something else, or to be an alarm where it was a notice, it gets a new one (``alarm-<id>.<version>``): what the old one has
open closes, and what is wrong now is news.

``modes`` lists the operating modes it applies in, such as ``[away]``; without it, every one (:mod:`sigint.modes`).

``stage`` says how far along it is. A ``draft`` is kept and does nothing, so it may be unfinished. A ``trial`` runs for real
until ``trial_until`` and after, and its events are kept but never sent to a sink. Left out it is ``on``. Only a person ends a
trial, and turning it on gives it a new asset, so what is wrong at that moment is news.
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from . import conditions
from .alarm_records import ALARM, AlarmRecord, current

THING = ("entity", "place", "where", "site", "role")
WRONG = ("limit", "silent_after", "forecast", "conditions")
MEANS = ("summary", "cause", "consequence", "consequence_level", "response", "respond_within", "class", "modes")
LATTICE = ("namespace", "tag_scheme", "role_attribute")
STAGE = ("stage", "trial_until")
LONGEST = pd.Timedelta("31D")  # a trial


def key_of(alarm_id: str) -> str:
    """What an alarm is kept under, and what its asset and record say they came with. No site's id has a colon."""
    return f"{ALARM}{alarm_id}"


def whose(key: str) -> str:
    """Who a setup is from, in words: ``lake's setup``, or ``the alarm 'front-door'``."""
    return f"the alarm {key.removeprefix(ALARM)!r}" if key.startswith(ALARM) else f"{key}'s setup"


def tidy(alarm: dict[str, Any]) -> dict[str, Any]:
    """The alarm as it is kept: with the names used now, without what was left empty, or the spaces around a text."""
    sent = current({k: v.strip() if isinstance(v, str) else v for k, v in alarm.items()})
    if sent.get("stage") == "on":
        del sent["stage"]
    return {k: v for k, v in sent.items() if v is not None and not (v == "" and k in (*THING, *MEANS, *LATTICE, *STAGE))
            and not (k == "modes" and v == [])}


def stage_of(alarm: dict[str, Any]) -> str:
    return str(alarm.get("stage") or "on")


def check_stage(what: str, alarm: dict[str, Any], was: dict[str, Any] | None, now: pd.Timestamp | None = None) -> None:
    """Refuse a stage an alarm can't go to from what it ``was``. One that is on would fall silent unseen."""
    stage, until = stage_of(alarm), alarm.get("trial_until")
    if stage not in ("draft", "trial", "on"):
        raise ValueError(f"{what}: stage is draft, trial or on, not {stage!r}")
    if was is not None and stage_of(was) == "on" and stage != "on":
        raise ValueError(f"{what} is on, so it can't become a {stage}: pause it, or take it away")
    if (stage == "trial") != (until is not None):
        raise ValueError(f"{what}: a trial needs trial_until, when it is over" if stage == "trial"
                         else f"{what}: only a trial has trial_until")  # fmt: skip
    if stage != "trial" or (was is not None and was.get("trial_until") == until):
        return
    now = now if now is not None else pd.Timestamp.now(tz="UTC")
    end = until_of(alarm)
    if end is None:
        raise ValueError(f"{what}: trial_until must be a time with its zone, such as 2026-12-29T18:00:00Z, not {until!r}")
    if not now < end <= now + LONGEST:
        raise ValueError(f"{what}: a trial ends in the next {LONGEST.days} days, not at {until}")


def until_of(alarm: dict[str, Any]) -> pd.Timestamp | None:
    """When a trial is over, or None when it doesn't say in a way anyone could read."""
    try:
        end = pd.Timestamp(alarm["trial_until"])
    except (KeyError, TypeError, ValueError):
        return None
    return end if end.tzinfo is not None else None


def known(alarm_id: str, alarm: dict[str, Any]) -> None:
    """Refuse a field that no alarm has."""
    if unknown := sorted(set(alarm) - {*THING, *WRONG, *MEANS, *LATTICE, *STAGE}):
        raise ValueError(f"alarm {alarm_id!r} has no {', '.join(unknown)}")


def lasting(limit: dict[str, Any]) -> dict[str, Any]:
    """A limit whose last reading stands until the next, unless it says otherwise (areed145/conn#62)."""
    return {"holds": True} | limit


def same_news(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Whether two setups of one alarm watch the same thing for the same people, so an alert that is open goes on."""

    if not a["assets"] or not b["assets"]:  # a draft watches nothing
        return False

    def of(s: dict[str, Any]) -> Any:
        [asset], [record] = s["assets"], s["records"]
        about = {k: v for k, v in asset.items() if k not in ("id", "limits", "forecast")}
        alarm = AlarmRecord.from_dict(record).cls
        return about, record["match"], alarm, {k: s.get(k) for k in LATTICE}

    return bool(of(a) == of(b))


def setup_of(alarm_id: str, alarm: dict[str, Any], defaults: dict[str, str], asset_id: str) -> dict[str, Any]:
    """The alarm as a setup with one asset and one record; ``ValueError`` when it can't be one. ``defaults`` say where in
    Lattice to look, for an alarm that doesn't."""
    what = f"alarm {alarm_id!r}"
    known(alarm_id, alarm)
    given = [k for k in WRONG if alarm.get(k) is not None]
    joined = conditions.checked(alarm["conditions"], f"{what}: conditions") if given == ["conditions"] else None
    if joined and not alarm.get("entity") and not alarm.get("place"):  # it is about the first thing it names
        alarm = alarm | {k: v for k, v in conditions.leaves(joined)[0].items() if k in ("entity", "place")}
    if bool(alarm.get("entity")) == bool(alarm.get("place")):
        raise ValueError(f"{what} needs an entity or a place (a Lattice reference or id), and not both")
    for k in ("entity", "place", "site", "role", *LATTICE):
        if not isinstance(alarm.get(k) or "", str):
            raise ValueError(f"{what}: {k} must be text, not {alarm[k]!r}")
    if not isinstance(alarm.get("where") or {}, dict):
        raise ValueError(f"{what}: where takes attributes, such as {{platform: zha}}, not {alarm['where']!r}")
    role = alarm.get("role")
    if joined and (extra := [k for k in ("role", "where") if alarm.get(k)]):
        raise ValueError(f"{what}: each condition has its own {' and '.join(extra)}, so the alarm has none")
    if not role and not joined and "conditions" not in given:
        raise ValueError(f"{what} needs a role: which of its readings to watch, such as temperature")
    if len(given) != 1:
        raise ValueError(f"{what} needs exactly one of {', '.join(WRONG)}" + (f", not {' and '.join(given)}" if given else ""))
    if alarm.get("silent_after") == "":
        raise ValueError(f"{what}: silent_after must be a duration such as 6h, not empty")
    if not isinstance(alarm.get("summary") or 0, str):
        raise ValueError(f"{what} needs a summary: the words a page starts with")

    asset: dict[str, Any] = {"id": asset_id}
    asset |= {k: alarm[k] for k in ("entity", "place", "where", "site") if alarm.get(k)}
    if stage_of(alarm) == "trial":
        asset["trial"] = True
    kind = given[0]
    if joined:
        asset["conditions"], monitor = joined, conditions.NAME
    elif kind == "silent_after":
        asset["limits"], monitor = {role: {"silent_after": alarm[kind]}}, f"silent:{role}"
    else:
        if not isinstance(alarm[kind], dict):
            raise ValueError(f"{what}: {kind} must say when, such as {{high: 80}}, not {alarm[kind]!r}")
        spec = {k: v for k, v in alarm[kind].items() if v is not None}
        if "silent_after" in spec:
            raise ValueError(f"{what}: a sensor that stopped reporting is an alarm of its own, with silent_after")
        low, high = spec.get("low"), spec.get("high")
        if low is None and high is None:
            raise ValueError(f"{what}: {kind} needs a low or a high")
        if isinstance(low, int | float) and isinstance(high, int | float) and low >= high:
            raise ValueError(f"{what}: {kind} needs a low below its high, not {low} and {high}")
        if kind == "limit":
            asset["limits"], monitor = {role: lasting(spec)}, f"limits:{role}"
        else:
            asset["forecast"], monitor = {role: spec}, f"forecast:{role}"
    record = {"id": alarm_id, "match": {"monitor": monitor}} | {k: alarm[k] for k in MEANS if alarm.get(k) is not None}
    lattice = {k: alarm.get(k) or defaults[k] for k in LATTICE if alarm.get(k) or k in defaults}
    return {**lattice, "assets": [asset], "records": [record]}
