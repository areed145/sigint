"""When an alarm that isn't saved would have gone off in the past (areed145/relay#198)."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
import pytest
from test_ops_os import _house
from test_setups import _down, _setups
from test_single_alarms import DAMP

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


def _live(state: str, alarm: dict[str, Any], source: _Source, since: str = "3D") -> list[tuple[str, str]]:
    """What the live alarm sends over the same week."""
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
        (DAMP | {"limit": {"high": 80, "on_delay": "10min", "holds": True}}, _Source(_week(**HOT)[::7], last=True), 3),
        (DAMP | {"limit": None, "silent_after": "3h"},
         _Source(_week()[lambda s: (s.index < "2026-12-19 00:00+00:00") | (s.index > "2026-12-19 09:00+00:00")]), 1),
    ],
)  # fmt: skip
def test_it_says_what_the_live_alarm_would_have_sent(state, alarm, source, n):
    got = _setups(state).try_alarm(alarm, source, since="3D", until=END)
    assert [(t["at"], t["start"]) for t in got["times"]] == _live(state, alarm, source) and len(got["times"]) == n
    assert all(t["end"] and t["at"] >= t["start"] for t in got["times"])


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
    assert first["end"].startswith("2026-12-14T03:59") and last["end"] is None  # it is still going on


def test_nothing_is_saved_or_sent(state):
    s = _setups(state)
    got = s.try_alarm(DAMP, _Source(_week(**HOT)), until=END)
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


def test_what_cant_be_tried_is_refused(state):
    s = _setups(state)
    for bad in ("soon", "7", "0D", "60D", ""):
        with pytest.raises(ValueError, match="since"):
            s.try_alarm(DAMP, _Source(_week()), since=bad, until=END)
    with pytest.raises(ValueError):
        s.try_alarm(DAMP | {"limit": {}}, _Source(_week()), until=END)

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
