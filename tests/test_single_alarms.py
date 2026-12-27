"""One alarm added, changed and removed on its own, beside a site's setup (areed145/relay#199)."""

from __future__ import annotations

import re
import urllib.error
from typing import Any

import pandas as pd
import pytest
from test_ops_os import _house
from test_setups import COLD, GUEST, ROOM, _down, _setups

from sigint.alarm_records import AlarmBook
from sigint.events import EventLog
from sigint.runner import Runner
from sigint.setups import Stale, alarm_book

DAMP = {"place": "ha_area=lake/bedroom", "role": "temperature", "limit": {"high": 80, "on_delay": "10min"},
        "summary": "The bedroom is hot", "response": "Open a window", "respond_within": "2h"}  # fmt: skip


@pytest.fixture
def state(tmp_path, monkeypatch) -> str:
    monkeypatch.setenv("LATTICE_URL", "http://lattice")
    monkeypatch.delenv("SIGINT_ALARMS", raising=False)
    return f"sqlite:///{tmp_path}/s.db"


class _Historian:
    name = "fake"

    def __init__(self, value: float) -> None:
        self.value = value

    def read(self, tags: list[str], start: Any, end: Any) -> pd.DataFrame:
        idx = pd.date_range(start, end, freq="1min")
        return pd.DataFrame(dict.fromkeys(tags, self.value), index=idx)


def test_an_alarm_is_added_changed_and_removed_without_touching_the_site(state):
    s = _setups(state)
    s.put("lake", {"assets": [ROOM], "records": [COLD]})
    site, bedroom = s.get("lake"), s.registry.get("bedroom").to_dict()
    got = s.put_alarm("bedroom-hot", DAMP)
    assert (got["changed"], got["version"], got["status"], got["class"], got["entity"]) == (True, 1, "active", "alarm", "room")
    assert got["alarm"] == DAMP and got["warnings"] == [] and (got["name"], got["unit"], got["site"]) == ("Bedroom", None, "lake")
    assert got["tag"] == next(iter(s.registry.get("alarm-bedroom-hot").tags.values()))
    got = s.put_alarm("bedroom-hot", DAMP | {"limit": {"high": 85}}, version=1)
    assert got["version"] == 2 and s.registry.get("alarm-bedroom-hot").setpoints == {"temperature": {"high": 85, "holds": True}}
    assert [a["id"] for a in _setups(state).alarms()] == ["bedroom-hot"]  # after a restart too
    s.remove_alarm("bedroom-hot", 2)
    assert s.alarms() == [] and s.registry.get("alarm-bedroom-hot").dropped
    assert s.get("lake") == site and s.registry.get("bedroom").to_dict() == bedroom


def test_sending_the_site_again_leaves_the_alarm(state):
    s = _setups(state)
    s.put("lake", {"assets": [ROOM], "records": [COLD]})
    s.put_alarm("bedroom-hot", DAMP)
    s.put("lake", {"assets": [ROOM], "records": [COLD]})
    s.put("lake", {"assets": [GUEST]})
    s.sync()
    assert [x.site for x in s.all()] == ["lake"]  # it is no site's setup
    s.remove("lake")
    assert s.alarm("bedroom-hot")["status"] == "active"


def test_a_stale_change_is_refused_and_the_same_one_again_is_not(state):
    s = _setups(state)
    s.put_alarm("bedroom-hot", DAMP)
    with pytest.raises(Stale, match="already there.*at 1"):
        s.put_alarm("bedroom-hot", DAMP | {"summary": "Hot"})
    s.put_alarm("bedroom-hot", DAMP | {"summary": "Hot"}, version=1)
    for dry in (True, False):
        with pytest.raises(Stale, match="at version 2, not 1"):
            s.put_alarm("bedroom-hot", DAMP | {"summary": "Too hot"}, version=1, dry_run=dry)
    with pytest.raises(Stale, match="at version 2"):
        s.remove_alarm("bedroom-hot", 1)
    again = s.put_alarm("bedroom-hot", DAMP | {"summary": "Hot"}, version=1)  # its answer was lost, so it was sent twice
    assert not again["changed"] and again["version"] == 2
    s.remove_alarm("bedroom-hot", 2)
    with pytest.raises(Stale, match="isn't there"):
        s.put_alarm("bedroom-hot", DAMP, version=2)
    with pytest.raises(KeyError):
        s.remove_alarm("bedroom-hot", 2)


def test_a_check_changes_nothing(state):
    s = _setups(state)
    assert s.put_alarm("bedroom-hot", DAMP, dry_run=True)["changed"]
    assert s.alarms() == [] and s.registry.all() == []


@pytest.mark.parametrize(
    "change",
    [
        {"place": None},
        {"entity": "ha_device=lake/x"},
        {"role": None},
        {"role": "humidity"},  # the room has no such sensor
        {"place": "ha_area=lake/nowhere"},
        {"limit": None},
        {"limit": {}},
        {"limit": {"on_delay": "10min"}},
        {"limit": {"low": 80, "high": 60}},
        {"limit": {"high": "80"}},
        {"limit": {"high": 80, "on_delay": 10}},
        {"limit": {"high": 80, "silent_after": "6h"}},
        {"limit": 80},
        {"silent_after": "6h"},  # with the limit it has: two things wrong and one record
        {"limit": None, "silent_after": "soon"},
        {"limit": None, "silent_after": ""},  # a field left blank: it would watch nothing and look active
        {"limit": None, "silent_after": " "},
        {"summary": "  "},
        {"response": "  ", "class": "alarm"},
        {"limit": None, "forecast": {"high": 80}},
        {"summary": ""},
        {"summary": None},
        {"summary": "{asset"},
        {"consequence_level": "bad"},
        {"respond_within": "soon"},
        {"response": "", "class": "alarm"},
        {"colour": "red"},
        {"where": "zha"},
        {"namespace": 5},
    ],
)
def test_an_alarm_that_cant_work_is_refused(state, change):
    s = _setups(state)
    for dry in (True, False):
        with pytest.raises(ValueError):
            s.put_alarm("bedroom-hot", DAMP | change, dry_run=dry)
    assert s.alarms() == [] and s.registry.all() == []


def test_an_id_is_one_word_and_is_nobody_elses(state, tmp_path):
    s = _setups(state)
    for bad in ("Hot Room", "a:b", ""):
        with pytest.raises(ValueError):
            s.put_alarm(bad, DAMP)
    s.put("lake", {"assets": [ROOM], "records": [COLD]})
    with pytest.raises(LookupError, match="already in lake's setup"):
        s.put_alarm("room-cold", DAMP)
    s.put_alarm("bedroom-hot", DAMP)
    with pytest.raises(LookupError, match="already in the alarm 'bedroom-hot'"):
        s.put("lake", {"records": [COLD | {"id": "bedroom-hot"}]})
    with pytest.raises(LookupError, match="already in the alarm 'bedroom-hot'"):
        s.put("lake", {"assets": [ROOM | {"id": "alarm-bedroom-hot"}]})


def test_nothing_is_saved_while_lattice_cant_be_read(state):
    s = _setups(state, _down)
    with pytest.raises(ConnectionError, match="Lattice can't be read"):
        s.put_alarm("bedroom-hot", DAMP)

    def gone(url: str) -> Any:
        raise urllib.error.HTTPError(url, 404, "Not Found", None, None)  # type: ignore[arg-type]

    s = _setups(state, gone)
    with pytest.raises(ValueError, match="Lattice has no lt-gone"):
        s.put_alarm("bedroom-hot", DAMP | {"place": None, "entity": "lt-gone"})
    assert s.alarms() == []


def test_its_own_record_speaks_for_it_whatever_the_file_says(state, tmp_path):
    f = tmp_path / "alarms.yaml"
    f.write_text("records: [{id: any-temperature, match: {monitor: 'limits:temperature'}}]")
    s = _setups(state)
    book = AlarmBook.load(str(f))
    s.books = lambda: [book]
    s.put("lake", {"assets": [ROOM]})
    s.put_alarm("bedroom-hot", DAMP)
    for b in (book, alarm_book(state, str(f))):  # the one in use, and one opened after
        assert b.classify(asset="alarm-bedroom-hot", monitor="limits:temperature")["record"] == "bedroom-hot"
        assert b.classify(asset="bedroom", monitor="limits:temperature")["record"] == "any-temperature"
    s.remove_alarm("bedroom-hot", 1)
    assert {r.id for r in book.records} == {"any-temperature"}


@pytest.mark.parametrize(
    ("wrong", "monitor"),
    [
        ({"limit": {"high": 80, "on_delay": "10min"}}, "limits:temperature"),
        ({"limit": None, "silent_after": "1h"}, "silent:temperature"),
        ({"limit": None, "forecast": {"high": 80, "horizon": "6h"}}, "forecast:temperature"),
    ],
)
def test_each_kind_is_watched_and_judged_by_its_record(state, wrong, monitor):
    s = _setups(state)
    s.put_alarm("bedroom-hot", DAMP | wrong)
    a = s.registry.get("alarm-bedroom-hot")
    assert monitor in a.watching() and a.status == "active"
    assert alarm_book(state).classify(asset=a.id, monitor=monitor)["record"] == "bedroom-hot"


def test_it_goes_off_and_taking_it_away_closes_what_is_open(state):
    s = _setups(state)
    s.put_alarm("bedroom-hot", DAMP)
    events = EventLog.from_url(state)
    r = Runner(s.registry, s.monitors, _Historian(90.0), events=events)
    now = pd.Timestamp.now(tz="UTC").floor("min")
    r.run_once(now=now)
    [e] = events.query(open_only=True)
    assert (e.asset, e.monitor, e.entity) == ("alarm-bedroom-hot", "limits:temperature", "room")
    s.remove_alarm("bedroom-hot", 1)
    r.run_once(now=now + pd.Timedelta("5min"))
    assert events.query(open_only=True) == []


def test_an_alarm_that_watches_something_else_starts_afresh(state):
    """What is open on the bedroom says nothing about the guest room, and must not be told as cleared."""
    s = _setups(state)
    s.put_alarm("hot", DAMP)
    events = EventLog.from_url(state)
    r = Runner(s.registry, s.monitors, _Historian(90.0), events=events)
    now = pd.Timestamp.now(tz="UTC").floor("min")
    r.run_once(now=now)
    s.put_alarm("hot", DAMP | {"place": "ha_area=lake/guest_bedroom"}, version=1)
    r.run_once(now=now + pd.Timedelta("5min"))
    assert [(e.entity, e.asset) for e in events.query(open_only=True)] == [("guest", "alarm-hot.2")]
    [old] = [e for e in events.query() if not e.open]
    assert old.entity == "room" and old.close_reason == "monitor_removed"
    s.remove_alarm("hot", 2)
    assert s.put_alarm("hot", DAMP)["version"] == 3  # so nobody who last saw version 1 can change this one
    r.run_once(now=now + pd.Timedelta("10min"))
    assert [(e.entity, e.asset) for e in events.query(open_only=True)] == [("room", "alarm-hot.3")]
    s.put_alarm("hot", DAMP | {"limit": {"high": 85}}, version=3)  # the same thing: its alert goes on
    r.run_once(now=now + pd.Timedelta("15min"))
    assert [e.asset for e in events.query(open_only=True)] == ["alarm-hot.3"]


def test_an_open_alert_that_becomes_an_alarm_is_news(state):
    s = _setups(state)
    s.put_alarm("hot", DAMP | {"response": " "})
    assert s.alarm("hot")["class"] == "notice"
    events = EventLog.from_url(state)
    r = Runner(s.registry, s.monitors, _Historian(90.0), events=events)
    now = pd.Timestamp.now(tz="UTC").floor("min")
    r.run_once(now=now)
    [before] = events.query(open_only=True)
    s.put_alarm("hot", DAMP, version=1)
    r.run_once(now=now + pd.Timedelta("5min"))
    [after] = events.query(open_only=True)
    assert after.id != before.id


def test_an_alarm_whose_thing_is_gone_says_so(state):
    house = _house()
    s = _setups(state, house)
    s.put_alarm("hot", DAMP)
    house.things.pop("room")
    house.rels = [r for r in house.rels if "room" not in r[1:]]
    s.sync()
    got = s.alarm("hot")
    assert got["status"] == "paused" and "no longer in Lattice" in got["note"]
    assert s.status() == {"sites": 0, "alarms": 1, "errors": 1}


def test_a_paused_alarm_stays_paused_when_it_watches_something_else(state):
    s = _setups(state)
    s.put_alarm("hot", DAMP)
    s.registry.set_status("alarm-hot", "paused")
    assert s.put_alarm("hot", DAMP | {"place": "ha_area=lake/guest_bedroom"}, version=1)["status"] == "paused"


def test_the_routes(state, monkeypatch):
    from fastapi.testclient import TestClient

    from sigint.headless import build

    monkeypatch.setenv("SIGINT_API_KEY", "k3y")
    h = build(state)
    h.ops.setups.fetch = _house()
    c = TestClient(h.app)
    assert c.put("/ops/alarms/bedroom-hot", json=DAMP).status_code == 401
    c.headers["X-API-Key"] = "k3y"
    assert c.put("/ops/alarms/bedroom-hot?dry_run=true", json=DAMP).json()["priority"] == "normal"
    assert c.get("/ops/alarms").json() == []
    assert c.put("/ops/alarms/bedroom-hot", json=DAMP).json()["version"] == 1
    assert c.get("/ops/alarms/bedroom-hot").json()["alarm"] == DAMP
    assert [a["id"] for a in c.get("/ops/alarms").json()] == ["bedroom-hot"] and c.get("/ops/setups").json() == []
    assert c.get("/health/scheduler").json()["setups"] == {"sites": 0, "alarms": 1, "errors": 0}
    warm = DAMP | {"limit": {"high": 85}, "class": "notice"}
    assert c.put("/ops/alarms/bedroom-hot", json=warm).status_code == 409
    assert c.put("/ops/alarms/bedroom-hot?version=1", json=warm).json()["class"] == "notice"
    assert c.put("/ops/alarms/bedroom-hot?version=2", json=DAMP | {"limit": {"hi": 1}}).status_code == 422
    h.ops.setups.fetch = _down
    h.ops.setups._readers.clear()
    assert c.put("/ops/alarms/bedroom-hot?version=2", json=DAMP).status_code == 502
    assert c.delete("/ops/alarms/bedroom-hot").status_code == 422  # it has to say which version
    assert c.delete("/ops/alarms/bedroom-hot?version=1").status_code == 409
    assert c.delete("/ops/alarms/bedroom-hot?version=2").status_code == 200
    assert c.get("/ops/alarms/bedroom-hot").status_code == 404


class _Settles:
    """A sensor that reports only when its reading changes: it warms up, says so once, and stays there."""

    name = "fake"

    def __init__(self, until: pd.Timestamp) -> None:
        at = pd.DatetimeIndex([until - pd.Timedelta("3h"), until - pd.Timedelta("20min")])
        self.data = pd.Series([70.0, 85.0], index=at)

    def read(self, tags: list[str], start: Any, end: Any) -> pd.DataFrame:
        return pd.DataFrame(dict.fromkeys(tags, self.data[(self.data.index > start) & (self.data.index <= end)]))


@pytest.mark.parametrize("limit", [{}, {"holds": True}], ids=["as a form sends it", "holds"])
def test_a_reading_that_passes_the_limit_and_settles_alarms_after_its_delay(state, limit):
    s, sent = _setups(state), []

    class Sink:
        def send(self, a: Any) -> None:
            sent.append((a.transition, now))

    until = pd.Timestamp.now(tz="UTC").floor("min")
    alarm = DAMP | {"limit": DAMP["limit"] | limit}
    s.put_alarm("bedroom-hot", alarm)
    assert s.alarm("bedroom-hot")["alarm"] == alarm  # as it was sent
    r = Runner(s.registry, s.monitors, _Settles(until), events=EventLog.from_url(state, sinks=[Sink()]))
    for now in pd.date_range(until - pd.Timedelta("30min"), until, freq="5min"):
        r.run_once(now=now)
    assert sent == [("open", until - pd.Timedelta("10min"))]  # 10 minutes after it went above, though it said nothing more


def test_an_alarm_saved_before_a_limit_held_holds_after_an_update(state, monkeypatch):
    with monkeypatch.context() as m:
        for name in ("single_alarms", "setups"):
            m.setattr(f"sigint.{name}.lasting", lambda limit: limit)  # as it was
        s = _setups(state)
        s.put_alarm("bedroom-hot", DAMP)
        assert not s.registry.get("alarm-bedroom-hot").holds()
    after = _setups(state)
    after.sync()
    got = after.registry.get("alarm-bedroom-hot")
    assert got.status == "active" and got.holds()
    assert (after.alarm("bedroom-hot")["version"], after.alarm("bedroom-hot")["alarm"]) == (1, DAMP)


@pytest.mark.parametrize("after", [90.0, 70.0], ids=["still hot", "cooled"])
def test_an_alert_that_is_open_when_a_limit_starts_to_hold_goes_on(state, monkeypatch, after):
    alarm, sent = DAMP | {"limit": {"high": 80, "on_delay": "2h"}}, []

    class Sink:
        def send(self, a: Any) -> None:
            sent.append(a.transition)

    def run(value: float) -> Runner:
        s = _setups(state)
        s.sync() if s.alarms() else s.put_alarm("bedroom-hot", alarm)
        return Runner(s.registry, s.monitors, _Historian(value), events=EventLog.from_url(state, sinks=[Sink()]))

    start = pd.Timestamp.now(tz="UTC").floor("min")
    with monkeypatch.context() as m:
        for name in ("single_alarms", "setups"):
            m.setattr(f"sigint.{name}.lasting", lambda limit: limit)  # as it was
        r = run(90.0)
        for now in pd.date_range(start, periods=11, freq="15min"):
            r.run_once(now=now)
    assert sent == ["open"]
    r = run(after)
    for now in pd.date_range(start + pd.Timedelta("165min"), periods=12, freq="15min"):
        r.run_once(now=now)
    assert sent == (["open"] if after == 90 else ["open", "close"])


def test_an_infinite_reading_is_no_reading(state):
    s = _setups(state)
    s.put_alarm("bedroom-hot", DAMP | {"limit": {"high": 80}})
    log = EventLog.from_url(state)
    Runner(s.registry, s.monitors, _Historian(float("inf")), events=log).run_once(now=pd.Timestamp.now(tz="UTC").floor("min"))
    assert log.query() == []


def test_an_agent_reads_events_and_alarms_as_the_http_api_gives_them(state):
    """#152: over MCP, what is wrong now, why, and what is watched for."""
    pytest.importorskip("mcp")
    pytest.importorskip("fastapi")
    import anyio
    from fastapi.testclient import TestClient
    from mcp.server.mcpserver.exceptions import ToolError

    from sigint.headless import build
    from sigint.service.core import MonitorService
    from sigint.service.mcp_server import build_server

    s = _setups(state)
    s.put("lake", {"assets": [ROOM], "records": [COLD]})
    s.put_alarm("bedroom-hot", DAMP)
    Runner.from_url(state, _Historian(90.0), workers=1, every="10min").run_once(now=pd.Timestamp("2026-12-24T12:00Z"))
    app = build(state)
    http, server = TestClient(app.app), build_server(MonitorService(state), app.ops)

    def tool(name: str, **args: Any) -> Any:
        async def call() -> Any:
            return await server.call_tool(name, args)

        got = anyio.run(call)
        got = got[1] if isinstance(got, tuple) else got.structured_content
        return got["result"] if set(got) == {"result"} else got

    events = tool("list_events", open_only=True)
    assert events["more"] is False
    events = events["events"]
    assert events and events == http.get("/ops/events", params={"open": True}).json()
    one = events[0]["id"]
    assert tool("event_info", event_id=one) == http.get(f"/ops/events/{one}").json()
    said = http.get(f"/ops/events/{one}/explain")  # there is no data to chart here, and both say so
    assert said.status_code == 409
    with pytest.raises(ToolError, match=re.escape(said.json()["detail"])):
        tool("explain_event", event_id=one)
    assert [a["id"] for a in tool("list_alarms")] == ["bedroom-hot"] and tool("list_alarms") == http.get("/ops/alarms").json()
    assert tool("alarm_info", alarm_id="bedroom-hot") == http.get("/ops/alarms/bedroom-hot").json()
    assert tool("list_site_alarms") and tool("list_site_alarms") == http.get("/ops/site-alarms").json()
    for name, what in (("event_info", "event_id"), ("explain_event", "event_id"), ("alarm_info", "alarm_id")):
        with pytest.raises(ToolError, match="no (event|alarm) 'x'"):
            tool(name, **{what: "x"})
