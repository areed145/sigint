"""The limits that documents give, beside Sigint's own (areed145/relay#591).

A drawing says that a tank alarms at 85 % and trips at 95 %, and Sigint alerts at 75 %. Dossier reads the first two, with their
place on the drawing. ``GET /ops/document-limits`` puts each beside what Sigint watches that reading by, and a person takes it
or turns it down::

    POST /ops/document-limits/lim_0a1b2c3d/answer
    {"take": false, "value": 95, "why": "The control system trips there. We want to know sooner"}

**A document never sets an alarm by itself.** Taking a limit changes the one alarm Sigint has on that side of the reading, as a
person would on its own page. Where it has none, taking makes a draft: an alarm needs somebody to say what to do about it before
it can wake anyone.

An answer is about the value that the person saw. When the document says another one later, it is asked again.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from .lattice_assets import http_fetch
from .single_alarms import stage_of
from .state import make_store

if TYPE_CHECKING:
    from .setups import Setups

PAGE = 1000  # the most that Dossier gives at once
UNITS = {"degf": "°f", "degc": "°c", "deg f": "°f", "deg c": "°c", "percent": "%", "ua": "µa"}  # the same, written another way


@dataclass
class Answer:
    """What a person said about one limit."""

    id: str
    take: bool
    value: float
    unit: str | None
    by: str | None
    at: str
    why: str = ""
    was: float | None = None  # Sigint's own limit then
    alarm: str | None = None  # the one it changed, or the draft it made


def _unit(u: str | None) -> str:
    said = (u or "").strip().lower().replace("\u03bc", "\u00b5")  # two letters that both look like µ
    return UNITS.get(said, said)


class DocumentLimits:
    """What Dossier has found, what Sigint has, and what people said about the difference."""

    def __init__(self, setups: Setups, state_url: str | None, fetch: Callable[[str], Any] | None = None) -> None:
        self.setups = setups
        self.answers = make_store(state_url, namespace="document_limits")
        self.fetch = fetch

    def _read(self) -> list[dict[str, Any]]:
        """Every limit that Dossier gives now, for the projects that Sigint watches."""
        url = (os.environ.get("DOSSIER_URL") or "").rstrip("/")
        if not url:
            raise LookupError("this Sigint doesn't know where Dossier is: set DOSSIER_URL")
        fetch = self.fetch or http_fetch(os.environ.get("DOSSIER_TOKEN"), what="Dossier")
        out: list[dict[str, Any]] = []
        while True:
            q = urllib.parse.urlencode({"limit": PAGE, "offset": len(out)})
            try:
                got = fetch(f"{url}/api/limits?{q}")
            except urllib.error.HTTPError as e:
                raise ConnectionError(f"Dossier answered {e.code}") from e
            except OSError as e:
                raise ConnectionError(f"Dossier can't be read: {e}") from e
            out += got["items"]
            if not got["items"] or len(out) >= got["total"]:
                return out

    def _own(self) -> dict[tuple[str, str, str], list[dict[str, Any]]]:
        """Each limit that Sigint has or has drafted, by the thing, the reading and the side."""
        out: dict[tuple[str, str, str], list[dict[str, Any]]] = {}

        def add(entity: Any, role: Any, limit: dict[str, Any], **about: Any) -> None:
            for way in ("low", "high"):
                if entity and role and limit.get(way) is not None:
                    out.setdefault((str(entity), str(role), way), []).append(about | {"value": limit[way]})

        for a in self.setups.site_alarms():
            if a["monitor"].startswith("limits:"):
                stage = "on" if a["on"] else "off"
                add(a["entity"], a["role"], a["settings"], alarm=a["id"], site_alarm=True, stage=stage, unit=a["unit"])
        for a in self.setups.alarms():
            sent = a["alarm"] or {}
            if isinstance(sent.get("limit"), dict):
                entity = a["entity"] or sent.get("entity")
                add(entity, sent.get("role"), sent["limit"], alarm=a["id"], site_alarm=False, stage=a["stage"], unit=a["unit"])
        return out

    def _answer(self, limit_id: str) -> Answer | None:
        raw = self.answers.get(limit_id)
        return Answer(**json.loads(raw)) if raw else None

    def _row(self, x: dict[str, Any], own: list[dict[str, Any]]) -> dict[str, Any]:
        answer = self._answer(x["id"])
        asked = answer is None or (answer.value, _unit(answer.unit)) != (x["value"], _unit(x["unit"]))
        works = [o for o in own if o["stage"] in ("on", "trial")]
        other = [o for o in own if o["unit"] and x["unit"] and _unit(o["unit"]) != _unit(x["unit"])]
        if any(o["value"] == x["value"] and o not in other for o in works):
            state = "same"
        elif not asked and answer is not None and not answer.take:
            state = "turned_down"
        elif not asked and answer is not None and any(o["alarm"] == answer.alarm and o["stage"] == "draft" for o in own):
            state = "drafted"
        else:
            state = "differs" if works else "missing"
        note = f"Sigint reads it in {other[0]['unit']}, and nothing is converted" if other else ""
        return {**x, "state": state, "own": own, "answer": asdict(answer) if answer else None, "note": note}

    def all(self, project: str | None = None, state: str | None = None) -> dict[str, Any]:
        """Each limit in a document of a thing in a project that Sigint watches, beside its own. ``state`` is ``differs``,
        ``missing`` (Sigint has none on that side), ``drafted``, ``turned_down`` or ``same``."""
        spaces = {str(s.setup.get("namespace") or "home") for s in self.setups.all()}
        spaces |= {str(a.source["lattice"]) for a in self.setups.registry.all() if a.source.get("lattice") and not a.dropped}
        own = self._own()
        rows = [self._row(x, own.get((x["entity"], x["reading"], x["way"]), []))
                for x in self._read() if x["namespace"] in spaces and project in (None, x["namespace"])]  # fmt: skip
        found = [r for r in rows if state in (None, r["state"])]
        return {"items": found, "total": len(found), "states": dict(Counter(r["state"] for r in rows))}

    def answer(self, limit_id: str, take: bool, value: float, by: str | None = None, why: str = "", alarm: str | None = None
               ) -> dict[str, Any]:  # fmt: skip
        """Take a limit or turn it down. ``value`` is the one the person saw, and ``alarm`` says which to change when Sigint has
        several on that side."""
        from .setups import Stale, _not_an_agent

        _not_an_agent(by)
        row = next((r for r in self.all()["items"] if r["id"] == limit_id), None)
        if row is None:
            raise KeyError(f"no document gives the limit {limit_id!r} now")
        if row["value"] != value:
            raise Stale(f"the document says {row['value']:g} now, not {value:g}")
        if take and row["state"] == "same":
            raise LookupError(f"Sigint has {value:g} already")
        said = Answer(limit_id, take, value, row["unit"], by, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), why.strip())
        working = [o for o in row["own"] if o["stage"] != "draft"]
        said.was = working[0]["value"] if working else None
        if take:
            if row["note"]:
                raise ValueError(f"it can't be taken: {row['note']}")
            said.alarm = self._change(row, working, alarm, by) if working else self._draft(row, by)
        self.answers.put(limit_id, json.dumps(asdict(said)).encode())
        return next(r for r in self.all()["items"] if r["id"] == limit_id)

    def _change(self, row: dict[str, Any], working: list[dict[str, Any]], alarm: str | None, by: str | None) -> str:
        """Set the alarm that Sigint has on this side of the reading to the document's value."""
        fits = [o for o in working if alarm in (None, o["alarm"])]
        if len(fits) != 1:
            has = ", ".join(f"{o['alarm']} at {o['value']:g}" for o in working)
            raise ValueError(f"say which alarm to change: Sigint has {has}")
        own, new = fits[0], {row["way"]: row["value"]}
        if own["site_alarm"]:
            now = self.setups.site_alarm(own["alarm"])
            change = (now["change"] or {}) | new
            if now["second_person"] and self.setups.change_alarm(own["alarm"], change, now["version"], True, by).get("waits"):
                raise LookupError("it is looser, and this alarm takes two people to weaken: change the alarm itself")
            self.setups.change_alarm(own["alarm"], change, now["version"], by=by)
        else:
            now = self.setups.alarm(own["alarm"])
            sent = {k: v for k, v in now["alarm"].items() if k != "severity"}
            sent |= {"limit": sent["limit"] | new}
            if now["second_person"] and self.setups.put_alarm(own["alarm"], sent, now["version"], True, by).get("waits"):
                raise LookupError("it is looser, and this alarm takes two people to weaken: change the alarm itself")
            self.setups.put_alarm(own["alarm"], sent, version=now["version"], by=by)
        return str(own["alarm"])

    def _draft(self, row: dict[str, Any], by: str | None) -> str:
        """An alarm with this limit that does nothing until a person says what it means and turns it on."""
        kept = {a["id"]: a["alarm"] or {} for a in self.setups.alarms()}
        same = {"entity": row["entity"], "role": row["reading"], "limit": {row["way"]: row["value"]}}
        for alarm_id, sent in kept.items():
            if stage_of(sent) == "draft" and {k: sent.get(k) for k in same} == same:
                return alarm_id
        words = f"{(row['entity_name'] or row['entity']).rsplit('/', 1)[-1]}-{row['reading']}-{row['way']}"
        name = re.sub(r"[^a-z0-9_]+", "-", words.lower()).strip("-_")
        alarm_id = next(i for n in range(1, len(kept) + 2) if (i := name if n == 1 else f"{name}-{n}") not in kept)
        looks = self.setups.looks_in(row["namespace"])
        self.setups.put_alarm(alarm_id, same | looks | {"stage": "draft"}, by=by)
        return alarm_id
