"""The past of a reading, to chart, with the limits its alarms have (areed145/sigint#122)."""

from __future__ import annotations

from typing import Any

import pandas as pd
import pytest
from test_ops_os import _house
from test_setups import _setups
from test_single_alarms import DAMP
from test_tryout import END, TAG, _Source, _week

from sigint.assets import Asset, MonitorEntry

DOOR = "lake/binary_sensor.front"


@pytest.fixture
def state(tmp_path, monkeypatch) -> str:
    monkeypatch.setenv("LATTICE_URL", "http://lattice")
    monkeypatch.delenv("SIGINT_ALARMS", raising=False)
    return f"sqlite:///{tmp_path}/s.db"


def _runs(*names: str, status: str = "fitted") -> list[MonitorEntry]:
    return [MonitorEntry(n, n, "limits", "range", "univariate", None, status) for n in names]


class _Two:
    """A room's temperature each minute, and a door that last said something nine days ago."""

    name = "fake"

    def __init__(self) -> None:
        self.reads: list[list[str]] = []
        self.data = pd.DataFrame({TAG: _week(spike=("2026-12-20 12:00", "2026-12-20 12:02", 99.0))})

    def read(self, tags: list[str], start: Any, end: Any) -> pd.DataFrame:
        self.reads.append(tags)
        d = self.data
        return d[(d.index >= start) & (d.index <= end)]

    def last(self, tags: list[str], before: Any, after: Any = None) -> pd.DataFrame:
        return pd.DataFrame({DOOR: [1.0], TAG: [70.5]}, index=[before - pd.Timedelta("9D")])


def test_a_day_of_two_tags_is_one_read_and_a_spike_shows(state):
    src = _Two()
    got = _setups(state).history([TAG, DOOR, TAG], src, until=END)
    assert src.reads == [[TAG, DOOR]] and got["note"] is None
    room, door = got["tags"]
    assert room["now"] == pytest.approx(_week().iloc[-1]) and room["at"] == END.isoformat()
    assert 280 <= len(room["drawn"]) <= 302 and max(hi for _, _, hi, _ in room["drawn"]) == 99
    assert room["drawn"][0][0] >= "2026-12-19T23" and room["before"]["value"] == 70.5
    # it says something only when it moves: nothing to draw, and still what it last was
    assert door["drawn"] == [] and door["now"] == door["before"]["value"] == 1
    assert door["at"] == (END - pd.Timedelta("10D")).isoformat()


def test_only_alarms_that_are_on_have_limits(state):
    s = _setups(state)
    s.put_alarm("damp", DAMP)
    a = s.registry.get("alarm-damp")
    [tag] = a.tags.values()

    def limits() -> list[dict[str, Any]]:
        return s.history([tag], _Two(), until=END)["tags"][0]["limits"]

    [limit] = limits()
    assert limit["alarm"] == "damp" and limit["kind"] == "limits" and limit["summary"] == DAMP["summary"]
    assert {k: limit[k] for k in ("low", "high")} == {k: DAMP["limit"].get(k) for k in ("low", "high")}
    s.registry.set_status("alarm-damp", "paused")
    assert limits() == []
    s.registry.set_status("alarm-damp", "active")
    assert limits() == [limit]
    a = s.registry.get("alarm-damp")
    a.source = a.source | {"trial": True}
    s.registry.put(a)
    assert limits() == []


def test_every_kind_of_threshold_is_named_by_its_alarm(state):
    s = _setups(state)
    joined = {"all": [{"role": "t", "tag": TAG, "high": 80}, {"not": {"role": "d", "tag": DOOR, "high": 0.5}}]}
    s.registry.put(Asset("room", {"t": TAG}, setpoints={"t": {"low": 55}, "gone": {"low": 1}}, units={TAG: "°F"},
                         source={"forecast": {"t": {"low": 58, "horizon": "6h"}}},
                         monitors=_runs("limits:t", "limits:gone", "forecast:t")))  # fmt: skip
    s.registry.put(Asset("both", {"t": TAG, "d": DOOR}, conditions=joined))
    s.registry.put(Asset("broken", {"t": TAG}, setpoints={"t": {"low": 1}}, monitors=_runs("limits:t", status="error")))
    s.registry.put(Asset("quiet", {"t": TAG}, setpoints={"t": {"silent_after": "6h"}}))
    room, door = s.history([TAG, DOOR], _Two(), until=END)["tags"]
    assert room["unit"] == "°F" and door["limits"] == []  # past what must not be so is fine
    assert [(x["alarm"], x["kind"], x["low"], x["high"]) for x in sorted(room["limits"], key=lambda x: x["alarm"])] == [
        ("both:conditions", "conditions", None, 80), ("room:forecast:t", "forecast", 58, None),
        ("room:limits:t", "limits", 55, None),
    ]  # fmt: skip


def test_without_a_historian_the_limits_still_come(state):
    s = _setups(state)
    s.registry.put(Asset("room", {"t": TAG}, setpoints={"t": {"low": 55}}, monitors=_runs("limits:t")))
    for source, why in ((None, "reads no historian"), (object(), "historian can't be read")):
        got = s.history([TAG], source, until=END)
        assert why in got["note"] and got["tags"][0]["limits"][0]["low"] == 55 and got["tags"][0]["now"] is None


def test_history_over_http(state, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from sigint.headless import build

    monkeypatch.delenv("SIGINT_API_KEY", raising=False)
    _week().rename_axis("timestamp").to_frame(TAG).to_csv(tmp_path / "d.csv")
    h = build(state, source=f"file:{tmp_path}/d.csv")
    h.ops.setups.fetch, h.ops.now = _house(), END
    c = TestClient(h.app)
    got = c.get("/ops/history", params={"tag": [TAG, "lake/nothing"], "since": "7D", "points": 50}).json()
    assert 45 <= len(got["tags"][0]["drawn"]) <= 52 and got["tags"][0]["before"] is None  # a file can't say
    assert got["tags"][1]["now"] is None and got["note"] is None
    then = END - pd.Timedelta("3D")
    past = c.get("/ops/history", params={"tag": TAG, "since": "6h", "until": then.isoformat()}).json()
    drawn = [pd.Timestamp(d[0]) for d in past["tags"][0]["drawn"]]
    assert len(drawn) > 20 and then - pd.Timedelta("7h") < drawn[0] and drawn[-1] <= then and pd.Timestamp(past["until"]) == then
    assert c.get("/ops/history", params={"tag": TAG, "until": "then"}).status_code == 422
    assert c.get("/ops/history").status_code == 422
    assert c.get("/ops/history", params={"tag": TAG, "since": "99D"}).status_code == 422
    assert c.get("/ops/history", params={"tag": [f"t{i}" for i in range(25)]}).status_code == 422


def test_a_source_without_a_last_reading_is_enough(state):
    got = _setups(state).history([TAG], _Source(_week()), since="6h", until=END)["tags"][0]
    assert got["before"] is None and got["now"] is not None


def test_a_template_forecasts_to_its_outer_limit(state):
    s = _setups(state)
    s.registry.put(Asset("c", {"t": TAG}, setpoints={"t": {"high_high": 180}}, monitors=_runs("limits:t", "forecast:t")))
    [limit] = s.history([TAG], _Two(), until=END)["tags"][0]["limits"]
    assert (limit["kind"], limit["high"]) == ("forecast", 180)


def test_an_alarm_that_the_mode_holds_back_says_so(state):
    s = _setups(state)
    s.put_alarm("damp", DAMP | {"modes": ["away"]})
    [tag] = s.registry.get("alarm-damp").tags.values()
    now = pd.Timestamp.now(tz="UTC").isoformat()

    def held(mode: str) -> Any:
        s.modes.put({"site": "lake", "mode": mode, "since": now, "said": pd.Timestamp.now(tz="UTC").isoformat(),
                     "modes": ["home", "away"]})  # fmt: skip
        return s.history([tag], _Two(), until=END)["tags"][0]["limits"][0]["held"]

    assert held("home") == "home" and held("away") is None


def test_the_readings_are_drawn_when_the_ones_before_cant_be_read(state):
    src = _Two()
    src.last = lambda *_: 1 / 0  # type: ignore[method-assign]
    got = _setups(state).history([TAG], src, until=END)
    assert got["note"] is None and got["tags"][0]["drawn"] and got["tags"][0]["before"] is None


def test_too_much_at_a_time_is_refused(state):
    with pytest.raises(ValueError, match="too much at a time"):
        _setups(state).history([f"t{i}" for i in range(24)], _Two(), since="31D")


def test_a_tag_is_only_text_to_influx():
    from sigint.connectors.influx import flux

    assert r'"\${r.site}"' in flux("b", ["${r.site}"], END, END)


def test_a_stretch_says_what_it_ended_at(state):
    """A door that opened and shut within one stretch is shut after it, which the lowest and highest can't say."""
    src = _Two()
    at = END - pd.Timedelta("3h")
    src.data = pd.DataFrame({DOOR: [1.0, 0.0]}, index=[at, at + pd.Timedelta("20s")])
    [[_, lo, hi, last]] = _setups(state).history([DOOR], src, until=END)["tags"][0]["drawn"]
    assert (lo, hi, last) == (0, 1, 0)
