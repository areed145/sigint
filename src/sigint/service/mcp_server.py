"""MCP server so AI agents can use the library as tools.

Run over stdio (for Claude Desktop / Claude Code / any MCP client)::

    sigint mcp                      # or: python -m sigint.service.mcp_server
    sigint mcp --transport streamable-http --port 8001

Claude Code: ``claude mcp add sigint -- sigint mcp``

Tools mirror the REST API: list_detectors, profile_data, detect_anomalies,
forecast_setpoint, assess_control_loop, alarm_system_kpis, list_asset_templates,
create_monitor, process_monitor, monitor_info, monitor_drift, label_event,
add_maintenance_window, list_monitors, delete_monitor. What Sigint thinks is wrong, and what it was told to
watch for, are read with the operations API's own answers: list_events, event_info, explain_event, list_alarms,
alarm_info, list_site_alarms, list_document_limits, list_waiting_changes. ask_alarm_change asks people to weaken an
alarm that takes two of them.
Data uses the same JSON payloads as the REST service (see ``service/core.py``).
Over HTTP it lets in whom the REST service lets in, by ``SIGINT_API_KEY`` and ``SIGINT_ACCESS`` (see
:mod:`sigint.service.callers`), and an agent may read, analyze and not change a monitor. Over stdio nobody is asked:
whoever starts the process already has its state store.

State lives in ``SIGINT_STATE_URL`` (default sqlite file), shared with the
REST service if both point at the same store.
"""

from __future__ import annotations

import logging
from functools import cache
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from ..id_token import ProviderDown, SignInError
from ..ops import Ops, jsonable, state_url
from . import core
from .callers import Access, ActorKind, Denied, Door, May, bearer

log = logging.getLogger("sigint.service")
ACTOR = "sigint.actor"  # where a request's scope keeps who it is from

INSTRUCTIONS = """Anomaly detection for industrial time series (PI historian, oil & gas, process plants).
Typical flow: profile_data -> pick detector(s) from list_detectors -> detect_anomalies (one-off)
or create_monitor + process_monitor (stateful, incremental; re-sending overlapping data is safe).
Pipeline config: {"detector": {"name": ..., "params": {...}}, "resample": {"freq": "1min"},
"columns": [...], "operating": "speed > 300", "threshold": ..., "events": {"merge_gap": "10min"}}.
Combine detectors with {"name": "ensemble", "detectors": [...]}. Scores above the threshold are anomalies;
events summarise contiguous anomalies and event_explanations name the tags that contributed most.
What is wrong now: list_events with open_only, then event_info and explain_event for one of them. What is watched for:
list_alarms (made one at a time) and list_site_alarms (those a site came with)."""


class Guard:
    """Asks every HTTP request who it is from, as the REST service does: 401 when nothing in it lets it in. Who it is goes
    with the request, so each call is judged by its own token and not by the one that opened the session."""

    def __init__(self, app: Any, door: Door) -> None:
        self.app, self.door = app, door

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        from anyio import to_thread
        from starlette.datastructures import Headers
        from starlette.responses import JSONResponse

        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            raise RuntimeError(f"the MCP server takes no {scope['type']} connection")
        sent = Headers(scope=scope)
        try:  # in a thread, because the first sign-in waits for the provider's keys
            who = await to_thread.run_sync(self.door.who, sent.get("x-api-key"), bearer(sent.get("authorization")))
            status, why = 401, "invalid or missing token"
        except SignInError as e:
            who, status, why = None, 401, f"this sign-in was not accepted: {e}"
        except ProviderDown as e:
            who, status, why = None, 503, str(e)
        if who is None:
            headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
            return await JSONResponse({"detail": why}, status, headers)(scope, receive, send)
        await self.app(scope | {ACTOR: who}, receive, send)


def _may_change(ctx: Context) -> None:
    """Refuse a caller who may not change a monitor. Over stdio there is no request, and nobody to ask."""
    request = ctx.request_context.request
    if request is None:
        return
    who = request.scope.get(ACTOR)
    if who is None:
        raise ToolError("nobody has said who this request is from, so it may only read")
    try:
        who.changes_monitors()
    except Denied as e:
        raise ToolError(str(e)) from e


def _name(ctx: Context, given: str | None) -> str:
    """Who is asking. Whoever no token names, as over stdio, is an agent here, whatever name it gives."""
    request = ctx.request_context.request
    who = request.scope.get(ACTOR) if request is not None else None
    if who is None or who.name is None:
        name = (given or "mcp").strip()
        named = name if ActorKind.of(name) is not ActorKind.PERSON else f"agent:{name}"
        if who is None:
            return named
        given = named
    try:
        who.needs(May.WORK)
        return str(who.named(given))
    except Denied as e:
        raise ToolError(str(e)) from e


def _asked(fn: Any, *args: Any, **kw: Any) -> Any:
    """What the operations say, or why they can't, as the operations API's refusals say it: a tool's own crash is not told."""
    try:
        return fn(*args, **kw)
    except (LookupError, PermissionError, ValueError, ConnectionError) as e:
        raise ToolError(str(e.args[0] if e.args else e)) from e


def build_server(service: core.MonitorService | None = None, ops: Any = None):
    """``ops`` answers what the operations API does, from ``SIGINT_STATE_URL`` unless given: an :class:`~sigint.ops.Ops`."""
    svc = service or core.MonitorService()
    if ops is not None:
        svc.refuse = ops.setups.refuse_monitor

    @cache
    def operations() -> Any:  # opened when first asked: most calls bring their own data
        return ops if ops is not None else Ops()

    mcp = MCPServer(name="sigint", instructions=INSTRUCTIONS)

    @mcp.tool()
    def list_detectors() -> list[dict[str, Any]]:
        """List available detectors with their parameters, defaults and when to use them."""
        return core.catalogue()

    @mcp.tool()
    def profile_data(data: dict[str, Any]) -> dict[str, Any]:
        """Profile tags (sampling rate, regularity, gaps, ranges, correlations) and suggest detectors.

        data: {"series": {tag: {"timestamps": [...ISO8601...], "values": [...]}}} or
              {"records": [{"timestamp", "tag", "value"}]} or {"timestamps": [...], "columns": {tag: [...]}}
        """
        return core.profile(core.parse_data(data))

    @mcp.tool()
    def detect_anomalies(data: dict[str, Any], pipeline: dict[str, Any], fit_data: dict[str, Any] | None = None,
                         train_fraction: float | None = None, include_scores: bool = False,
                         max_points: int | None = 500) -> dict[str, Any]:
        """Run a detection pipeline over a batch of data and return anomaly events (and optionally scores).

        pipeline example: {"detector": {"name": "robust_z", "params": {"window": "2h"}}}
        fit_data / train_fraction: known-normal data used to fit detectors that need training (pca, proxy...).
        """
        return core.detect(data, pipeline, fit_data, train_fraction, include_scores, max_points)

    @mcp.tool()
    def create_monitor(series_id: str, pipeline: dict[str, Any], fit_data: dict[str, Any] | None = None,
                       replace: bool = False, *, ctx: Context) -> dict[str, Any]:
        """Create a persistent monitor for a series/asset. Its detector state is saved between calls."""
        _may_change(ctx)
        return svc.create(series_id, pipeline, fit_data, None, replace)

    @mcp.tool()
    def process_monitor(series_id: str, data: dict[str, Any], include_scores: bool = False, *,
                        ctx: Context) -> dict[str, Any]:
        """Feed new data to a monitor. Only points newer than previously processed ones are scored."""
        _may_change(ctx)
        return svc.process(series_id, data, include_scores)

    @mcp.tool()
    def monitor_info(series_id: str) -> dict[str, Any]:
        """Show a monitor's detector, fitted status, high-water mark and online state."""
        return svc.info(series_id)

    @mcp.tool()
    def forecast_setpoint(data: dict[str, Any], setpoints: dict[str, float], tag: str | None = None,
                          horizon: str = "24h") -> dict[str, Any]:
        """Forecast when a tag will cross alarm setpoints (keys: high, high_high, low, low_low) from its trend.

        Returns status (ok/watch/developing/in_alarm), level, slope per hour, ETA and probability per setpoint.
        """
        return core.forecast(data, tag, setpoints, horizon)

    @mcp.tool()
    def assess_control_loop(data: dict[str, Any], pv: str, sp: str | float, op: str | None = None,
                            mode: str | None = None) -> dict[str, Any]:
        """Control loop performance: oscillation, stiction, saturation, time in manual, Harris index, diagnosis."""
        return core.assess_loop(data, pv, sp, op, mode)

    @mcp.tool()
    def discover_process(data: dict[str, Any], freq: str | None = None, max_lag: str = "2h") -> dict[str, Any]:
        """Identify the process from data alone: tag kinds, control loops, lead/lag map, process units, key
        variables, FOPDT models, running condition and suggested monitor configs. Use a window with movement."""
        return core.discover_process(data, freq=freq, max_lag=max_lag)

    @mcp.tool()
    def infer_running_condition(data: dict[str, Any]) -> dict[str, Any]:
        """Infer when equipment is running (rule such as 'speed > 310') and its shutdown periods."""
        return core.running_condition(data)

    @mcp.tool()
    def qc_tag_mapping(data: dict[str, Any], mapping: list[dict[str, Any]],
                       required: dict[str, list[str]] | None = None) -> dict[str, Any]:
        """Check an AF-style tag mapping [{element, attribute, tag, template?}] against the data: swapped tags,
        wrong units, wrong element, duplicates, dead tags, time offsets, missing attributes."""
        return core.metadata_qc(data, mapping, required=required)

    @mcp.tool()
    def virtual_well_tests(data: dict[str, Any], facility: str, wells: list[str],
                           status: dict[str, str] | None = None, pressure: dict[str, str] | None = None,
                           drivers: dict[str, dict[str, str]] | None = None,
                           tests: list[dict[str, Any]] | None = None, freq: str = "1h") -> dict[str, Any]:
        """Estimate each well's rate from the facility total, on/off status (or tubing pressure) and drivers
        such as lift-gas injection; ranks wells and flags those far from their last test. Wells with
        'informed' false are set by the prior (test), not the data."""
        return core.virtual_well_tests(data, facility, wells, status=status, pressure=pressure, drivers=drivers,
                                       tests=tests, freq=freq)

    @mcp.tool()
    def remaining_life(data: dict[str, Any], tag: str, limit: float, window: str = "14D", model: str = "linear",
                       direction: str | None = None) -> dict[str, Any]:
        """Project a health index (efficiency, fouling, filter dP at design flow, vibration...) to its limit:
        ETA with an 80% band. model 'exp' for accelerating wear. A projection of the recent trend, not a
        failure model - refresh it each run."""
        return core.remaining_life(data, tag, limit, window=window, model=model, direction=direction)

    @mcp.tool()
    def analyze_alarm_floods(records: list[dict[str, Any]], process: dict[str, Any] | None = None,
                             chatter: str | None = "2min") -> dict[str, Any]:
        """Alarm floods from a journal [{timestamp, tag, priority?, end?}]: flood episodes, root-cause candidates
        (first specific alarms, and process tags that moved or stopped moving beforehand if process data is
        given), recurring flood families and consequential alarm pairs."""
        return core.alarm_floods(records, process=process, chatter=chatter)

    @mcp.tool()
    def deferment_accounting(data: dict[str, Any], rate: str, causes: dict[str, str] | None = None,
                             potential: str | None = None, window: str = "7D") -> dict[str, Any]:
        """Deferred production for a rate tag: events with lost volume, attributed to causes (name -> boolean
        rule over the data, e.g. {"compressor down": "`GLC.speed` < 300"}), Pareto and unexplained share."""
        return core.deferment(data, rate, causes=causes, potential=potential, window=window)

    @mcp.tool()
    def instrument_air(data: dict[str, Any], loads: dict[str, str], capacity: dict[str, float],
                       flow: str | None = None, dew_point: str | None = None, tower: str | None = None,
                       switch_every: str | None = None) -> dict[str, Any]:
        """Instrument/utility air system: duty and starts per hour per load/unload compressor, air made, demand
        floor (leaks), N+1 spare-capacity margin per hour (negative = one trip starves the header) and dryer
        dew point excursions and tower switching stalls."""
        return core.air_system(data, loads, capacity, flow=flow, dew_point=dew_point, tower=tower,
                               switch_every=switch_every)

    @mcp.tool()
    def batch_compare(data: dict[str, Any], batch_tag: str, phase_tag: str | None = None,
                      tags: list[str] | None = None, reference: list[str] | None = None) -> dict[str, Any]:
        """Batch processes: split by batch id/phase tags, align batches on the recipe clock, build a golden
        envelope from reference batches, score each batch (worst tag and phase) and report batch-to-batch drift."""
        return core.batch_compare(data, batch_tag, phase_tag=phase_tag, tags=tags, reference=reference)

    @mcp.tool()
    def entity_health(entities: list[dict[str, Any]], rollups: dict[str, list[str]] | None = None,
                      weights: dict[str, float] | None = None, horizon_days: float = 30.0) -> dict[str, Any]:
        """0-100 health score per entity (equipment, well, facility) with the reasons behind it, from open alerts,
        health indices ({"value","good","bad"}), remaining-life forecasts, data quality and trips/uptime; plus
        roll-ups (parent -> children) that never hide the worst child. Scores are triage aids, not probabilities."""
        return core.entity_health(entities, rollups=rollups, weights=weights, horizon_days=horizon_days)

    @mcp.tool()
    def alarm_system_kpis(records: list[dict[str, Any]], operators: int = 1) -> dict[str, Any]:
        """ISA-18.2 alarm KPIs from alarm journal records [{timestamp, tag, end?, priority?}]."""
        return core.alarm_kpis(records, operators=operators)

    @mcp.tool()
    def list_asset_templates() -> list[dict[str, Any]]:
        """Equipment templates (compressor, esp, well_daily, pipeline, separator, ...) with roles and fault signatures."""
        return core.templates()

    @mcp.tool()
    def monitor_drift(series_id: str) -> dict[str, Any]:
        """Is the monitor's fitted model still valid? Input/score drift and a refit recommendation."""
        return svc.drift(series_id)

    @mcp.tool()
    def label_event(series_id: str, start: str, end: str, label: str, note: str = "", *, ctx: Context) -> dict[str, Any]:
        """Record feedback on an event: label is 'true' (real), 'false' (false alarm) or 'known' (expected)."""
        _may_change(ctx)
        return svc.label(series_id, start, end, label, note)

    @mcp.tool()
    def shadow_report(series_id: str) -> dict[str, Any]:
        """Compare a monitor's shadow (candidate) model with its live model: events per day, time in alarm,
        shared events and a recommendation (promote / watch / reject). Promoting is left to a person or the API."""
        return svc.shadow_report(series_id)

    @mcp.tool()
    def add_maintenance_window(series_id: str, start: str, end: str, note: str = "", *, ctx: Context) -> dict[str, Any]:
        """Suppress anomaly scoring for a monitor between start and end (planned work, known outages)."""
        _may_change(ctx)
        return svc.maintenance(series_id, start, end, note)

    @mcp.tool()
    def list_monitors() -> list[str]:
        """List monitor series ids."""
        return svc.list()

    @mcp.tool()
    def list_projects() -> list[dict[str, Any]]:
        """The projects Sigint watches something of: the namespace in Lattice (name), its sites, whether it is an exercise
        (not real), and how many alerts are open there, critical ones as urgent."""
        return _asked(operations().projects)

    @mcp.tool()
    def list_events(open_only: bool = False, severity: str | None = None, asset: list[str] | None = None,
                    label: str | None = None, since: str | None = None, monitor: str | None = None,
                    limit: int = 100, project: str | None = None) -> dict[str, Any]:
        """Events (alerts), newest first: when, on what, how bad, and the alarm's own record. open_only: what is wrong now.
        project: only one's, by a name from list_projects.
        since: a time or a span such as '7D'. asset: ids to keep. label: 'true', 'false' or 'known'.
        Gives {"events": [...], "more": bool}: ``more`` says that older ones match too, beyond ``limit``."""
        if limit < 1:
            raise ToolError("limit is 1 or more")
        recs = _asked(operations().events, open_only=open_only, severity=severity, asset=asset, label=label, since=since,
                      monitor=monitor, limit=limit + 1, project=project)
        return {"events": [r.to_dict() for r in recs[:limit]], "more": len(recs) > limit}

    @mcp.tool()
    def event_info(event_id: str) -> dict[str, Any]:
        """One event (alert) in full. The first 4 or more characters of its id are enough."""
        rec = operations().event(event_id)
        if rec is None:
            raise ToolError(f"no event {event_id!r}")
        return rec.to_dict()

    @mcp.tool()
    def explain_event(event_id: str) -> dict[str, Any]:
        """Why an event (alert) fired: the readings that moved, the score breakdown and similar events before it."""
        return _asked(operations().explain, event_id)

    @mcp.tool()
    def list_alarms() -> list[dict[str, Any]]:
        """The alarms made one at a time: the limits, the time each must last, the record, and whether it is watched."""
        return jsonable(_asked(operations().alarms))

    @mcp.tool()
    def alarm_info(alarm_id: str) -> dict[str, Any]:
        """One alarm made by itself, with its version."""
        return jsonable(_asked(operations().alarm, alarm_id))

    @mcp.tool()
    def list_site_alarms() -> list[dict[str, Any]]:
        """The alarms that the assets file and each site's setup bring, as the site has them and as they are now."""
        return jsonable(_asked(operations().setups.site_alarms))

    @mcp.tool()
    def list_waiting_changes() -> list[dict[str, Any]]:
        """Changes that would weaken an important alarm, and wait for a second person: who asked, why, until when, which alarms,
        and how many more people have to agree (needs). Only people agree."""
        return jsonable(_asked(operations().setups.waiting_changes))

    @mcp.tool()
    def ask_alarm_change(alarm_id: str, change: dict[str, Any], version: int, why: str, until: str | None = None,
                         by: str | None = None, *, ctx: Context) -> dict[str, Any]:
        """Ask people to weaken one of a site's alarms that takes two people (second_person in list_site_alarms): off
        ({"on": false}), or with a looser limit. Nothing changes until two people agree. why says what for, and until when it
        comes back. version is as list_site_alarms has it. Any other alarm is a person's to change."""
        sent = change | {"why": why} | ({"until": until} if until else {})
        return jsonable(_asked(operations().setups.change_alarm, alarm_id, sent, version, by=_name(ctx, by), only_ask=True))

    @mcp.tool()
    def list_document_limits(project: str | None = None, state: str | None = None) -> dict[str, Any]:
        """The limits that drawings and other documents give, each beside Sigint's own, with where the document says it. state is
        differs, missing, drafted, turned_down or same. Only a person takes one or turns it down."""
        return jsonable(_asked(operations().document_limits.all, project, state))

    @mcp.tool()
    def delete_monitor(series_id: str, *, ctx: Context) -> str:
        """Delete a monitor and its saved state."""
        _may_change(ctx)
        svc.delete(series_id)
        return f"deleted {series_id}"

    return mcp


def http_app(server: Any, transport: str = "streamable-http", host: str = "127.0.0.1", door: Door | None = None) -> Any:
    """The server as an ASGI app that asks who is calling."""
    app = server.sse_app(host=host) if transport == "sse" else server.streamable_http_app(host=host)
    return Guard(app, door or Door(Access.load()))


def main(transport: str = "stdio", host: str = "127.0.0.1", port: int = 8001, state: str | None = None,
         file: str | None = None, source: str | None = None) -> None:
    """``state``, ``file`` and ``source`` are as ``sigint serve`` has them: whose events and alarms these are, and the data
    that explains an event."""
    url = state_url(state)
    server = build_server(core.MonitorService(url), Ops(url, file=file, source=source))
    if transport == "stdio":
        server.run("stdio")
        return
    import uvicorn

    from .app import exposure_warning

    if warning := exposure_warning(host):
        log.warning(warning)
    uvicorn.run(http_app(server, transport, host), host=host, port=port)


if __name__ == "__main__":  # pragma: no cover
    main()
