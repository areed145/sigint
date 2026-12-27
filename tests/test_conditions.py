"""Alarms that join several conditions with and, or and not (areed145/relay#197)."""

from __future__ import annotations

import random
from typing import Any

import pandas as pd
import pytest
import yaml
from test_ops_os import GraphLattice, _sensor
from test_setups import _setups

from sigint import conditions
from sigint.alarm_records import AlarmBook
from sigint.alerts import Alert
from sigint.events import EventLog
from sigint.relay_link import alert_payload, kinds_path
from sigint.runner import Runner
from sigint.setups import Setups

T0 = pd.Timestamp("2026-12-20 00:00", tz="UTC")
DOOR = {"entity": "ha_entity=lake/sensor.door", "role": "door", "high": 0.5, "holds": True, "on_delay": "10min"}
COLD = {"entity": "ha_entity=lake/sensor.outside", "role": "temperature", "low": 32, "on_delay": "5min"}
TAPE = {"entity": "ha_entity=lake/sensor.tape", "role": "switch", "high": 0.5, "holds": True}
FREEZING = {"conditions": {"all": [DOOR, COLD, {"not": TAPE}]}, "summary": "The door is open and it is freezing",
            "response": "Shut it", "respond_within": "30min"}  # fmt: skip


@pytest.fixture
def state(tmp_path, monkeypatch) -> str:
    monkeypatch.setenv("LATTICE_URL", "http://lattice")
    monkeypatch.delenv("SIGINT_ALARMS", raising=False)
    return f"sqlite:///{tmp_path}/s.db"


def _porch() -> GraphLattice:
    return GraphLattice({"dr": _sensor("door", "door"), "ot": _sensor("outside"), "tp": _sensor("tape", "switch"),
                         "yard": ("area", "lake/Yard", {}, {"ha_area": "lake/yard"})},
                        [("located_in", "ot", "yard")])  # fmt: skip


def at(minutes: float) -> pd.Timestamp:
    return T0 + pd.Timedelta(minutes=minutes)


class _Source:
    """Readings by tag as ``(minute, value)`` or ``(minute, value, the minute it arrives)``."""

    name = "fake"

    def __init__(self, **tags: list[tuple[float, ...]]) -> None:
        self.tags = {f"lake/sensor.{k}": v for k, v in tags.items()}
        self.now = T0

    def _frame(self, tags: list[str], keep: Any) -> pd.DataFrame:
        cols = {t: pd.Series({at(r[0]): r[1] for r in self.tags.get(t, []) if at(r[-1] if len(r) == 3 else r[0]) <= self.now
                              and keep(at(r[0]))}, dtype=float) for t in tags}  # fmt: skip
        return pd.DataFrame(cols).sort_index()

    def read(self, tags: list[str], start: Any, end: Any) -> pd.DataFrame:
        return self._frame(tags, lambda t: start <= t <= end)

    def last(self, tags: list[str], before: Any, after: Any = None) -> pd.DataFrame:
        return self._frame(tags, lambda t: t < before and (after is None or t >= after)).tail(1)


class _Told:
    def __init__(self, source: Any = None) -> None:
        self.got: list[Alert] = []
        self.at: list[tuple[pd.Timestamp, Alert]] = []
        self.source = source

    def send(self, a: Alert) -> None:
        self.got.append(a)
        self.at.append((self.source.now if self.source else T0, a))

    @property
    def said(self) -> list[tuple[str, float]]:
        return [(a.transition, (pd.Timestamp(a.end if a.transition == "close" else a.start) - T0).total_seconds() / 60)
                for a in self.got]  # fmt: skip


def _live(state: str, alarm: dict[str, Any], source: _Source, until: int, every: int = 5) -> tuple[Any, _Told]:
    s, told = _setups(state, _porch()), _Told(source)
    s.put_alarm("freezing", alarm)
    a = s.registry.get("alarm-freezing")
    a.watched_since = a.created = T0.timestamp()
    s.registry.put(a)
    r = Runner(s.registry, s.monitors, source, events=EventLog.from_url(state, sinks=[told]))
    for m in range(every, until + 1, every):
        source.now = at(m)
        rep = r.run_once(now=source.now)
        assert not rep.failed, rep.rows
    return s, told


# outside: 40 °F, then freezing from 60. A reading every 10 minutes.
def _outside(cold: int = 60, until: int = 400) -> list[tuple[float, float]]:
    return [(m, 25.0 if m >= cold else 40.0) for m in range(0, until, 10)]


def test_two_things_with_their_own_hold_times_and_one_negated_open_and_close_one_alert(state):
    source = _Source(door=[(-300, 0), (30, 1), (200, 0)], outside=_outside(), tape=[(-900, 1), (100, 0)])
    s, told = _live(state, FREEZING, source, 240)
    assert told.said == [("open", 100.0), ("close", 200.0)]
    opened = told.got[0]
    assert opened.details["entities"] == ["dr"]
    assert opened.details["tags"] == [f"lake/sensor.{x}" for x in ("door", "outside", "tape")]
    seen = opened.details["conditions"]
    assert [(c["name"], c["true"], c["met"], c["value"]) for c in seen] == [
        ("door", True, True, 1), ("outside", True, True, 25), ("tape", False, True, 0)]  # fmt: skip
    assert seen[0]["since"] == at(30).isoformat() and seen[2]["not"] is True
    kind, data, entities = alert_payload(opened, AlarmBook())
    assert (kind, data["conditions"], entities) == ("sigint.alert.opened", seen, ["dr"])
    jsonschema = pytest.importorskip("jsonschema")  # what is sent is what the kind files say
    [opens] = [k for k in yaml.safe_load(open(f"{kinds_path()}/sigint.yaml"))["kinds"] if k["kind"] == kind]
    jsonschema.validate(data, opens["versions"][3])
    got = s.alarm("freezing")
    assert (got["status"], got["entity"], got["site"], got["note"]) == ("active", "dr", "lake", "")
    assert [c["met"] for c in got["conditions"]] == [False, True, True]


@pytest.mark.parametrize("cold,opens", [(60, []), (0, [("open", 40.0)])])
def test_a_hold_time_is_each_conditions_own(state, cold, opens):
    """The door is open for 34 minutes: the 5 the cold needs haven't gone by when it began at 60."""
    source = _Source(door=[(-300, 0), (30, 1), (64, 0)], outside=_outside(cold), tape=[(-900, 0)])
    assert [x for x in _live(state, FREEZING, source, 120)[1].said if x[0] == "open"] == opens


def test_a_silent_input_opens_nothing_and_the_alarm_says_which(state):
    source = _Source(door=[(-300, 0), (250, 1)], outside=[(m, 25.0) for m in range(0, 100, 10)], tape=[(-900, 0)])
    s, told = _live(state, FREEZING, source, 300)  # the last word on the cold is from 90, and stands until 210
    assert told.said == []
    got = _setups(state, _porch()).alarm("freezing")
    assert got["unsure"] and got["status"] == "active"
    assert got["note"] == f"it can't tell: no reading of outside temperature since {at(90).isoformat()}"
    assert [c["true"] for c in got["conditions"]] == [True, None, False]


def test_a_silent_input_closes_nothing_and_a_known_false_does(state):
    source = _Source(door=[(-300, 1), (300, 0)], outside=[(m, 25.0) for m in range(0, 100, 10)], tape=[(-900, 0)])
    s, told = _live(state, FREEZING, source, 290)
    assert told.said == [("open", 5.0)]  # still open, 80 minutes after the cold went silent
    [event] = [e for e in EventLog.from_url(state).all() if e.open]
    assert [c["true"] for c in event.conditions] == [True, True, False]  # as when they were last seen to be met
    source.now = at(305)
    log = EventLog.from_url(state, sinks=[told])
    assert not Runner(s.registry, s.monitors, source, events=log).run_once(now=source.now).failed
    assert told.said == [("open", 5.0), ("close", 300.0)]  # the shut door settles it, whatever the cold is


def test_the_same_readings_after_a_silence_go_on_with_the_same_alert(state):
    cold = [(m, 25.0) for m in [*range(0, 100, 10), *range(280, 400, 10)]]
    source = _Source(door=[(-300, 1)], outside=cold, tape=[(-900, 0)])
    assert _live(state, FREEZING, source, 380)[1].said == [("open", 5.0)]


def test_a_reading_that_arrives_late_counts_from_when_it_was_read(state):
    source = _Source(door=[(-300, 0), (30, 1, 52)], outside=_outside(0), tape=[(-900, 0)])
    s, told = _live(state, FREEZING, source, 120)
    assert told.said == [("open", 50.0)]  # open for 22 minutes by then, but it was judged up to 50 without it


def test_any_and_a_join_with_a_hold_of_its_own(state):
    either = {"any": [DOOR | {"on_delay": None}, TAPE], "on_delay": "20min"}
    source = _Source(door=[(-300, 0), (30, 1), (40, 0)], outside=_outside(0), tape=[(-900, 0), (40, 1), (70, 0)])
    told = _live(state, FREEZING | {"conditions": {"all": [either, COLD]}}, source, 120)[1]
    assert told.said == [("open", 50.0), ("close", 70.0)]  # one or the other since 30


def test_a_source_that_cant_be_read_keeps_what_is_known(state):
    source = _Source(door=[(-300, 1)], outside=_outside(0), tape=[(-900, 0)])
    s, told = _live(state, FREEZING, source, 60)
    was = s.registry.get("alarm-freezing").judged
    source.read = lambda *a: (_ for _ in ()).throw(OSError("down"))
    r = Runner(s.registry, s.monitors, source, events=EventLog.from_url(state, sinks=[told]), retries=0)
    r.run_once(now=at(600))
    assert s.registry.get("alarm-freezing").judged == was and told.said == [("open", 5.0)]


def test_an_alert_that_couldnt_be_kept_is_found_again(state, monkeypatch):
    source = _Source(door=[(-300, 1)], outside=_outside(0), tape=[(-900, 0)])
    s = _setups(state, _porch())
    s.put_alarm("freezing", FREEZING)
    log = EventLog.from_url(state, sinks=[told := _Told()])
    r = Runner(s.registry, s.monitors, source, events=log)
    source.now = at(30)
    with monkeypatch.context() as m:
        m.setattr(log, "record", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
        assert r.run_once(now=at(30)).rows[0]["held_error"] == "conditions: OSError: disk full"
    source.now = at(35)
    r.run_once(now=at(35))
    assert [t for t, _ in told.said] == ["open"]


def test_a_changed_condition_is_a_new_alarm_and_a_new_text_is_not(state):
    source = _Source(door=[(-300, 1)], outside=_outside(0), tape=[(-900, 0)])
    s, told = _live(state, FREEZING, source, 60)
    s.put_alarm("freezing", FREEZING | {"summary": "Freezing"}, version=1)
    assert s.registry.get("alarm-freezing").judged["since"]
    colder = {"conditions": {"all": [DOOR, COLD | {"low": 10}]}}
    got = s.put_alarm("freezing", FREEZING | colder, version=2)
    assert got["asset"] == "alarm-freezing.3" and s.registry.get("alarm-freezing").dropped
    Runner(s.registry, s.monitors, source, events=EventLog.from_url(state, sinks=[told])).run_once(now=at(70))
    assert [t for t, _ in told.said] == ["open", "close"]


def test_what_it_is_about_can_be_something_else(state):
    s = _setups(state, _porch())
    by_place = COLD | {"entity": None, "place": "ha_area=lake/yard"}
    got = s.put_alarm("freezing", FREEZING | {"place": "ha_area=lake/yard", "conditions": {"all": [DOOR, by_place]}})
    assert (got["entity"], got["name"], got["status"]) == ("yard", "Yard", "active")
    assert [c["entity"] for c in got["conditions"]] == ["dr", "yard"]
    assert got["tag"] is None and [c["tag"] for c in got["conditions"]] == ["lake/sensor.door", "lake/sensor.outside"]
    assert s.registry.get("alarm-freezing").tags == {"door": "lake/sensor.door", "temperature": "lake/sensor.outside"}
    s.sync()
    assert s.registry.get("alarm-freezing").status == "active"


def test_a_sensor_that_leaves_lattice_is_said(state):
    fake = _porch()
    s = _setups(state, fake)
    s.put_alarm("freezing", FREEZING)
    del fake.things["ot"]
    s.sync()
    got = s.alarm("freezing")
    assert got["status"] == "review" and "no single entity for ha_entity=lake/sensor.outside" in got["note"]


@pytest.mark.parametrize(("given", "why"), [
    ([DOOR], "must be all, any or not"),
    (DOOR, "must be all, any or not"),
    ({"all": []}, "needs a list"),
    ({"all": DOOR}, "needs a list"),
    ({"all": [DOOR], "any": [COLD]}, "takes one of"),
    ({"all": [DOOR], "low": 3}, "has no low"),
    ({"all": [DOOR | {"colour": 1}]}, "has no colour"),
    ({"all": [{"role": "door", "high": 1}]}, "an entity or a place"),
    ({"all": [DOOR | {"place": "x"}]}, "an entity or a place"),
    ({"all": [DOOR | {"role": None}]}, "needs a role"),
    ({"all": [DOOR | {"high": None}]}, "needs a low or a high"),
    ({"all": [DOOR | {"high": True}]}, "must be a number"),
    ({"all": [DOOR | {"high": float("nan")}]}, "must be a number"),
    ({"all": [DOOR | {"high": 10**400}]}, "must be a number"),
    ({"all": [DOOR | {"on_delay": "+10"}]}, "must be a duration"),
    ({"all": [DOOR | {"low": 1}]}, "a low below its high"),
    ({"all": [DOOR | {"on_delay": "10"}]}, "must be a duration"),
    ({"all": [DOOR | {"on_delay": 600}]}, "must be a duration"),
    ({"all": [DOOR | {"on_delay": "-5min"}]}, "must be a duration"),
    ({"all": [COLD | {"stale_after": "0min"}]}, "must be a duration"),
    ({"all": [DOOR | {"holds": "yes"}]}, "true or false"),
    ({"not": [DOOR]}, "must be a condition"),
    ({"not": {"not": {"not": {"not": DOOR}}}}, "deep"),
    ({"any": [DOOR] * 13}, "12 conditions"),
    ({"all": [DOOR, COLD | {"role": "humidity"}]}, "has no humidity to watch"),
    ({"all": [DOOR, COLD | {"entity": "ha_entity=lake/sensor.nowhere"}]}, "no single entity"),
])  # fmt: skip
def test_conditions_that_cant_work_are_refused(state, given, why):
    s = _setups(state, _porch())
    for dry in (True, False):
        with pytest.raises(ValueError, match=why):
            s.put_alarm("freezing", FREEZING | {"conditions": given}, dry_run=dry)
    assert s.alarms() == []


@pytest.mark.parametrize("gone", ["door", "tape"])
def test_what_is_left_is_judged_when_an_input_leaves_lattice(state, gone):
    """Either one open is enough, so the one that is still there opens the alert. It can't close it: the other may be open."""
    left = {"door": "tape", "tape": "door"}[gone]
    source = _Source(**{left: [(-900, 0), (130, 1), (200, 0)], gone: [(-900, 0)]})
    s, told = _live(state, FREEZING | {"conditions": {"any": [DOOR | {"on_delay": None}, TAPE]}}, source, 60)
    del s._readers["alarm:freezing"][1].fetch.things[{"door": "dr", "tape": "tp"}[gone]]
    s.put_alarm("freezing", s.alarm("freezing")["alarm"], version=1)
    s.sync()
    if gone == "door":  # it is about the door, which isn't there to be about: nothing can be read of it
        assert s.status()["errors"] == 1
        return
    r = Runner(s.registry, s.monitors, source, events=EventLog.from_url(state, sinks=[told]))
    for m in range(65, 301, 5):
        source.now = at(m)
        r.run_once(now=source.now)
    assert told.said == [("open", 130.0)]
    got = s.alarm("freezing")
    assert got["status"] == "review" and got["unsure"] and "no single entity" in got["note"] and s.status()["errors"] == 1


def test_one_with_nothing_left_to_read_shows_no_old_state(state):
    source = _Source(door=[(-300, 1)], outside=_outside(0), tape=[(-900, 0)])
    s, _ = _live(state, FREEZING, source, 30)
    for i in ("dr", "ot", "tp"):
        s._readers["alarm:freezing"][1].fetch.things[i][2]["device_class"] = "other"
    s.sync()
    got = s.alarm("freezing")
    assert got["status"] == "review" and "unsure" not in got and not any("true" in c for c in got["conditions"])


def test_an_alarm_that_is_only_busy_is_no_error():
    assert not Setups.failed("alarm:a", {"result": "waiting", "note": "being run now"})


def test_a_draft_no_one_can_read_hides_no_other(state):
    s = _setups(state, _porch())
    huge = {"stage": "draft", "summary": "x", "conditions": {"all": [DOOR | {"high": 10**400}]}}
    assert "must be a number" in s.put_alarm("bad", huge)["note"]
    s.put_alarm("freezing", FREEZING)
    assert len(s.alarms()) == 2
    s.remove_alarm("bad", 1)


def test_conditions_are_an_assets_only_alarm_and_each_reading_is_kept(state):
    s = _setups(state, fake := _porch())
    asset = {"entity": "ha_entity=lake/sensor.door", "id": "x", "conditions": {"all": [DOOR]}}
    for beside in ({"limits": {"temperature": {"low": 5}}}, {"forecast": {"temperature": {"low": 5, "horizon": "6h"}}}):
        with pytest.raises(ValueError, match="asset of their own"):
            s.put("lake", {"assets": [asset | beside]})
    fake.things |= {"a": _sensor("a", "temperature 2"), "b": _sensor("b"), "c": _sensor("c")}
    two = [COLD | {"entity": f"ha_entity=lake/sensor.{x}", "role": r} for x, r in
           (("a", "temperature 2"), ("b", "temperature"), ("c", "temperature"))]  # fmt: skip
    s.put("lake", {"assets": [asset | {"conditions": {"all": two}}]})
    assert sorted(s.registry.get("x").tags.values()) == [f"lake/sensor.{x}" for x in "abc"]


@pytest.mark.parametrize("more", [{"limit": {"high": 1}}, {"role": "door"}, {"where": {"platform": "zha"}}])
def test_an_alarm_with_conditions_has_nothing_beside_them(state, more):
    with pytest.raises(ValueError):
        _setups(state, _porch()).put_alarm("freezing", FREEZING | more)


def test_an_unfinished_one_is_a_draft_that_says_what_it_needs(state):
    got = _setups(state, _porch()).put_alarm("freezing", {"stage": "draft", "conditions": {"all": []}, "summary": "Freezing"})
    assert got["stage"] == "draft" and "needs a list" in got["note"]


def test_a_try_finds_what_the_live_alarm_does(state):
    rng = random.Random(3)
    days = 3 * 1440
    door = [(m, float(i % 2)) for i, m in enumerate(sorted(rng.sample(range(0, days), 60)))]
    tape = [(m, float(i % 2)) for i, m in enumerate(sorted(rng.sample(range(0, days), 14)))]
    cold = [(m, 32 + 8 * rng.uniform(-1, 1)) for m in range(0, days, 45) if not 1500 < m < 1900]
    source = _Source(door=door, outside=cold, tape=tape)
    told = _live(state, FREEZING, source, days, every=15)[1]
    source.now = at(days)
    tried = _setups(state, _porch()).try_alarm(FREEZING, source, since="3D", until=at(days), every="15min")
    assert [pd.Timestamp(t["at"]) for t in tried["times"]] == [t for t, a in told.at if a.transition == "open"]
    assert len(tried["times"]) > 5
    assert [(c["name"], c["readings"]["count"]) for c in tried["conditions"]] == [
        ("door", 60), ("outside", len(cold)), ("tape", 14)]  # fmt: skip


# ---------------------------------------------------------------------------- against a plain reading of what it should say
def _tree(rng: random.Random, depth: int = 0) -> dict[str, Any]:
    delay = {"on_delay": f"{rng.randint(1, 25)}min"} if rng.random() < 0.4 else {}
    pick = rng.random()
    if depth == 0 or (depth < 3 and pick < 0.5):
        join = rng.choice(["all", "any", "not"])
        kids = [_tree(rng, depth + 1) for _ in range(rng.randint(1, 3))]
        return {join: kids[0] if join == "not" else kids} | delay
    leaf = {"tag": rng.choice("abc"), rng.choice(["low", "high"]): 0.5}
    return leaf | delay | rng.choice([{"holds": True}, {"stale_after": f"{rng.randint(5, 30)}min"}])


def _plain(node: dict[str, Any], rows: dict[str, dict[int, float]], n: int) -> list[bool | None]:
    """Minute by minute, as the module's text says it."""
    if "not" in node:
        raw = [None if x is None else not x for x in _plain(node["not"], rows, n)]
    elif "all" in node or "any" in node:
        settles = "any" in node
        each = [_plain(x, rows, n) for x in node.get("all") or node["any"]]
        raw = [settles if settles in now else None if None in now else not settles for now in zip(*each, strict=True)]
    else:
        raw, last = [], None
        for m in range(n):
            last = m if m in rows[node["tag"]] else last
            stale = None if node.get("holds") else pd.Timedelta(node["stale_after"]).total_seconds() / 60
            if last is None or (stale is not None and m - last >= stale):
                raw.append(None)
            else:
                v = rows[node["tag"]][last]
                raw.append(v < node.get("low", -1) or v > node.get("high", 2))
    delay, since, out = pd.Timedelta(node.get("on_delay") or 0).total_seconds() / 60, None, []
    for m, x in enumerate(raw):
        since = since if x is None else (m if since is None else since) if x else None
        out.append(x if not x else m - since >= delay)
    return out


@pytest.mark.parametrize("seed", range(150))
def test_it_says_what_a_minute_by_minute_reading_does_however_the_runs_fall(seed):
    rng, n = random.Random(seed), 180
    node = _tree(rng)
    rows = {t: {m: float(rng.random() < 0.5) for m in rng.sample(range(n), rng.randint(1, 25))} for t in "abc"}
    data = pd.DataFrame({t: pd.Series({at(m): v for m, v in r.items()}) for t, r in rows.items()}).sort_index()
    first = min(min(r) for r in rows.values())
    want, on = [], None
    for m, x in enumerate(_plain(node, rows, n)):
        if m >= first and (x if on is None else x is False):
            want, on = (want, m) if on is None else ([*want, (on, m)], None)
    want += [(on, n - 1)] if on is not None else []
    for cuts in ([], sorted(rng.sample(range(first, n - 1), min(6, n - 1 - first)))):
        was: dict[str, Any] = {}
        got: dict[int, int] = {}
        for end in [*cuts, n - 1]:
            runs, was = conditions.judge(node, was, data[data.index <= at(end)], at(end))
            got |= {int((r["start"] - T0).total_seconds() / 60): int((r["end"] - T0).total_seconds() / 60) for r in runs}
        used = {leaf["tag"] for leaf in conditions.leaves(node)}
        if min(min(rows[t]) for t in used) == first:
            assert sorted(got.items()) == want
