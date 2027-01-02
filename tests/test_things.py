"""A thing with the readings of what is in it, how each is watched and which stands out (areed145/sigint#127)."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
import pytest
from test_setups import _setups
from test_story import (
    DOOR,
    NOW,
    OUT,
    POWER,
    TEMP,
    _alert,
    _asset,
    _garage_past,
    _Lattice,
    _Past,
    _reading,
    _thing,
)
from test_story import _garage as _story_garage

from sigint import things
from sigint.alarm_records import AlarmBook, AlarmRecord
from sigint.assets import Asset, MonitorEntry


@pytest.fixture
def state(tmp_path, monkeypatch) -> str:
    monkeypatch.setenv("LATTICE_URL", "http://lattice")
    monkeypatch.delenv("SIGINT_ALARMS", raising=False)
    return f"sqlite:///{tmp_path}/s.db"


class _Named(_Lattice):
    """A Lattice that knows its things by their ids here, too."""

    def __call__(self, url: str) -> Any:
        ref = url.partition("/lookup?ref=")[2]
        if not ref:
            return super().__call__(url)
        self.asked += 1
        return {"entities": [ref] if ref in self.things else []}


def _garage() -> _Named:
    g = _story_garage()
    return _Named(g.things, g.rels)


def _by_tag(got: dict[str, Any], i: int = 0) -> dict[str, dict[str, Any]]:
    return {r["tag"]: r for r in got["things"][i]["readings"]}


def _monitor(name: str, columns: list[str] | None = None, status: str = "fitted") -> MonitorEntry:
    return MonitorEntry(name, f"x/{name}", "k", "d", "univariate", columns, status)


def test_a_room_lists_what_is_in_it_with_one_read(state):
    s, src = _setups(state, _garage()), _Past(_garage_past())
    _asset(s)
    got = s.things(["garage", "freezer", "nope"], [], src, NOW)
    assert src.reads == 1 and got["note"] is None
    room, freezer, nope = got["things"]
    assert room["name"] == "Garage" and room["kind"] == "area"
    # its own sensor first, then those of the devices in it
    assert [r["tag"] for r in room["readings"]] == [OUT, POWER, TEMP, DOOR]
    assert [r["label"] for r in room["readings"]] == ["humidity", "Freezer Power", "Freezer Temperature", "Garage Door"]
    assert [r["label"] for r in freezer["readings"]] == ["power", "temperature"]
    assert room["readings"][2]["thing"] == "Freezer" and room["readings"][2]["entity"] == "freezer"
    assert nope["readings"] == [] and "nope" in nope["note"]


def test_a_thing_with_a_reading_of_its_own_still_has_those_of_what_is_in_it(state):
    lat = _garage()
    kind, name, attributes, _ = lat.things["freezer"]
    lat.things["freezer"] = (kind, name, attributes, {"ha_entity": "lake/freezer.mode"})  # as a well has its mode
    s = _setups(state, lat)
    _asset(s)
    [freezer] = s.things(["freezer"], [], _Past(_garage_past()), NOW)["things"]
    assert {"lake/freezer.mode", TEMP, POWER} == {r["tag"] for r in freezer["readings"]}


def test_a_reading_goes_by_what_lattice_says_people_call_it(state):
    g = _garage()
    g.things["t"][2]["label"] = "air in the freezer"
    got = _setups(state, g).things(["freezer", "garage"], [], _Past(_garage_past()), NOW)
    assert [r["label"] for r in got["things"][0]["readings"]] == ["power", "air in the freezer"]
    assert _by_tag(got, 1)[TEMP]["label"] == "Freezer air in the freezer" and _by_tag(got)[TEMP]["role"] == "temperature"


def test_a_reading_is_a_thing_with_one(state):
    got = _setups(state, _garage()).things(["t"], [], _Past(_garage_past()), NOW)
    [r] = got["things"][0]["readings"]
    assert r["tag"] == TEMP and r["now"] == pytest.approx(23.6) and r["unit"] == "°F"


def test_a_reading_that_kept_its_value_didnt_vary(state):
    past = _garage_past()
    past[TEMP] = 5.0
    got = _by_tag(_setups(state, _garage()).things(["freezer"], [], _Past(past), NOW))
    assert got[TEMP]["now"] == 5.0 and got[TEMP]["varied"] is False and got[POWER]["varied"] is True


def test_what_stands_out(state):
    s = _setups(state, _garage())
    _asset(s)
    rows = _by_tag(s.things(["garage"], [], _Past(_garage_past()), NOW))
    assert rows[TEMP]["stands"] == "past"  # nobody was told yet, and it is
    assert rows[POWER]["stands"] == "moved" and rows[POWER]["moved"]["did"] == "went to 0"
    assert rows[OUT]["stands"] is None and rows[OUT]["now"] is not None
    assert rows[POWER]["varied"] and rows[DOOR]["varied"]
    assert rows[DOOR]["stands"] is None and rows[DOOR]["states"] == ["shut", "open"]  # it was open, and shut again
    rows = _by_tag(s.things(["garage"], [_alert()], _Past(_garage_past()), NOW))
    assert rows[TEMP]["stands"] == "alert" and rows[TEMP]["alert"]["id"] == "e-freezer"
    assert rows[POWER]["alert"] is None


@pytest.mark.parametrize("kw", [{"open": False}, {"sent": False}, {"suppressed": {"mode": "away"}}])
def test_an_alert_nobody_was_told_of_is_none(state, kw):
    s = _setups(state, _garage())
    _asset(s)
    assert _by_tag(s.things(["freezer"], [_alert(**kw)], _Past(_garage_past()), NOW))[TEMP]["alert"] is None


def test_of_two_alerts_the_more_severe_is_named(state):
    s = _setups(state, _garage())
    _asset(s)
    late = _alert(severity="critical", start=NOW - pd.Timedelta("5min"))
    late.id = "late"
    assert _by_tag(s.things(["freezer"], [_alert(), late], _Past(_garage_past()), NOW))[TEMP]["alert"]["id"] == "late"


def _how(a: Asset, book: AlarmBook | None = None, modes: Any = None) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for tag, x in things.watched_by(a, book or AlarmBook([]), modes):
        out.setdefault(tag, []).append(x["by"])
    return out


def test_every_way_of_watching_is_named():
    limits = {"t": {"high": 1, "silent_after": "6h"}, "w": {"silent_after": "6h"}}
    a = Asset("a", {"t": TEMP, "w": POWER, "o": OUT}, setpoints=limits, source={"forecast": {"t": {"high": 1}}},
              monitors=[_monitor(n) for n in ("limits:t", "limits:w", "forecast:t")])  # fmt: skip
    assert {t: sorted(w) for t, w in _how(a).items()} == {TEMP: ["forecast", "limits", "silent"], POWER: ["silent"]}
    a.monitors = [_monitor("ewma", ["o"]), _monitor("pca", status="error")]
    a.setpoints = {}
    assert _how(a) == {OUT: ["detector"]}
    a.last_run = {"monitors": {"ewma": {"provisional": True}}}  # still learning: it tells nobody
    assert _how(a) == {}
    a.monitors = [_monitor("auto:robust_z", ["o"])]  # one that Sigint found for itself
    assert _how(a) == {OUT: ["detector"]}
    a.monitors = [_monitor("pca")]
    assert set(_how(a)) == {TEMP, POWER, OUT}
    joined = {"all": [{"role": "t", "tag": TEMP, "high": 80}, {"not": {"role": "d", "tag": DOOR, "high": 0.5}}]}
    assert _how(Asset("b", {"t": TEMP, "d": DOOR}, conditions=joined)) == {TEMP: ["conditions"], DOOR: ["conditions"]}


@pytest.mark.parametrize("off", [{"status": "paused"}, {"dropped": True}, {"source": {"trial": True}}])
def test_an_alarm_that_is_off_watches_nothing(off):
    a = Asset("a", {"t": TEMP}, setpoints={"t": {"high": 1}}, monitors=[_monitor("limits:t")])
    assert _how(a)
    for k, v in off.items():
        setattr(a, k, v)
    assert _how(a) == {}


def test_a_mode_that_holds_an_alarm_back_is_named():
    class _Away:
        def judged(self, wanted: Any, site: Any, things: Any = None) -> Any:
            return ({"mode": "away"} if wanted else None), ""

    a = Asset("a", {"t": TEMP}, setpoints={"t": {"high": 1, "silent_after": "1h"}},
              monitors=[_monitor("limits:t")])  # fmt: skip
    record = AlarmRecord(id="r", match={"monitor": "silent:*"}, modes=("home",))
    got = [x for _, x in things.watched_by(a, AlarmBook([record]), _Away())]  # type: ignore[arg-type]
    assert got == [{"by": "limits", "held": None}, {"by": "silent", "held": "away"}]


def test_a_past_that_cant_be_read_leaves_the_rest(state):
    class _Down(_Past):
        def read(self, *a: Any) -> pd.DataFrame:
            raise OSError("no route")

    s = _setups(state, _garage())
    _asset(s)
    got = s.things(["freezer"], [_alert()], _Down(_garage_past()), NOW)
    assert "no route" in got["note"]
    row = _by_tag(got)[TEMP]
    assert row["varied"] is False
    assert row["now"] is None and row["watched"] == [{"by": "limits", "held": None}] and row["stands"] == "alert"


def test_lattice_is_asked_once_and_unknown_things_dont_stop_the_rest(state, monkeypatch):
    lat = _garage()
    s, src = _setups(state, lat), _Past(_garage_past())
    s.things(["garage"], [], src, NOW)
    asked = lat.asked
    s.things(["garage"], [], src, NOW)
    assert lat.asked == asked

    def down(url: str) -> Any:
        raise OSError("refused")

    s2 = _setups(state + "2", down)
    with pytest.raises(ConnectionError, match="Lattice can't be read"):
        s2.things(["garage"], [], src, NOW)
    with pytest.raises(ValueError, match="at most 24"):
        s.things([f"t{i}" for i in range(25)], [], src, NOW)


def _pad(wells: int, each: int) -> tuple[_Lattice, pd.DataFrame]:
    it: dict[str, Any] = {"pad": _thing("Pad", "pad")}
    rels, cols = [], {}
    t = pd.date_range(NOW - pd.Timedelta("1D"), NOW, freq="10min")
    for w in range(wells):
        it[f"w{w}"] = _thing(f"GL-{w:02}", "well")
        rels.append(("part_of", f"w{w}", "pad"))
        for r in range(each):
            it[f"w{w}r{r}"] = _reading(f"GL-{w:02} r{r}", f"r{r}", "psi", tag=f"w{w}.r{r}")
            rels.append(("part_of", f"w{w}r{r}", f"w{w}"))
            cols[f"w{w}.r{r}"] = 900 + np.sin(np.arange(len(t)) + w + r)
    return _Named(it, rels), pd.DataFrame(cols, index=t)


def test_a_thing_with_more_than_is_looked_at_says_so(state, monkeypatch):
    lat, past = _pad(12, 5)
    s, src = _setups(state, lat), _Past(past)
    got = s.things(["pad"], [], src, NOW)["things"][0]
    assert len(got["readings"]) == 60 and got["note"] is None and {r["stands"] for r in got["readings"]} == {None}
    assert got["readings"][0]["label"] == "GL-00 r0"
    monkeypatch.setattr(things, "MOST", 20)
    pad, well = s.things(["pad", "w3"], [], src, NOW)["things"]
    assert len(well["readings"]) == 5 and well["note"] is None  # a small thing keeps all of its readings
    assert len(pad["readings"]) == 15 and "more in it" in pad["note"]


def test_a_part_without_a_reading_is_looked_into_a_step_further(state, monkeypatch):
    lat, past = _pad(3, 2)
    lat.things |= {"site": _thing("Platform", "platform"), "crane": _thing("Crane")}
    lat.things["wx"] = _reading("Wind", "wind", tag="wx.wind")
    lat.rels += [("part_of", i, "site") for i in ("pad", "wx", "crane")]
    past["wx.wind"] = 12.0
    s, src = _setups(state, lat), _Past(past)
    [site] = s.things(["site"], [], src, NOW)["things"]
    assert {r["tag"] for r in site["readings"]} == set(past.columns) and site["note"] is None
    assert site["readings"][0]["tag"] == "wx.wind" and site["readings"][1]["thing"] == "GL-00"
    lat.things["pad0"] = _reading("Pad Pressure", "p", tag="wx.wind2")  # a part with a reading of its own stays as it was
    lat.rels.append(("part_of", "pad0", "pad"))
    past["wx.wind2"] = 5.0
    [site] = _setups(state + "2", lat).things(["site"], [], _Past(past), NOW)["things"]
    assert {r["tag"] for r in site["readings"]} == {"wx.wind", "wx.wind2"}


def test_looking_further_keeps_to_what_may_be_looked_at(state, monkeypatch):
    lat, past = _pad(3, 2)
    lat.things["site"] = _thing("Platform", "platform")
    lat.rels.append(("part_of", "pad", "site"))
    monkeypatch.setattr(things, "MOST_IN", 7)
    [site] = _setups(state, lat).things(["site"], [], _Past(past), NOW)["things"]
    assert len(site["readings"]) == 3 and "more in it" in site["note"]


def test_an_alarm_for_silence_watches(state):
    s = _setups(state, _garage())
    _asset(s, temperature={"silent_after": "6h"})
    assert _by_tag(s.things(["freezer"], [], _Past(_garage_past()), NOW))[TEMP]["watched"] == [{"by": "silent", "held": None}]


def test_what_isnt_a_reference_spares_the_others(state):
    from urllib.error import HTTPError

    lat = _garage()

    def strict(url: str) -> Any:
        if url.endswith("ref=garage!") or url.endswith("ref=garage%21"):
            raise HTTPError(url, 400, "not a reference", None, None)  # type: ignore[arg-type]
        return lat(url)

    bad, room = _setups(state, strict).things(["garage!", "garage"], [], _Past(_garage_past()), NOW)["things"]
    assert "garage!" in bad["note"] and len(room["readings"]) == 4


def test_readings_go_before_the_things_they_are_in(state, monkeypatch):
    lat, past = _pad(12, 5)
    monkeypatch.setattr(things, "MOST_IN", 30)
    [pad] = _setups(state, lat).things(["pad"], [], _Past(past), NOW)["things"]
    assert len(pad["readings"]) == 30 and "more in it" in pad["note"]


def test_the_route(state, monkeypatch):
    from fastapi.testclient import TestClient

    from sigint.headless import build

    monkeypatch.delenv("SIGINT_API_KEY", raising=False)
    h = build(state)
    c = TestClient(h.app)
    h.ops.setups.fetch, h.ops.source, h.ops.now = _garage(), _Past(_garage_past()), NOW
    _asset(h.ops.setups)
    h.ops.event_log.put(_alert())
    got = c.get("/ops/things", params={"entity": ["freezer", "gone"]}).json()
    assert _by_tag(got)[TEMP]["stands"] == "alert" and got["things"][1]["entity"] is None
    assert c.get("/ops/things").status_code == 422
