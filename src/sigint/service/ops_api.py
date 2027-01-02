"""The operations API, ``/ops`` on ``sigint serve``: the console's calls over HTTP, and JSON for scripts and CI.

Every route is one method of :class:`sigint.ops.Ops`, the layer the console and the diagnostics UI use too, so the
three read the same state the same way. ``sigint --connect URL`` drives the console through these routes
(:class:`sigint.ops.RemoteOps`). Onboarding runs as a background job: ``POST /ops/onboard`` (or ``/ops/onboard/plan``
then ``/ops/onboard/{plan_id}/fit``) returns a job id to poll at ``GET /ops/jobs/{id}``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field

from ..measures import MOST_DAYS
from ..ops import Ops, ansi, jsonable
from .callers import Actor, ActorKind, Installer, May, Reader, Worker, asking


class StatusBody(BaseModel):
    status: str = Field(examples=["active"], description="active, paused or review")


class ThresholdBody(BaseModel):
    value: float = Field(examples=[3.2])


class LabelBody(BaseModel):
    label: str | None = Field(None, examples=["false"], description="true, false, known, consequential, or null to clear")
    note: str = Field("", examples=["compressor wash"])


class RecoveryBody(BaseModel):
    entities: list[str] = Field(min_length=1, max_length=1000, description="Lattice ids, of what the trouble may have reached")
    since: str = Field(examples=["2026-12-26T14:36:00+00:00"], description="When the trouble began")


class PlanBody(BaseModel):
    source: str = Field(examples=["pi+https://pi.example/piwebapi"])
    hierarchy: str | None = Field(None, examples=["\\\\AFSRV\\Permian"])
    since: str = "30D"


class OnboardBody(PlanBody):
    only: list[str] | None = None
    templates: dict[str, str] | None = None
    dry_run: bool = False


class ReplanBody(BaseModel):
    asset: str
    template: str | None = None


class FitBody(BaseModel):
    only: list[str] | None = None
    templates: dict[str, str] | None = None


Project = Annotated[str | None, Query(min_length=1, description="Only of this project, as GET /ops/projects names it")]


class SecondPersonBody(BaseModel):
    """The alarms that it takes two people to weaken."""

    model_config = ConfigDict(extra="forbid")

    alarms: list[str] = Field(default_factory=list, examples=[["gas-high"]],
                              description="Alarm records, or alarms as GET /ops/site-alarms names them, with wildcards")
    longest: str = Field("24h", description="How long one may be off, or looser, before it is agreed again")


class AnswerBody(BaseModel):
    """What a person says about a change that waits."""

    model_config = ConfigDict(extra="forbid")

    by: str | None = Field(None, description="Who is asking, when the token doesn't say")
    why: str = Field("", max_length=500)


class SetupBody(BaseModel):
    """What one site adds: the assets to watch, as in the assets file, and their alarm records, as in the records file."""

    model_config = ConfigDict(extra="forbid")

    namespace: str = Field("home", description="The Lattice namespace its assets are in")
    tag_scheme: str = Field("ha_entity", description="The identifier that names a tag in the historian")
    role_attribute: str = Field("device_class", description="The Lattice attribute that names a tag's role")
    refresh: str = Field("1h", description="How often its assets are read from Lattice again")
    historian: str | None = Field(None, description="Which of the historians in this Sigint's file (SIGINT_HISTORIANS) its "
                                                    "readings are in; the one of --source when left out")
    exercise: bool = Field(False, description="The project isn't real: a console showing another one doesn't call for it")
    second_person: SecondPersonBody | None = Field(None, description="The alarms that one person can't turn off. None when left "
                                                                     "out")
    assets: list[dict[str, Any]] = Field(default_factory=list)
    records: list[dict[str, Any]] = Field(default_factory=list)


class LimitBody(BaseModel):
    """A value outside a range: below ``low`` or above ``high``, for ``on_delay``."""

    model_config = ConfigDict(extra="forbid")

    low: float | None = None
    high: float | None = None
    on_delay: str | None = Field(None, examples=["10min"], description="How long it has to stay outside")
    holds: bool = Field(True, description="Its last reading stands until the next, as when a tag reports only changes")


class ForecastBody(BaseModel):
    """A trend on course to pass ``low`` or ``high`` within ``horizon``."""

    model_config = ConfigDict(extra="forbid")

    low: float | None = None
    high: float | None = None
    horizon: str = Field(examples=["6h"])
    window: str | None = Field(None, description="How much of the past the trend is read from; a quarter of the horizon")
    on_delay: str | None = None


class AlarmBody(BaseModel):
    """One alarm: the reading it watches, the one thing that is wrong with it, and what that means."""

    model_config = ConfigDict(extra="forbid")

    entity: str | None = Field(None, examples=["ha_entity=lake/binary_sensor.front_door"],
                               description="What it watches: a Lattice reference or id. This or place")
    place: str | None = Field(None, description="Where it watches: the one sensor there with this role")
    where: dict[str, Any] | None = Field(None, description="Attributes that say which of a place's sensors")
    role: str | None = Field(None, examples=["door"],
                             description="Which of its readings, such as temperature. A draft may lack it")
    site: str | None = Field(None, description="Its Relay site; its tag's when left out")
    namespace: str | None = Field(None, description="The Lattice namespace it is in; the assets file's when left out")
    tag_scheme: str | None = None
    role_attribute: str | None = None
    limit: LimitBody | None = None
    silent_after: str | None = Field(None, examples=["6h"], description="It has sent nothing for this long")
    forecast: ForecastBody | None = None
    conditions: dict[str, Any] | None = Field(
        None, examples=[{"all": [{"entity": "ha_entity=lake/binary_sensor.front_door", "role": "door", "high": 0.5, "holds": True,
                                  "on_delay": "10min"},
                                 {"entity": "ha_entity=lake/sensor.outside", "role": "temperature", "low": 32}]}],
        description="Several conditions, on different things if need be, joined with all, any and not. Each names an entity or a "
                    "place, a role and a low or a high; each, and each join, may have an on_delay")
    summary: str | None = Field(None, examples=["The front door has been open for 10 minutes"],
                                description="What a page starts with. Only a draft can lack it")
    cause: str = ""
    consequence: str = ""
    consequence_level: str | None = Field(None, description="How bad the consequence is: minor, major or severe. major when "
                                                                "left out")
    severity: str | None = Field(None, deprecated=True, description="What consequence_level was called")
    response: str = Field("", description="What to do about it. Without one it is a notice, not an alarm")
    respond_within: str | None = Field(None, examples=["30min"])
    class_: str | None = Field(None, alias="class", description="alarm, notice or log; from the response when left out. The old "
                                                                "names of the last two, alert and event, still read")
    modes: list[str] | None = Field(None, examples=[["away"]],
                                    description="The operating modes it applies in, as GET /ops/modes names them; all when empty")
    stage: str | None = Field(None, examples=["trial"],
                              description="draft (kept, does nothing), trial (runs, sends nothing) or on; on when left out")
    trial_until: str | None = Field(None, examples=["2026-12-29T18:00:00Z"],
                                    description="When a trial is over, in the next 31 days. It never turns itself on")


class SiteAlarmBody(BaseModel):
    """What a person changes about an alarm a site came with. What is left out stays as the site has it."""

    model_config = ConfigDict(extra="forbid")

    on: bool = Field(True, description="false: it isn't watched, and nobody is told")
    low: float | None = None
    high: float | None = None
    on_delay: str | None = Field(None, examples=["20min"], description="How long a value has to stay outside")
    silent_after: str | None = Field(None, examples=["12h"], description="For an alarm on a sensor that stopped reporting")
    horizon: str | None = Field(None, examples=["6h"], description="For a forecast: how far ahead it looks")
    summary: str | None = Field(None, examples=["The kitchen is below 55 °F"], description="What a page starts with")
    why: str | None = Field(None, max_length=500, examples=["The detector is being calibrated"],
                            description="Needed to weaken an alarm that takes two people")
    until: str | None = Field(None, examples=["2026-12-29T18:00:00Z"],
                              description="When it is taken back by itself. Left out, an alarm that takes two people gets the "
                                          "longest it may have")
    override: bool | None = Field(None, description="Turn on again what somebody else turned off, which needs a why too")


class LimitAnswerBody(BaseModel):
    """What a person says about a limit that a document gives."""

    model_config = ConfigDict(extra="forbid")

    take: bool = Field(description="true: Sigint's alarm goes by it, or a draft is made where it has none. false: leave it")
    value: float = Field(examples=[85], description="The document's value that you saw. 409 when it says another one now")
    alarm: str | None = Field(None, description="Which alarm to change, when Sigint has several on that side of the reading")
    why: str = Field("", max_length=500)


Why = Annotated[str, Query(max_length=500, description="Why, for an alarm that takes two people to weaken")]
By = Annotated[str | None, Query(description="Who is asking, when the token doesn't say")]


def cards_router(ops: Ops) -> APIRouter:
    """What every piece offers under the same path, which is why it isn't under ``/ops``."""
    r = APIRouter(tags=["Operations"], dependencies=[Depends(asking)])

    @r.get("/api/cards", summary="What to show about one thing: its open alerts, its readings and its past alerts, as the cards "
                                 "that every piece offers in one shape")
    def cards(entity: Annotated[str, Query(min_length=1, description="The thing, by its Lattice id")],
              inside: Annotated[list[str], Query(max_length=1000, description="The ids of the things in it")] = [],  # noqa: B006
              namespace: Annotated[str | None, Query(description="Where Lattice has it")] = None) -> dict[str, Any]:
        return {"cards": ops.cards(entity, inside, namespace)}

    return r


def ops_router(ops: Ops) -> APIRouter:
    """The ``/ops`` API over ``ops``: JSON for scripts and CI, and the console's calls for ``sigint --connect``."""
    r = APIRouter(prefix="/ops", tags=["Operations"], dependencies=[Depends(asking)])

    def not_an_agent(who: Actor) -> None:
        """What an alarm's limit is and whether it runs isn't an agent's to change by way of its asset either."""
        if who.name and ActorKind.of(who.name) is ActorKind.AGENT:
            raise HTTPException(403, f"{who.name} is an agent, and what is watched is a person's to change")

    def no_file(who: Actor, target: str | None) -> None:
        """A file on this machine can hold anything, and an error about one quotes it, so reading isn't enough to open one."""
        if target and target.startswith("file:") and May.SETUP not in who.may:
            raise HTTPException(403, "opening a file on the server takes a caller with may: [setup]")

    def guard(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except PermissionError as e:
            raise HTTPException(403, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, str(e.args[0] if e.args else e)) from e
        except LookupError as e:
            raise HTTPException(409, str(e.args[0] if e.args else e)) from e
        except ConnectionError as e:
            raise HTTPException(502, str(e.args[0] if e.args else e)) from e
        except ValueError as e:
            raise HTTPException(422, str(e.args[0] if e.args else e)) from e

    def answered(response: Response, got: dict[str, Any]) -> dict[str, Any]:
        """202 for a change that wasn't made: it waits for a second person, and ``waiting`` says how it goes on."""
        if got.get("asked"):
            response.status_code = 202
        return got

    @r.get("/info", summary="State URL, version and scheduler status")
    def info():
        return jsonable(ops.info())

    @r.get("/projects", summary="The projects it watches something of (a namespace in Lattice and its sites), with how many "
                                "alerts are open in each")
    def projects():
        return ops.projects()

    @r.get("/assets", summary="Every registered asset, or one project's: tags, monitors, methods, discovery, QC, last run")
    def assets(project: Project = None):
        return [a.to_dict() for a in ops.assets(project)]

    @r.get("/assets/{asset_id}", summary="One asset")
    def asset(asset_id: str):
        a = ops.asset(asset_id)
        if a is None:
            raise HTTPException(404, f"no asset {asset_id!r}")
        return a.to_dict()

    @r.post("/assets/{asset_id}/status", summary="Approve (active), pause or send an asset back to review")
    def status(who: Worker, asset_id: str, body: StatusBody):
        not_an_agent(who)
        if asset_id not in ops.registry:
            raise HTTPException(404, f"no asset {asset_id!r}")
        return guard(ops.set_status, asset_id, body.status).to_dict()

    @r.delete("/assets/{asset_id}", summary="Remove an asset and its monitors' state (its events stay)")
    def remove(who: Installer, asset_id: str):
        guard(ops.remove, asset_id)
        return {"removed": asset_id}

    @r.post("/assets/{asset_id}/monitors/{monitor}/threshold", summary="Save a monitor's threshold")
    def threshold(who: Worker, asset_id: str, monitor: str, body: ThresholdBody):
        not_an_agent(who)
        return guard(ops.apply_threshold, asset_id, monitor, body.value)

    @r.get("/events", summary="Events, newest first, filtered")
    def events(open: bool = False, severity: str | None = None, asset: Annotated[list[str] | None, Query()] = None,
               label: str | None = None, since: str | None = None, monitor: str | None = None,
               limit: Annotated[int | None, Query(ge=1)] = None, project: Project = None):
        recs = guard(ops.events, open_only=open, severity=severity, asset=asset, label=label, since=since,
                     monitor=monitor, limit=limit, project=project)
        return [e.to_dict() for e in recs]

    @r.get("/events/{event_id}", summary="One event (the first 4+ characters of its id are enough)")
    def event(event_id: str):
        rec = ops.event(event_id)
        if rec is None:
            raise HTTPException(404, f"no event {event_id!r}")
        return rec.to_dict()

    @r.post("/events/{event_id}/label", summary="Mark an event real (true), a false alarm (false), expected (known) "
                                                "or clear the label")
    def label(who: Worker, event_id: str, body: LabelBody):
        if ops.event(event_id) is None:
            raise HTTPException(404, f"no event {event_id!r}")
        return guard(ops.label, event_id, body.label, body.note).to_dict()

    @r.get("/events/{event_id}/explain", summary="Why an event fired: what moved, score breakdown, similar events")
    def explain(event_id: str):
        return guard(ops.explain, event_id)

    @r.get("/events/{event_id}/story", summary="The readings that belong beside an alert, on one time axis: why each is there, "
                                               "when it moved, and one sentence on what moved first")
    def story(event_id: str,
              add: Annotated[list[str] | None, Query(max_length=8, description="A tag to show too, as others names it")] = None,
              points: Annotated[int, Query(ge=20, le=1000)] = 200):
        return guard(ops.story, event_id, add=add, points=points)

    @r.get("/setups", summary="What each site adds: its assets and alarm records")
    def setups():
        return [s.to_dict() for s in ops.setups.all()]

    @r.get("/setups/{site}", summary="What one site adds, and what became of its assets when Lattice was last read")
    def setup(who: Reader, site: str):
        return guard(ops.setups.get, site, only=who.exercises).to_dict() | ops.setups.read(site)

    @r.put("/setups/{site}", summary="Set a site up: replace its assets and alarm records, and read the assets from "
                                     "Lattice (dry_run only checks)")
    def set_up(who: Installer, response: Response, site: str, body: SetupBody, dry_run: bool = False, by: By = None,
               why: Why = ""):
        sent = body.model_dump()
        if sent["second_person"] is None:
            del sent["second_person"]  # a setup that was sent before there was such a list is still the same one
        return answered(response, guard(lambda: ops.setups.put(site, sent, dry_run=dry_run, by=who.named(by),
                                                               only=who.exercises, why=why)))

    @r.delete("/setups/{site}", summary="Take a site's setup away; its assets are paused and keep their history")
    def take_down(who: Installer, response: Response, site: str, by: By = None, why: Why = ""):
        return answered(response, guard(lambda: ops.setups.remove(site, by=who.named(by), only=who.exercises, why=why)))

    @r.get("/readings", summary="What a thing in Lattice has for an alarm to watch: each reading's role, unit, value now "
                                "and range in the last day")
    def readings(entity: Annotated[str, Query(min_length=1, description="A Lattice reference or id")],
                 namespace: str | None = None, tag_scheme: str | None = None, role_attribute: str | None = None):
        return guard(ops.readings, entity, namespace=namespace, tag_scheme=tag_scheme, role_attribute=role_attribute)

    @r.get("/things", summary="Things in Lattice with the readings of what is in them: each one's value now, how it is watched, "
                              "the alert open about it, and whether it stands out")
    def things(entity: Annotated[list[str], Query(min_length=1, max_length=24, description="A Lattice reference or id")],
               namespace: str | None = None, tag_scheme: str | None = None, role_attribute: str | None = None):
        return guard(ops.things, entity, namespace=namespace, tag_scheme=tag_scheme, role_attribute=role_attribute)

    @r.post("/recovery", summary="Which of the things that some trouble reached are back to how they were before: each one down, "
                                 "silent or fine by its own limits. It changes nothing")
    def recovery(body: RecoveryBody):
        return guard(ops.recovery, body.entities, body.since)

    @r.get("/history", summary="The past of some tags (since, up to 31D, until then or now) to chart, each with its last "
                               "reading and the limits that alarms have on it")
    def history(tag: Annotated[list[str], Query(min_length=1, description="A historian tag, as GET /ops/readings names it")],
                since: str = "1D", points: Annotated[int, Query(ge=20, le=1000)] = 300,
                until: Annotated[datetime | None, Query(description="The end, for a time that is over")] = None):
        return guard(ops.history, tag, since=since, points=points, until=until)

    @r.get("/alarms", summary="The alarms made one at a time, and whether each is being watched")
    def alarms():
        return ops.alarms()

    @r.post("/alarms/try", summary="When an alarm that isn't saved would have gone off in the past (since, up to 31D). "
                                   "Nothing is saved or sent")
    def try_alarm(body: AlarmBody, since: str = "7D"):
        return guard(ops.try_alarm, body.model_dump(by_alias=True, exclude_unset=True), since=since)

    @r.get("/alarms/{alarm_id}", summary="One alarm, with the version to send back when changing it")
    def alarm(alarm_id: str):
        return guard(ops.alarm, alarm_id)

    @r.put("/alarms/{alarm_id}", summary="Add an alarm, or change the version of it you name (dry_run only checks). "
                                         "409 when someone changed it since")
    def put_alarm(who: Worker, response: Response, alarm_id: str, body: AlarmBody, version: int | None = None,
                  dry_run: bool = False, by: By = None, why: Why = ""):
        sent = body.model_dump(by_alias=True, exclude_unset=True)
        return answered(response, guard(lambda: ops.setups.put_alarm(
            alarm_id, sent, version=version, dry_run=dry_run, by=who.named(by), only_drafts=May.SETUP not in who.may, why=why)))

    @r.delete("/alarms/{alarm_id}", summary="Take the version of an alarm you name away; its history is kept")
    def remove_alarm(who: Worker, response: Response, alarm_id: str, version: int, by: By = None, why: Why = ""):
        return answered(response, guard(lambda: ops.setups.remove_alarm(
            alarm_id, version, by=who.named(by), only_drafts=May.SETUP not in who.may, why=why)))

    @r.get("/site-alarms", summary="The alarms the assets file and each setup bring, as the site has them and as they are now")
    def site_alarms():
        return guard(ops.setups.site_alarms)

    @r.get("/site-alarms/{alarm_id:path}", summary="One of a site's alarms, with the version to send back when changing it")
    def site_alarm(alarm_id: str):
        return guard(ops.setups.site_alarm, alarm_id)

    @r.put("/site-alarms/{alarm_id:path}", summary="Turn one of a site's alarms off, or change its settings (version 0: nobody "
                                                   "has; dry_run only checks). 409 when someone changed it since")
    def change_alarm(who: Reader, response: Response, alarm_id: str, body: SiteAlarmBody, version: int, dry_run: bool = False,
                     by: By = None):
        def change() -> dict[str, Any]:
            if only_ask := May.SETUP not in who.may and ops.setups.takes_two(alarm_id):
                who.needs(May.WORK)
            else:
                who.needs(May.SETUP)
            sent = body.model_dump(exclude_unset=True)
            return ops.setups.change_alarm(alarm_id, sent, version, dry_run=dry_run, by=who.named(by), only_ask=only_ask)

        return answered(response, guard(change))

    @r.delete("/site-alarms/{alarm_id:path}", summary="Take the change to one of a site's alarms back: it is as the site has it")
    def restore_alarm(who: Installer, alarm_id: str, version: int, by: By = None, why: Why = "", override: bool = False):
        return guard(lambda: ops.setups.restore_alarm(alarm_id, version, by=who.named(by), why=why, override=override))

    @r.get("/waiting-changes", summary="The changes that would weaken an alarm that takes two people, until they are agreed")
    def waiting_changes():
        return guard(ops.setups.waiting_changes)

    @r.post("/waiting-changes/{change_id}/agree", summary="Want a change that somebody else asked for too. It is made once two "
                                                          "people do. 409 when what it changes was changed since")
    def agree(who: Installer, change_id: str, body: AnswerBody):
        return guard(lambda: ops.setups.agree(change_id, who.named(body.by)))

    @r.post("/waiting-changes/{change_id}/turn-down", summary="Say no to a change that waits, with why, or take back your own")
    def turn_down(who: Worker, change_id: str, body: AnswerBody):
        def answer():
            by = who.named(body.by)
            if May.SETUP not in who.may and by not in (w["by"] for w in ops.setups.waiting_changes() if w["id"] == change_id):
                who.needs(May.SETUP)
            return ops.setups.turn_down(change_id, by, body.why)

        return guard(answer)

    @r.get("/document-limits", summary="The limits that documents give (from Dossier), each beside Sigint's own")
    def document_limits(
            project: Project = None,
            state: Annotated[str | None, Query(pattern="^(differs|missing|drafted|turned_down|same)$", description="Only "
                             "these: differs, missing (Sigint has none on that side), drafted, turned_down or same")] = None):
        return guard(ops.document_limits.all, project, state)

    @r.post("/document-limits/{limit_id}/answer", summary="Take a document's limit, or turn it down. A document never sets an "
                                                          "alarm by itself")
    def answer_limit(who: Installer, limit_id: str, body: LimitAnswerBody, by: By = None):
        return guard(lambda: ops.document_limits.answer(limit_id, **body.model_dump(), by=who.named(by)))

    @r.get("/modes", summary="Each site's operating mode, since when, and the names it has, as Relay last said it")
    def modes():
        return guard(ops.setups.modes.all)

    @r.get("/modes/things", summary="The same of each thing with a mode of its own, such as a well in workover, or only of "
                                    "the one that an alarm on entity goes by")
    def thing_modes(entity: Annotated[str | None, Query(min_length=1, description="A Lattice reference or id")] = None,
                    namespace: str | None = None, tag_scheme: str | None = None, role_attribute: str | None = None):
        if entity is None:
            return guard(ops.setups.modes.all_things)
        return guard(ops.setups.modes_near, entity, namespace=namespace, tag_scheme=tag_scheme, role_attribute=role_attribute)

    @r.get("/runs", summary="The run log, newest first")
    def runs(n: Annotated[int, Query(ge=1, le=1000)] = 50):
        return jsonable(ops.runs(n))

    @r.get("/health", summary="Runner health: scheduler, and per asset the last pull, lag, state and events")
    def health(stale_after: str = "6h", project: Project = None):
        h = guard(ops.health, stale_after, project)
        return jsonable(h)

    @r.get("/measures", summary="How many alarms there were, how many at once, and which never clear or keep coming back")
    def measures(days: Annotated[int, Query(ge=1, le=MOST_DAYS)] = 7, site: str | None = None):
        return guard(ops.measures, days, site)

    @r.get("/scheduler", summary="The scheduler in this process (sigint serve --source)")
    def scheduler():
        return jsonable(ops.scheduler())

    @r.get("/sinks", summary="Where events are forwarded, and for Relay the alerts it refused (set_aside), newest last")
    def sinks():
        return guard(ops.sinks)

    @r.post("/sinks/test", summary="Send a test alert through each sink and report delivery")
    def sinks_test(who: Worker):
        not_an_agent(who)
        return jsonable(guard(ops.test_sinks))

    @r.get("/explore", summary="Load the data behind asset:ID or file:PATH")
    def explore(who: Reader, target: str):
        no_file(who, target)
        return guard(ops.explore, target)

    @r.get("/explore/tune", summary="Back-test the i-th monitor of an asset (or detector on a file) over a "
                                    "threshold grid")
    def tune(who: Reader, target: str, i: int = 0):
        no_file(who, target)
        bt = guard(ops.tune, target, i)
        return jsonable({**bt.to_dict(), "monitor": getattr(bt, "monitor", None)})

    @r.get("/explore/tune/count", include_in_schema=False)
    def tune_count(target: str):
        return {"count": guard(ops.tune_count, target)}

    @r.post("/onboard", summary="Onboard from a source in one go (plan, then fit), as a background job")
    def onboard(who: Installer, body: OnboardBody):
        jid = ops.start_job("onboard", lambda progress: jsonable(ops.onboard(
            body.source, hierarchy=body.hierarchy, since=body.since or "30D", only=body.only, templates=body.templates,
            dry_run=body.dry_run, progress=progress)))
        return {"job": jid}

    @r.post("/onboard/plan", summary="Find the assets and plan their monitors, without fitting (a job)")
    def onboard_plan(who: Installer, body: PlanBody):
        def run(progress):
            pid, plan = ops.onboard_plan(body.source, body.hierarchy, body.since or "30D", progress)
            return {"plan_id": pid, "plan": [{"asset": a.to_dict(), "registered": reg} for a, reg in plan]}

        return {"job": ops.start_job("plan", run)}

    @r.post("/onboard/{plan_id}/replan", summary="Plan one asset of a plan again with another template")
    def onboard_replan(who: Installer, plan_id: str, body: ReplanBody):
        return guard(ops.onboard_replan, plan_id, body.asset, body.template).to_dict()

    @r.post("/onboard/{plan_id}/fit", summary="Fit and register the assets of a plan (a job)")
    def onboard_fit(who: Installer, plan_id: str, body: FitBody | None = None):
        body = body or FitBody()
        guard(ops._plan, plan_id)
        jid = ops.start_job("fit", lambda progress: jsonable(ops.onboard_fit(plan_id, body.only, body.templates,
                                                                             progress)))
        return {"job": jid}

    @r.get("/jobs/{job_id}", summary="A background job: state, progress and result")
    def job(job_id: str):
        j = ops.jobs.get(job_id)
        if j is None:
            raise HTTPException(404, f"no job {job_id!r}")
        return jsonable(j)

    @r.get("/view/{name}", response_class=PlainTextResponse,
           summary="A console panel drawn as ANSI text at ?width= (for `sigint --connect`)")
    def view(who: Reader, name: str, width: Annotated[int, Query(ge=40, le=400)] = 120, id: str | None = None,
             target: str | None = None, tab: str | None = None, mode: str | None = None, scores: bool | None = None,
             detector: int | None = None, window: int | None = None, tune: int | None = None,
             height: int | None = None, keys: bool | None = None, assets: bool | None = None,
             project: Project = None):
        no_file(who, target)
        p = {k: v for k, v in {"id": id, "target": target, "tab": tab, "mode": mode, "scores": scores,
                               "detector": detector, "window": window, "tune": tune, "height": height,
                               "keys": keys, "assets": assets, "project": project}.items() if v is not None}
        return ansi(guard(ops.view, name, width, **p), width)

    return r
