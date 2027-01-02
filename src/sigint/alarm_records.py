"""Rationalized alarms: the master alarm database (ISA-18.2), and the alarm KPIs that come from it.

Every alarm Sigint can raise gets a record: its cause, its consequence, the response expected of a person, how long
they have to respond, and so its priority. If no one needs to act, it isn't an alarm: a record without a response is
a ``notice`` (worth seeing, no case), and an event with no record at all is a ``log`` entry. Only ``alarm`` class alerts
open cases downstream.

Records are Sigint's configuration, kept in a YAML file (``SIGINT_ALARMS``), and match events by asset, monitor or
Lattice entity, with shell-style wildcards::

    targets: {low: 80, normal: 15, high: 5}        # % of alarms by priority (EEMUA 191); urgent counts as high
    records:
      - id: freezer-warm
        match: {monitor: "limits:temperature", entity: "ent_*"}
        summary: "{name} is warm"
        cause: The door was left open, the freezer lost power, or the compressor is failing
        consequence: The food in it spoils
        consequence_level: major                   # minor, major or severe
        response: Check the door is shut and the freezer has power; move the food if it stays above -10 °C
        respond_within: 2h

``monitor`` may be a list: other ways to see the same alarm, such as a limit of Sigint's own and the tag of an alarm that the
site's control system raises, ``[limits:speed, limits:trip]``. When two of them alert on one asset, the second is marked
``same_as`` the first (:func:`sigint.events.twin_of`), so it is one alarm and not two. A wildcard alone doesn't say that.

Priority comes from the consequence and the time to respond, not from how far past the threshold a value went:

=================  =========  =========  =========  =========
time to respond    <= 15 min  <= 1 h     <= 8 h     longer
=================  =========  =========  =========  =========
minor              normal     low        low        low
major              high       high       normal     low
severe             urgent     urgent     high       normal
=================  =========  =========  =========  =========

``loss`` says what is lost for as long as the alarm stands, as a number and a unit that the site chooses, so that of two cases
with one priority the one that costs more comes first (areed145/relay#350). It never changes the priority::

    loss: {value: 90, unit: bbl/d}                             # the same for each asset the record covers
    loss: {value: 90, unit: bbl/d, each: {gl-07: 410}}         # and one that isn't like the rest, by asset id

``consequence_level`` was called ``severity``, the class ``notice`` was ``alert`` and ``log`` was ``event``. Files, setups and
alarms with the old words still read (:func:`current`).
"""

from __future__ import annotations

import fnmatch
import math
import os
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

import pandas as pd

CLASSES = ("alarm", "notice", "log")
_OLD_CLASSES = {"alert": "notice", "event": "log"}
CONSEQUENCE_LEVELS = ("minor", "major", "severe")
PRIORITIES = ("low", "normal", "high", "urgent")
_LIMITS = (900.0, 3600.0, 28800.0, float("inf"))
_MATRIX = {
    "minor": ("normal", "low", "low", "low"),
    "major": ("high", "high", "normal", "low"),
    "severe": ("urgent", "urgent", "high", "normal"),
}
DEFAULT_TARGETS = {"low": 80.0, "normal": 15.0, "high": 5.0}


def class_now(value: Any) -> Any:
    """An alert class by its name now: ``"alert"`` -> ``"notice"``, ``"event"`` -> ``"log"``. Anything else is kept."""
    return _OLD_CLASSES.get(value, value) if isinstance(value, str) else value


def current(record: dict[str, Any]) -> dict[str, Any]:
    """An alarm record, or an alarm, with the names used now. ``ValueError`` when it has both names of one field and they
    disagree, since nobody could tell which was meant."""
    d = dict(record)
    if "severity" in d:
        old, new = d.pop("severity"), d.get("consequence_level")
        if None not in (old, new) and old != new:
            what = f"alarm record {d['id']!r}: " if d.get("id") else ""
            raise ValueError(f"{what}severity is now called consequence_level, and here they differ: {old!r} and {new!r}")
        d["consequence_level"] = old if new is None else new
    if "class" in d:
        d["class"] = class_now(d["class"])
    return d


def _with_kind(fields: dict[str, Any]) -> dict[str, Any]:
    """What a record can match on and name in its summary, with ``detection`` under its old name ``kind`` too."""
    return {"kind": fields["detection"]} | fields if "detection" in fields else fields


def priority_of(consequence_level: str, respond_within_s: float | None) -> str:
    """The priority for how bad the consequence is and the time a person has to respond."""
    if consequence_level not in _MATRIX:
        raise ValueError(f"consequence_level must be one of {CONSEQUENCE_LEVELS}, not {consequence_level!r}")
    t = float("inf") if respond_within_s is None else float(respond_within_s)
    col = next(i for i, lim in enumerate(_LIMITS) if t <= lim)
    return _MATRIX[consequence_level][col]


def _seconds(v: Any) -> float | None:
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    return pd.Timedelta(str(v)).total_seconds()


def check_duration(what: str, given: Any, least: float = 1e-3) -> None:
    """Refuse a duration that isn't one. A bare number would be read as nanoseconds."""
    try:
        ok = not re.fullmatch(r"[\d.\s]+", str(given)) and pd.Timedelta(str(given)).total_seconds() >= least
    except ValueError:
        ok = False
    if not ok:
        raise ValueError(f"{what} must be a duration such as 10min, not {given!r}")


def _check_loss(what: str, loss: Any) -> None:
    """Refuse a loss that can't be added up. Relay refuses an alert that carries anything but a number."""
    if not isinstance(loss, dict) or (unknown := sorted(map(str, set(loss) - {"value", "unit", "each"}))):
        gives = f"not {loss!r}" if not isinstance(loss, dict) else f"and has no {', '.join(unknown)}"
        raise ValueError(f"{what}: loss takes value, unit and each, such as {{value: 90, unit: bbl/d}}, {gives}")
    if not isinstance(unit := loss.get("unit"), str) or not unit.strip():
        raise ValueError(f"{what}: loss.unit must be text, such as bbl/d, not {unit!r}")
    each = loss.get("each")
    if each is not None and (not isinstance(each, dict) or not all(isinstance(k, str) for k in each)):
        raise ValueError(f"{what}: loss.each takes a number for each asset id, such as {{gl-07: 410}}, not {each!r}")
    if loss.get("value") is None and not each:
        raise ValueError(f"{what}: loss needs a value, or an each")
    given = {"value": loss["value"]} if loss.get("value") is not None else {}
    for k, v in (given | {f"each.{a}": v for a, v in (each or {}).items()}).items():
        if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v) or v < 0:
            raise ValueError(f"{what}: loss.{k} must be a number from 0, not {v!r}")


def check_one_unit(records: list[AlarmRecord]) -> None:
    """Refuse one site's records that count what is lost in different units: nobody could say which of two is more."""
    units = {r.loss["unit"]: r.id for r in records if r.loss}
    if len(units) > 1:
        (a, x), (b, y) = list(units.items())[:2]
        raise ValueError(f"a site counts what is lost in one unit, and here alarm record {x!r} has {a!r} and {y!r} has {b!r}")


class _Blank(dict):
    def __missing__(self, key: str) -> str:
        return ""


@dataclass
class AlarmRecord:
    """One row of the master alarm database."""

    id: str
    match: dict[str, Any] = field(default_factory=dict)  # a pattern each; ``monitor`` may be a list of them
    summary: str = ""
    cause: str = ""
    consequence: str = ""
    consequence_level: str = "major"
    response: str = ""
    respond_within: str | None = None
    modes: tuple[str, ...] = ()  # the operating modes it applies in (sigint.modes); every one when empty
    loss: dict[str, Any] | None = None  # what is lost while it stands: a ``value``, its ``unit``, and ``each`` for some assets
    klass: str | None = None  # "class" in YAML; derived when not given
    setup: str | None = None  # the site whose setup it came with, which is then the only one it is for

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id:
            raise ValueError(f"an alarm record's id must be text, not {self.id!r}")
        for k in ("summary", "cause", "consequence", "response"):  # Relay refuses an alert that carries anything else
            v = getattr(self, k)
            if v and not isinstance(v, str):
                raise ValueError(f"alarm record {self.id!r}: {k} must be text, not {v!r}")
            setattr(self, k, v or "")  # nothing after a key, or false, is as good as empty
        if not isinstance(self.match, dict):
            raise ValueError(f"alarm record {self.id!r}: it needs a match, such as {{monitor: 'limits:temperature'}}")
        if isinstance(ways := self.match.get("monitor"), list) and not (ways and all(isinstance(w, str) and w for w in ways)):
            raise ValueError(f"alarm record {self.id!r}: match.monitor must be a name or a list of names, not {ways!r}")
        if self.consequence_level not in CONSEQUENCE_LEVELS:
            raise ValueError(f"alarm record {self.id!r}: consequence_level must be one of {CONSEQUENCE_LEVELS}")
        if not isinstance(self.modes, list | tuple) or not all(isinstance(m, str) and m for m in self.modes):
            raise ValueError(f"alarm record {self.id!r}: modes must be a list of names, such as [away], not {self.modes!r}")
        self.modes = tuple(self.modes)
        self.klass = class_now(self.klass)
        if self.klass is not None and self.klass not in CLASSES:
            raise ValueError(f"alarm record {self.id!r}: class must be one of {CLASSES}")
        if self.klass == "alarm" and not self.response:
            raise ValueError(f"alarm record {self.id!r}: an alarm needs a response; without one it is a notice")
        if self.respond_within is not None:
            check_duration(f"alarm record {self.id!r}: respond_within", self.respond_within)
        if self.loss is not None:
            _check_loss(f"alarm record {self.id!r}", self.loss)
        try:
            self.describe(dict.fromkeys(("asset", "monitor", "entity", "detection", "kind", "name"), "x"))
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as e:
            raise ValueError(f"alarm record {self.id!r}: summary can't be filled in: {e}") from e

    @property
    def cls(self) -> str:
        """``alarm`` only when someone has something to do; otherwise ``notice``."""
        return self.klass or ("alarm" if self.response else "notice")

    @property
    def respond_within_s(self) -> float | None:
        return _seconds(self.respond_within)

    @property
    def priority(self) -> str:
        return priority_of(self.consequence_level, self.respond_within_s)

    def loss_of(self, asset: Any) -> dict[str, Any] | None:
        """What is lost while this alarm stands at an asset, or None when nobody has said."""
        if self.loss is None:
            return None
        value = (self.loss.get("each") or {}).get(asset, self.loss.get("value"))
        return None if value is None else {"value": float(value), "unit": self.loss["unit"]}

    def matches(self, fields: dict[str, Any]) -> bool:
        if not self.match:
            return False
        for k, pattern in self.match.items():
            v = fields.get(k)
            values = v if isinstance(v, list) else [v]
            patterns = pattern if isinstance(pattern, list) else [pattern]
            if not any(x is not None and fnmatch.fnmatchcase(str(x), str(p)) for x in values for p in patterns):
                return False
        return True

    def way(self, monitor: str) -> int | None:
        """Which of the ways to see this alarm a monitor is, or None when the record doesn't list several."""
        ways = self.match.get("monitor")
        if not isinstance(ways, list):
            return None
        return next((i for i, w in enumerate(ways) if fnmatch.fnmatchcase(monitor, w)), None)

    def same_alarm(self, a: str, b: str) -> bool:
        """Whether two monitors of one asset are two of the ways this record lists to see its alarm."""
        x, y = self.way(a), self.way(b)
        return x is not None and y is not None and x != y

    def describe(self, fields: dict[str, Any] | None = None) -> dict[str, Any]:
        """What an alert carries from its record."""
        summary = (
            self.summary.format_map(_Blank({k: "" if v is None else v for k, v in (fields or {}).items()}))
            if self.summary
            else ""
        )
        return {
            "record": self.id,
            "class": self.cls,
            "priority": self.priority,
            "summary": summary,
            "cause": self.cause,
            "consequence": self.consequence,
            "response": self.response,
            "respond_within_s": self.respond_within_s,
            "loss": self.loss_of((fields or {}).get("asset")),
        }

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["class"] = d.pop("klass")
        d["modes"] = list(self.modes)
        for k in ("setup", "loss"):
            if d[k] is None:
                del d[k]
        return d | {"priority": self.priority, "class_effective": self.cls}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> AlarmRecord:
        d = current(d)
        if "class" in d:
            d["klass"] = d.pop("class")
        if d.get("respond_within") == "":
            d["respond_within"] = None
        known = {"id", "match", "summary", "cause", "consequence", "consequence_level", "response", "respond_within",
                 "klass", "modes", "loss"}
        return cls(**{k: v for k, v in d.items() if k in known and not (k in ("match", "modes") and v is None)})


ALARM = "alarm:"  # starts the ``setup`` of an alarm made on its own (sigint.single_alarms)


@dataclass
class AlarmBook:
    """Every alarm record, and the KPI targets."""

    records: list[AlarmRecord] = field(default_factory=list)
    targets: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_TARGETS))
    owner: Callable[[str], str | None] | None = field(default=None, repr=False)  # asset id -> the setup it came with
    words: Callable[[str, str], str | None] | None = field(default=None, repr=False)  # asset, monitor -> a person's summary
    site: Callable[[str, list[str]], str | None] | None = field(default=None, repr=False)  # asset id, its tags -> its site
    second_person: Any = None  # the file's list of alarms that take two people to weaken (sigint.second_person)

    @classmethod
    def load(cls, path: str | None = None) -> AlarmBook:
        """From ``path`` or ``$SIGINT_ALARMS``; an empty book when neither is set."""
        path = path or os.environ.get("SIGINT_ALARMS")
        if not path:
            return cls()
        import yaml

        with open(path) as f:
            doc = yaml.safe_load(f) or {}
        book = cls([AlarmRecord.from_dict(r) for r in doc.get("records", [])], {**DEFAULT_TARGETS, **(doc.get("targets") or {})})
        ids = [r.id for r in book.records]
        if len(ids) != len(set(ids)):
            raise ValueError("alarm record ids must be unique")
        check_one_unit(book.records)
        from .second_person import SecondPerson

        book.second_person = SecondPerson.parse(doc.get("second_person"))
        return book

    def find(self, **fields: Any) -> AlarmRecord | None:
        """The first record that matches ``asset``, ``monitor``, ``entity``, ``detection`` and the like."""
        fields = _with_kind(fields)
        mine = self.owner(str(fields.get("asset"))) if self.owner else None
        if mine is not None and mine.startswith(ALARM):  # it was made with its own record: a general one doesn't speak for it
            return next((r for r in self.records if r.setup == mine and r.matches(fields)), None)
        return next((r for r in self.records if r.setup in (None, mine) and r.matches(fields)), None)

    def classify(self, **fields: Any) -> dict[str, Any]:
        """What an alert carries: its record's fields, or ``log`` class when no record covers it."""
        fields = _with_kind(fields)
        r = self.find(**fields)
        said = self.words(str(fields.get("asset")), str(fields.get("monitor"))) if self.words else None
        if r is None:
            return {
                "record": None,
                "class": "log",
                "priority": "low",
                "summary": said or "",
                "cause": "",
                "consequence": "",
                "response": "",
                "respond_within_s": None,
                "loss": None,
            }
        return r.describe(fields) | ({"summary": said} if said else {})

    def kpis(self, events: list[Any]) -> dict[str, Any]:
        """Priority distribution of alarm-class events against the targets, and how triage labelled each record.

        ``events`` are :class:`~sigint.events.EventRecord` (or dicts with ``asset``, ``monitor``, ``entity`` and
        ``label``). An unlabelled alarm that Sigint marked as a knock-on (``consequence_of``) counts as consequential;
        a person's label wins. Declined (``false``) alarms count against their record as false alarms. One that is the
        ``same_as`` another isn't counted again, unless a person labelled it. ``suppressed`` counts what a mode held back
        by monitor, so an alarm that is seen two ways counts twice there: neither was told, so neither is marked."""
        by_priority: Counter[str] = Counter()
        by_record: dict[str, Counter[str]] = {}
        held: Counter[str] = Counter()
        unrecorded = 0
        for e in events:
            d = e if isinstance(e, dict) else e.to_dict()
            if not d.get("sent", True) and (why := d.get("suppressed")) and "until" not in why and not why.get("silent"):
                if (r := self.find(asset=d.get("asset"), monitor=d.get("monitor"), entity=d.get("entity"))) is not None:
                    held[r.id] += 1
            if d.get("sent") is False:  # nobody was told: a trial's, or a monitor's that is still learning
                continue
            if d.get("same_as") and not d.get("label"):
                continue
            r = self.find(asset=d.get("asset"), monitor=d.get("monitor"), entity=d.get("entity"))
            if r is None:
                unrecorded += 1
                continue
            c = by_record.setdefault(r.id, Counter())
            c["events"] += 1
            c[f"label_{d.get('label') or ('consequential' if d.get('consequence_of') else 'none')}"] += 1
            if r.cls == "alarm":
                by_priority[r.priority] += 1
        n = sum(by_priority.values())
        share = {p: round(100.0 * by_priority[p] / n, 1) if n else 0.0 for p in PRIORITIES}
        compare = {"low": share["low"], "normal": share["normal"], "high": round(share["high"] + share["urgent"], 1)}
        records = []
        for r in self.records:
            c = by_record.get(r.id, Counter())
            labelled = c["label_true"] + c["label_false"] + c["label_consequential"]
            records.append(
                {
                    "record": r.id,
                    "class": r.cls,
                    "priority": r.priority,
                    "events": c["events"],
                    "suppressed": held[r.id],
                    "true": c["label_true"],
                    "false": c["label_false"],
                    "consequential": c["label_consequential"],
                    "false_alarm_rate": round(c["label_false"] / labelled, 3) if labelled else None,
                }
            )
        return {
            "alarms": n,
            "by_priority": dict(by_priority),
            "share_pct": share,
            "targets_pct": self.targets,
            "against_targets": {
                p: {
                    "share": compare[p],
                    "target": self.targets.get(p),
                    "ok": n == 0 or compare[p] <= self.targets.get(p, 100) + 1e-9
                    if p != "low"
                    else n == 0 or compare[p] >= self.targets.get(p, 0) - 1e-9,
                }
                for p in ("low", "normal", "high")
            },
            "records": records,
            "events_without_a_record": unrecorded,
        }
