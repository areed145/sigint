"""A draft does nothing and a trial tells nobody, until a person turns the alarm on (areed145/relay#221)."""

from __future__ import annotations

from typing import Any

import pandas as pd
import pytest
from test_setups import _setups
from test_single_alarms import DAMP, _Historian, state  # noqa: F401

from sigint.alerts import CallbackSink
from sigint.events import EventLog
from sigint.runner import Runner
from sigint.setups import Stale, alarm_book


def soon(days: float = 7) -> str:
    return (pd.Timestamp.now(tz="UTC") + pd.Timedelta(days=days)).isoformat()


def _run(s: Any, state: str, value: float = 90.0) -> tuple[Runner, list[tuple[str, str]]]:  # noqa: F811
    heard: list[tuple[str, str]] = []
    sink = CallbackSink(lambda a: heard.append((a.transition, a.details["asset"])))
    return Runner(s.registry, s.monitors, _Historian(value), events=EventLog.from_url(state, sinks=[sink])), heard


WRONG = {
    "limit": {"limit": {"high": 80, "on_delay": "10min", "holds": False}},
    "held": {"limit": {"high": 80, "on_delay": "10min", "holds": True}},
    "silent": {"limit": None, "silent_after": "6h"},
}


@pytest.mark.parametrize("wrong", WRONG)
def test_a_trial_tells_nobody_and_turning_it_on_does(state, wrong):  # noqa: F811
    s = _setups(state)
    alarm = DAMP | WRONG[wrong]
    got = s.put_alarm("hot", alarm | {"stage": "trial", "trial_until": soon()})
    assert (got["stage"], got["status"], got["over"]) == ("trial", "active", False)
    r, heard = _run(s, state)
    now = pd.Timestamp.now(tz="UTC").floor("min")
    if wrong == "silent":
        r.source.read = lambda tags, start, end: pd.DataFrame()
        now += pd.Timedelta("8h")
    r.run_once(now=now)
    [e] = r.events.query(open_only=True)
    assert e.asset == "alarm-hot" and not e.sent and heard == []
    assert s.put_alarm("hot", alarm, version=1)["stage"] == "on"
    r.run_once(now=now + pd.Timedelta("5min"))
    assert heard == [("open", "alarm-hot.2")]  # what is wrong now is news, and the trial's own end isn't
    assert [e.asset for e in r.events.query(open_only=True)] == ["alarm-hot.2"]


@pytest.mark.parametrize("then_on", [False, True])
def test_what_a_trial_owes_the_event_log_is_never_sent(state, monkeypatch, then_on):  # noqa: F811
    s = _setups(state)
    alarm = DAMP | {"limit": DAMP["limit"] | {"holds": False}}  # a monitor's: one that holds is judged again, and owes nothing
    s.put_alarm("hot", alarm | {"stage": "trial", "trial_until": soon()})
    r, heard = _run(s, state)
    now = pd.Timestamp.now(tz="UTC").floor("min")

    def down(plan: str) -> None:
        raise OSError("the event store is down")

    with monkeypatch.context() as m:
        m.setattr(r.events, "commit", down)
        r.run_once(now=now)
    assert r.events.query() == [] and heard == []
    if then_on:
        s.put_alarm("hot", alarm, version=1)
    r.run_once(now=now + pd.Timedelta("5min"))
    r.run_once(now=now + pd.Timedelta("10min"))
    assert heard == ([("open", "alarm-hot.2")] if then_on else [])
    going = [(e.asset, e.sent) for e in r.events.query(open_only=True)]
    assert going == [("alarm-hot.2", True) if then_on else ("alarm-hot", False)]


def test_a_sensor_dead_for_days_is_news_as_soon_as_it_is_on(state):  # noqa: F811
    s = _setups(state)
    alarm = DAMP | WRONG["silent"]
    s.put_alarm("hot", alarm | {"stage": "trial", "trial_until": soon()})
    r, heard = _run(s, state)
    now = pd.Timestamp.now(tz="UTC").floor("min")
    r.run_once(now=now)  # its last reading
    r.source.read = lambda tags, start, end: pd.DataFrame()
    r.run_once(now=now + pd.Timedelta("8D"))
    assert r.events.query(open_only=True) and heard == []
    s.put_alarm("hot", alarm, version=1)
    r.run_once(now=now + pd.Timedelta("8D5min"))
    assert heard == [("open", "alarm-hot.2")]


def test_a_slow_sensor_is_not_called_silent_after_a_paused_trial(state):  # noqa: F811
    s = _setups(state)
    alarm = DAMP | {"limit": None, "silent_after": "2D"}
    s.put_alarm("hot", alarm | {"stage": "trial", "trial_until": soon()})
    r, heard = _run(s, state)
    now = pd.Timestamp.now(tz="UTC").floor("min")
    r.run_once(now=now)
    s.registry.set_status("alarm-hot", "paused")
    later, said = now + pd.Timedelta("4D"), now + pd.Timedelta("4D") - pd.Timedelta("30h")
    r.source.read = lambda tags, start, end: (
        pd.DataFrame(dict.fromkeys(tags, 60.0), index=[said]) if start <= said < end else pd.DataFrame()
    )
    s.put_alarm("hot", alarm, version=1)
    r.run_once(now=later)
    assert heard == []


def test_turning_on_a_paused_trial_starts_it(state):  # noqa: F811
    s = _setups(state)
    s.put_alarm("hot", DAMP | {"stage": "trial", "trial_until": soon()})
    s.registry.set_status("alarm-hot", "paused")
    assert s.put_alarm("hot", DAMP, version=1)["status"] == "active"


def test_a_trial_lists_nothing_from_before_it_began(state):  # noqa: F811
    from sigint.ops import Ops

    s = _setups(state)
    s.put_alarm("hot", DAMP | {"stage": "trial", "trial_until": soon()})
    now = pd.Timestamp.now(tz="UTC").floor("min")
    r, _ = _run(s, state)

    def read(tags: list[str], start: Any, end: Any) -> pd.DataFrame:
        idx = pd.date_range(start, end, freq="1min")
        hot = (idx > now - pd.Timedelta("9h")) & (idx < now - pd.Timedelta("8h"))
        return pd.DataFrame(dict.fromkeys(tags, pd.Series(60.0, idx).mask(hot, 90.0)))

    r.source.read = read
    r.run_once(now=now)
    assert len(r.events.query()) == 1 and Ops(state).alarm("hot")["times"] == []


def test_a_trial_that_clears_or_is_dropped_says_nothing(state):  # noqa: F811
    s = _setups(state)
    s.put_alarm("hot", DAMP | {"stage": "trial", "trial_until": soon()})
    r, heard = _run(s, state)
    now = pd.Timestamp.now(tz="UTC").floor("min")
    r.run_once(now=now)
    r.source.value = 60.0
    r.run_once(now=now + pd.Timedelta("2h"))
    assert [e.open for e in r.events.query()] == [False]
    r.source.value = 90.0
    r.run_once(now=now + pd.Timedelta("5h"))
    assert r.events.query(open_only=True)
    s.remove_alarm("hot", 1)
    r.run_once(now=now + pd.Timedelta("6h"))
    assert not r.events.query(open_only=True) and heard == []
    assert alarm_book(state).kpis(r.events.all())["alarms"] == 0


def test_a_trial_that_is_over_stays_a_trial_until_someone_decides(state, monkeypatch):  # noqa: F811
    s = _setups(state)
    until = soon(1)
    s.put_alarm("hot", DAMP | {"stage": "trial", "trial_until": until})
    real = pd.Timestamp.now
    monkeypatch.setattr(pd.Timestamp, "now", lambda tz=None: real(tz=tz) + pd.Timedelta("2D"), raising=False)
    assert s.alarm("hot")["over"]
    r, heard = _run(s, state)
    r.run_once(now=pd.Timestamp.now(tz="UTC").floor("min"))
    assert r.events.query(open_only=True) and heard == []
    [e] = r.events.query()
    again = s.put_alarm("hot", DAMP | {"stage": "trial", "trial_until": until}, version=1)
    assert not again["changed"]  # the same one again, though its end is past
    longer = s.put_alarm("hot", DAMP | {"stage": "trial", "trial_until": soon(3)}, version=1)
    assert longer["changed"] and not longer["over"] and longer["asset"] == e.asset  # it goes on, with what it has listed


def test_a_draft_may_be_unfinished_and_does_nothing(state):  # noqa: F811
    s = _setups(state)
    got = s.put_alarm("hot", {"stage": "draft", "place": "ha_area=lake/bedroom"})
    assert (got["stage"], got["status"], got["version"]) == ("draft", "draft", 1) and "needs a role" in got["note"]
    s.sync()
    assert s.registry.all() == [] and alarm_book(state).records == []
    r, heard = _run(s, state)
    r.run_once()
    assert r.events.query() == [] and heard == []
    whole = DAMP | {"stage": "draft"}
    assert s.put_alarm("hot", whole, version=1)["note"] == "" and not s.put_alarm("hot", whole, version=1)["changed"]
    assert _setups(state).alarm("hot")["alarm"] == whole  # after a restart too
    with pytest.raises(Stale):
        s.put_alarm("hot", DAMP)
    assert s.put_alarm("hot", DAMP, version=2)["status"] == "active"


def test_a_trial_can_go_back_to_a_draft(state):  # noqa: F811
    s = _setups(state)
    s.put_alarm("hot", DAMP | {"stage": "trial", "trial_until": soon()})
    s.put_alarm("hot", DAMP | {"stage": "draft"}, version=1)
    assert s.registry.get("alarm-hot").dropped
    s.remove_alarm("hot", 2)
    assert s.alarms() == []


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("stage", [{"stage": "draft"}, {"stage": "trial", "trial_until": soon()}])
def test_one_that_is_on_cannot_fall_silent_unseen(state, stage, dry_run):  # noqa: F811
    s = _setups(state)
    s.put_alarm("hot", DAMP)
    with pytest.raises(ValueError, match="is on, so it can't become"):
        s.put_alarm("hot", DAMP | stage, version=1, dry_run=dry_run)
    assert s.alarm("hot")["status"] == "active"


@pytest.mark.parametrize(
    "stage",
    [
        {"stage": "later"},
        {"stage": "trial"},
        {"stage": "trial", "trial_until": "next week"},
        {"stage": "trial", "trial_until": "2030-01-01T00:00:00"},  # no zone
        {"stage": "trial", "trial_until": soon(-1)},
        {"stage": "trial", "trial_until": soon(40)},
        {"trial_until": soon()},
        {"stage": "draft", "trial_until": soon()},
        {"stage": "draft", "colour": "red"},
    ],
)
def test_a_stage_that_makes_no_sense_is_refused(state, stage):  # noqa: F811
    s = _setups(state)
    with pytest.raises(ValueError):
        s.put_alarm("hot", DAMP | stage)
    assert s.alarms() == []


def test_a_draft_checked_is_not_kept_and_its_id_is_its_own(state):  # noqa: F811
    s = _setups(state)
    assert s.put_alarm("hot", {"stage": "draft"}, dry_run=True)["changed"] and s.alarms() == []
    s.put("lake", {"assets": [], "records": [{"id": "hot", "match": {"monitor": "limits:temperature"}}]})
    with pytest.raises(LookupError, match="already in lake's setup"):
        s.put_alarm("hot", {"stage": "draft"})


def test_over_http_a_trial_lists_when_it_went_off(state):  # noqa: F811
    from fastapi.testclient import TestClient
    from test_ops_os import _house

    from sigint.headless import build

    h = build(state)
    h.ops.setups.fetch = _house()
    c = TestClient(h.app)
    body = DAMP | {"stage": "trial", "trial_until": soon()}
    assert c.put("/ops/alarms/hot", json=body).status_code == 200
    assert c.put("/ops/alarms/half", json={"stage": "draft"}).status_code == 200
    r, _ = _run(h.ops.setups, state)
    r.run_once(now=pd.Timestamp.now(tz="UTC").floor("min"))
    trial, draft = c.get("/ops/alarms").json()
    assert [t["end"] for t in trial["times"]] == [None] and "times" not in draft
    assert c.get("/ops/alarms/hot").json()["times"] == trial["times"]
    assert c.get("/health/scheduler").json()["setups"] == {"sites": 0, "alarms": 1, "errors": 0}  # a draft isn't watched
