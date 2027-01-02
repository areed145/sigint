"""How far to trust each module: ``stable``, ``beta`` or ``experimental``.

* **stable** - core detection path. Covered by unit tests and checked against
  public benchmarks (TSB-AD, UCR, Tennessee Eastman, SKAB, NAB) in CI. The API
  changes only with a deprecation.
* **beta** - tested and used in the examples, but either validated only on
  simulated data or its API may still change.
* **experimental** - domain calculations checked only against the library's
  own simulator, with lower test coverage, and physics assumptions not yet
  confirmed on field data. Treat outputs as leads to investigate, not numbers
  to report.

``sigint ops view detectors`` and :func:`stability_table` list them. A module
moves up a tier when it gains public or field validation and the tests to
match.
"""

from __future__ import annotations

import pandas as pd

STABLE, BETA, EXPERIMENTAL = "stable", "beta", "experimental"

#: module (relative to ``sigint``) -> (tier, why)
STABILITY: dict[str, tuple[str, str]] = {
    # core detection path
    "base": (STABLE, "core API"),
    "pipeline": (STABLE, "core API; alert-budget calibration checked on public benchmarks"),
    "preprocessing": (STABLE, "PI cleaning and time-weighted resampling; unit tested"),
    "state": (STABLE, "monitor persistence; unit tested"),
    "serialization": (STABLE, "versioned state format; round-trip tested for every detector"),
    "thresholds": (STABLE, "unit tested; alert-rate calibration checked on benchmarks"),
    "metrics": (STABLE, "VUS matches the TSB-AD reference implementation exactly"),
    "registry": (STABLE, "core API"),
    "ensemble": (STABLE, "benchmarked"),
    "alerts": (STABLE, "unit tested"),
    "utils": (STABLE, "internal helpers"),
    "stability": (STABLE, "this table"),
    "detectors.univariate": (STABLE, "benchmarked on NAB / TSB-AD / UCR"),
    "detectors.multivariate": (STABLE, "benchmarked on SKAB / TEP / TSB-AD-M"),
    "detectors.streaming": (STABLE, "benchmarked; state round-trip tested"),
    # tested, simulator-validated or API still moving
    "detectors.subsequence": (BETA, "tuned Sub-PCA first of 32 on TSB-AD-U; weak on ECG, Yahoo, OPPORTUNITY"),
    "detectors.kalman": (BETA, "benchmarked on NAB; sensor fusion simulator-only"),
    "detectors.proxy": (BETA, "simulator-validated"),
    "changepoint": (BETA, "BOCPD benchmarked; PELT unit tested"),
    "drift": (BETA, "unit tested"),
    "regime": (BETA, "simulator-validated"),
    "forecast": (BETA, "simulator-validated"),
    "spectral": (BETA, "simulator-validated"),
    "discovery": (BETA, "simulator-validated; API may change"),
    "metadata_qc": (BETA, "simulator-validated"),
    "templates": (BETA, "simulator-validated; templates will grow"),
    "assets": (EXPERIMENTAL, "new: registry format and template matching rules may change"),
    "runner": (EXPERIMENTAL, "new: scheduled historian runs; options may change"),
    "alarms": (BETA, "ISA-18.2 KPIs unit tested"),
    "alarm_records": (EXPERIMENTAL, "new: rationalized alarm records (ISA-18.2) for Ops OS; fields may change"),
    "measures": (EXPERIMENTAL, "new: how many alarms, floods and standing ones, for Ops OS; fields may change"),
    "relay_link": (EXPERIMENTAL, "new: alerts on Relay and triage labels back (Ops OS)"),
    "lattice_assets": (EXPERIMENTAL, "new: assets read from Lattice (Ops OS)"),
    "modes": (EXPERIMENTAL, "new: alarms that apply in some operating modes (Ops OS)"),
    "conditions": (EXPERIMENTAL, "new: alarms that join several conditions (Ops OS)"),
    "single_alarms": (EXPERIMENTAL, "new: one alarm added or changed on its own (Ops OS)"),
    "second_person": (EXPERIMENTAL, "new: alarms that take two people to weaken (Ops OS)"),
    "document_limits": (EXPERIMENTAL, "new: limits that documents give, beside its own (Ops OS)"),
    "site_alarms": (EXPERIMENTAL, "new: the alarms a site came with, and a person's changes to them (Ops OS)"),
    "tryout": (EXPERIMENTAL, "new: when an alarm would have gone off in the past (Ops OS)"),
    "history": (EXPERIMENTAL, "new: the past of a reading, to chart, with its alarms' limits (Ops OS)"),
    "story": (EXPERIMENTAL, "new: the readings that belong beside an alert, and what moved first (Ops OS)"),
    "recovery": (EXPERIMENTAL, "new: which things are back after some trouble, by their own limits (Ops OS)"),
    "things": (EXPERIMENTAL, "new: a thing with its readings, how each is watched and which stands out (Ops OS)"),
    "around": (EXPERIMENTAL, "new: what is around a thing in Lattice, for story"),
    "moves": (EXPERIMENTAL, "new: when a reading stopped being as it usually is, for story"),
    "setups": (EXPERIMENTAL, "new: a site's assets and alarm records over the API (Ops OS)"),
    "alarm_floods": (BETA, "simulator-validated"),
    "loops": (BETA, "simulator-validated"),
    "diagnose": (BETA, "simulator-validated; narration needs an API key"),
    "health": (BETA, "simulator-validated"),
    "soft_sensors": (BETA, "simulator-validated"),
    "equipment": (BETA, "standard correlations; simulator-validated"),
    "fleet": (BETA, "new; scale-tested to 2,000 monitors"),
    "connectors.pi_webapi": (BETA, "tested against a fake PI Web API; needs field confirmation"),
    "connectors.pi_replay": (BETA, "new: record a live PI Web API once, replay it in tests"),
    "connectors.kusto": (BETA, "tested against a fake Kusto client; needs field confirmation"),
    "connectors.files": (BETA, "thin wrappers"),
    "connectors.influx": (EXPERIMENTAL, "new: InfluxDB 2 (the home historian); tested on recorded answers"),
    "connectors.pi_sim": (EXPERIMENTAL, "PI Web API simulator (AF + data archive) for demos and tests"),
    "service.api_docs": (BETA, "REST endpoint descriptions"),
    "service.app": (BETA, "REST API may change"),
    "service.callers": (BETA, "who a request is from; the same rules as Dispatch and Helm"),
    "id_token": (BETA, "whether a person's sign-in is good; a copy of the file that every piece shares"),
    "service.core": (BETA, "REST/MCP shared layer"),
    "service.mcp_server": (BETA, "MCP tool set may change"),
    "cli": (BETA, "`sigint` opens the console; `sigint serve` and `sigint mcp` run headless"),
    "cli_ops": (BETA, "new: `sigint ops ACTION`, the console's actions as JSON for scripts"),
    "historians": (EXPERIMENTAL, "new: a historian of its own for a site"),
    "people_first": (EXPERIMENTAL, "new: a run lets whoever waits for an answer go first"),
    "headless": (BETA, "new: `sigint serve` with the scheduler and the diagnostics UI"),
    "ops": (BETA, "new: one operations layer for the console, /ops and the diagnostics UI"),
    "service.ops_api": (BETA, "new: /ops JSON API for scripts, CI and `sigint --connect`"),
    "service.ui": (EXPERIMENTAL, "new: read-only diagnostics UI at /ui; pages may change"),
    "console": (BETA, "terminal styling for the console; output layout may change"),
    "termplot": (BETA, "terminal charts for the console; output layout may change"),
    "view": (BETA, "chart layouts for the console's Explore screen; options may change"),
    "events": (BETA, "new event log; record fields may grow"),
    "incidents": (BETA, "explain, threshold sweeps and runner health; new"),
    "panels": (BETA, "terminal panels for the console and the diagnostics UI; layout may change"),
    "terminal": (EXPERIMENTAL, "new: the console in a browser; the same file in every Ops OS piece, owned by Relay"),
    "switcher": (EXPERIMENTAL, "new: the console's key to another Ops OS piece; the same file in every piece, owned by Relay"),
    "projects": (EXPERIMENTAL, "new: the console's key to show one project; the same file in every piece, owned by Relay"),
    "by_project": (EXPERIMENTAL, "new: which project each asset and event is in, for lists that show one (Ops OS)"),
    "cards": (EXPERIMENTAL, "new: what Sigint shows about one thing, as the cards that every piece offers (Ops OS)"),
    "links": (EXPERIMENTAL, "new: where the Ops OS pieces' consoles are; the same file in every piece, owned by Relay"),
    "tui": (EXPERIMENTAL, "the keyboard console, Sigint's interactive interface; keys and layout may change"),
    "tui_explore": (EXPERIMENTAL, "new: chart, profile, discover and tune screen for the console"),
    "tui_onboard": (EXPERIMENTAL, "new: onboarding and an in-console scheduler for the keyboard console"),
    "benchmarks.datasets": (BETA, "benchmark tooling"),
    "benchmarks.run": (BETA, "benchmark tooling"),
    "synthetic": (BETA, "test data generator"),
    "scenarios": (BETA, "test data generator"),
    # domain calculations, now in the separate sigint_domains package, checked only against our own simulator
    "sigint_domains.production": (EXPERIMENTAL, "simulator-only; 57% coverage"),
    "sigint_domains.deferment": (EXPERIMENTAL, "simulator-only; 59% coverage"),
    "sigint_domains.leaks": (EXPERIMENTAL, "simulator-only; 54% coverage"),
    "sigint_domains.energy": (EXPERIMENTAL, "simulator-only; 68% coverage"),
    "sigint_domains.emissions": (EXPERIMENTAL, "simulator-only; 70% coverage; not for regulatory reporting"),
    "sigint_domains.flow_assurance": (EXPERIMENTAL, "simulator-only; correlations unconfirmed on field data"),
    "sigint_domains.air": (EXPERIMENTAL, "simulator-only"),
    "sigint_domains.batch": (EXPERIMENTAL, "simulator-only"),
}


def tier(module: str) -> str:
    """Tier of ``module`` (``"leaks"``, ``"sigint.leaks"`` or a submodule such as ``"scenarios.wells"``)."""
    name = module.removeprefix("sigint.")
    if f"sigint_domains.{name.split('.')[0]}" in STABILITY:  # old sigint.<module> paths of moved modules
        name = f"sigint_domains.{name}"
    while name:
        if name in STABILITY:
            return STABILITY[name][0]
        name = name.rpartition(".")[0]
    return BETA


def stability_table() -> pd.DataFrame:
    order = {STABLE: 0, BETA: 1, EXPERIMENTAL: 2}
    rows = [{"module": m if m.startswith("sigint_domains.") else f"sigint.{m}", "tier": t, "why": why}
            for m, (t, why) in STABILITY.items()]
    df = pd.DataFrame(rows)
    return df.sort_values(["tier", "module"], key=lambda c: c.map(order) if c.name == "tier" else c) \
        .reset_index(drop=True)
