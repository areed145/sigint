"""One alarm on its own: what a person makes on a screen, beside the assets file and each site's setup (areed145/relay#199).

``PUT /ops/alarms/<id>`` takes the whole of one alarm: the one reading it watches, the one thing that is wrong with it,
and what that means::

    {"entity": "ha_entity=lake/binary_sensor.front_door", "role": "door",
     "limit": {"high": 0.5, "on_delay": "10min", "holds": true},
     "summary": "The front door has been open for 10 minutes", "consequence": "The heat gets out",
     "response": "Close it, or ask who is there", "respond_within": "30min", "severity": "major"}

``limit`` says a value is out of range, ``silent_after`` that a sensor stopped reporting, and ``forecast`` that a trend is
heading past a threshold. An alarm has exactly one, since it has one record: what to do about a cold room isn't what to
do about a dead sensor.

An alarm is kept as a setup with one asset and one record (:mod:`sigint.setups`), so it is read from Lattice, run, judged
and taken away the way a site's are. It has an asset of its own, ``alarm-<id>``, so changing it never touches another
alarm's state, and its record comes before any other, so a general record in the file can't speak for it. Made to watch
something else, or to be an alarm where it was an alert, it gets a new one (``alarm-<id>.<version>``): what the old one has
open closes, and what is wrong now is news.
"""

from __future__ import annotations

from typing import Any

from .alarm_records import ALARM, AlarmRecord

THING = ("entity", "place", "where", "site", "role")
WRONG = ("limit", "silent_after", "forecast")
MEANS = ("summary", "cause", "consequence", "severity", "response", "respond_within", "class")
LATTICE = ("namespace", "tag_scheme", "role_attribute")


def key_of(alarm_id: str) -> str:
    """What an alarm is kept under, and what its asset and record say they came with. No site's id has a colon."""
    return f"{ALARM}{alarm_id}"


def whose(key: str) -> str:
    """Who a setup is from, in words: ``lake's setup``, or ``the alarm 'front-door'``."""
    return f"the alarm {key.removeprefix(ALARM)!r}" if key.startswith(ALARM) else f"{key}'s setup"


def tidy(alarm: dict[str, Any]) -> dict[str, Any]:
    """The alarm as it is kept: without what was left empty, or the spaces around a text."""
    sent = {k: v.strip() if isinstance(v, str) else v for k, v in alarm.items()}
    return {k: v for k, v in sent.items() if v is not None and not (v == "" and k in (*THING, *MEANS, *LATTICE))}


def same_news(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Whether two setups of one alarm watch the same thing for the same people, so an alert that is open goes on."""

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
    if unknown := sorted(set(alarm) - {*THING, *WRONG, *MEANS, *LATTICE}):
        raise ValueError(f"{what} has no {', '.join(unknown)}")
    if bool(alarm.get("entity")) == bool(alarm.get("place")):
        raise ValueError(f"{what} needs an entity or a place (a Lattice reference or id), and not both")
    for k in ("entity", "place", "site", "role", *LATTICE):
        if not isinstance(alarm.get(k) or "", str):
            raise ValueError(f"{what}: {k} must be text, not {alarm[k]!r}")
    if not isinstance(alarm.get("where") or {}, dict):
        raise ValueError(f"{what}: where takes attributes, such as {{platform: zha}}, not {alarm['where']!r}")
    role = alarm.get("role")
    if not role:
        raise ValueError(f"{what} needs a role: which of its readings to watch, such as temperature")
    given = [k for k in WRONG if alarm.get(k) is not None]
    if len(given) != 1:
        raise ValueError(f"{what} needs exactly one of {', '.join(WRONG)}" + (f", not {' and '.join(given)}" if given else ""))
    if alarm.get("silent_after") == "":
        raise ValueError(f"{what}: silent_after must be a duration such as 6h, not empty")
    if not isinstance(alarm.get("summary") or 0, str):
        raise ValueError(f"{what} needs a summary: the words a page starts with")

    asset: dict[str, Any] = {"id": asset_id}
    asset |= {k: alarm[k] for k in ("entity", "place", "where", "site") if alarm.get(k)}
    kind = given[0]
    if kind == "silent_after":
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
            asset["limits"], monitor = {role: spec}, f"limits:{role}"
        else:
            asset["forecast"], monitor = {role: spec}, f"forecast:{role}"
    record = {"id": alarm_id, "match": {"monitor": monitor}} | {k: alarm[k] for k in MEANS if alarm.get(k) is not None}
    lattice = {k: alarm.get(k) or defaults[k] for k in LATTICE if alarm.get(k) or k in defaults}
    return {**lattice, "assets": [asset], "records": [record]}
