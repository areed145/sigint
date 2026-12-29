"""Which things are back to how they were before some trouble (areed145/relay#578)."""

from __future__ import annotations

from typing import Any

import pandas as pd
import pytest
from test_setups import _setups
from test_story import NOW, _asset, _garage
from test_story import _Past as _Whole

from sigint.historians import Historians

DIP = NOW - pd.Timedelta("40min")
WELLS = {f"w{i}": f"w{i}.tubing_p" for i in range(1, 5)}


@pytest.fixture
def state(tmp_path, monkeypatch) -> str:
    monkeypatch.setenv("LATTICE_URL", "http://lattice")
    monkeypatch.delenv("SIGINT_ALARMS", raising=False)
    return f"sqlite:///{tmp_path}/s.db"


class _Past(_Whole):
    """With each tag's newest reading at its own time, as a historian gives it."""

    def last(self, tags: list[str], before: Any, after: Any = None) -> pd.DataFrame:
        d = self.data[self.data.index < before]
        return pd.concat([d[t].dropna().tail(1) for t in tags], axis=1, sort=True)


class _Plain:
    """One that can't say its newest reading, as most can't."""

    name = "plain"

    def __init__(self, data: pd.DataFrame) -> None:
        self.read = _Whole(data).read


def _pad(s: Any, limit: dict[str, Any] | None = None) -> pd.DataFrame:
    """A pad that loses its power. w1 is open again, w2 is still shut, w3 was shut all day, and w4 says nothing any more."""
    for w, tag in WELLS.items():
        _asset(s, w, entity=w, tags={"tubing_p": tag}, tubing_p=limit or {"high": 350, "on_delay": "10min"})
    t = pd.date_range(NOW - pd.Timedelta("1D"), NOW - pd.Timedelta("1min"), freq="1min")
    after = t >= DIP
    past = pd.DataFrame({tag: 120.0 for tag in WELLS.values()}, index=t)
    past.loc[after & (t < NOW - pd.Timedelta("10min")), "w1.tubing_p"] = 600.0
    past.loc[after, "w2.tubing_p"] = 600.0
    past["w3.tubing_p"] = 600.0
    past.loc[after, "w4.tubing_p"] = None
    return past


def _states(got: dict[str, Any]) -> dict[str, tuple[str, bool]]:
    return {t["entity"]: (t["state"], t["before"]) for t in got["things"]}


def test_each_thing_says_whether_it_is_back(state):
    s = _setups(state, _garage())
    got = s.recovery([*WELLS, "road"], DIP.isoformat(), _Past(_pad(s)), NOW)
    assert _states(got) == {"w1": ("fine", False), "w2": ("down", False), "w3": ("down", True), "w4": ("silent", False)}
    assert got["unwatched"] == ["road"]  # nothing here can say
    [row] = got["things"][1]["readings"]
    assert (row["role"], row["now"], row["high"]) == ("tubing_p", 600.0, 350)


def test_one_that_reports_only_changes_is_still_what_it_said(state):
    s = _setups(state, _garage())
    got = _states(s.recovery(list(WELLS), DIP, _Past(_pad(s, {"high": 350, "holds": True})), NOW))
    assert got["w4"] == ("fine", False) and got["w2"] == ("down", False)
    s = _setups(state + "2", _garage())
    got = _states(s.recovery(list(WELLS), DIP, _Past(_pad(s, {"silent_after": "15min"})), NOW))
    assert got["w4"] == ("silent", False) and got["w2"] == ("fine", False)


def test_a_limit_that_doesnt_apply_now_says_nothing(state, monkeypatch):
    s = _setups(state, _garage())
    past = _pad(s)
    monkeypatch.setattr("sigint.history.held", lambda a, *_: "workover" if a.id == "w2" else None)
    got = s.recovery(["w1", "w2"], DIP, _Past(past), NOW)
    assert _states(got) == {"w1": ("fine", False)} and got["unwatched"] == ["w2"]


def test_nobody_can_say_when_the_historian_cant_be_read(state):
    class _Down(_Past):
        def last(self, *a: Any) -> pd.DataFrame:
            raise OSError("no route")

    s = _setups(state, _garage())
    past = _pad(s)
    with pytest.raises(ConnectionError, match="no route"):
        s.recovery(["w1"], DIP, _Down(past), NOW)
    with pytest.raises(ConnectionError, match="no historian"):
        s.recovery(["w1"], DIP, None, NOW)
    with pytest.raises(ValueError, match="in the future"):
        s.recovery(["w1"], NOW + pd.Timedelta("1h"), _Past(past), NOW)


def test_over_http(state, monkeypatch):
    from fastapi.testclient import TestClient

    from sigint.headless import build

    monkeypatch.delenv("SIGINT_API_KEY", raising=False)
    h = build(state)
    c = TestClient(h.app)
    h.ops.setups.fetch, h.ops.now = _garage(), NOW
    h.ops.source = _Past(_pad(h.ops.setups))
    got = c.post("/ops/recovery", json={"entities": ["w1", "w2"], "since": DIP.isoformat()}).json()
    assert _states(got) == {"w1": ("fine", False), "w2": ("down", False)}
    assert c.post("/ops/recovery", json={"entities": [], "since": DIP.isoformat()}).status_code == 422
    assert c.post("/ops/recovery", json={"entities": ["w1"], "since": "soon"}).status_code == 422


def test_each_of_several_historians_is_read_as_it_can_be(state):
    """One that can't say its newest reading, whatever its age, is read a day back (areed145/relay#578)."""
    s = _setups(state, _garage())
    past = _Plain(_pad(s))
    both = Historians(past, {}, dict, s.registry)
    want = {"w1": ("fine", False), "w2": ("down", False), "w3": ("down", True), "w4": ("silent", False)}
    assert _states(s.recovery(list(WELLS), DIP.isoformat(), both, NOW)) == want


def test_one_that_is_down_with_nothing_from_before_isnt_said_to_have_been_down(state):
    s = _setups(state, _garage())
    past = _pad(s)
    past.loc[past.index < DIP, "w2.tubing_p"] = None
    assert _states(s.recovery(["w2"], DIP.isoformat(), _Plain(past), NOW)) == {"w2": ("down", False)}
