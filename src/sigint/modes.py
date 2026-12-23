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

When in doubt an alarm goes off: nothing is held back while a site's mode isn't known, nor by a record that lists a mode the site
doesn't have, since a misspelled name would otherwise silence it for good.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from .state import StateStore, make_store

log = logging.getLogger("sigint.modes")


class Modes:
    """Each site's operating mode as Relay last said it, in a state store namespace."""

    def __init__(self, store: StateStore) -> None:
        self.store = store

    @classmethod
    def from_url(cls, url: str | None) -> Modes:
        return cls(make_store(url, namespace="modes"))

    def put(self, data: dict[str, Any]) -> bool:
        """Keep what a ``relay.mode.changed`` says. True when the site's mode, or the names it has, changed."""
        site = str(data["site"])
        new = {
            "site": site,
            "mode": data.get("mode"),
            "since": data.get("since"),
            "modes": [str(m) for m in data.get("modes") or []],
        }
        if self.get(site) == new:
            return False
        self.store.put(site, json.dumps(new).encode())
        return True

    def get(self, site: str) -> dict[str, Any] | None:
        raw = self.store.get(site)
        return json.loads(raw) if raw is not None else None

    def all(self) -> list[dict[str, Any]]:
        return [m for k in sorted(self.store.keys()) if (m := self.get(k)) is not None]

    def judged(self, wanted: tuple[str, ...], site: str | None) -> tuple[dict[str, Any] | None, str]:
        """``(what holds an alarm back, why nothing can)``: the mode and since when, for one that applies in none but
        ``wanted`` modes; or a note, when that can't be told."""
        if not wanted:
            return None, ""
        now = self.get(site) if site else None
        if now is None or not now["mode"]:
            return None, f"the mode of {site or 'its site'} isn't known, so it applies in every mode"
        if now["modes"] and (wrong := [m for m in wanted if m not in now["modes"]]):
            return None, f"{site} has no mode {' or '.join(wrong)}, so it applies in every mode"
        return (None if now["mode"] in wanted else {"mode": now["mode"], "since": now["since"]}), ""


class Holding:
    """What holds an event back: its alarm record's modes, against its site's. Given to :class:`~sigint.events.EventLog`."""

    def __init__(self, modes: Modes, registry: Any, record_of: Any) -> None:
        self.modes, self.registry, self.record_of = modes, registry, record_of

    def __call__(self, event: Any) -> dict[str, Any] | None:
        from .headless import site_of

        try:
            rec = self.record_of(event)
            if rec is None or not rec.modes:
                return None
            return self.modes.judged(rec.modes, site_of(event, self.registry.get(event.asset)))[0]
        except Exception as e:  # nothing here may keep an alarm from going off
            log.warning("could not tell whether %s applies in this mode, so it does: %s", event.id, e)
            return None
