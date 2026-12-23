"""When an alarm that isn't saved would have gone off in the past (areed145/relay#198)."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
import pytest
from test_ops_os import _house
from test_setups import _down, _setups
from test_single_alarms import DAMP

from sigint import tryout
from sigint.events import EventLog
from sigint.runner import Runner

END = pd.Timestamp("2026-12-21 00:00", tz="UTC")
TAG = "lake/sensor.bedroom"


@pytest.fixture
def state(tmp_path, monkeypatch) -> str:
    monkeypatch.setenv("LATTICE_URL", "http://lattice")
    monkeypatch.delenv("SIGINT_ALARMS", raising=False)
    return f"sqlite:///{tmp_path}/s.db"


def _week(**spans: tuple[str, str, float]) -> pd.Series:
    """Eight days a minute apart at about 70, with each span at a value of its own."""
    idx = pd.date_range(END - pd.Timedelta("8D"), END, freq="1min")
    s = pd.Series(70 + np.sin(np.arange(len(idx)) / 200), index=idx)
    for a, b, v in spans.values():
        s[(s.index >= pd.Timestamp(a, tz="UTC")) & (s.index < pd.Timestamp(b, tz="UTC"))] = v
    return s


class _Source:
    name = "fake"

    def __init__(self, s: pd.Series, last: bool = False) -> None:
        self.s, self.reads = s, 0
        if last:
            self.last = lambda tags, before, after=None: s[s.index < before].tail(1).to_frame(TAG)

    def read(self, tags: list[str], start: Any, end: Any) -> pd.DataFrame:
        self.reads += 1
        return self.s[(self.s.index >= start) & (self.s.index <= end)].to_frame(TAG)


HOT = {
    "long": ("2026-12-18 06:00", "2026-12-18 08:00", 90.0),
    "short": ("2026-12-19 06:00", "2026-12-19 06:05", 90.0),  # over before its delay
    "twice": ("2026-12-20 01:00", "2026-12-20 02:00", 95.0),
    "again": ("2026-12-20 02:20", "2026-12-20 03:00", 95.0),  # within the gap that is one event
}


def _live(state: str, alarm: dict[str, Any], source: _Source, since: str = "3D", end: pd.Timestamp = END) -> list[Any]:
    """When the live alarm opens an alert over the same stretch, and the start of the event it is about."""
    s, sent = _setups(state), []

    class Sink:
        def send(self, a: Any) -> None:
            if a.transition == "open":
                sent.append((now.isoformat(), pd.Timestamp(a.start).isoformat()))

    s.put_alarm("hot", alarm)
    a = s.registry.get("alarm-hot")
    start = END - pd.Timedelta(since)
    a.watched_since = a.created = start.timestamp()
    s.registry.put(a)
    r = Runner(s.registry, s.monitors, source, events=EventLog.from_url(state, sinks=[Sink()]))
    for now in pd.date_range(start, END, freq="15min")[1:]:
        r.run_once(now=now)
    return sent


@pytest.mark.parametrize(
    ("alarm", "source", "n"),
    [
        (DAMP, _Source(_week(**HOT)), 3),
        (DAMP | {"limit": {"high": 80, "on_delay": "10min", "holds": False}}, _Source(_week(**HOT)), 3),
        (DAMP | {"limit": {"high": 80, "on_delay": "10min", "holds": True}}, _Source(_week(**HOT)[::7], last=True), 3),
        (DAMP | {"limit": None, "silent_after": "3h"},
         _Source(_week()[lambda s: (s.index < "2026-12-19 00:00+00:00") | (s.index > "2026-12-19 09:00+00:00")]), 1),
    ],
)  # fmt: skip
def test_it_says_what_the_live_alarm_would_have_sent(state, alarm, source, n):
    got = _setups(state).try_alarm(alarm, source, since="3D", until=END)
    live = _live(state, alarm, source)
    assert [t["at"] for t in got["times"]] == [at for at, _ in live] and len(live) == n
    # one that opens again is the same event live, so its alert says when that began; here it is when it came back
    assert all(t["start"] == start or t["start"].startswith("2026-12-20T02:2") for t, (_, start) in zip(got["times"], live))
    assert all(t["end"] and t["at"] >= t["start"] for t in got["times"])


def test_one_that_comes_and_goes_has_each_stretch(state):
    """Two bursts between two runs are one event, which closes and opens again in the one run."""
    day = "2026-12-19 "
    s = _week(
        a=(day + "06:01", day + "06:04", 90.0), b=(day + "06:08", day + "06:20", 90.0), c=(day + "07:01", day + "07:20", 90.0)
    )
    alarm = DAMP | {"limit": {"high": 80}}
    got = _setups(state).try_alarm(alarm, _Source(s), since="3D", until=END)["times"]
    want = [("06:15", "06:01", "06:04"), ("06:15", "06:08", "06:20"), ("07:15", "07:01", "07:20")]
    assert [tuple(t[k][11:16] for k in ("at", "start", "end")) for t in got] == want
    assert [t["at"] for t in got] == [at for at, _ in _live(state, alarm, _Source(s))]


@pytest.mark.parametrize("holds", [True, False])
@pytest.mark.parametrize("seed", range(6))
def test_the_runs_it_skips_change_nothing(state, monkeypatch, seed, holds):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(END - pd.Timedelta("4D"), END, freq=["1min", "10min", "17min"][seed % 3])
    s = pd.Series(70.0, index=idx)[rng.random(len(idx)) > 0.1 * (seed % 2)]
    for at, hours in zip(rng.uniform(0, 90, 6), rng.exponential(5, 6), strict=True):
        a = idx[0] + pd.Timedelta(hours=at)
        s[(s.index >= a) & (s.index < a + pd.Timedelta(hours=hours))] = 90
    alarm = DAMP | {"limit": {"high": 80, "on_delay": ["0min", "10min", "2h"][seed // 2], "holds": holds}}
    quick = _setups(state).try_alarm(alarm, _Source(s), since="2D", until=END)
    monkeypatch.setattr("sigint.tryout._busy", lambda v, limit, start, runs: np.ones(len(runs), bool))
    monkeypatch.setattr("sigint.tryout._steady", lambda v, limit, start, runs, step: np.zeros(len(runs), bool))
    assert quick == _setups(state).try_alarm(alarm, _Source(s), since="2D", until=END) and quick["times"]


def test_runs_are_on_the_clock_and_one_try_at_a_time(state, monkeypatch):
    s = _week()[lambda x: (x.index <= "2026-12-19 00:00+00:00") | (x.index > "2026-12-19 03:05+00:00")]
    quiet = DAMP | {"limit": None, "silent_after": "3h"}
    for off in ("0min", "2min", "7min"):
        got = _setups(state).try_alarm(quiet, _Source(s), since="3D", until=END - pd.Timedelta(off))
        assert [t["at"][:16] for t in got["times"]] == ["2026-12-19T03:00"]
    monkeypatch.setattr("sigint.tryout.WAIT", 0.01)
    with tryout._turn, pytest.raises(LookupError, match="another alarm"):
        _setups(state).try_alarm(DAMP, _Source(s), until=END)


def test_a_week_is_tried_at_the_live_pace_unless_too_much_happened(state, monkeypatch):
    """At 5 minutes a week has 2,016 runs, of which few have something to judge. An alert is then as late as live, not later."""
    source = _Source(_week(a=("2026-12-19 06:01", "2026-12-19 08:00", 90.0)))
    alarm = DAMP | {"limit": {"high": 80, "on_delay": "5min"}}
    got = _setups(state).try_alarm(alarm, source, until=END, every="5min")
    assert got["every_s"] == 300 and [t["at"][:16] for t in got["times"]] == ["2026-12-19T06:10"]
    monkeypatch.setattr("sigint.tryout.MOST_LIVE", 5)  # seen on the way: past the limit all week, with a reading an hour
    sparse = _Source(pd.Series(90.0, index=pd.date_range(END - pd.Timedelta("8D"), END, freq="1h")))
    got = _setups(state).try_alarm(alarm, sparse, until=END, every="5min")
    assert got["every_s"] == 900 and len(got["times"]) == 1


def test_a_door_last_heard_of_long_ago_is_asked_for_once(state):
    source, asked = _Source(pd.Series([1.0], index=[END - pd.Timedelta("40D")])), []

    def last(tags: list[str], before: Any, after: Any = None) -> pd.DataFrame:
        asked.append(before)
        return source.s[source.s.index < before].to_frame(TAG)

    source.last = last
    door = DAMP | {"limit": {"high": 0.5, "on_delay": "10min", "holds": True}}
    assert len(_setups(state).try_alarm(door, source, until=END)["times"]) == 1 and len(asked) == 1


def test_a_trend_is_tried_too(state):
    s = _week()
    ramp = (s.index >= "2026-12-19 00:00+00:00") & (s.index < "2026-12-19 12:00+00:00")
    s[ramp] = np.linspace(70, 79, ramp.sum())
    alarm = DAMP | {"limit": None, "forecast": {"high": 80, "horizon": "3h", "on_delay": "15min"}}
    got = _setups(state).try_alarm(alarm, _Source(s), since="3D", until=END)
    assert got["times"] and got["times"][0]["start"].startswith("2026-12-19")


def test_what_was_open_before_and_what_still_is(state):
    source = _Source(_week(a=("2026-12-13 20:00", "2026-12-14 04:00", 90.0), b=("2026-12-20 22:00", "2026-12-22 00:00", 90.0)))
    first, last = _setups(state).try_alarm(DAMP, source, until=END)["times"]
    assert first["end"].startswith("2026-12-14T04:00") and last["end"] is None  # it is still going on


def test_nothing_is_saved_or_sent(state):
    s = _setups(state)
    week = _week(**HOT)
    week.iloc[-50] = np.inf  # not a number that JSON has
    got = s.try_alarm(DAMP, _Source(week), until=END)
    assert s.alarms() == [] and s.registry.all() == [] and s._readers == {} and s.monitors.keys() == []
    assert EventLog.from_url(state).all() == []
    assert (got["class"], got["priority"]) == ("alarm", "normal")
    r = got["readings"]
    assert r["count"] == 7 * 24 * 60 + 1 and len(r["drawn"]) <= 301 and max(hi for _, _, hi in r["drawn"]) == 95


def test_little_or_no_past_is_said(state):
    few = _setups(state).try_alarm(DAMP, _Source(_week()[-60:]), until=END)
    assert few["times"] == [] and few["readings"]["count"] == 60 and few["readings"]["first"].startswith("2026-12-20T23")
    none = _setups(state).try_alarm(DAMP, _Source(_week()[:0]), until=END)
    assert none["readings"] == {"count": 0, "first": None, "last": None, "unit": None, "drawn": []}


@pytest.mark.parametrize("wrong", [{}, {"limit": None, "silent_after": "3h"}])
def test_no_past_at_all_is_said_at_any_moment(state, wrong):
    """The time now has a fraction of a second, which an empty index kept in whole seconds can't be searched for."""
    from sigint.connectors.influx import parse_csv

    class Nothing:
        name = "influx"

        def read(self, tags: list[str], start: Any, end: Any) -> pd.DataFrame:
            return parse_csv("", tags)

    got = _setups(state).try_alarm(DAMP | wrong, Nothing(), until=END + pd.Timedelta("123456us"))
    assert got["readings"]["count"] == 0 and len(got["times"]) == (1 if wrong else 0)


def test_what_cant_be_tried_is_refused(state):
    s = _setups(state)
    for bad in ("soon", "7", "0D", "60D", "", "100ns"):
        with pytest.raises(ValueError, match="since"):
            s.try_alarm(DAMP, _Source(_week()), since=bad, until=END)
    with pytest.raises(ValueError):
        s.try_alarm(DAMP | {"limit": {}}, _Source(_week()), until=END)

    with pytest.raises(ValueError, match="can't be watched"):
        s.try_alarm(
            DAMP | {"limit": None, "forecast": {"high": 80, "horizon": "3h", "window": "1ns"}}, _Source(_week()), until=END
        )

    class Broken(_Source):
        def read(self, *a: Any) -> pd.DataFrame:
            raise TimeoutError("slow")

    with pytest.raises(ConnectionError, match="historian can't be read"):
        s.try_alarm(DAMP, Broken(_week()), until=END)
    with pytest.raises(ConnectionError, match="Lattice"):
        _setups(state, _down).try_alarm(DAMP, _Source(_week()), until=END)


def test_the_route(state, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from sigint.headless import build

    monkeypatch.delenv("SIGINT_API_KEY", raising=False)
    h = build(state)
    h.ops.setups.fetch = _house()
    assert TestClient(h.app).post("/ops/alarms/try", json=DAMP).status_code == 409  # it reads no historian
    _week(**HOT).rename_axis("timestamp").to_frame(TAG).to_csv(tmp_path / "d.csv")
    h = build(state, source=f"file:{tmp_path}/d.csv")
    h.ops.setups.fetch, h.ops.now = _house(), END
    c = TestClient(h.app)
    assert len(c.post("/ops/alarms/try?since=7D", json=DAMP).json()["times"]) == 3
    assert c.post("/ops/alarms/try?since=99D", json=DAMP).status_code == 422
    assert c.get("/ops/alarms").json() == []


def test_a_burst_that_was_over_before_isnt_the_start(state):
    """Two bursts just before the first run: only the one that is still going is sent, so its start is its own."""
    since = END - pd.Timedelta("1D")
    s = _week()
    for a, b in ((-50, -45), (-5, 40)):
        s[(s.index >= since + pd.Timedelta(minutes=a)) & (s.index < since + pd.Timedelta(minutes=b))] = 90
    alarm = DAMP | {"limit": {"high": 80}}
    [got] = _setups(state).try_alarm(alarm, _Source(s), since="1D", until=END)["times"]
    assert got["start"].startswith("2026-12-19T23:55") and got["end"].startswith("2026-12-20T00:40")


def test_what_a_thing_has_to_watch(state):
    both = pd.DataFrame({TAG: _week(), f"{TAG}_occupancy": float("nan")})
    both.iloc[-3000, 1] = 1.0  # last heard of two days ago

    class Source:
        name = "fake"

        def read(self, tags: list[str], start: Any, end: Any) -> pd.DataFrame:
            return both[(both.index >= start) & (both.index <= end)][tags]

        def last(self, tags: list[str], before: Any, after: Any = None) -> pd.DataFrame:
            older = pd.DataFrame({t: [0.5] for t in tags}, index=[END - pd.Timedelta("9D")])  # under another unit
            return pd.concat([both[both.index < before][tags].dropna().tail(1), older])

    s, d1 = _setups(state), "ha_device=lake/x"
    s.fetch.things["d1"] = ("device", "lake/Bedroom Sensor", {}, {"ha_device": "lake/x"})
    got = s.readings(d1, Source(), now=END)
    assert got["name"] == "lake/Bedroom Sensor" and got["site"] == "lake"
    occupancy, temperature = got["readings"]
    assert (occupancy["role"], occupancy["now"], occupancy["steps"]) == ("occupancy", 1.0, True)
    assert occupancy["low"] is None and got["note"] is None  # it said nothing in the last day
    assert (temperature["role"], temperature["steps"]) == ("temperature", False)
    assert 69 <= temperature["low"] <= temperature["now"] <= temperature["high"] <= 71
    assert all(r["now"] is None and r["steps"] is None for r in s.readings(d1)["readings"])  # no historian
    broken = s.readings(d1, object(), now=END)
    assert len(broken["readings"]) == 2 and "historian can't be read" in broken["note"]
    assert s.registry.all() == [] and s._readers == {}
    with pytest.raises(KeyError, match="no single entity"):
        s.readings("ha_device=lake/y")
    with pytest.raises(ConnectionError, match="Lattice"):
        _setups(state, _down).readings(d1)


def test_a_things_readings_are_found_as_its_sites_setup_finds_them(state, monkeypatch):
    from fastapi.testclient import TestClient

    from sigint.headless import build

    monkeypatch.delenv("SIGINT_API_KEY", raising=False)
    asked = []

    def house(url: str) -> Any:
        asked.append(url)
        if "/neighbors" in url:
            return {"entities": [], "relations": []}
        return {"id": "lt-1", "name": "Pump", "attributes": {"measures": "flow", "device_class": "x"},
                "members": [{"identifiers": [["tag", "field/P1.PV"], ["ha_entity", "lake/sensor.p1"]]}]}  # fmt: skip

    h = build(state)
    h.ops.setups.fetch = house
    c = TestClient(h.app)
    assert c.get("/ops/readings?entity=lt-1").json()["readings"][0]["tag"] == "lake/sensor.p1"
    h.ops.setups.put("lake", {"tag_scheme": "tag", "assets": []})  # in the namespace that is meant when none is named
    assert c.get("/ops/readings?entity=lt-1").json()["readings"][0]["tag"] == "field/P1.PV"
    h.ops.setups.put("field", {"namespace": "wells", "tag_scheme": "tag", "role_attribute": "measures", "assets": []})
    got = c.get("/ops/readings?entity=lt-1&namespace=wells").json()
    assert [(r["role"], r["tag"]) for r in got["readings"]] == [("flow", "field/P1.PV")] and "/ns/wells/" in asked[-1]
    assert (got["tag_scheme"], got["role_attribute"], got["site"]) == ("tag", "measures", "field")
    assert c.get("/ops/readings?entity=lt-1&namespace=wells&tag_scheme=ha_entity").json()["site"] == "lake"
    assert c.get("/ops/readings?entity=").status_code == 422


def test_an_infinite_reading_is_not_past_the_limit(state):
    """The detector doesn't flag it, so the runs around it can't be taken as one."""
    s = pd.Series(90.0, index=pd.date_range(END - pd.Timedelta("8D"), END, freq="1min"))
    s[s.index < END - pd.Timedelta("20h")] = 70
    s.iloc[-600] = np.inf
    alarm = DAMP | {"limit": {"high": 80}}
    quick = _setups(state).try_alarm(alarm, _Source(s), since="1D", until=END)["times"]
    with pytest.MonkeyPatch.context() as m:
        m.setattr("sigint.tryout._steady", lambda v, limit, start, runs, step: np.zeros(len(runs), bool))
        assert quick == _setups(state).try_alarm(alarm, _Source(s), since="1D", until=END)["times"]
