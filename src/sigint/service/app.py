"""REST + WebSocket service.

Run:  ``sigint serve --port 8000``  or  ``uvicorn sigint.service.app:app``

Environment:
  SIGINT_STATE_URL  where monitor state lives (``sqlite:///sigint_state.db`` default,
                     ``file:///dir``, ``redis://host:6379/0``, ``memory://``)
  SIGINT_API_KEY    if set, every request must send it, as ``X-API-Key: <key>`` or
                     ``Authorization: Bearer <key>``. WebSocket clients send the same headers, or the
                     subprotocol ``sigint-key.<key>`` from a browser; ``?api_key=`` in the URL still works
                     but is deprecated, because URLs end up in proxy and server logs.
  SIGINT_ACCESS     a file with the agents and services that have a token of their own, and the provider people
                     sign in with (see :mod:`sigint.service.callers`)

Without a key anyone who can reach the port can read monitors and change thresholds:
:func:`exposure_warning` says so for a host that isn't loopback, and the service logs it at startup.

OpenAPI docs are served at ``/docs``.
"""

from __future__ import annotations

import logging
import os
from importlib import resources
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from .. import __version__
from . import core
from .api_docs import API_DESCRIPTION, TAGS, route
from .callers import Access, Actor, ActorKind, Door, May, NoKeys, SignInError, Worker, asking, bearer

log = logging.getLogger("sigint.service")
_LOOPBACK = {"127.0.0.1", "localhost", "::1", ""}


def exposure_warning(host: str | None, open_console: bool = False) -> str | None:
    """A warning when the service would listen beyond this machine with no API key, or with a console anyone can open
    (``open_console``), else None."""
    if (host or "").strip("[]") in _LOOPBACK:
        return None
    if os.environ.get("SIGINT_API_KEY") or not Access.load().empty:
        return (f"sigint is listening on {host} and its console asks for no sign-in: anyone who can reach this port can "
                "label events, tune monitors and remove assets in it. The API still asks for the key."
                if open_console else None)
    return (f"sigint is listening on {host} with no SIGINT_API_KEY: anyone who can reach this port can read "
            "monitors and change thresholds. Set SIGINT_API_KEY, or bind to 127.0.0.1.")


def _is_agent(who: Actor) -> bool:
    return who.name is not None and ActorKind.of(who.name) is ActorKind.AGENT


def _changing(who: Worker) -> Actor:
    """Someone who may change a monitor. An agent may not: the monitors behind a site's alarms are kept with all the others,
    and one refitted or removed here would leave an alarm that says it is on and never goes off."""
    if _is_agent(who):
        raise HTTPException(403, f"{who.name} is an agent, and what is watched is a person's to change")
    return who


def ws_key_ok(ws: WebSocket) -> tuple[bool, str | None]:
    """Check a WebSocket's key or token, whose caller has to be one who may change a monitor. Returns (ok, subprotocol to
    accept with)."""
    door: Door = ws.app.state.door

    def good(*given: str | None) -> bool:
        try:
            who = door.who(*given)
        except (SignInError, NoKeys):
            return False
        return who is not None and May.WORK in who.may and not _is_agent(who)

    if good(ws.headers.get("x-api-key"), bearer(ws.headers.get("authorization"))):
        return True, None
    for proto in (ws.headers.get("sec-websocket-protocol") or "").split(","):
        proto = proto.strip()
        if proto.startswith("sigint-key.") and good(proto[len("sigint-key."):]):
            return True, proto
    if good(ws.query_params.get("api_key")):
        log.warning("WebSocket key sent in the URL (?api_key=); URLs end up in logs. Send the X-API-Key header "
                    "or the sigint-key.<key> subprotocol instead.")
        return True, None
    return False, None


class DetectRequest(BaseModel):
    data: dict[str, Any] = Field(..., description="series / records / columns payload (see docs)")
    pipeline: dict[str, Any] = Field(..., description="Pipeline config, e.g. {'detector': 'robust_z'}")
    fit_data: dict[str, Any] | None = Field(None, description="known-good history to fit on")
    train_fraction: float | None = Field(None, description="fit on the first fraction of data instead")
    include_scores: bool = True
    max_points: int | None = None


class ProfileRequest(BaseModel):
    data: dict[str, Any]


class ForecastRequest(BaseModel):
    data: dict[str, Any]
    tag: str | None = None
    setpoints: dict[str, float] = Field(default_factory=dict, description="high / high_high / low / low_low")
    horizon: str = "24h"


class LoopRequest(BaseModel):
    data: dict[str, Any]
    pv: str
    sp: str | float
    op: str | None = None
    mode: str | None = None


class AlarmLogRequest(BaseModel):
    records: list[dict[str, Any]]
    operators: int = 1


class DiscoverRequest(BaseModel):
    data: dict[str, Any]
    freq: str | None = None
    max_lag: str = "2h"
    max_proxies: int = 10


class DataRequest(BaseModel):
    data: dict[str, Any]


class MetadataQCRequest(BaseModel):
    data: dict[str, Any]
    mapping: list[dict[str, Any]] = Field(description="[{element, attribute, tag, template?}]")
    required: dict[str, list[str]] | None = None
    freq: str = "1h"


class VirtualWellTestRequest(BaseModel):
    data: dict[str, Any]
    facility: str
    wells: list[str]
    status: dict[str, str] | None = None
    pressure: dict[str, str] | None = None
    drivers: dict[str, dict[str, str]] | None = None
    tests: list[dict[str, Any]] | None = None
    freq: str = "1h"
    window: str | None = None


class RULRequest(BaseModel):
    data: dict[str, Any]
    tag: str
    limit: float
    window: str = "14D"
    model: str = "linear"
    direction: str | None = None


class FloodRequest(BaseModel):
    records: list[dict[str, Any]]
    process: dict[str, Any] | None = None
    chatter: str | None = "2min"
    threshold: int = 10


class DefermentRequest(BaseModel):
    data: dict[str, Any]
    rate: str
    causes: dict[str, str] | None = None
    potential: str | None = None
    window: str = "7D"
    min_loss: float = 0.05
    min_duration: str = "2h"


class AirRequest(BaseModel):
    data: dict[str, Any]
    loads: dict[str, str] = Field(..., description="unit -> load state tag (0/1)")
    capacity: dict[str, float] = Field(..., description="unit -> rated capacity (scfm, Nm3/h, ...)")
    flow: str | None = None
    dew_point: str | None = None
    tower: str | None = None
    switch_every: str | None = None
    dew_limit: float = -40.0


class BatchRequest(BaseModel):
    data: dict[str, Any]
    batch_tag: str
    phase_tag: str | None = None
    tags: list[str] | None = None
    reference: list[str] | None = None
    n_points: int = 50
    k: float = 4.0


class HealthRequest(BaseModel):
    entities: list[dict[str, Any]]
    rollups: dict[str, list[str]] | None = None
    weights: dict[str, float] | None = None
    horizon_days: float = 30.0


class LabelRequest(BaseModel):
    start: str
    end: str
    label: str = Field(..., description="true | false | known")
    note: str = ""


class WindowRequest(BaseModel):
    start: str
    end: str
    note: str = ""


class MonitorCreate(BaseModel):
    series_id: str
    pipeline: dict[str, Any]
    fit_data: dict[str, Any] | None = None
    lookback: Any = None
    replace: bool = False


class ProcessRequest(BaseModel):
    data: dict[str, Any]
    include_scores: bool = True


class ShadowRequest(BaseModel):
    data: dict[str, Any] = Field(..., description="history to fit the candidate on (recent known-good data)")
    pipeline: dict[str, Any] | None = Field(None, description="candidate pipeline config (default: the live one)")
    note: str = ""


_STATIC = resources.files(__package__) / "static"
_STATIC_TYPES = {"swagger.css": "text/css", "logo.svg": "image/svg+xml", "favicon.svg": "image/svg+xml"}
_FONTS = ("https://fonts.googleapis.com/css2?family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700"
          "&family=JetBrains+Mono:wght@400;600;700&display=swap")


def _docs_page(openapi_url: str, title: str) -> HTMLResponse:
    """FastAPI's Swagger UI page with the Sigint stylesheet, fonts, favicon and a header bar."""
    page = get_swagger_ui_html(
        openapi_url=openapi_url, title=title, swagger_favicon_url="/static/favicon.svg",
        swagger_ui_parameters={"syntaxHighlight": {"theme": "obsidian"}, "defaultModelsExpandDepth": 0,
                               "docExpansion": "list", "filter": True},
    ).body.decode()
    head = (f'<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>\n'
            f'<link rel="stylesheet" href="{_FONTS}">\n'
            f'<link rel="stylesheet" href="/static/swagger.css?v={__version__}">\n</head>')
    header = ('<body>\n<header class="sg-header"><img src="/static/logo.svg" alt="">'
              '<span class="sg-name">Sigint</span><span class="sg-pill">API</span>'
              '<nav class="sg-links"><a href="/redoc">ReDoc</a><a href="/openapi.json">openapi.json</a></nav></header>')
    return HTMLResponse(page.replace("</head>", head, 1).replace("<body>", header, 1))


def create_app(service: core.MonitorService | None = None, access: Access | None = None) -> FastAPI:
    app = FastAPI(title="Sigint", version=__version__, docs_url=None, description=API_DESCRIPTION,
                  openapi_tags=TAGS)

    @app.get("/docs", include_in_schema=False)
    def docs():
        return _docs_page(app.openapi_url, f"{app.title} API")

    @app.get("/static/{name}", include_in_schema=False)
    def static(name: str):
        if name not in _STATIC_TYPES:
            raise HTTPException(404, "not found")
        return Response((_STATIC / name).read_bytes(), media_type=_STATIC_TYPES[name],
                        headers={"Cache-Control": "public, max-age=86400"})

    svc = service or core.MonitorService()
    app.state.monitors = svc
    app.state.door = Door(access if access is not None else Access.load())
    deps, work = [Depends(asking)], [Depends(_changing)]

    def guard(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except FileExistsError as e:
            raise HTTPException(409, str(e)) from e
        except KeyError as e:
            raise HTTPException(404 if "no saved state" in str(e) else 400, str(e)) from e
        except ValueError as e:
            code = 404 if "no saved state" in str(e) else 400
            raise HTTPException(code, str(e)) from e
        except RuntimeError as e:
            raise HTTPException(400, str(e)) from e

    def not_watching() -> str | None:
        """Why this process's scheduler watches nothing (``sigint serve --source``), or None."""
        h = getattr(app.state, "headless", None)
        return h.failure() if h is not None else None

    def not_reading() -> str | None:
        """Why no asset can be read though the scheduler runs, or None."""
        h = getattr(app.state, "headless", None)
        return h.blind() if h is not None else None

    @app.get("/health", **route("GET /health"))
    def health():
        if why := not_watching():
            return JSONResponse({"status": "failed", "version": __version__, "detail": why}, status_code=503)
        if why := not_reading():
            return {"status": "degraded", "ok": False, "version": __version__, "detail": why}
        return {"status": "ok", "version": __version__}

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        """The same question every Ops OS piece answers, for Conn and for health checks. 503 while the scheduler watches
        nothing: its runs keep failing, or it has ended. While no asset can be read it stays 200 and says ``ok: false``:
        this process is well, and restarting it wouldn't bring a historian back."""
        if why := not_watching():
            return JSONResponse({"ok": False, "detail": why}, status_code=503)
        if why := not_reading():
            return {"ok": False, "detail": why}
        return {"ok": True}

    @app.get("/readyz", include_in_schema=False)
    def readyz():
        """Whether Sigint can do its job: 503 when ``/healthz`` is, and while no asset can be read."""
        if why := not_watching():
            checks = {"scheduler": why, "readings": "not known: nothing is reading them"}
        elif why := not_reading():
            checks = {"scheduler": "ok", "readings": why}
        else:
            return {"ok": True, "checks": {"scheduler": "ok", "readings": "ok"}}
        return JSONResponse({"ok": False, "detail": why, "checks": checks}, status_code=503)

    @app.get("/detectors", dependencies=deps, **route("GET /detectors"))
    def detectors():
        return core.catalogue()

    @app.post("/profile", dependencies=deps, **route("POST /profile"))
    def profile(req: ProfileRequest):
        return guard(lambda: core.profile(core.parse_data(req.data)))

    @app.post("/detect", dependencies=deps, **route("POST /detect"))
    def detect(req: DetectRequest):
        return guard(core.detect, req.data, req.pipeline, req.fit_data, req.train_fraction,
                     req.include_scores, req.max_points)

    @app.post("/forecast", dependencies=deps, **route("POST /forecast"))
    def forecast(req: ForecastRequest):
        return guard(core.forecast, req.data, req.tag, req.setpoints, req.horizon)

    @app.post("/loops/assess", dependencies=deps, **route("POST /loops/assess"))
    def loops_assess(req: LoopRequest):
        return guard(core.assess_loop, req.data, req.pv, req.sp, req.op, req.mode)

    @app.post("/discover", dependencies=deps, **route("POST /discover"))
    def discover(req: DiscoverRequest):
        return guard(core.discover_process, req.data, req.freq, req.max_lag, req.max_proxies)

    @app.post("/running", dependencies=deps, **route("POST /running"))
    def running(req: DataRequest):
        return guard(core.running_condition, req.data)

    @app.post("/metadata/qc", dependencies=deps, **route("POST /metadata/qc"))
    def metadata_qc(req: MetadataQCRequest):
        return guard(core.metadata_qc, req.data, req.mapping, req.required, req.freq)

    @app.post("/production/virtual-well-tests", dependencies=deps, **route("POST /production/virtual-well-tests"))
    def virtual_well_tests(req: VirtualWellTestRequest):
        return guard(core.virtual_well_tests, req.data, req.facility, req.wells, req.status, req.pressure,
                     req.drivers, req.tests, req.freq, req.window)

    @app.post("/equipment/remaining-life", dependencies=deps, **route("POST /equipment/remaining-life"))
    def remaining_life(req: RULRequest):
        return guard(core.remaining_life, req.data, req.tag, req.limit, req.window, req.model, req.direction)

    @app.post("/alarms/floods", dependencies=deps, **route("POST /alarms/floods"))
    def alarm_floods(req: FloodRequest):
        return guard(core.alarm_floods, req.records, req.process, req.chatter, req.threshold)

    @app.post("/production/deferment", dependencies=deps, **route("POST /production/deferment"))
    def deferment(req: DefermentRequest):
        return guard(core.deferment, req.data, req.rate, req.causes, req.potential, req.window, req.min_loss,
                     req.min_duration)

    @app.post("/air/system", dependencies=deps, **route("POST /air/system"))
    def air_system(req: AirRequest):
        return guard(core.air_system, req.data, req.loads, req.capacity, req.flow, req.dew_point, req.tower,
                     req.switch_every, req.dew_limit)

    @app.post("/batches/compare", dependencies=deps, **route("POST /batches/compare"))
    def batch_compare(req: BatchRequest):
        return guard(core.batch_compare, req.data, req.batch_tag, req.phase_tag, req.tags, req.reference,
                     req.n_points, req.k)

    @app.post("/entities/health", dependencies=deps, **route("POST /entities/health"))
    def entity_health(req: HealthRequest):
        return guard(core.entity_health, req.entities, req.rollups, req.weights, req.horizon_days)

    @app.post("/alarms/kpis", dependencies=deps, **route("POST /alarms/kpis"))
    def alarms_kpis(req: AlarmLogRequest):
        return guard(core.alarm_kpis, req.records, operators=req.operators)

    @app.get("/templates", dependencies=deps, **route("GET /templates"))
    def templates():
        return core.templates()

    @app.get("/monitors", dependencies=deps, **route("GET /monitors"))
    def list_monitors():
        return svc.list()

    @app.post("/monitors", dependencies=work, status_code=201, **route("POST /monitors"))
    def create_monitor(req: MonitorCreate):
        return guard(svc.create, req.series_id, req.pipeline, req.fit_data, req.lookback, req.replace)

    @app.get("/monitors/{series_id:path}/info", dependencies=deps, **route("GET /monitors/{series_id}/info"))
    def monitor_info(series_id: str):
        return guard(svc.info, series_id)

    @app.post("/monitors/{series_id:path}/fit", dependencies=work, **route("POST /monitors/{series_id}/fit"))
    def monitor_fit(series_id: str, req: ProcessRequest):
        return guard(svc.fit, series_id, req.data)

    @app.post("/monitors/{series_id:path}/process", dependencies=work, **route("POST /monitors/{series_id}/process"))
    def monitor_process(series_id: str, req: ProcessRequest):
        return guard(svc.process, series_id, req.data, req.include_scores)

    @app.get("/monitors/{series_id:path}/drift", dependencies=deps, **route("GET /monitors/{series_id}/drift"))
    def monitor_drift(series_id: str):
        return guard(svc.drift, series_id)

    @app.post("/monitors/{series_id:path}/labels", dependencies=work, **route("POST /monitors/{series_id}/labels"))
    def monitor_label(series_id: str, req: LabelRequest):
        return guard(svc.label, series_id, req.start, req.end, req.label, req.note)

    @app.post("/monitors/{series_id:path}/tune", dependencies=work, **route("POST /monitors/{series_id}/tune"))
    def monitor_tune(series_id: str, apply: bool = True):
        return guard(svc.tune, series_id, apply)

    @app.post("/monitors/{series_id:path}/maintenance", dependencies=work, **route("POST /monitors/{series_id}/maintenance"))
    def monitor_maintenance(series_id: str, req: WindowRequest):
        return guard(svc.maintenance, series_id, req.start, req.end, req.note)

    @app.post("/monitors/{series_id:path}/shadow/promote", dependencies=work,
              **route("POST /monitors/{series_id}/shadow/promote"))
    def monitor_shadow_promote(series_id: str):
        return guard(svc.shadow_promote, series_id)

    @app.post("/monitors/{series_id:path}/shadow", dependencies=work, **route("POST /monitors/{series_id}/shadow"))
    def monitor_shadow_start(series_id: str, req: ShadowRequest):
        return guard(svc.shadow_start, series_id, req.data, req.pipeline, req.note)

    @app.get("/monitors/{series_id:path}/shadow", dependencies=deps, **route("GET /monitors/{series_id}/shadow"))
    def monitor_shadow_report(series_id: str):
        return guard(svc.shadow_report, series_id)

    @app.delete("/monitors/{series_id:path}/shadow", dependencies=work, status_code=204,
                **route("DELETE /monitors/{series_id}/shadow"))
    def monitor_shadow_drop(series_id: str):
        guard(svc.shadow_drop, series_id)

    @app.delete("/monitors/{series_id:path}", dependencies=work, status_code=204, **route("DELETE /monitors/{series_id}"))
    def monitor_delete(series_id: str):
        svc.delete(series_id)

    @app.websocket("/monitors/{series_id:path}/ws")
    async def monitor_ws(ws: WebSocket, series_id: str):
        """Send ``{"data": {...}}`` messages; receive the processed result for each."""
        ok, proto = await run_in_threadpool(ws_key_ok, ws)  # it may have to ask the provider for its keys
        if not ok:
            await ws.close(code=4401)
            return
        await ws.accept(subprotocol=proto)
        try:
            while True:
                msg = await ws.receive_json()
                try:
                    out = svc.process(series_id, msg.get("data", msg), msg.get("include_scores", True))
                except Exception as e:  # report and keep the socket open
                    out = {"error": str(e)}
                await ws.send_json(out)
        except WebSocketDisconnect:
            return

    return app


app = create_app() if os.environ.get("SIGINT_NO_APP") is None else None
