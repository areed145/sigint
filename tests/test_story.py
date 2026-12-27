"""The readings that belong beside an alert, and in what order they moved (areed145/sigint#129)."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlsplit

import numpy as np
import pandas as pd
import pytest
from test_ops_os import GraphLattice
from test_setups import _setups

from sigint import moves, story
from sigint.assets import Asset, MonitorEntry
from sigint.events import EventRecord

NOW = pd.Timestamp("2026-12-26 16:00", tz="UTC")
START = pd.Timestamp("2026-12-26 14:36", tz="UTC")
IMPACT = {"feeds", "part_of"}  # a unit takes its station down, and the station its wells


@pytest.fixture
def state(tmp_path, monkeypatch) -> str:
    monkeypatch.setenv("LATTICE_URL", "http://lattice")
    monkeypatch.delenv("SIGINT_ALARMS", raising=False)
    return f"sqlite:///{tmp_path}/s.db"


class _Lattice(GraphLattice):
    """With names on the relations, and what a failure reaches."""

    asked = 0
    no_impact: Exception | None = None  # what asking for it fails with

    def _rel(self, r: tuple[str, str, str]) -> dict[str, str]:
        return super()._rel(r) | {"to_name": self.things[r[2]][1]}

    def __call__(self, url: str) -> Any:
        self.asked += 1
        u = urlsplit(url)
        if not u.path.endswith("/impact"):
            return super().__call__(url)
        if self.no_impact:
            raise self.no_impact
        way, start = parse_qs(u.query)["direction"][0], u.path.split("/")[-2]
        seen, front = [start], [start]
        while front:
            step = [(r[1], r[2]) if way == "downstream" else (r[2], r[1]) for r in self.rels if r[0] in IMPACT]
            front = [b for a, b in step if a in front and b not in seen]
            seen += front
        return {"entities": [self._row(i) for i in seen[1:]]}


def _thing(name: str, kind: str = "device") -> tuple[str, str, dict, dict]:
    return (kind, f"lake/{name}", {}, {})


def _reading(name: str, role: str, unit: str | None = None, tag: str | None = None) -> tuple[str, str, dict, dict]:
    slug = tag or f"lake/sensor.{name.lower().replace(' ', '_')}"
    return ("entity", f"lake/{name}", {"device_class": role} | ({"unit": unit} if unit else {}), {"ha_entity": slug})


TEMP, POWER, DOOR, OUT = (
    "lake/sensor.freezer_temperature",
    "lake/sensor.freezer_power",
    "lake/sensor.garage_door",
    "lake/sensor.garage_humidity",
)


def _garage() -> _Lattice:
    return _Lattice(
        {
            "garage": _thing("Garage", "area"),
            "house": _thing("House", "site"),
            "freezer": _thing("Freezer"),
            "opener": _thing("Opener"),
            "t": _reading("Freezer Temperature", "temperature", "°F"),
            "p": _reading("Freezer Power", "power", "W"),
            "d": _reading("Garage Door", "door"),
            "h": _reading("Garage Humidity", "humidity", "%"),
            "room": _thing("Bedroom", "area"),
            "b": _reading("Bedroom Temperature", "temperature", "°F"),
        },
        [
            ("part_of", "t", "freezer"),
            ("part_of", "p", "freezer"),
            ("located_in", "freezer", "garage"),
            ("part_of", "d", "opener"),
            ("located_in", "opener", "garage"),
            ("located_in", "h", "garage"),
            ("part_of", "garage", "house"),
            ("part_of", "room", "house"),
            ("located_in", "b", "room"),
        ],
    )


def _span(a: str, b: str = "2026-12-26 16:00", every: str = "1min") -> pd.DatetimeIndex:
    return pd.date_range(a, b, freq=every, tz="UTC")


def _garage_past() -> pd.DataFrame:
    """The freezer's compressor stops at 10:36 and it warms up. The garage door was open for 11 minutes before."""
    t = _span("2026-12-25 06:00")
    died = pd.Timestamp("2026-12-26 10:36", tz="UTC")
    hours = ((t - died).total_seconds() / 3600).to_numpy()
    on = (np.arange(len(t)) % 50) < 22
    power = np.where(hours >= 0, 0.0, np.where(on, 118.0, 4.0))
    temp = np.where(hours < 0, 4 * np.sin(np.arange(len(t)) * 2 * np.pi / 50), 2 + hours * 4.0)
    door = pd.Series(
        [0.0, 1.0, 0.0], index=pd.DatetimeIndex(["2026-12-25 05:00", "2026-12-26 09:58", "2026-12-26 10:09"], tz="UTC")
    )
    humid = 40 + np.sin(np.arange(len(t)) / 90)
    return pd.DataFrame({TEMP: temp, POWER: power, OUT: humid}, index=t).join(door.rename(DOOR), how="outer")


class _Past:
    name = "fake"

    def __init__(self, data: pd.DataFrame) -> None:
        self.data, self.reads = data, 0

    def read(self, tags: list[str], start: Any, end: Any) -> pd.DataFrame:
        self.reads += 1
        d = self.data[[t for t in tags if t in self.data]]
        return d[(d.index >= start) & (d.index <= end)]

    def last(self, tags: list[str], before: Any, after: Any = None) -> pd.DataFrame:
        d = self.data[[t for t in tags if t in self.data]]
        return d[d.index < before].ffill().tail(1)


def _asset(s: Any, name: str = "freezer", entity: str = "freezer", tags: dict[str, str] | None = None, **limits: Any) -> Asset:
    tags = tags or {"temperature": TEMP, "power": POWER}
    limits = limits or {"temperature": {"high": 15}}
    a = Asset(
        id=name,
        tags=tags,
        entity=entity,
        name=name.title(),
        source={"lattice": "home", "limits": limits},
        setpoints=limits,
        units={TEMP: "°F", POWER: "W"},
        monitors=[MonitorEntry(f"limits:{r}", f"{name}/{r}", "limits", "range", "univariate", None, "fitted") for r in limits],
    )
    s.registry.put(a)
    return a


def _alert(asset: str = "freezer", role: str = "temperature", start: Any = START, open: bool = True, **kw: Any) -> EventRecord:
    tags = kw.pop("tags", [TEMP])
    return EventRecord(
        id=f"e-{asset}",
        asset=asset,
        monitor=f"limits:{role}",
        monitor_id="m",
        start=start.isoformat(),
        end=kw.pop("end", NOW).isoformat(),
        peak_score=1.0,
        open=open,
        tags=tags,
        entity=kw.pop("entity", asset),
        name=asset.title(),
        **kw,
    )


def _story(state: str, source: Any = None, lattice: Any = None, rec: EventRecord | None = None, **kw: Any) -> dict[str, Any]:
    s = _setups(state, lattice or _garage())
    _asset(s)
    rec = rec or _alert()
    return s.story(rec, [rec], source or _Past(_garage_past()), now=NOW, **kw)


def test_a_freezer_that_lost_its_power(state):
    got = _story(state)
    assert got["notes"] == [] and got["place"] == "Garage" and got["state"] == "open"
    assert got["namespace"] == "home"  # where in Lattice its things are
    assert got["says"] == "The power went to 0 first. The temperature followed."
    assert [(t["tag"], t["because"], t["watched"]) for t in got["tracks"]] == [
        (TEMP, "in alarm", True),
        (POWER, "same thing", False),
        (DOOR, "also in Garage", False),
    ]
    temp, power, door = got["tracks"]
    assert temp["limits"][0]["high"] == 15 and temp["unit"] == "°F" and temp["moved"]["did"] == "rose"
    assert power["moved"]["way"] == "down" and power["moved"]["until"] is None
    assert "2026-12-26T10:2" <= power["moved"]["at"] < "2026-12-26T10:37"  # as its last cycle ended, or the cut itself
    assert door["states"] == ["shut", "open"] and door["now"] == 0 and door["moved"]["did"] == "opened"
    assert door["moved"]["at"].startswith("2026-12-26T09:58") and door["moved"]["until"].startswith("2026-12-26T10:09")
    assert [(e["n"], e["kind"], e["what"]) for e in got["events"]] == [
        (1, "moved", "Garage Door opened"),
        (2, "moved", "the power went to 0"),
        (3, "moved", "the temperature rose"),
        (4, "alarm", "this alarm began"),
    ]
    [humid] = got["others"]  # it did nothing, and can still be asked for. The bedroom isn't looked at
    assert humid["tag"] == OUT and humid["moved"] is None and humid["readings"]


FOUND = [MonitorEntry("auto:robust_z", "power/z", "auto", "robust_z", "univariate", ["power"], "fitted")]  # by Sigint itself


@pytest.mark.parametrize("on, watched", [
    ({"monitors": FOUND}, True),
    ({"setpoints": {"power": {"silent_after": "6h"}}}, True),
    ({"monitors": FOUND, "last_run": {"monitors": {"auto:robust_z": {"provisional": True}}}}, False),  # still learning
])  # fmt: skip
def test_what_a_detector_watches_isnt_said_to_be_unwatched(state, on, watched):
    """areed145/sigint#134"""
    s = _setups(state, _garage())
    a = _asset(s, "power", "freezer", {"power": POWER}, power={})
    a.monitors = []
    for k, v in on.items():
        setattr(a, k, v)
    s.registry.put(a)
    got = _story(state)
    assert {t["tag"]: t["watched"] for t in got["tracks"]}[POWER] is watched


UNIT, HEADER = "GLC.unit_B_speed", "GLC.header_p"
WELLS = [f"GL-{i:02}" for i in range(1, 25)]


def _field() -> _Lattice:
    """A compression station with two units, and 24 wells that take their lift gas from it."""
    things = {
        "field": ("site", "north", {}, {}),
        "glc": ("station", "north/GLC", {}, {}),
        "glc-a": ("compressor", "north/GLC-A", {}, {}),
        "glc-b": ("compressor", "north/GLC-B", {}, {}),
        "a": _reading("GLC.unit_A_speed", "speed", "rpm", "GLC.unit_A_speed"),
        "b": _reading(UNIT, "speed", "rpm", UNIT),
        "hp": _reading(HEADER, "header_p", "psi", HEADER),
    }
    rels = [
        ("part_of", "a", "glc-a"),
        ("part_of", "b", "glc-b"),
        ("part_of", "hp", "glc"),
        ("part_of", "glc-a", "glc"),
        ("part_of", "glc-b", "glc"),
        ("part_of", "glc", "field"),
    ]
    for w in WELLS:
        things |= {
            w: ("well", f"north/{w}", {}, {}),
            f"{w}c": _reading(f"{w}.casing_p", "casing_p", "psi", f"{w}.casing_p"),
            f"{w}i": _reading(f"{w}.inj_rate", "inj_rate", "mcf/d", f"{w}.inj_rate"),
        }
        rels += [("part_of", f"{w}c", w), ("part_of", f"{w}i", w), ("feeds", "glc", w), ("part_of", w, "field")]
    return _Lattice(things, rels)


TRIP = pd.Timestamp("2026-12-26 14:36", tz="UTC")


def _field_past(trips: bool = True) -> pd.DataFrame:
    t = _span("2026-12-25 06:00")
    rng = np.random.default_rng(3)
    late = ((t - TRIP).total_seconds() / 60).to_numpy() if trips else np.full(len(t), -1.0)
    out = {
        UNIT: np.where(late >= 0, 0, 1155 + rng.normal(0, 2, len(t))),
        "GLC.unit_A_speed": 1146 + rng.normal(0, 2, len(t)),
        HEADER: 1180 + rng.normal(0, 2, len(t)) - np.clip(late, 0, 40) * 2,
    }
    for i, w in enumerate(WELLS):
        out[f"{w}.casing_p"] = 970 + rng.normal(0, 3, len(t)) - np.clip(late - 10 - i, 0, 40) * 1.7
        out[f"{w}.inj_rate"] = 700 + rng.normal(0, 8, len(t))
    return pd.DataFrame(out, index=t)


def _trip(state: str, trips: bool = True) -> dict[str, Any]:
    s = _setups(state, _field())
    _asset(s, "glc-b", tags={"speed": UNIT}, speed={"low": 300})
    _asset(s, "glc", tags={"header_p": HEADER}, header_p={"low": 1110})
    events = [_alert("glc-b", "speed", TRIP, tags=[UNIT])]
    for i, w in enumerate(WELLS):
        _asset(s, w, w, {"casing_p": f"{w}.casing_p", "inj_rate": f"{w}.inj_rate"}, casing_p={"low": 920})
        if i > 1:
            events.append(_alert(w, "casing_p", TRIP + pd.Timedelta(f"{30 + i}min"), tags=[f"{w}.casing_p"]))
    return s.story(events[0], events, _Past(_field_past(trips)), now=NOW)


def test_wells_that_follow_a_trip_are_one_band(state):
    got = _trip(state)
    assert got["says"] == "The speed went to 0 first. GLC header p and 24 more followed."
    speed, header, wells = got["tracks"]
    assert (speed["why"], header["why"], header["because"]) == ("alarm", "whole", "GLC-B is part of it")
    assert wells["kind"] == "band" and wells["because"] == "depends on GLC-B" and wells["label"] == "24 × casing p"
    assert {r["entity"] for r in wells["rows"]} == set(WELLS)
    moves = [r["moved"]["at"] for r in wells["rows"]]
    assert moves == sorted(moves) and wells["rows"][0]["entity"] in WELLS[:3]  # the first to move is first
    assert all(r["watched"] and r["limits"][0]["low"] == 920 for r in wells["rows"])
    assert max(len(r["drawn"]) for r in wells["rows"]) <= 81  # a row is short: 24 of them mustn't weigh much
    whats = [e["what"] for e in got["events"]]
    assert whats[0] in ("this alarm began", "the speed went to 0") and "alarm on Gl-03, the first of 22" in whats
    assert [o["label"] for o in got["others"]] == ["GLC unit A speed"]


def test_on_a_quiet_day_nothing_moved(state):
    got = _trip(state, trips=False)
    assert len(got["tracks"]) == 1 and all(o["moved"] is None for o in got["others"])
    assert got["says"] == "No sudden change that lasted was found around this alarm."


def test_a_reading_a_person_adds_is_drawn(state):
    got = _story(state, add=[OUT, OUT])
    assert [t["why"] for t in got["tracks"]] == ["alarm", "asked", "same", "place"] and got["tracks"][1]["drawn"]
    assert got["others"] == []


def test_without_lattice_its_own_readings_still_come(state):
    def down(url: str) -> Any:
        raise OSError("connection refused")

    got = _story(state, lattice=down)
    assert got["place"] is None and "connection refused" in got["notes"][0]
    assert [t["tag"] for t in got["tracks"]] == [TEMP, POWER] and got["says"].startswith("The power went to 0 first.")


def test_without_a_historian_what_is_around_it_still_comes(state):
    class Broken(_Past):
        def read(self, *a: Any) -> pd.DataFrame:
            raise OSError("no route")

    got = _story(state, Broken(_garage_past()))
    assert "the historian can't be read" in got["notes"][0] and got["says"] is None
    assert [t["tag"] for t in got["tracks"]] == [TEMP] and {o["tag"] for o in got["others"]} == {POWER, DOOR, OUT}


def test_what_is_around_a_thing_is_asked_once(state):
    fake, s = _garage(), _setups(state)
    s = _setups(state, fake)
    _asset(s)
    rec, past = _alert(), _Past(_garage_past())
    s.story(rec, [rec], past, now=NOW)
    asked = fake.asked
    s.story(rec, [rec], past, now=NOW)
    assert fake.asked == asked


def test_an_alert_that_is_over_shows_what_came_after(state):
    rec = _alert(open=False, end=START + pd.Timedelta("10min"))
    got = _story(state, rec=rec)
    assert got["until"] == (START + pd.Timedelta("40min")).isoformat() and got["state"] == "closed"
    assert got["since"] == (START - pd.Timedelta("6h")).isoformat()


def test_a_long_alert_shows_its_first_days():
    since, until, cut = story.window(_alert(start=NOW - pd.Timedelta("9D")), NOW)
    assert cut and until - since == pd.Timedelta("4D")


def _s(values: Any, index: pd.DatetimeIndex) -> pd.Series:
    return pd.Series(np.asarray(values, float), index=index)


def test_a_spike_or_a_slow_day_is_no_move():
    t = _span("2026-12-25 06:00")
    since = START - pd.Timedelta("6h")
    swing = 60 + 5 * np.sin(np.arange(len(t)) * 2 * np.pi / 1440)
    assert moves.moved(_s(swing, t), None, since, START, NOW) is None
    swing[-90:-88] = 99
    assert moves.moved(_s(swing, t), None, since, START, NOW) is None
    swing[-90:-60] = 99
    got = moves.moved(_s(swing, t), None, since, START, NOW)
    assert got and got.way == 1 and got.until == t[-60]


def test_too_few_readings_say_nothing():
    t = _span("2026-12-26 10:00", every="2h")
    assert moves.moved(_s([1, 1, 9, 9], t), None, START - pd.Timedelta("6h"), START, NOW) is None


def test_a_motion_sensor_that_changes_all_day_is_no_news():
    t = _span("2026-12-25 06:00", every="7min")
    s = _s(np.arange(len(t)) % 2, t)
    assert moves.two_state(s, 0, "motion", t[0], START - pd.Timedelta("6h"), START, NOW) is None


def test_a_door_that_was_open_already_is_no_news():
    t = _span("2026-12-26 09:00", every="1h")
    assert moves.two_state(_s([1] * len(t), t), 1, "door", t[0], START - pd.Timedelta("6h"), START, NOW) is None


def _hours(h: float) -> pd.Timestamp:
    return START - pd.Timedelta(hours=h)


def test_power_that_failed_long_before_the_alarm_is_still_first(state):
    past = _garage_past()
    died = _hours(9)
    past.loc[past.index >= died, POWER] = 0.0
    late = ((past.index - died).total_seconds() / 3600).to_numpy()
    past.loc[past.index >= died, TEMP] = (2 + late * 1.6)[late >= 0]
    got = _story(state, _Past(past))
    assert got["says"] == "The power went to 0 first. The temperature followed."
    power = next(t for t in got["tracks"] if t["tag"] == POWER)
    assert pd.Timestamp(power["moved"]["at"]) - died < pd.Timedelta("1min")
    assert pd.Timestamp(got["since"]) < died  # and it is drawn from there
    assert got["events"][0]["what"] == "the power went to 0"


def test_a_restart_that_didnt_help_doesnt_change_the_order(state):
    past = _garage_past()
    past.loc[(past.index >= "2026-12-26 14:28") & (past.index < "2026-12-26 14:32"), POWER] = 118
    got = _story(state, _Past(past))
    power = next(t for t in got["tracks"] if t["tag"] == POWER)
    assert power["moved"]["at"].startswith("2026-12-26T10:3") and got["says"].startswith("The power went to 0 first.")


def test_a_reading_that_is_sent_once_as_it_changes_can_move():
    since, t = _hours(12), pd.DatetimeIndex([_hours(9), _hours(-1)])
    got = moves.moved(_s([0, 0], t), 118.0, since, START, NOW)
    assert got and got.at == t[0] and got.did == "went to 0" and got.until is None
    assert moves.moved(_s([70.5], t[:1]), 70.0, since, START, NOW) is None  # nobody can say what is usual for it
    often = _span("2026-12-25 02:00", "2026-12-26 09:00", "20min")
    s = pd.concat([_s(70 + np.arange(len(often)) % 3, often), _s([40], pd.DatetimeIndex([_hours(4)]))])
    got = moves.moved(s, None, since, START, NOW)
    assert got and got.did == "fell" and got.at == _hours(4)


def test_a_door_is_judged_by_how_it_was_even_before_it_said_anything():
    since, read = _hours(12), _hours(36)
    was_open = pd.DatetimeIndex([since - pd.Timedelta("50min"), since - pd.Timedelta("10min")])
    again = pd.DatetimeIndex(["2026-12-26 10:00", "2026-12-26 10:09"], tz="UTC")
    got = moves.two_state(_s([1, 0, 1, 0], was_open.append(again)), 0.0, "door", read, since, START, NOW)
    assert got and got.did == "opened" and (got.at, got.until) == tuple(again)


def test_a_door_that_has_been_open_since_the_night_says_so_now(state):
    past = _garage_past()
    past[DOOR] = np.nan
    past.loc[past.index[0], DOOR] = 0.0
    past.loc[_hours(10), DOOR] = 1.0
    door = next(t for t in _story(state, _Past(past))["tracks"] if t["tag"] == DOOR)
    assert door["now"] == 1 and door["moved"]["until"] is None


def test_when_what_depends_on_it_cant_be_read_it_says_so_and_asks_again(state, monkeypatch):
    monkeypatch.setattr("sigint.around.RETRY", 0.0)
    fake = _field()
    fake.no_impact = TimeoutError("timed out")
    s = _setups(state, fake)
    _asset(s, "glc-b", tags={"speed": UNIT}, speed={"low": 300})
    rec, past = _alert("glc-b", "speed", TRIP, tags=[UNIT]), _Past(_field_past())
    got = s.story(rec, [rec], past, now=NOW)
    assert "isn't known: timed out" in got["notes"][0] and len(got["tracks"]) == 2  # what it is part of still is
    fake.no_impact = None
    assert s.story(rec, [rec], past, now=NOW)["notes"] == []


def test_an_older_lattice_without_impact_is_no_trouble(state):
    from urllib.error import HTTPError

    fake = _garage()
    fake.no_impact = HTTPError("u", 404, "Not Found", None, None)  # type: ignore[arg-type]
    assert _story(state, lattice=fake)["notes"] == []


def test_a_relation_to_something_that_isnt_loaded_is_passed_over(state):
    class Gap(_Lattice):
        def __call__(self, url: str) -> Any:
            got = super().__call__(url)
            if "relations" in got and "/neighbors" not in url:
                got["relations"] = [{"type": "part_of", "from_entity": "freezer", "to_entity": None}, *got["relations"]]
            return got

    g = _garage()
    got = _story(state, lattice=Gap(g.things, g.rels))
    assert got["notes"] == [] and got["place"] == "Garage"


def test_two_alarms_on_a_well_both_count(state):
    s = _setups(state, _field())
    _asset(s, "glc-b", tags={"speed": UNIT}, speed={"low": 300})
    _asset(s, "gl-03", "GL-03", {"casing_p": "GL-03.casing_p"}, casing_p={"low": 920})
    _asset(s, "alarm-3", "GL-03", {"inj_rate": "GL-03.inj_rate"}, inj_rate={"low": 100})
    rec = _alert("glc-b", "speed", TRIP, tags=[UNIT])
    got = s.story(rec, [rec], _Past(_field_past()), now=NOW)
    seen = {t["tag"] for t in got["tracks"]} | {o["tag"] for o in got["others"]}
    assert {"GL-03.casing_p", "GL-03.inj_rate"} <= seen
    assert not any("GL-04" in t for t in seen)  # no alarm watches it, and being on the same field says nothing


def test_an_alert_on_many_readings_still_has_five_tracks(state):
    s = _setups(state, _field())
    tags = {f"r{i}": f"{w}.casing_p" for i, w in enumerate(WELLS)}
    _asset(s, "all", "field", tags, r0={"low": 1})
    rec = _alert("all", "r0", TRIP, tags=list(tags.values()), entity="field")
    got = s.story(rec, [rec], _Past(_field_past()), now=NOW)
    assert len(got["tracks"]) <= story.TRACKS and sum(t["why"] == "alarm" for t in got["tracks"]) == story.MOST_ALARM


@pytest.mark.parametrize("open", [True, False])
def test_a_sensor_that_went_quiet_says_when_it_was_last_heard(state, open):
    past = _garage_past()
    last = _hours(20)  # it is silent for 20 hours before that is an alert
    end = NOW if open else START + pd.Timedelta("30min")
    past.loc[(past.index > last) & (past.index < end), TEMP] = np.nan
    rec = _alert(open=open, end=end)
    rec.monitor = "silent:temperature"
    got = _story(state, _Past(past), rec=rec)
    assert got["says"] == "The temperature stopped reporting."
    heard = next(e for e in got["events"] if e["what"] == "last reading of the temperature")
    assert last - pd.Timestamp(heard["at"]) < pd.Timedelta("1min") and got["tracks"][0]["drawn"]


def test_without_a_reading_of_its_own_nothing_is_said(state):
    past = _garage_past()
    past[TEMP] = np.nan
    assert _story(state, _Past(past))["says"] is None


def test_one_that_left_its_range_just_before_the_search_keeps_its_time():
    t = _span("2026-12-25 02:00")
    since, died = _hours(12), _hours(12) - pd.Timedelta("20min")
    got = moves.moved(_s(np.where(t < died, 118 + np.arange(len(t)) % 3, 0), t), None, since, START, NOW)
    assert got and got.at == died


def test_one_that_is_read_seldom_is_not_said_to_be_second(state):
    """Humidity is read every 15 minutes, so when it is seen to have changed it may have done so before the power."""
    past = _garage_past()
    past.loc[past.index >= "2026-12-26 10:37", OUT] = 70
    past.loc[past.index.minute % 15 != 0, OUT] = np.nan
    got = _story(state, _Past(past))
    assert got["says"] == ("The power went to 0 first. The temperature followed. "
                           "Garage Humidity may have moved before that: it is read seldom.")  # fmt: skip


def test_an_alarm_that_crept_up_isnt_said_to_be_usual(state):
    past = _garage_past()
    past[TEMP] = np.minimum(np.linspace(0, 24, len(past)), 16)  # over many hours, and past its limit long since
    got = _story(state, _Past(past))
    assert got["says"] == "The power went to 0. The temperature had no sudden change of its own."


def test_a_door_that_only_said_it_shut_was_open_before():
    t = pd.DatetimeIndex([_hours(13), _hours(2)])
    got = moves.two_state(_s([1, 0], t), None, "door", _hours(36), _hours(12), START, NOW)
    assert got and got.did == "opened" and got.at == t[0] and got.until == t[1]


def test_a_reading_added_from_elsewhere_isnt_named_after_this_thing(state):
    past = _garage_past()
    past["lake/sensor.attic"] = 70.0
    got = _story(state, _Past(past), add=["lake/sensor.attic"])
    assert next(t for t in got["tracks"] if t["why"] == "asked")["label"] == "sensor.attic"


def test_an_alarm_that_joins_conditions_draws_each(state):
    s = _setups(state, _garage())
    a = _asset(s)
    cond = [{"entity": "freezer", "name": "Freezer", "role": "temperature", "tag": TEMP, "high": 15},
            {"entity": "opener", "name": "Opener", "role": "door", "tag": DOOR, "high": 0.5}]  # fmt: skip
    a.tags, a.conditions, a.setpoints, a.monitors = {"temperature": TEMP, "door": DOOR}, {"all": cond}, {}, []
    a.source = a.source | {"limits": {}}
    s.registry.put(a)
    rec = _alert(tags=[])
    rec.monitor = "conditions"
    got = s.story(rec, [rec], _Past(_garage_past()), now=NOW)
    assert [(t["tag"], t["why"], t["thing"]) for t in got["tracks"]] == [
        (TEMP, "alarm", "Freezer"), (DOOR, "alarm", "Opener"), (POWER, "same", "Freezer")]  # fmt: skip
    assert got["tracks"][0]["limits"][0]["kind"] == "conditions"
    assert got["says"] == "Freezer Power went to 0 first. Freezer Temperature followed."  # each named by its thing


def test_the_route(state, monkeypatch):
    from fastapi.testclient import TestClient

    from sigint.headless import build

    monkeypatch.delenv("SIGINT_API_KEY", raising=False)
    h = build(state)
    c = TestClient(h.app)
    h.ops.setups.fetch, h.ops.source, h.ops.now = _garage(), _Past(_garage_past()), NOW
    _asset(h.ops.setups)
    h.ops.event_log.put(_alert())
    got = c.get("/ops/events/e-freezer/story", params={"add": OUT, "points": 50}).json()
    assert [t["tag"] for t in got["tracks"]] == [TEMP, OUT, POWER, DOOR] and len(got["tracks"][0]["drawn"]) <= 52
    assert c.get("/ops/events/nope/story").status_code == 404
    assert c.get("/ops/events/e-freezer/story", params={"add": ["x"] * 9}).status_code == 422
