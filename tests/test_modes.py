"""Alarms that apply in some operating modes, held back in the others (areed145/relay#48)."""

from __future__ import annotations

import json
from typing import Any

import pandas as pd
import pytest
from test_ops_os import FakeLink
from test_setups import _setups
from test_single_alarms import DAMP

from sigint.alarm_records import AlarmBook, AlarmRecord
from sigint.events import EventLog
from sigint.modes import Modes
from sigint.relay_link import Outbox, RelaySink
from sigint.runner import Runner
from sigint.state import make_store

SINCE = "2026-12-20T08:00:00+00:00"
AWAY = DAMP | {"modes": ["away"]}
T = pd.Timestamp("2026-12-20T12:00Z")


@pytest.fixture
def state(tmp_path, monkeypatch) -> str:
    monkeypatch.setenv("LATTICE_URL", "http://lattice")
    monkeypatch.delenv("SIGINT_ALARMS", raising=False)
    return f"sqlite:///{tmp_path}/s.db"


class _Room:
    """A historian whose one room is as warm as it is told to be."""

    name = "fake"
    value = 70.0

    def read(self, tags: list[str], start: Any, end: Any) -> pd.DataFrame:
        return pd.DataFrame(dict.fromkeys(tags, self.value), index=pd.date_range(start, end, freq="1min"))


class _Told:
    def __init__(self) -> None:
        self.got: list[str] = []

    def send(self, a: Any) -> None:
        self.got.append(a.transition)


def _in(mode: str | None, names: list[str] | None = None) -> dict[str, Any]:
    return {"site": "lake", "mode": mode, "was": None, "since": SINCE, "modes": names or ["home", "away", "asleep"], "ref": "x"}


class _House:
    """A Sigint with one alarm on one room, run every quarter of an hour."""

    def __init__(self, state: str, alarm: dict[str, Any]) -> None:
        self.setups, self.room, self.told, self.now = _setups(state), _Room(), _Told(), T
        self.setups.put_alarm("bedroom-hot", alarm)
        self.runner = Runner.from_url(state, self.room, sinks=[self.told], every="15min")  # type: ignore[arg-type]
        self.setups.books = self.runner.events.books

    def run(self, value: float) -> Any:
        self.room.value = value
        self.now += pd.Timedelta("15min")
        rep = self.runner.run_once(now=self.now)
        assert not rep.failed
        return next(iter(self.runner.events.query()), None)

    def mode(self, *a: Any) -> None:
        assert self.runner.modes is not None
        if self.runner.modes.put(_in(*a)):
            self.runner.release()


def test_an_alarm_that_does_not_apply_is_kept_and_nobody_is_told(state):
    h = _House(state, AWAY)
    h.mode("home")
    h.run(70)
    rec = h.run(90)
    assert rec.open and rec.held and not rec.sent and rec.suppressed == {"mode": "home", "since": SINCE}
    assert h.setups.alarm("bedroom-hot")["suppressed"] == {"mode": "home", "since": SINCE}
    h.run(120)  # it gets worse
    rec = h.run(70)
    assert not rec.open and rec.held and h.told.got == []
    h.mode("away")  # it is over: nothing to tell
    assert h.told.got == [] and h.setups.alarm("bedroom-hot")["suppressed"] is None
    [row] = h.runner.events.books()[0].kpis(h.runner.events.all())["records"]
    assert (row["events"], row["suppressed"]) == (0, 1)


def test_what_still_goes_on_when_the_mode_changes_is_told_then(state):
    h = _House(state, AWAY)
    h.mode("asleep")
    h.run(70)
    h.run(90)
    h.mode("home")
    assert h.told.got == []
    h.mode("away")
    rec = h.runner.events.query()[0]
    assert h.told.got == ["open"] and rec.sent and not rec.held and rec.suppressed["mode"] == "asleep" and rec.suppressed["until"]
    h.runner.release()  # once
    h.mode("home")  # somebody knows of it: it goes on, and its end is told
    h.run(90)
    h.run(70)
    assert h.told.got == ["open", "close"]


def test_an_alarm_that_opens_again_is_judged_by_the_mode_it_is_then(state):
    h = _House(state, AWAY)
    h.mode("away")
    for v in (70, 90, 70):
        h.run(v)
    assert h.told.got == ["open", "close"]
    h.mode("home")
    assert h.run(90).held  # within the hour, so it is the same event
    h.run(70)
    assert h.told.got == ["open", "close"]


@pytest.mark.parametrize(
    ("said", "note"),
    [
        (None, "the mode of lake isn't known"),
        (_in(None), "the mode of lake isn't known"),
        (_in("home", ["home", "gone"]), "lake has no mode away"),
    ],
)
def test_in_doubt_an_alarm_goes_off(state, said, note):
    h = _House(state, AWAY)
    if said:
        h.runner.modes.put(said)
    h.run(70)
    h.run(90)
    shown = h.setups.alarm("bedroom-hot")
    assert h.told.got == ["open"] and shown["suppressed"] is None and note in shown["note"]


def test_an_alarm_with_no_modes_or_another_sites_is_not_held_back(state):
    h = _House(state, DAMP)
    h.mode("home")
    h.runner.modes.put(_in("home") | {"site": "hewie"})
    h.run(70)
    h.run(90)
    assert h.told.got == ["open"] and "suppressed" not in h.setups.alarm("bedroom-hot")


def test_taking_the_modes_off_an_alarm_tells_of_what_they_held_back(state):
    h = _House(state, AWAY)
    h.mode("home")
    h.run(70)
    h.run(90)
    got = h.setups.put_alarm("bedroom-hot", DAMP | {"modes": []}, version=1)
    assert "modes" not in got["alarm"]
    h.run(90)
    assert h.told.got == ["open"]


def test_a_trial_is_never_told_whatever_the_mode_does(state):
    from sigint.ops import Ops

    until = (pd.Timestamp.now(tz="UTC") + pd.Timedelta("2D")).isoformat()
    h = _House(state, AWAY | {"stage": "trial", "trial_until": until})
    h.mode("home")
    h.run(70)
    h.run(90)
    a = h.runner.registry.get("alarm-bedroom-hot")
    a.created = 0.0  # the clock of this test is behind
    h.runner.registry.put(a)
    ops = Ops(state)
    assert ops.alarms()[0]["times"] == []  # it wouldn't have gone off
    h.mode("away")
    assert h.told.got == [] and len(ops.alarms()[0]["times"]) == 1


def test_a_mode_that_changes_while_a_run_is_being_written_loses_nothing(tmp_path):
    held = [{"mode": "home", "since": SINCE}]
    log = EventLog.from_url(f"sqlite:///{tmp_path}/s.db")
    told = _Told()
    log.sinks, log.hold = [told], lambda e: held[0]
    idx = pd.date_range("2026-12-20", periods=4, freq="h")

    def events(n: int) -> pd.DataFrame:
        return pd.DataFrame({"start": [idx[0]], "end": [idx[n]], "peak_score": [1.5], "peak_time": [idx[0]], "n_points": [n]})

    log.record("a", "limits:x", events(1), 0.5, through=idx[1])
    plan = log.record("a", "limits:x", events(1), 0.5, through=idx[3], plan=True)  # it is over
    held[0] = None  # type: ignore[call-overload]
    assert len(log.release()) == 1
    log.send(log.commit(plan))
    assert told.got == ["open", "close"]  # who was told that it opened hears that it closed
    old = json.loads(plan) | {"send": []}  # a plan kept by a version that knew no modes
    del old["notify"]
    assert log.commit(json.dumps(old)) == []


def test_a_mode_that_cannot_be_judged_holds_nothing_back(tmp_path):
    from sigint.modes import Holding

    def broken(e: Any) -> Any:
        raise OSError("the store is away")

    log = EventLog.from_url(f"sqlite:///{tmp_path}/s.db")
    assert Holding(Modes(make_store(None)), {}, broken)(type("E", (), {"id": "e"})) is None
    assert log.hold is None


def test_a_records_modes_are_checked():
    r = AlarmRecord.from_dict({"id": "m", "match": {"monitor": "x"}, "modes": ["away", "vacation"]})
    assert r.modes == ("away", "vacation") and r.to_dict()["modes"] == ["away", "vacation"]
    assert AlarmRecord.from_dict({"id": "m", "modes": None}).modes == ()
    for wrong in ("away", [1], [""]):
        with pytest.raises(ValueError, match="modes must be a list of names"):
            AlarmRecord.from_dict({"id": "m", "modes": wrong})


def test_modes_come_from_relay(state):
    from sigint.headless import watch_modes

    h = _House(state, AWAY)
    sink = RelaySink(FakeLink(), Outbox(make_store(None)), AlarmBook([]))  # type: ignore[arg-type]
    calls: list[Any] = []
    sink.watch_modes = calls.append  # type: ignore[method-assign]
    h.runner.events.sinks.append(sink)
    assert watch_modes(h.runner) == 1
    calls[0](_in("home"))
    calls[0](_in("home"))  # said again each day
    assert h.runner.modes.all() == [{"site": "lake", "mode": "home", "since": SINCE, "modes": ["home", "away", "asleep"]}]
