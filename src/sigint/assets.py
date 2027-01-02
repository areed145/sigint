"""Asset registry and automated onboarding: point Sigint at the data and let it work out what to run.

The registry records every monitored asset: its tags, the template it matched (if any), what discovery
found, the mapping QC result, and an inventory of the monitors scheduled on it and the analysis methods
its tags support. Monitor state stays in the usual store; the registry sits beside it under its own
namespace (a separate SQLite table, directory or Redis prefix), so ``Fleet`` and the service never mistake
an asset record for a monitor.

Onboarding, in order:

1. **Find assets.** From an AF-style hierarchy (``element, attribute, tag[, template]``) when there is one,
   otherwise from tag names (``ESP-01.intake_p`` -> asset ``ESP-01``, attribute ``intake_p``).
2. **Check the mapping** with :func:`~sigint.metadata_qc.qc_mapping`, across all assets at once so
   peers can be compared.
3. **Discover** each asset's process with :func:`~sigint.discovery.discover`: tag kinds, units, loops and
   the running condition.
4. **Choose monitors.** An asset template (compressor, ESP, ...) when the attributes fit one, otherwise the
   monitors discovery suggests.
5. **Fit and register.** Each monitor is fitted on the history and its state saved; the asset record goes
   in the registry. Assets with high-severity mapping issues or no working monitor wait for review.

Running :func:`onboard` again on newer data skips assets that are already registered, so a scheduled
re-scan picks up new assets without touching the rest. :func:`run_assets` feeds new data to every active
asset.
"""

from __future__ import annotations

import json
import math
import re
import time
import warnings
from dataclasses import asdict, dataclass, field
from functools import partial
from typing import Any

import pandas as pd

from . import conditions
from .state import Monitor, StateStore, kept_labels, make_store

#: Analysis methods beyond the scheduled monitors, offered per template when the roles they need are mapped.
METHODS: dict[str, list[dict[str, Any]]] = {
    "compressor": [
        {"method": "equipment.compressor_performance", "needs": ["suction_p", "discharge_p", "suction_t", "discharge_t"],
         "gives": "polytropic efficiency, head and power"},
        {"method": "equipment.remaining_life", "needs": ["discharge_t"], "gives": "time to a limit with a band"},
        {"method": "energy.specific_energy", "needs": ["flow"], "gives": "energy per unit of gas moved"},
    ],
    "reciprocating_compressor": [
        {"method": "equipment.compressor_performance", "needs": ["suction_p", "discharge_p", "suction_t", "discharge_t"],
         "gives": "stage efficiency and temperature ratio"},
        {"method": "equipment.remaining_life", "needs": ["valve_cap_t_discharge"], "gives": "valve wear trend"},
    ],
    "centrifugal_compressor": [
        {"method": "equipment.compressor_performance", "needs": ["suction_p", "discharge_p", "suction_t", "discharge_t"],
         "gives": "efficiency and head against the curve"},
        {"method": "energy.recycle_energy", "needs": ["recycle", "flow"], "gives": "energy lost to recycle"},
    ],
    "screw_compressor": [
        {"method": "equipment.remaining_life", "needs": ["separator_dp"], "gives": "separator element change-out date"},
    ],
    "air_compressor": [
        {"method": "energy.specific_energy", "needs": ["motor_amps", "flow"], "gives": "kW per scfm"},
    ],
    "esp": [
        {"method": "equipment.pump_performance", "needs": ["intake_p", "discharge_p", "rate"],
         "gives": "head per Hz and hydraulic efficiency"},
        {"method": "deferment.well_deferment", "needs": ["rate"], "gives": "lost volume by cause"},
    ],
    "centrifugal_pump": [
        {"method": "equipment.pump_performance", "needs": ["suction_p", "discharge_p", "flow"],
         "gives": "head and efficiency against the curve"},
        {"method": "equipment.remaining_life", "needs": ["bearing_t"], "gives": "bearing temperature to limit"},
    ],
    "heat_exchanger": [
        {"method": "equipment.heat_exchanger", "needs": ["hot_in", "hot_out", "cold_in"], "gives": "UA, fouling, effectiveness"},
    ],
    "well_daily": [
        {"method": "deferment.well_deferment", "needs": ["oil"], "gives": "lost volume by cause"},
        {"method": "flow_assurance.liquid_loading", "needs": ["gas", "tubing_p"], "gives": "Turner critical rate margin"},
        {"method": "flow_assurance.choke_coefficient", "needs": ["choke", "tubing_p"], "gives": "erosion or plugging"},
    ],
    "pipeline": [
        {"method": "leaks.network_balance", "needs": ["flow_in", "flow_out"], "gives": "mass balance with line pack"},
        {"method": "leaks.pressure_residuals", "needs": ["inlet_p", "outlet_p"], "gives": "hydraulic leak signature"},
    ],
    "separator": [
        {"method": "loops.assess_loop", "needs": ["level", "lcv_op"], "gives": "level loop performance"},
    ],
}

_SEPARATORS = (".", "/", ":", "|", "\\")
_STATUSES = ("active", "review", "paused")


@dataclass
class MonitorEntry:
    """One scheduled monitor on an asset."""

    name: str
    monitor_id: str
    source: str  # template | discovered | limits | forecast
    detector: str
    kind: str
    columns: list[str] | None
    status: str = "unfitted"  # fitted | error | unfitted
    threshold: float | None = None
    error: str | None = None


@dataclass
class Asset:
    """A registry record: what the asset is, how it is monitored and what else can be run on it."""

    id: str
    tags: dict[str, str]  # attribute -> historian tag
    template: str | None = None
    template_hint: str | None = None  # the AF template name, when there was one
    coverage: float | None = None  # share of the asset's attributes the template uses
    status: str = "active"
    reasons: list[str] = field(default_factory=list)  # why it is waiting for review
    monitors: list[MonitorEntry] = field(default_factory=list)
    methods: list[dict[str, Any]] = field(default_factory=list)
    discovery: dict[str, Any] = field(default_factory=dict)
    qc: dict[str, Any] = field(default_factory=dict)
    setpoints: dict[str, dict] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)
    source: dict[str, Any] = field(default_factory=dict)
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)
    last_run: dict[str, Any] | None = None
    tz: str | None = None  # time zone of the onboarding data's index (None: naive timestamps, taken as UTC)
    cursor: str | None = None  # newest timestamp read from a historian source (see sigint.runner)
    last_data: str | None = None  # when the source last returned data for this asset
    entity: str | None = None  # the Lattice id this asset is, when it came from Lattice
    name: str | None = None  # a display name (Lattice's), for alerts
    upstream: list[str] = field(default_factory=list)  # Lattice ids whose failure reaches this asset, nearest first
    within: list[dict[str, str]] = field(default_factory=list)  # what it is part of in Lattice, as sigint.modes.Things
    units: dict[str, str] = field(default_factory=dict)  # tag -> the unit its readings are in, where Lattice says
    seen: dict[str, str] = field(default_factory=dict)  # tag -> its newest reading's time (UTC)
    holding: dict[str, dict[str, Any]] = field(default_factory=dict)  # tag -> its last reading, for a limit that ``holds``
    conditions: dict[str, Any] | None = None  # what it alarms on, joined (:mod:`sigint.conditions`), each with its tag
    judged: dict[str, Any] = field(default_factory=dict)  # what is known of its conditions, as of the last run
    watched_since: float | None = None  # when it began reading the tags it has now
    dropped: bool = False  # paused because it left Lattice or the config
    retired: bool = False  # and the thing itself is gone from Lattice
    lost: list[str] = field(default_factory=list)  # the limits' roles whose sensor is gone from Lattice, while the asset stays
    held: bool = False  # a person paused it, so only a person resumes it: a sync doesn't, even if it left and came back

    @property
    def tag_map(self) -> dict[str, str]:
        """Template role -> tag (only the attributes the template knows)."""
        if not self.template:
            return {}
        from .templates import TEMPLATES

        roles = TEMPLATES[self.template]["roles"]
        return {a: t for a, t in self.tags.items() if a in roles}

    def watching(self) -> set[str]:
        """The names its events can carry: its monitors', and ``silent:<role>`` for each limit with a ``silent_after``.
        None once it was dropped. One that a person paused keeps them, since its problem may still be there."""
        if self.dropped:
            return set()
        silent = {f"silent:{r}" for r, lim in self.setpoints.items() if isinstance(lim, dict) and lim.get("silent_after")}
        return {m.name for m in self.monitors} | silent | ({conditions.NAME} if self.conditions else set())

    def was_retired(self, monitor: str) -> bool:
        """Whether what a monitor watched is gone from Lattice: the thing itself, or its sensor."""
        return self.retired or monitor.partition(":")[2] in self.lost

    @property
    def trial(self) -> bool:
        """It is an alarm on trial (:mod:`sigint.single_alarms`): its events are kept, and nobody is told."""
        return bool(self.source.get("trial"))

    def holds(self) -> dict[str, dict[str, Any]]:
        """The limits, by role, on tags that report only when they change (``holds: true``), such as a door's."""
        return {r: lim for r, lim in self.setpoints.items() if isinstance(lim, dict) and lim.get("holds") and r in self.tags}

    def carried(self) -> list[str]:
        """The tags whose last reading stands past the run that read it: of the limits that hold, and of its conditions."""
        joined = [str(c["tag"]) for c in conditions.leaves(self.conditions) if c.get("tag")] if self.conditions else []
        return list(dict.fromkeys([self.tags[r] for r in self.holds()] + joined))

    def last_heard(self, tag: str) -> pd.Timestamp | None:
        """When a carried tag's last reading was read, or None when it has none."""
        joined = (self.judged.get("last") or {}).get(tag) or [None]
        known = [x for x in ((self.holding.get(tag) or {}).get("at"), joined[0]) if x]
        return min(map(_utc_ts, known)) if known else None

    @property
    def quiet_is_normal(self) -> bool:
        """Every monitor is on a tag that reports only changes, so no data for days doesn't mean a dead source."""
        if self.conditions:
            return all(c.get("holds") for c in conditions.leaves(self.conditions))
        if had := self.source.get("own"):  # a person changed its alarms, and the limit that says a tag holds may be off
            held = {f"{x}:{r}" for r, lim in had["limits"].items() if lim.get("holds") for x in ("limits", "silent")}
            return self.watching() <= held
        return bool(self.monitors) and {m.name for m in self.monitors} <= {f"limits:{r}" for r in self.holds()}

    @property
    def partly_watched(self) -> bool:
        """In review because Lattice has no tag for some of its limits or conditions: the rest can still be judged. An active
        asset that a person sent to review has no reasons, and waits for them."""
        return bool(self.status == "review" and self.reasons and self.source.get("lattice")
                    and (any(m.status == "fitted" for m in self.monitors) or (self.conditions and self.tags)))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Asset:
        from dataclasses import fields

        known = {f.name for f in fields(cls)}
        d = {k: v for k, v in d.items() if k in known}  # records from a newer version keep loading
        d["monitors"] = [MonitorEntry(**m) for m in d.get("monitors", [])]
        return cls(**d)


class AssetRegistry:
    """Asset records, kept beside the monitor state at the same store URL.

    ``AssetRegistry.from_url("sqlite:///state.db")`` uses the table ``assets`` in that file.
    """

    def __init__(self, store: StateStore):
        self.store = store

    @classmethod
    def from_url(cls, url: str | None) -> AssetRegistry:
        return cls(make_store(url, namespace="assets"))

    def get(self, asset_id: str) -> Asset | None:
        raw = self.store.get(asset_id)
        return None if raw is None else Asset.from_dict(json.loads(raw))

    def __contains__(self, asset_id: str) -> bool:
        return self.store.get(asset_id) is not None

    def put(self, asset: Asset) -> None:
        asset.updated = time.time()
        self.store.put(asset.id, json.dumps(asset.to_dict(), default=_json_default).encode())

    def delete(self, asset_id: str, monitor_store: StateStore | None = None) -> None:
        """Remove the record and, with ``monitor_store``, the state of its monitors."""
        a = self.get(asset_id)
        if a is not None and monitor_store is not None:
            for m in a.monitors:
                monitor_store.delete(m.monitor_id)
        self.store.delete(asset_id)

    def ids(self) -> list[str]:
        return sorted(self.store.keys())

    def all(self) -> list[Asset]:
        return [Asset.from_dict(json.loads(raw)) for _, raw in sorted(self.store.items().items())]

    def set_status(self, asset_id: str, status: str, dropped: bool = False, retired: bool = False) -> Asset:
        """Set an asset's status. ``dropped`` says that it is paused because it left Lattice or the config, and not by a
        person, whose own pause is kept beside it (``held``), and ``retired`` that Lattice no longer has the thing."""
        if status not in _STATUSES:
            raise ValueError(f"status must be one of {_STATUSES}")
        a = self.get(asset_id)
        if a is None:
            raise KeyError(asset_id)
        a.status, a.dropped, a.retired = status, dropped, dropped and retired
        if not dropped:
            a.held = status == "paused"
        if status == "active":
            a.reasons = []
        self.put(a)
        return a

    def table(self) -> pd.DataFrame:
        rows = []
        for a in self.all():
            fitted = sum(m.status == "fitted" for m in a.monitors)
            rows.append({"asset": a.id, "status": a.status, "template": a.template or "generic",
                         "tags": len(a.tags), "monitors": len(a.monitors), "fitted": fitted,
                         "errors": sum(m.status == "error" for m in a.monitors), "methods": len(a.methods),
                         "qc_issues": a.qc.get("n_issues", 0),
                         "last_run": (a.last_run or {}).get("at"), "open_events": (a.last_run or {}).get("events", 0)})
        return pd.DataFrame(rows, columns=["asset", "status", "template", "tags", "monitors", "fitted", "errors",
                                           "methods", "qc_issues", "last_run", "open_events"])


# ---------------------------------------------------------------------------- finding assets
def _norm(s: str) -> str:
    return re.sub(r"[^0-9a-z]+", "_", str(s).strip().lower()).strip("_")


def split_assets(columns: list[str], hierarchy: pd.DataFrame | None = None, sep: str | None = None,
                 min_tags: int = 2, default_id: str = "asset") -> dict[str, dict[str, Any]]:
    """Group tags into assets: ``{asset_id: {"tags": {attribute: tag}, "template_hint": str | None}}``.

    With ``hierarchy`` (``element, attribute, tag[, template]``) the elements are the assets. Otherwise
    tags are split on ``sep`` (default: the separator that most tags share, from ``. / : | \\``) into
    asset and attribute. Groups with fewer than ``min_tags`` tags go into one ``shared`` asset, and with
    no separator at all every tag belongs to ``default_id``.
    """
    cols = [str(c) for c in columns]
    if hierarchy is not None:
        h = hierarchy[hierarchy["tag"].astype(str).isin(cols)]
        out: dict[str, dict[str, Any]] = {}
        for el, g in h.groupby("element", sort=True):
            hint = g["template"].dropna().astype(str).iloc[0] if "template" in g and g["template"].notna().any() else None
            out[str(el)] = {"tags": {_norm(a): str(t) for a, t in zip(g["attribute"], g["tag"], strict=True)},
                            "template_hint": hint or None}
        return out
    if sep is None:
        counts = {s: sum(s in c for c in cols) for s in _SEPARATORS}
        best = max(counts, key=counts.get)
        sep = best if counts[best] >= max(2, len(cols) // 2) else ""
    if not sep:
        return {default_id: {"tags": {_norm(c): c for c in cols}, "template_hint": None}}
    groups: dict[str, dict[str, str]] = {}
    for c in cols:
        head, _, tail = c.partition(sep) if sep in c else ("", "", c)
        groups.setdefault(head or "shared", {})[_norm(tail)] = c
    out, shared = {}, {}
    for el, tags in groups.items():
        if len(tags) < min_tags or el == "shared":
            shared.update({f"{_norm(el)}_{a}" if el != "shared" else a: t for a, t in tags.items()})
        else:
            out[el] = {"tags": tags, "template_hint": None}
    if shared:
        out["shared" if out else default_id] = {"tags": shared, "template_hint": None}
    return dict(sorted(out.items()))


def match_template(attributes: list[str], hint: str | None = None, min_roles: int = 3,
                   min_coverage: float = 0.5) -> tuple[str | None, float]:
    """The asset template whose required roles are all present, best coverage first.

    Returns ``(template, coverage)`` where coverage is the share of ``attributes`` the template uses, or
    ``(None, 0.0)`` when none fits. A template must use at least ``min_roles`` attributes and
    ``min_coverage`` of them, so a facility oil total is not taken for a well. An AF template name in
    ``hint`` that names a Sigint template wins when it fits.
    """
    from .templates import TEMPLATES

    attrs = {_norm(a) for a in attributes}
    scored = []
    for name, t in TEMPLATES.items():
        if not set(t["required"]) <= attrs:
            continue
        used = attrs & set(t["roles"])
        if len(used) < min_roles or len(used) / max(len(attrs), 1) < min_coverage:
            continue
        named = bool(hint) and _norm(hint) == name
        scored.append((named, len(used) / max(len(attrs), 1), len(used), name))
    if not scored:
        return None, 0.0
    best = max(scored)
    return best[3], round(float(best[1]), 3)


def fitting_templates(attributes: list[str]) -> list[str]:
    """Every template whose required roles are all among ``attributes`` (best coverage first), for overriding
    the one :func:`match_template` picks."""
    from .templates import TEMPLATES

    attrs = {_norm(a) for a in attributes}
    ok = [(len(attrs & set(t["roles"])), n) for n, t in TEMPLATES.items() if set(t["required"]) <= attrs]
    return [n for _, n in sorted(ok, reverse=True)]


def methods_for(template: str | None, attributes: list[str], discovery: dict[str, Any] | None = None) -> list[dict]:
    """Analysis methods the asset's tags support, beyond the scheduled monitors."""
    attrs = set(attributes)
    out = [{**m, "ready": set(m["needs"]) <= attrs, "missing": sorted(set(m["needs"]) - attrs)}
           for m in METHODS.get(template or "", [])]
    loops = (discovery or {}).get("loops") or {}
    if loops:
        out.append({"method": "loops.assess_loops", "needs": [], "ready": True, "missing": [],
                    "gives": f"control-loop performance for {len(loops)} loop(s) found by discovery"})
    if (discovery or {}).get("running_rule"):
        out.append({"method": "production.infer_on_status", "needs": [], "ready": True, "missing": [],
                    "gives": "run time and stops, from the discovered running condition"})
    return out


# ---------------------------------------------------------------------------- onboarding
def _detector_kinds() -> dict[str, str]:
    from .registry import describe_detectors

    return {d["name"]: d["kind"] for d in describe_detectors()}


def _discover(df: pd.DataFrame) -> tuple[dict[str, Any], dict[str, dict]]:
    """Discovery summary for the registry, plus the suggested monitor configs."""
    from .discovery import discover

    num = df.select_dtypes("number")
    if num.shape[1] == 0 or len(num.dropna(how="all")) < 50:
        return {"error": "not enough numeric data to discover"}, {}
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            pm = discover(num)
    except Exception as e:  # discovery is advisory: keep onboarding
        return {"error": f"{type(e).__name__}: {e}"[:300]}, {}
    sug = pm.suggest_monitors()
    kinds = pm.tags["kind"].value_counts().to_dict()
    key = list(pm.key_variables(5).index)
    summary = {"freq": pm.freq, "kinds": {str(k): int(v) for k, v in kinds.items()},
               "units": {u: len(g) for u, g in pm.units.items()}, "loops": dict(pm.loops),
               "running_rule": (pm.running or {}).get("rule"),
               "down_fraction": float((pm.running or {}).get("down_fraction") or 0.0),
               "key_variables": key, "notes": list(pm.notes)}
    return summary, sug.get("monitors", {})


def _entries_for(asset: Asset, configs: dict[str, dict], source_of, kinds: dict[str, str]) -> list[MonitorEntry]:
    out = []
    for name, cfg in configs.items():
        det = cfg["detector"]["name"] if isinstance(cfg.get("detector"), dict) else str(cfg.get("detector"))
        out.append(MonitorEntry(name=name, monitor_id=f"{asset.id}:{name}", source=source_of(name), detector=det,
                                kind=kinds.get(det, "?"), columns=cfg.get("columns")))
    return out


def _template_source(name: str) -> str:
    return name.split(":", 1)[0] if name.startswith(("forecast:", "limits:")) else "template"


def onboard_asset(asset_id: str, data: pd.DataFrame, tags: dict[str, str], monitor_store: StateStore,
                  template_hint: str | None = None, template: str | None = None,
                  setpoints: dict[str, dict] | None = None, params: dict | None = None, fit: bool = True,
                  qc: dict[str, Any] | None = None, source: dict[str, Any] | None = None) -> Asset:
    """Build, fit and describe the monitors for one asset. Does not write to the registry.

    ``template`` forces a template; ``""`` forces none (discovered monitors); ``None`` matches one."""
    from .pipeline import Pipeline
    from .templates import TEMPLATES, AssetMonitor

    tags = {a: t for a, t in tags.items() if t in data.columns}
    guessed = False
    if template == "":  # no template: the monitors discovery suggests
        template, coverage = None, None
    elif template is None:
        template, coverage = match_template(list(tags), template_hint)
        guessed = template is not None and not (template_hint and _norm(template_hint) == template)
    else:
        if template not in TEMPLATES:
            raise ValueError(f"unknown template {template!r}; known: {sorted(TEMPLATES)}")
        coverage = round(len(set(tags) & set(TEMPLATES[template]["roles"])) / max(len(tags), 1), 3)
    tz = str(data.index.tz) if isinstance(data.index, pd.DatetimeIndex) and data.index.tz is not None else None
    asset = Asset(id=asset_id, tags=tags, template=template, template_hint=template_hint, coverage=coverage, tz=tz,
                  setpoints=setpoints or {}, params=params or {}, qc=qc or {}, source=source or {})
    raw = data[list(tags.values())]
    asset.discovery, suggested = _discover(raw)
    kinds = _detector_kinds()
    configs: dict[str, dict] = {}
    am = None
    if guessed and coverage < 0.8:
        asset.reasons.append(f"template {template!r} guessed from tag names ({coverage:.0%} of tags fit it)")
    if template:
        try:
            am = AssetMonitor(asset_id, template, asset.tag_map, setpoints=asset.setpoints, params=asset.params,
                              store=monitor_store)
            configs = am.pipelines()
            asset.monitors = _entries_for(asset, configs, _template_source, kinds)
        except ValueError as e:
            asset.reasons.append(f"template {template!r} could not be used: {e}")
            asset.template, am = None, None
    unmapped = [t for a, t in tags.items() if a not in asset.tag_map]
    if am is None:
        gen = {f"auto:{k}": v for k, v in suggested.items()}
        if not any(k != "auto:stuck_sensors" for k in gen):
            # discovery found no relationships to model: robust z on every tag, so values are still watched
            num = list(raw.select_dtypes("number").columns) or list(tags.values())
            gen["auto:robust_z"] = {"columns": num, "detector": {"name": "robust_z", "params": {}},
                                    **({"operating": asset.discovery["running_rule"]}
                                       if asset.discovery.get("running_rule") else {})}
        asset.monitors = _entries_for(asset, gen, lambda _n: "discovered", kinds)
        configs = gen
    elif unmapped:  # tags the template does not use still get a stuck-sensor check
        extra = {"auto:unmapped_stuck": {"columns": unmapped, "detector": {"name": "flatline",
                                                                          "params": {"min_duration": "2h", "learn": True}}}}
        asset.monitors += _entries_for(asset, extra, lambda _n: "discovered", kinds)
        configs = {**configs, **extra}
    asset.methods = methods_for(asset.template, list(asset.tag_map) or list(tags), asset.discovery)
    if fit:
        frame = am.frame(raw) if am is not None else raw
        for m in asset.monitors:
            cfg = configs[m.name]
            X = raw if (am is None or m.name.startswith("auto:")) else frame
            try:
                mon = Monitor(m.monitor_id, Pipeline.from_config(cfg), store=monitor_store, reset=True)
                mon.state["labels"] = kept_labels(monitor_store, m.monitor_id)
                mon.fit(X)
                m.status, m.threshold = "fitted", _float(mon.pipeline.current_threshold)
            except Exception as e:  # one monitor that cannot fit must not stop the asset
                m.status, m.error = "error", f"{type(e).__name__}: {e}"[:300]
    high = int((qc or {}).get("by_severity", {}).get("high", 0))
    if high:
        asset.reasons.append(f"{high} high-severity mapping issue(s)")
    if fit and not any(m.status == "fitted" for m in asset.monitors):
        asset.reasons.append("no monitor could be fitted")
    if asset.reasons:
        asset.status = "review"
    return asset


def _qc_by_asset(data: pd.DataFrame, assets: dict[str, dict[str, Any]], hierarchy: pd.DataFrame | None) -> dict:
    from .metadata_qc import qc_mapping
    from .templates import TEMPLATES

    if hierarchy is not None:
        m = hierarchy[hierarchy["tag"].astype(str).isin(data.columns)].copy()
        m["attribute"] = m["attribute"].map(_norm)
    else:
        m = pd.DataFrame([{"element": el, "attribute": a, "tag": t, "template": ""}
                          for el, spec in assets.items() for a, t in spec["tags"].items()])
    if m.empty:
        return {}
    if "template" not in m:
        m["template"] = ""
    m["template"] = m["template"].fillna("").astype(str)
    required = {k: v["required"] for k, v in TEMPLATES.items()}
    try:
        res = qc_mapping(data, m, required=required)
    except Exception as e:  # QC is advisory
        return {el: {"error": f"{type(e).__name__}: {e}"[:300]} for el in assets}
    iss, out = res["issues"], {}
    q = res["elements"].set_index("element")["quality"] if len(res["elements"]) else pd.Series(dtype=float)
    for el in assets:
        g = iss[iss["element"] == el]
        out[el] = {"n_issues": int(len(g)), "by_severity": {str(k): int(v) for k, v in g["severity"].value_counts().items()},
                   "quality": _float(q.get(el)),
                   "issues": g.drop(columns="element").head(20).astype(object).where(g.notna(), None).to_dict("records")}
    return out


def onboard(data: pd.DataFrame, registry: AssetRegistry, monitor_store: StateStore,
            hierarchy: pd.DataFrame | None = None, sep: str | None = None, asset_id: str | None = None,
            template: str | None = None, train_until: Any = None, refit: bool = False, fit: bool = True,
            dry_run: bool = False, source: dict[str, Any] | None = None, setpoints: dict | None = None,
            min_tags: int = 2, only: list[str] | None = None, templates: dict[str, str] | None = None,
            progress: Any = None) -> list[dict[str, Any]]:
    """Find the assets in ``data``, check, discover, choose and fit their monitors, and register them.

    ``asset_id`` treats the whole frame as one asset. ``train_until`` limits fitting to history up to that
    time (default: everything given). Registered assets are skipped unless ``refit``, so running this on
    every new extract is how new assets get picked up. ``dry_run`` plans without fitting or saving.
    ``only`` onboards just these assets; ``templates`` overrides the template per asset (``""`` = none, use the
    monitors discovery suggests). ``progress(asset, done, total)`` is called before each asset.
    Returns one row per asset found: ``{asset, action, status, template, monitors, ...}``.
    """
    if asset_id:
        found = {asset_id: {"tags": {_norm(c): str(c) for c in data.columns}, "template_hint": template}}
    else:
        found = split_assets(list(data.columns), hierarchy, sep, min_tags=min_tags)
    if only is not None:
        found = {k: v for k, v in found.items() if k in set(only)}
    hist = data.loc[:train_until] if train_until is not None else data
    todo = {k: v for k, v in found.items() if refit or k not in registry}
    templates = templates or {}
    qc = _qc_by_asset(hist, todo, hierarchy) if todo else {}
    rows = []
    for i, (el, spec) in enumerate(found.items()):
        if progress is not None:
            progress(el, i, len(found))
        if el not in todo:
            a = registry.get(el)
            rows.append({"asset": el, "action": "skipped (registered)", "status": a.status, "template": a.template,
                         "tags": len(a.tags), "monitors": len(a.monitors), "reasons": a.reasons})
            continue
        a = onboard_asset(el, hist, spec["tags"], monitor_store, template_hint=spec.get("template_hint"),
                          template=template if asset_id else templates.get(el), setpoints=(setpoints or {}).get(el),
                          fit=fit and not dry_run, qc=qc.get(el), source=source)
        prev = registry.get(el)
        if not dry_run:
            if prev is not None:
                a.created = prev.created
            registry.put(a)
        action = "planned" if dry_run else ("refitted" if prev is not None else "added")
        rows.append({"asset": el, "action": action,
                     "status": a.status, "template": a.template, "tags": len(a.tags), "monitors": len(a.monitors),
                     "fitted": sum(m.status == "fitted" for m in a.monitors), "reasons": a.reasons})
    return rows


def plan_onboarding(data: pd.DataFrame, registry: AssetRegistry, monitor_store: StateStore,
                    hierarchy: pd.DataFrame | None = None, sep: str | None = None, min_tags: int = 2,
                    templates: dict[str, str] | None = None, progress: Any = None) -> list[tuple[Asset, bool]]:
    """What :func:`onboard` would do, asset by asset, without fitting or saving: ``[(asset, registered), ...]``.
    Each asset carries its mapping QC, discovery summary, chosen template and planned monitors, for review."""
    found = split_assets(list(data.columns), hierarchy, sep, min_tags=min_tags)
    qc = _qc_by_asset(data, found, hierarchy) if found else {}
    out = []
    for i, (el, spec) in enumerate(found.items()):
        if progress is not None:
            progress(el, i, len(found))
        a = onboard_asset(el, data, spec["tags"], monitor_store, template_hint=spec.get("template_hint"),
                          template=(templates or {}).get(el), fit=False, qc=qc.get(el))
        out.append((a, el in registry))
    return out


# ---------------------------------------------------------------------------- running
def run_assets(data: pd.DataFrame, registry: AssetRegistry, monitor_store: StateStore,
               ids: list[str] | None = None, include_review: bool = False, events: Any = None) -> list[dict[str, Any]]:
    """Feed new data to every active asset (``include_review`` adds those awaiting review).

    Each monitor only scores rows newer than what it has already seen, so the same extract can be
    passed twice safely. Returns one row per asset with events, open alerts and failures. With ``events`` (an
    :class:`~sigint.events.EventLog`) every event is also kept, for the console's Alerts tab.
    """
    rows = []
    for a in (a for level in upstream_first(registry.all()) for a in level):
        if ids is not None and a.id not in ids:
            continue
        if not runnable(a, include_review):
            rows.append(_row(a, note="skipped"))
            continue
        rows.append(run_asset(a, data, monitor_store, registry, events=events))
    return rows


def upstream_first(assets: list[Asset]) -> list[list[Asset]]:
    """The assets in groups, causes before consequences: an asset comes after every asset upstream of it, so when both
    alert in one run the upstream alert is there to be named. Assets in one group don't depend on each other (unless
    they are in a loop) and can run at the same time."""
    watched = {a.entity for a in assets if a.entity}
    groups: dict[int, list[Asset]] = {}
    for a in assets:  # ``upstream`` is everything upstream, not only the next one, so counting it orders a chain
        groups.setdefault(len((watched & set(a.upstream)) - {a.entity}), []).append(a)
    return [groups[n] for n in sorted(groups)]


def runnable(asset: Asset, include_review: bool = False) -> bool:
    return asset.status == "active" or asset.partly_watched or (asset.status == "review" and include_review)


def _row(a: Asset, ran: int = 0, events: int = 0, alerts: int = 0, errors: int = 0, note: str = "") -> dict:
    return {"asset": a.id, "status": a.status, "ran": ran, "events": events, "alerts": alerts, "errors": errors,
            "note": note}


def align_tz(data: pd.DataFrame, tz: str | None) -> pd.DataFrame:
    """Put ``data``'s index in the time zone the asset was onboarded with (``None`` = naive UTC)."""
    idx = data.index
    if not isinstance(idx, pd.DatetimeIndex):
        return data
    if tz is None and idx.tz is not None:
        return data.set_axis(idx.tz_convert("UTC").tz_localize(None))
    if tz is not None and idx.tz is None:
        return data.set_axis(idx.tz_localize("UTC").tz_convert(tz))
    if tz is not None and str(idx.tz) != tz:
        return data.set_axis(idx.tz_convert(tz))
    return data


def run_asset(a: Asset, data: pd.DataFrame, monitor_store: StateStore,
              registry: AssetRegistry | None = None, events: Any = None, over_before: Any = None,
              judge_held: bool = True, more: bool = False) -> dict[str, Any]:
    """Feed ``data`` to one asset's fitted monitors, record the run on the asset and return a summary row.

    With ``events`` (an :class:`~sigint.events.EventLog`) each monitor's events are added to the log. One that
    was over before ``over_before`` is kept but not sent; ``more`` says that newer data follows.
    ``judge_held=False`` leaves the limits that ``hold`` to the
    caller, who has more to read before :func:`check_held` can tell what lasted."""
    from .templates import AssetMonitor

    present = [t for t in a.tags.values() if t in data.columns]
    if not present or data.empty:
        return _row(a, note="no tags in this data" if not present else "no new data")
    raw = align_tz(data[present], a.tz)
    for t in present:
        at = data[t].last_valid_index()
        if at is not None:
            a.seen[t] = str(max(_utc_ts(at), _utc_ts(a.seen[t])) if t in a.seen else _utc_ts(at))
    ran = n_events = alerts = errors = 0
    per: dict[str, Any] = {}
    names = {m.name for m in a.monitors}
    pairs = {x: y for n in names if n.startswith("limits:") and (f := f"forecast:{n[7:]}") in names for x, y in ((n, f), (f, n))}
    frame = None
    if a.template and any(m.source != "discovered" for m in a.monitors):
        am = AssetMonitor(a.id, a.template, a.tag_map, setpoints=a.setpoints, params=a.params, store=monitor_store)
        frame = am.frame(raw)
    held = {f"limits:{r}": r for r in a.holds()}
    if held and judge_held:
        found, failed = check_held(a, _utc_ts(data.index.max()), events, data, over_before)
        ran, n_events, errors = ran + len(found), n_events + sum(found.values()), errors + len(failed)
        per |= held_report(found, failed)
    if a.conditions and judge_held:
        n, why = check_conditions(a, _utc_ts(data.index.max()), events, data, over_before)
        ran, n_events, errors = ran + 1, n_events + n, errors + bool(why)
        per |= conditions_report(n, why)
    for m in a.monitors:
        if m.status != "fitted" or m.name in held:
            continue
        try:
            mon = Monitor(m.monitor_id, store=monitor_store)
            if events is not None and mon.owed:  # what an earlier run found and couldn't save comes first
                mon.settle_owed(events.commit, events.send)
                mon = Monitor(m.monitor_id, store=monitor_store)  # a label may have come back while it was sent
        except Exception as e:
            errors += 1
            per[m.name] = {"error": f"{type(e).__name__}: {e}"[:300]}
            continue
        X = raw if (frame is None or m.source == "discovered") else frame
        if m.columns and set(m.columns) <= set(X.columns):
            # a historian returns tags polled at their own times, joined with gaps: rows where none of this monitor's
            # tags has a value say nothing to it, and would split one excursion into a run of one-point events
            X = X[X[m.columns].notna().any(axis=1)]
            if X.empty:
                continue
        try:
            res = mon.process(X, owe=partial(_owe, a, m, mon, X, events, present, raw, pairs.get(m.name), over_before, more)
                              if events is not None else None)
            if events is not None:
                mon.settle_owed(events.commit, events.send)
            ev = res.details.get("events")
            n_ev = 0 if ev is None else len(ev)
            n_al = len(res.details.get("alerts", []))
            per[m.name] = {"points": int(len(res.scores)), "events": n_ev,
                           "late": int(res.details.get("late_points", 0) or 0)}
            if res.details.get("provisional"):
                per[m.name]["provisional"] = True
            if res.details.get("shadow"):
                per[m.name]["shadow"] = res.details["shadow"]
            if res.details.get("waiting_on"):
                per[m.name]["waiting_on"] = list(res.details["waiting_on"])
            ran, n_events, alerts = ran + 1, n_events + n_ev, alerts + n_al
        except Exception as e:  # one failing monitor must not stop the asset
            errors += 1
            per[m.name] = {"error": f"{type(e).__name__}: {e}"[:300]}
    a.last_run = {"at": pd.Timestamp.now(tz="UTC").isoformat(timespec="seconds"), "through": str(raw.index.max()),
                  "monitors": per, "events": n_events, "alerts": alerts, "errors": errors}
    if registry is not None:
        registry.put(a)
    return _row(a, ran, n_events, alerts, errors)


def _owe(a: Asset, m: MonitorEntry, mon: Monitor, X: pd.DataFrame, events: Any, present: list[str], raw: pd.DataFrame,
         paired: str | None, over_before: Any, more: bool, res: Any) -> str | None:
    """What a monitor's result changes in the event log, saved with the monitor until the log has it."""
    if not len(res.scores):
        return None
    cols, through = m.columns or list(a.tags.values()), res.scores.index.max()
    return events.record(a.id, m, res.details.get("events"), res.threshold, tags=[c for c in cols if c in raw.columns] or present,
                         through=through, notify=not (a.trial or res.details.get("provisional")), entity=a.entity,
                         asset_name=a.name, upstream=a.upstream, paired=paired,
                         time_to_threshold=getattr(mon.pipeline.detector, "time_to_threshold", None),
                         over_before=over_before, more=more, reading=_past_limit(a, m, X, through), plan=True)


def settle_owed(a: Asset, monitor_store: StateStore, events: Any) -> dict[str, str]:
    """Record and send what an asset's monitors found in a run that couldn't save it, for a run that read nothing new.
    Returns what went wrong, per monitor."""
    failed: dict[str, str] = {}
    held = {f"limits:{r}" for r in a.holds()}
    for m in a.monitors:
        if m.status == "fitted" and m.name not in held:
            try:
                if monitor_store.get(m.monitor_id) is not None:
                    Monitor(m.monitor_id, store=monitor_store).settle_owed(events.commit, events.send)
            except Exception as e:
                failed[m.name] = f"{type(e).__name__}: {e}"[:300]
    return failed


def _past_limit(a: Asset, m: MonitorEntry, X: pd.DataFrame, through: Any) -> dict[str, Any] | None:
    """The newest reading a limit scored, when it is past the limit: what is wrong now, in the tag's own numbers. A
    score doesn't say that to a person. ``since`` is the first of the readings past it in a row, and ``whole`` that all
    of this run's are, so it may have begun before. None for any other monitor, whose score isn't about one reading."""
    if m.source != "limits" or not m.columns or m.columns[0] not in X.columns:
        return None
    tag, lim = m.columns[0], a.setpoints.get(m.name.split(":", 1)[-1]) or {}
    got = pd.to_numeric(X[tag], errors="coerce").dropna()
    got = got[got.index <= through].sort_index(kind="stable")
    if got.empty:
        return None
    value, low, high = float(got.iloc[-1]), _float(lim.get("low")), _float(lim.get("high"))
    side, limit = ("below", low) if low is not None and value < low else ("above", high)
    if limit is None or (side == "above" and value <= limit):
        return None
    past = [bool(v < limit if side == "below" else v > limit) for v in got]
    first = len(past) - past[::-1].index(False) if False in past else 0
    unit = a.units.get(tag)
    return {"value": value, "at": _utc_ts(got.index[-1]).isoformat(), "side": side, "limit": limit,
            "since": _utc_ts(got.index[first]).isoformat(), "whole": all(past), **({"unit": unit} if unit else {})}


def check_silence(a: Asset, now: Any, events: Any) -> list[str]:
    """Open a ``silent:<role>`` event for each limit whose tag has had no reading for its ``silent_after``, and close it
    when readings return. A limit only judges the readings it gets, so without this a dead sensor looks like a quiet
    one (relay#154). A tag that never had a reading counts from when the asset began to watch it, and so does a limit
    with no tag at all. Returns the roles that are silent."""
    now, out = _utc_ts(now), []
    for role, lim in a.setpoints.items():
        after = lim.get("silent_after") if isinstance(lim, dict) else None
        if not after:
            continue
        tag = a.tags.get(role)
        last = a.seen.get(tag) if tag else None
        since = _utc_ts(last) if last else pd.Timestamp(a.watched_since or a.created, unit="s", tz="UTC")
        # it starts when the wait ran out, not at the last reading: that is when it became silent
        start, ev = since + pd.Timedelta(after), None
        if now >= start:
            out.append(role)
            ev = pd.DataFrame({"start": [start], "end": [now], "peak_score": [1.0], "peak_time": [start], "n_points": [0]})
        events.record(a.id, f"silent:{role}", ev, None, tags=[tag] if tag else [], through=now, entity=a.entity,
                      asset_name=a.name, upstream=a.upstream, notify=not a.trial)
    return out


def check_held(a: Asset, now: Any, events: Any, data: pd.DataFrame | None = None,
               over_before: Any = None) -> tuple[dict[str, int], dict[str, str]]:
    """Judge each limit that ``holds``: its tag reports only when it changes, so its last reading is taken to last until
    the next one. A door that opened and has said nothing since is still open, and alerts once that has lasted for the
    limit's ``on_delay``. A monitor can't see that, because it judges only the readings it gets.

    ``data`` is what was just read; without it the last readings are carried on to ``now``. What was read last is kept
    on the asset, so a restart forgets nothing and a reading that comes late still counts if it is the newest. Returns
    the events per role, and what went wrong per role: one that fails keeps what it knew, and stops no other."""
    out: dict[str, int] = {}
    failed: dict[str, str] = {}
    entries = {m.name: m for m in a.monitors if m.status == "fitted"}
    for role, lim in a.holds().items():
        m = entries.get(f"limits:{role}")
        if m is None:
            continue
        try:
            n = _check_held(a, role, lim, m, now, events, data, over_before)
        except Exception as e:
            failed[role] = f"{type(e).__name__}: {e}"[:300]
        else:
            if n is not None:
                out[role] = n
    return out, failed


def check_conditions(a: Asset, now: Any, events: Any, data: pd.DataFrame | None = None, over_before: Any = None
                     ) -> tuple[int, str | None]:  # fmt: skip
    """Judge the asset's joined conditions (:mod:`sigint.conditions`) up to ``now``, with what was just read. Returns how many
    events it had, and what went wrong: then it keeps what it knew, and judges the same time again at the next run."""
    if not a.conditions:
        return 0, None
    try:
        runs, state = conditions.judge(a.conditions, a.judged, data, _utc_ts(now))
        for c in (x for seen in [state["conditions"], *(r["conditions"] or [] for r in runs)] for x in seen):
            c |= {"unit": a.units[c["tag"]]} if c.get("tag") in a.units else {}
        if events is not None:
            through = _utc_ts(state["through"])
            if state["since"] is None:  # what ended just now is over, not still going at ``through``
                through += pd.Timedelta("1us")
            tags = list(dict.fromkeys(str(c["tag"]) for c in state["conditions"] if c.get("tag")))
            events.record(a.id, conditions.NAME, pd.DataFrame(runs) if runs else None, None, tags=tags, through=through,
                          entity=a.entity, asset_name=a.name, upstream=a.upstream, over_before=over_before,
                          heard=max((_utc_ts(at) for at, _ in state["last"].values()), default=None), notify=not a.trial)
    except Exception as e:
        return 0, f"{type(e).__name__}: {e}"[:300]
    a.judged = state  # last, so what couldn't be recorded is judged again
    return len(runs), None


def conditions_report(n: int, why: str | None) -> dict[str, Any]:
    """What :func:`check_conditions` returned, as an asset's ``last_run`` keeps it."""
    return {conditions.NAME: {"error": why} if why else {"events": n}}


def held_report(found: dict[str, int], failed: dict[str, str]) -> dict[str, Any]:
    """What :func:`check_held` returned, as an asset's ``last_run`` keeps it per monitor."""
    return {f"limits:{r}": {"events": n} for r, n in found.items()} | {f"limits:{r}": {"error": e} for r, e in failed.items()}


def _check_held(a: Asset, role: str, lim: dict[str, Any], m: Any, now: Any, events: Any, data: pd.DataFrame | None,
                over_before: Any) -> int | None:
    from .detectors.univariate import RangeCheck

    tag = a.tags[role]
    check = RangeCheck(low=lim.get("low"), high=lim.get("high"))
    delay = pd.Timedelta(lim.get("on_delay") or 0)
    st = dict(a.holding.get(tag) or {})
    at = _utc_ts(st["at"]) if st else None
    readings = [(at, float(st["value"]))] if at is not None else []
    if data is not None and tag in data.columns:
        new = data[tag].dropna()
        new = new[new.abs() != math.inf]
        readings += [(t, float(v)) for t, v in zip(map(_utc_ts, new.index), new, strict=True) if at is None or t > at]
    if not readings:
        return None
    scores = check._score_series(pd.Series([v for _, v in readings]))
    through = max(_utc_ts(now), readings[-1][0], *([_utc_ts(st["through"])] if st else []))
    since = _utc_ts(st["since"]) if st.get("since") else None  # when it went outside, if it still was
    if not st and events is not None:  # it was a monitor's until now: an alert that is open goes on from where it began
        since = min((_utc_ts(e.start) for e in events.query(asset=a.id, monitor=m.name, open_only=True)), default=None)
    runs: list[dict[str, Any]] = []
    for i, (t, _) in enumerate(readings):
        if scores[i] <= 0:
            since = None
            continue
        until = readings[i + 1][0] if i + 1 < len(readings) else through
        if since is None or not runs:
            since = since or t
            runs.append({"start": since, "end": until, "peak_score": float(scores[i]), "peak_time": t, "n_points": 0})
        runs[-1]["end"] = until
        runs[-1]["n_points"] += int(t != at)
        if scores[i] > runs[-1]["peak_score"]:
            runs[-1] |= {"peak_score": float(scores[i]), "peak_time": t}
    holding = {"value": readings[-1][1], "at": str(readings[-1][0]), "through": str(through),
               "since": str(since) if since is not None else None}
    runs = [r for r in runs if r["end"] - r["start"] >= delay]
    if events is not None:
        if since is None:  # a run that ended with the last reading is over, not still going at ``through``
            through += pd.Timedelta("1us")
        said = None
        if tag in a.units:  # a door's 1 says nothing to a person
            said = _past_limit(a, m, pd.DataFrame({tag: [v for _, v in readings]}, index=[t for t, _ in readings]), through)
        events.record(a.id, m, pd.DataFrame(runs) if runs else None, 0.5, tags=[tag], through=through,
                      entity=a.entity, asset_name=a.name, upstream=a.upstream, over_before=over_before,
                      heard=readings[-1][0], notify=not a.trial, reading=said)
    a.holding[tag] = holding  # last, so what couldn't be recorded is judged again
    return len(runs)


# ---------------------------------------------------------------------------- helpers
def _utc_ts(v: Any) -> pd.Timestamp:
    t = pd.Timestamp(v)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _float(x: Any) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if v != v else v


def _json_default(o: Any) -> Any:
    if isinstance(o, (pd.Timestamp, pd.Timedelta)):
        return str(o)
    if hasattr(o, "item"):
        return o.item()
    if isinstance(o, (set, tuple)):
        return list(o)
    return str(o)
