"""A site whose readings are in a historian of its own (areed145/relay#471)."""

from __future__ import annotations

import threading
import time
from typing import Any

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from test_ops_os import GraphLattice, _sensor

from sigint.headless import build
from sigint.historians import load
from sigint.ops import Ops

NOW = pd.Timestamp.now(tz="UTC").floor("min")


def _lattice(*more: tuple[str, str, str], **things: Any) -> GraphLattice:
    well = ("entity", "sensor.well", {"device_class": "temperature"}, {"ha_entity": "field/sensor.well"})
    return GraphLattice(
        {"room": ("area", "lake/Bedroom", {}, {"ha_area": "lake/bedroom"}), "t1": _sensor("bedroom"),
         "d1": ("device", "D", {}, {}),
         "well": ("device", "field/Well", {}, {"ha_device": "field/well"}), "t2": well,
         "gate": ("device", "field/G1", {}, {"ha_device": "field/g1"}),
         "t3": ("entity", "field/G1.late", {"device_class": "late"}, {"ha_entity": "G1.late"}), **things},
        [("part_of", "t3", "gate"),
         ("located_in", "d1", "room"), ("part_of", "t1", "d1"), ("part_of", "t2", "well"), *more])  # fmt: skip


HOUSE = {"assets": [{"place": "ha_area=lake/bedroom", "id": "bedroom", "limits": {"temperature": {"low": 60}}}]}
FIELD = {
    "assets": [{"entity": "ha_device=field/well", "id": "well", "limits": {"temperature": {"low": 60}}}],
    "historian": "fields",
}


class Source:
    """A historian that has ``value`` for every tag it is asked for, and keeps which those were."""

    def __init__(self, name: str, value: float) -> None:
        self.name, self.value = name, value
        self.asked: list[str] = []
        self.fails = False
        self.go = threading.Event()
        self.go.set()

    def read(self, tags: list[str], start: Any, end: Any) -> pd.DataFrame:
        self.asked += tags
        self.go.wait(30)
        if self.fails:
            raise ConnectionError("away")
        return pd.DataFrame(dict.fromkeys(tags, self.value), index=pd.date_range(NOW - pd.Timedelta("1h"), NOW, freq="1min"))


@pytest.fixture
def serving(tmp_path, monkeypatch):
    """``sigint serve`` with a historian for the houses and one called fields, and a site in each."""
    monkeypatch.setenv("LATTICE_URL", "http://lattice")
    monkeypatch.delenv("SIGINT_ALARMS", raising=False)
    (tmp_path / "homes").mkdir()
    (tmp_path / "fields").mkdir()
    file = tmp_path / "historians.yaml"
    file.write_text(f"historians:\n  fields: {{url: '{tmp_path}/fields'}}\n")
    h = build(f"sqlite:///{tmp_path}/s.db", source=str(tmp_path / "homes"), every="1h", historians=str(file), retries=0)
    homes, fields = Source("homes", 50.0), Source("fields", 40.0)
    router = h.ops.historian()
    router.default, router.name, router.named["fields"] = homes, homes.name, fields
    h.ops.setups.fetch = _lattice()
    h.ops.setups.put("lake", HOUSE)
    h.ops.setups.put("field", FIELD)
    yield h, homes, fields
    fields.go.set()
    h.close()


def _until(true: Any) -> None:
    end = time.monotonic() + 20
    while not true():
        assert time.monotonic() < end, "it never came"
        time.sleep(0.02)


def test_each_site_is_read_from_its_own_historian(serving):
    h, homes, fields = serving
    h.start(max_runs=1)
    _until(lambda: h.runs == 1 and h.ran)
    assert set(homes.asked) == {"lake/sensor.bedroom"} and set(fields.asked) == {"field/sensor.well"}
    assert {e.asset for e in h.runner.events.query(open_only=True)} == {"bedroom", "well"}
    told = h.told()["historians"]["fields"]
    assert told["runs"] == 1 and told["source"] == "fields" and told["last"]["assets"] == 1
    health = h.ops.health()
    assert health["scheduler"]["source"] == "homes" and health["scheduler"]["historians"]["fields"]["assets"] == 1
    assert {a["asset"]: a["state"] for a in health["assets"]} == {"bedroom": "ok", "well": "ok"}


def test_a_historian_that_hangs_keeps_only_its_own_site_waiting(serving):
    h, _, fields = serving
    fields.go.clear()
    h.start(max_runs=1)
    _until(lambda: h.runs == 1)  # the houses' run is over
    assert fields.asked and not h.ran  # and the field's isn't
    assert [e.asset for e in h.runner.events.query(open_only=True)] == ["bedroom"]
    fields.go.set()
    _until(lambda: h.ran)
    assert {e.asset for e in h.runner.events.query(open_only=True)} == {"bedroom", "well"}


def test_a_historian_that_is_away_is_asked_about_by_name(serving):
    h, _, fields = serving
    fields.fails = True
    for r in h.runners:
        r.loop(every="1h", max_runs=2, wait=lambda s: None)
    c = TestClient(h.app)
    assert c.get("/readyz").status_code == 200 and c.get("/healthz").json() == {"ok": True}  # the houses are watched
    got = c.get("/readyz", params={"historian": "fields"})
    assert got.status_code == 503 and "ConnectionError" in got.json()["checks"]["readings"]
    assert c.get("/readyz", params={"historian": "other"}).status_code == 404


def test_a_chart_reads_each_tag_from_its_own_historian(serving):
    h, homes, fields = serving
    got = h.ops.historian().read(["lake/sensor.bedroom", "field/sensor.well"], NOW - pd.Timedelta("1h"), NOW)
    assert got.iloc[-1].to_dict() == {"lake/sensor.bedroom": 50.0, "field/sensor.well": 40.0}
    assert homes.asked == ["lake/sensor.bedroom"] and fields.asked == ["field/sensor.well"]


def test_a_reading_that_names_no_site_is_read_from_its_things_own(serving):
    """No alarm watches the gate, and its tag has no site in front, so only the gate's name says where it is (#198)."""
    h, homes, fields = serving
    (row,) = h.ops.readings("ha_device=field/g1")["readings"]
    assert (row["tag"], row["now"], row["series"]) == ("G1.late", 40.0, "field/G1.late") and not homes.asked
    (past,) = h.ops.history([row["series"]])["tags"]
    assert past["now"] == 40.0 and not homes.asked
    (well,) = h.ops.readings("ha_device=field/well")["readings"]
    assert well["series"] == well["tag"] == "field/sensor.well"
    (room,) = h.ops.readings("ha_entity=lake/sensor.bedroom")["readings"]
    assert room["series"] == room["tag"] and room["now"] == 50.0


def test_things_and_their_past_are_read_from_their_own_site_whether_or_not_an_alarm_watches_them(serving):
    """What Trends and Charts ask: the readings of a thing, then the past of each by the tag that came back (#210)."""
    h, homes, fields = serving
    (gate,) = h.ops.things(["ha_device=field/g1"])["things"]
    (row,) = gate["readings"]
    assert (row["tag"], row["now"]) == ("field/G1.late", 40.0) and not homes.asked
    (past,) = h.ops.history([row["tag"]])["tags"]
    assert past["now"] == 40.0 and past["drawn"] and not homes.asked
    limits = {"limits": {"late": {"high": 30}}}
    h.ops.setups.put("field", FIELD | {"assets": [*FIELD["assets"], {"entity": "ha_device=field/g1", "id": "gate"} | limits]})
    (gate,) = h.ops.things(["ha_device=field/g1"])["things"]
    (row,) = gate["readings"]
    assert (row["tag"], row["now"], row["stands"]) == ("G1.late", 40.0, "past"), "its alarm goes by the tag as Lattice has it"
    assert not homes.asked


def test_the_story_of_an_alert_reads_what_is_beside_it_from_the_same_site(serving):
    h, homes, fields = serving
    pump = ("device", "field/Pump", {}, {"ha_device": "field/pump"})
    amps = ("entity", "field/P.amps", {"device_class": "amps"}, {"ha_entity": "P.amps"})
    h.ops.setups.fetch = _lattice(("part_of", "pump", "well"), ("part_of", "t4", "pump"), pump=pump, t4=amps)
    h.ops.setups.put("field", FIELD | {"refresh": "2h"})  # read again, with what is new in Lattice
    h.start(max_runs=1)
    _until(lambda: h.runs == 1 and h.ran)
    (alert,) = h.runner.events.query(asset="well")
    homes.asked.clear()
    got = h.ops.story(alert.id)
    there = {x["tag"]: x for x in [*got["tracks"], *got["others"]]}
    assert set(there) == {"field/sensor.well", "field/P.amps"} and not homes.asked
    assert there["field/P.amps"]["readings"]


def test_a_setup_can_only_name_a_historian_of_the_file(serving, tmp_path, monkeypatch):
    h, homes, fields = serving
    with pytest.raises(ValueError, match="names no historian 'theirs': it has fields"):
        h.ops.setups.put("field", FIELD | {"historian": "theirs"}, dry_run=True)
    monkeypatch.delenv("SIGINT_HISTORIANS", raising=False)
    with pytest.raises(ValueError, match="none beside its own"):
        Ops(f"sqlite:///{tmp_path}/other.db").setups.put("field", FIELD)
    # one that has gone from the file since is not looked for in the houses'
    del h.ops.historian().named["fields"]
    rep = h.runner.run_once()
    unread = {r["asset"]: r["read_error"] for r in rep.rows if r.get("read_error")}
    assert list(unread) == ["well"] and "no historian called 'fields'" in unread["well"]
    assert set(homes.asked) == {"lake/sensor.bedroom"} and not fields.asked


def test_a_site_can_move_to_another_historian(serving):
    h, homes, fields = serving
    h.ops.setups.put("field", {k: v for k, v in FIELD.items() if k != "historian"})
    h.runner.run_once()
    assert "field/sensor.well" in homes.asked and not fields.asked


@pytest.mark.parametrize(("text", "why"), [
    ("fields: {url: x}", "needs historians"),
    ("historians: {Fields: {url: x}}", "lowercase"),
    ("historians: {fields: {}}", "needs a url"),
    ("historians: {fields: {url: x, token: s3cret}}", "only a token_env"),
    ("historians: {fields: {url: 'influx+http://db:8086', token_env: NOT_THERE}}", "NOT_THERE is not set"),
    ("historians: {fields: {url: 'ftp://x'}}", "unknown source"),
])  # fmt: skip
def test_a_file_that_cannot_work_stops_sigint_at_start(tmp_path, text, why):
    (tmp_path / "h.yaml").write_text(text)
    with pytest.raises(ValueError, match=why):
        load(str(tmp_path / "h.yaml"))


def test_each_historian_has_a_token_of_its_own(tmp_path, monkeypatch):
    monkeypatch.setenv("SIGINT_INFLUX_TOKEN", "the-houses")
    monkeypatch.setenv("FIELDS_TOKEN", "the-fields")
    (tmp_path / "h.yaml").write_text(
        "historians:\n  fields: {url: 'influx+http://db:8086', token_env: FIELDS_TOKEN}\n  open: {url: 'influx+http://sim:8086'}\n"
    )
    got: Any = load(str(tmp_path / "h.yaml"))
    assert got["fields"].headers["Authorization"] == "Token the-fields"
    assert "Authorization" not in got["open"].headers  # the houses' token goes nowhere else
