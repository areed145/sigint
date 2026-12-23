"""Alarms that apply in some operating modes, held back in the others (areed145/relay#48)."""

from __future__ import annotations

import threading
from dataclasses import replace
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
T = pd.Timestamp("2026-12-20T12:00Z")


@pytest.fixture
def state(tmp_path, monkeypatch) -> str:
    monkeypatch.setenv("LATTICE_URL", "http://lattice")
    monkeypatch.delenv("SIGINT_ALARMS", raising=False)
    return f"sqlite:///{tmp_path}/s.db"


class _Room:
    """A historian of one room, with what it was told."""

    name = "fake"

    def __init__(self) -> None:
        self.said: dict[pd.Timestamp, float] = {}

    def read(self, tags: list[str], start: Any, end: Any) -> pd.DataFrame:
        s = pd.Series(self.said, dtype=float).sort_index()
        s = s[(s.index >= start) & (s.index <= end)] if len(s) else s
        return pd.DataFrame(dict.fromkeys(tags, s))


class _Told:
    def __init__(self) -> None:
        self.got: list[str] = []

    def send(self, a: Any) -> None:
        self.got.append(a.transition)


def _in(
    mode: str | None, at: Any = SINCE, was: str | None = None, names: list[str] | None = None, said: Any = None
) -> dict[str, Any]:
    names = names or ["home", "away", "asleep"]
    return {"site": "lake", "mode": mode, "was": was, "since": str(at), "said": str(said or at), "modes": names, "ref": "x"}


class _House:
    """A Sigint with one alarm on one room, run every quarter of an hour."""

    def __init__(self, state: str, alarm: dict[str, Any]) -> None:
        self.setups, self.room, self.told, self.now, self.was = _setups(state), _Room(), _Told(), T, None
        self.setups.put_alarm("bedroom-hot", alarm)
        self.runner = Runner.from_url(state, self.room, sinks=[self.told], every="15min")  # type: ignore[arg-type]
        self.setups.books = self.runner.events.books
        a = self.runner.registry.get("alarm-bedroom-hot")
        a.watched_since = T.timestamp()  # this test's clock is behind
        self.runner.registry.put(a)
        assert self.runner.modes is not None
        self.runner.modes.now = self.setups.modes.now = lambda: self.now

    def run(self, *values: float) -> Any:
        """The next quarter of an hour, in equal parts of each value."""
        self.now += pd.Timedelta("15min")
        idx = pd.date_range(self.now - pd.Timedelta("14min"), self.now, freq="1min")
        self.room.said.update({t: values[i * len(values) // len(idx)] for i, t in enumerate(idx)})
        rep = self.runner.run_once(now=self.now)
        assert not rep.failed
        return next(iter(self.runner.events.query()), None)

    def mode(self, mode: str, ago: str = "0min") -> None:
        """The house has been in ``mode`` since a while ago, and Relay says so now."""
        if self.runner.modes.put(_in(mode, self.now - pd.Timedelta(ago), self.was)):
            self.runner.release(read=True)
        self.was = mode


ALARM = DAMP | {"limit": {"high": 80}}  # at once
AWAY = ALARM | {"modes": ["away"]}


def test_an_alarm_that_does_not_apply_is_kept_and_nobody_is_told(state):
    h = _House(state, AWAY)
    h.mode("home")
    since = T.isoformat()
    h.run(70)
    rec = h.run(90)
    assert rec.open and rec.held and not rec.sent and (rec.suppressed["mode"], rec.suppressed["since"]) == ("home", since)
    assert h.setups.alarm("bedroom-hot")["suppressed"] == {"mode": "home", "since": since}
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


def test_what_happens_while_away_is_told_though_the_same_was_held_back_at_home(state):
    """Short bursts within the hour are one event: the one at home must not silence those that follow."""
    h = _House(state, AWAY)
    h.mode("home")
    h.run(70, 90, 70)
    h.run(70)
    assert h.runner.events.query()[0].held
    h.mode("away")
    h.run(70)
    assert h.told.got == []  # what was over by then stays so, though it is read again
    h.run(70, 90, 70)
    assert h.told.got == ["open", "close"] and len(h.runner.events.all()) == 1


def test_a_burst_while_away_is_told_though_one_was_held_back_before_and_someone_is_home_again(state):
    h = _House(state, AWAY)
    h.mode("home")
    h.run(70)
    assert h.run(70, 90, 70).held
    h.mode("away")
    h.now += pd.Timedelta("14min")
    h.mode("home")
    h.now -= pd.Timedelta("14min")
    h.run(70, 90, 70)
    assert h.told.got == ["open", "close"] and len(h.runner.events.all()) == 1


def test_who_comes_home_before_the_next_run_does_not_silence_what_happened(state):
    h = _House(state, AWAY)
    h.mode("away")
    h.run(70)
    h.now += pd.Timedelta("14min")  # someone comes home, and Sigint hasn't looked since
    h.mode("home")
    h.now -= pd.Timedelta("14min")
    h.run(70, 90, 70)
    assert h.told.got == ["open", "close"]
    assert h.run(70, 90, 70).open is False and h.told.got == ["open", "close"]  # at home now


def test_word_of_a_mode_that_comes_after_the_run_still_tells(state):
    """Sigint was down while everyone left, or Relay was slow: a run went by the old mode, and what it held back is over."""
    h = _House(state, AWAY)
    h.mode("home")
    h.run(70)
    h.run(70, 90, 70)
    h.run(70)
    assert h.told.got == [] and not h.runner.events.query()[0].open
    h.mode("asleep", ago="40min")  # that says nothing new
    assert h.told.got == []
    h.was = "home"
    h.mode("away", ago="35min")
    assert h.told.got == ["open", "close"]
    h.run(70)
    h.mode("home")
    h.mode("away")
    assert h.told.got == ["open", "close"]


def test_word_of_a_mode_that_comes_late_is_kept_for_a_busy_asset_and_across_a_later_mode(state):
    h = _House(state, AWAY)
    h.mode("home")
    h.run(70)
    h.run(70, 90, 70)
    with h.runner.store.lease("asset/alarm-bedroom-hot", owner="a run"):
        h.mode("away", ago="14min")
        h.mode("home")
    assert h.told.got == []
    h.run(70)
    assert h.told.got == ["open", "close"]


def test_changing_an_alarms_modes_tells_nothing_of_what_is_over(state):
    h = _House(state, AWAY)
    h.mode("home")
    h.run(70)
    h.run(70, 90, 70)
    h.run(70)
    h.setups.put_alarm("bedroom-hot", ALARM | {"modes": ["home"]}, version=1)
    h.run(70)
    assert h.told.got == []


def test_changing_an_alarms_modes_hides_nothing_that_is_still_owed(state):
    h = _House(state, AWAY)
    h.mode("home")
    h.run(70)
    h.run(70, 90, 70)
    h.runner.modes.put(_in("away", h.now - pd.Timedelta("14min"), "home"))  # word of it comes late, and it is home again
    h.runner.modes.put(_in("home", h.now, "away"))
    h.setups.put_alarm("bedroom-hot", ALARM | {"modes": ["away", "asleep"]}, version=1)
    h.run(70, 90, 70)  # at home, within the hour
    assert h.told.got == ["open", "close"]


def test_one_asset_that_fails_keeps_no_other_waiting(state, monkeypatch):
    h = _House(state, AWAY)
    h.setups.put_alarm("a-first", AWAY)
    h.mode("home")
    h.run(70)
    h.run(90)
    run = h.runner._run_asset

    def fails(asset_id: str, now: Any) -> Any:
        if asset_id == "alarm-a-first":
            raise OSError("no")
        return run(asset_id, now)

    monkeypatch.setattr(h.runner, "_run_asset", fails)
    h.mode("away")
    assert h.told.got == ["open"]


def test_leaving_pages_nobody_for_what_ended_since_the_last_run(state):
    h = _House(state, AWAY)
    h.mode("home")
    h.run(70)
    assert h.run(90).open
    h.now += pd.Timedelta("10min")
    h.room.said.update({t: 70.0 for t in pd.date_range(T + pd.Timedelta("31min"), h.now, freq="1min")})
    h.mode("away")
    assert h.told.got == [] and not h.runner.events.query()[0].open


def test_a_paused_or_removed_alarm_says_nothing_when_the_mode_changes(state):
    h = _House(state, AWAY)
    h.mode("home")
    h.run(70)
    h.run(90)
    a = h.runner.registry.get("alarm-bedroom-hot")
    h.runner.registry.put(replace(a, status="paused"))
    h.mode("away")
    assert h.told.got == []
    h.runner.registry.put(replace(a, status="active", monitors=[]))
    h.runner.release()
    assert h.told.got == []
    h.setups.remove_alarm("bedroom-hot", version=1)
    h.mode("asleep")
    h.runner.run_once(now=h.now)
    assert h.told.got == [] and not h.runner.events.query(open_only=True)


def test_an_alarm_that_opens_again_is_judged_by_the_mode_it_is_then(state):
    h = _House(state, AWAY)
    h.mode("away")
    for v in (70, 90, 70):
        rec = h.run(v)
    assert h.told.got == ["open", "close"]
    h.runner.events.set_label(rec.id, "false")
    h.mode("home")
    assert h.run(90).held  # within the hour, so it is the same event
    h.run(70)
    assert h.told.got == ["open", "close"]
    [row] = h.runner.events.books()[0].kpis(h.runner.events.all())["records"]
    assert (row["events"], row["false"], row["suppressed"]) == (1, 1, 0)  # somebody was told, and called it false


@pytest.mark.parametrize(
    ("said", "note"),
    [
        (None, "the mode of lake isn't known"),
        (_in(None), "the mode of lake isn't known"),
        (_in("home", T - pd.Timedelta("3D")), "the mode of lake isn't known"),  # Relay hasn't said it for days
        (_in("home", names=["home", "gone"]), "lake has no mode away"),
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


def test_a_mode_nobody_vouches_for_any_more_lets_go(state):
    h = _House(state, AWAY)
    h.mode("home")
    h.run(70)
    h.run(90)
    h.now += pd.Timedelta("3D")
    h.runner.release()
    assert h.told.got == ["open"] and h.runner.modes.all()[0]["mode"] is None


def test_an_alarm_with_no_modes_or_another_sites_is_not_held_back(state):
    h = _House(state, ALARM)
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
    got = h.setups.put_alarm("bedroom-hot", ALARM | {"modes": []}, version=1)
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


# -- the event log on its own ----------------------------------------------------------------------------------
IDX = pd.date_range("2026-12-20", periods=6, freq="h", tz="UTC")


class _Log:
    """An event log whose monitor is held back while ``home``."""

    def __init__(self, tmp_path: Any, asset: str = "a") -> None:
        self.log, self.sink, self.home = EventLog.from_url(f"sqlite:///{tmp_path}/s.db"), _Told(), True
        self.log.sinks, self.log.hold = [self.sink], lambda e, s, t: {"mode": "home", "since": SINCE} if self.home else None

    def record(self, end: int, through: int, asset: str = "a", score: float = 1.5, **kw: Any) -> Any:
        ev = {"start": [IDX[0]], "end": [IDX[end]], "peak_score": [score], "peak_time": [IDX[0]], "n_points": [end]}
        return self.log.record(asset, "limits:x", pd.DataFrame(ev), 0.5, through=IDX[through], **kw)


def test_a_store_that_fails_while_telling_leaves_the_rest_for_next_time(tmp_path):
    x = _Log(tmp_path)
    x.record(1, 1, "a")
    x.log.record("a", "limits:y", pd.DataFrame({"start": [IDX[0]], "end": [IDX[1]], "peak_score": [1.5]}), 0.5, through=IDX[1])
    x.home, put, n = False, x.log.put, []

    def second_fails(rec: Any) -> None:
        n.append(1)
        if len(n) == 2:
            raise OSError("database is locked")
        put(rec)

    x.log.put = second_fails  # type: ignore[method-assign]
    with pytest.raises(OSError, match="locked"):
        x.log.release("a")
    x.log.release("a")
    assert x.sink.got == ["open", "open"] and all(e.sent and not e.held for e in x.log.all())


def test_a_run_that_is_repeated_neither_hides_nor_repeats_what_was_told(tmp_path):
    x = _Log(tmp_path)
    plan = x.record(1, 1, plan=True)
    x.log.send(x.log.commit(plan))
    x.log.send(x.log.commit(plan))  # saving that it was done had failed
    x.home = False
    x.log.release("a")
    x.home = True
    x.log.set_label(x.log.all()[0].id, "true")
    x.log.send(x.log.commit(x.record(1, 3, plan=True)))
    assert x.sink.got == ["open", "close"]


def test_a_monitor_that_tells_nobody_yet_is_told_of_once_it_does(tmp_path):
    x = _Log(tmp_path)
    x.record(1, 1, notify=False)
    x.record(2, 2, score=9.0)  # it is fitted now
    x.home = False
    x.log.release("a")
    assert x.sink.got == ["open"]


def test_whether_its_monitor_tells_is_as_of_the_last_run(tmp_path):
    x = _Log(tmp_path)
    x.record(1, 1)
    x.record(2, 2, score=9.0, notify=False)  # on trial again
    x.home = False
    x.log.release("a")
    assert x.sink.got == [] and x.log.all()[0].suppressed == {
        "mode": "home",
        "since": SINCE,
        "until": x.log.all()[0].suppressed["until"],
    }


def test_what_was_held_back_causes_nothing_and_closes_unheard(tmp_path):
    from sigint.events import root_of

    x = _Log(tmp_path)
    x.record(2, 2)
    [held] = x.log.all()
    held.entity = "up"
    x.home = False
    x.record(2, 2, "b")
    [b] = [e for e in x.log.all() if e.asset == "b"]
    assert root_of(b, [held], ["up"]) is None
    x.home = True
    x.log.close_unwatched("a", set())
    assert x.sink.got == ["open"] and not x.log.query(asset="a")[0].open  # b's


def test_all_the_times_it_was_held_back_are_kept(tmp_path):
    x, m = _Log(tmp_path), pd.Timedelta("1min")
    x.log.hold = lambda e, s, t: {"mode": "home", "since": SINCE, "only": ["away"], "span": [str(s), str(t)]}

    def spans(start: Any, end: Any, through: Any) -> list[tuple[float, float]]:
        ev = {"start": [IDX[0] + start * m], "end": [IDX[0] + end * m], "peak_score": [1.5]}
        x.log.record("a", "limits:x", pd.DataFrame(ev), 0.5, through=IDX[0] + through * m)
        [rec] = x.log.all()
        return [((pd.Timestamp(s) - IDX[0]) / m, (pd.Timestamp(e) - IDX[0]) / m) for s, e, _ in rec.suppressed["spans"]]

    assert spans(0, 15, 15) == [(0, 15)]
    assert spans(16, 30, 30) == [(0, 30)]  # it went on between the runs
    assert spans(31, 40, 45) == [(0, 40)]  # and ended
    assert spans(42, 43, 60) == [(0, 40), (42, 43)]  # another time
    assert spans(5, 6, 60) == [(0, 40), (42, 43), (5, 6)]  # read late
    assert spans(4, 5.5, 60) == [(0, 40), (42, 43), (4, 6)]
    x.log.hold = lambda e, s, t: {"mode": "home", "since": SINCE, "only": ["asleep"], "span": [str(s), str(t)]}
    assert spans(4, 5, 70) == [(0, 40), (42, 43), (4, 6), (4, 5)]  # its alarm is for another mode now: those apart


def test_a_label_does_not_undo_what_is_told_meanwhile(tmp_path):
    x = _Log(tmp_path)
    x.record(1, 1)
    x.home, other = False, EventLog.from_url(f"sqlite:///{tmp_path}/s.db")  # the API's
    get, put, released = other.get, other.put, threading.Event()

    def release() -> None:
        x.log.release("a")
        released.set()

    def slow(rec: Any) -> None:
        threading.Thread(target=release).start()
        released.wait(0.3)
        put(rec)

    other.put = slow  # type: ignore[method-assign]
    other.set_label(get(x.log.all()[0].id).id, "true")
    assert released.wait(5)
    [rec] = x.log.all()
    assert rec.label == "true" and not rec.held and x.sink.got == ["open"]


def test_what_was_held_back_and_ended_in_a_gap_closes_unheard(tmp_path):
    x = _Log(tmp_path)
    x.record(1, 1)
    ev = {"start": [IDX[0] - pd.Timedelta("1D")], "end": [IDX[0]], "peak_score": [1.5]}  # not a continuation of it
    x.log.record("a", "limits:x", pd.DataFrame(ev), 0.5, through=IDX[3])
    x.log.record("a", "limits:x", None, 0.5, through=IDX[4])
    assert x.sink.got == [] and not x.log.query(open_only=True)


def test_what_a_run_still_owes_is_settled_before_anything_is_told(state, monkeypatch):
    import sigint.runner as runner_

    h = _House(state, AWAY)
    h.mode("home")
    h.run(70)
    h.run(90)
    monkeypatch.setattr(runner_, "settle_owed", lambda *a: {"limits": "the store is away"})
    h.runner.modes.put(_in("away", h.now, "home"))
    h.runner.release()
    assert h.told.got == []
    monkeypatch.undo()
    h.runner.release()
    assert h.told.got == ["open"]


def test_a_change_of_mode_waits_for_an_asset_that_is_running(state):
    h = _House(state, AWAY)
    h.mode("home")
    h.run(70)
    h.run(90)
    with h.runner.store.lease("asset/alarm-bedroom-hot", owner="a run"):
        h.mode("away")
        assert h.told.got == []
    h.run(90)
    assert h.told.got == ["open"]


# -- the modes ---------------------------------------------------------------------------------------------------
def test_modes_are_kept_in_order_and_with_what_was_missed():
    m = Modes(make_store(None), now=lambda: T)
    h = pd.Timedelta("1h")
    assert m.put(_in("home", T - 9 * h)) and not m.put(_in("home", T - 9 * h, "home", said=T - 8 * h))  # said again
    assert m.put(_in("asleep", T - 2 * h, "away"))  # it was away in between, and nobody knows from when
    assert not m.put(_in("home", T - 9 * h, said=T - 7 * h))  # delivered again, late
    assert m.all()[0]["mode"] == "asleep"

    def held(start: Any, end: Any) -> Any:
        got = m.judged(("away",), "lake", start, end)[0]
        return got and got["mode"]

    assert held(T - 8.9 * h, T - 8.5 * h) == "home" and held(T - h, T) == "asleep"
    assert held(T - 5 * h, T - 4 * h) is None and held(T - 10 * h, T) is None
    assert held(T + 50 * h, T + 51 * h) == "asleep"  # from a clock that is ahead
    assert m.judged(("asleep",), "lake", T - 3 * h, T)[0] is None


def test_a_mode_relay_had_forgotten_leaves_no_gap():
    m, h = Modes(make_store(None), now=lambda: T), pd.Timedelta("1h")
    m.put(_in("home", T - 9 * h))
    m.put(_in("home", T - h))
    assert m.judged(("away",), "lake", T - 5 * h, T - 4 * h)[0]["mode"] == "home"
    m.put(_in("asleep", T - h / 2))
    assert m.judged(("away",), "lake", T - h * 0.7, T - h * 0.6)[0] is None  # which it was before that, nobody knows
    m.now = lambda: T + 144 * h
    m.put(_in("asleep", T + 143 * h))  # nobody had said it for days
    assert m.judged(("away",), "lake", T + 96 * h, T + 97 * h)[0] is None


def test_a_mode_from_a_clock_that_was_ahead_does_not_outlast_it():
    m, h = Modes(make_store(None), now=lambda: T), pd.Timedelta("1h")
    m.put(_in("home", T + 3 * h))
    assert m.get("lake")["since"] == T.isoformat()
    m.now = lambda: T + h / 6
    assert not m.put(_in("home", T + 3 * h, "home")) and m.get("lake")["since"] == T.isoformat()
    m.now = lambda: T + h
    assert m.put(_in("away", T + h / 2, "home")) and m.all()[0]["mode"] == "away"


def test_a_mode_that_cannot_be_judged_holds_nothing_back():
    from sigint.modes import Holding

    def broken(e: Any) -> Any:
        raise OSError("the store is away")

    assert Holding(Modes(make_store(None)), {}, broken)(type("E", (), {"id": "e"})) is None


def test_a_records_modes_are_checked():
    r = AlarmRecord.from_dict({"id": "m", "match": {"monitor": "x"}, "modes": ["away", "vacation"]})
    assert r.modes == ("away", "vacation") and r.to_dict()["modes"] == ["away", "vacation"]
    assert AlarmRecord.from_dict({"id": "m", "modes": None}).modes == ()
    for wrong in ("away", [1], [""], 0, False):
        with pytest.raises(ValueError, match="modes must be a list of names"):
            AlarmRecord.from_dict({"id": "m", "modes": wrong})


def test_modes_come_from_relay_also_when_it_is_down_at_the_start(state):
    from sigint.headless import watch_modes

    h = _House(state, AWAY)
    sink = RelaySink(FakeLink(), Outbox(make_store(None)), AlarmBook([]))  # type: ignore[arg-type]
    tries, heard = [], threading.Event()

    def watch(changed: Any) -> None:
        tries.append(changed)
        if len(tries) < 3:
            raise ConnectionError("down")
        heard.set()

    sink.watch_modes = watch  # type: ignore[method-assign]
    h.runner.events.sinks.append(sink)
    assert watch_modes(h.runner, again=0.01) == 0
    assert heard.wait(5)
    h.now, released = T + pd.Timedelta("1h"), []
    h.runner.release = lambda read: released.append(read)  # type: ignore[method-assign]
    tries[-1](_in("home", T - pd.Timedelta("1h")))
    assert released == []  # it was away while Sigint was down, or not: the next one may say
    tries[-1](_in("home", T, "home", ["home", "away", "asleep"], said=h.now))
    [got] = h.runner.modes.all()
    assert released == [True]
    assert (got["site"], got["mode"], got["modes"]) == ("lake", "home", ["home", "away", "asleep"])
