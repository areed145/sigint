"""Which project an asset or an event is part of, for lists that show one at a time.

A project is a namespace in Lattice and the sites whose things are in it. An asset read from Lattice keeps the
namespace it was read from, and a site's setup names one. What says neither is in this Sigint's own project, so that nothing
is ever in none.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .events import wants_a_person

if TYPE_CHECKING:
    from .assets import Asset, AssetRegistry
    from .events import EventRecord
    from .setups import Setups

OWN = "home"  # as a setup's and the assets file's namespace, when they don't say


class ByProject:
    """The projects as they are now. Make one for each list: setups and assets change."""

    def __init__(self, registry: AssetRegistry, setups: Setups):
        self.assets = {a.id: a for a in registry.all()}
        self.setups = {s.site: s.setup for s in setups.all()}
        self.own = setups.lattice.namespace if setups.lattice else OWN

    def of_site(self, site: str | None) -> str:
        return str(self.setups.get(site or "", {}).get("namespace") or self.own)

    def of_asset(self, a: Asset) -> str:
        source = a.source or {}
        return str(source.get("lattice") or self.of_site(source.get("site") or source.get("setup")))

    def of_event(self, e: EventRecord) -> str:
        """The asset's. One whose asset is gone is in the project of the site its tags name."""
        from .headless import site_of  # it imports what makes these lists

        a = self.assets.get(e.asset)
        return self.of_asset(a) if a is not None else self.of_site(site_of(e))

    def listed(self, open_events: list[EventRecord]) -> list[dict[str, Any]]:
        """Each project with its sites and how many alerts there want a person, this Sigint's own first."""
        sites: dict[str, set[str]] = {self.own: set()}
        for site in self.setups:
            sites.setdefault(self.of_site(site), set()).add(site)
        for a in self.assets.values():
            there = sites.setdefault(self.of_asset(a), set())
            if site := (a.source or {}).get("site"):
                there.add(str(site))
        alerts: dict[str, list[EventRecord]] = {}
        for e in open_events:
            if wants_a_person(e):
                alerts.setdefault(self.of_event(e), []).append(e)
        for name in alerts:
            sites.setdefault(name, set())
        unreal = {self.of_site(site) for site, setup in self.setups.items() if setup.get("exercise") is True}
        return [
            {
                "name": name,
                "sites": sorted(there),
                "exercise": name in unreal and name != self.own,
                "own": name == self.own,
                "open": len(alerts.get(name, [])),
                "urgent": sum(e.severity == "critical" for e in alerts.get(name, [])),
            }
            for name, there in sites.items()
        ]
