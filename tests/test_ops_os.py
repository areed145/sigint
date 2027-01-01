"""Sigint in Ops OS: alarm records, alerts on Relay, triage labels back, the Influx historian and assets from Lattice."""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
from functools import partialmethod
from typing import Any
from urllib.parse import parse_qs, urlsplit

import numpy as np
import pandas as pd
import pytest

from sigint.alarm_records import AlarmBook, AlarmRecord, priority_of
from sigint.alerts import Alert
from sigint.assets import Asset, AssetRegistry, MonitorEntry, _past_limit, run_asset, run_assets
from sigint.connectors.influx import flux, parse_csv, split_tag
from sigint.events import EventLog
from sigint.lattice_assets import LatticeAssetConfig, LatticeAssets
from sigint.relay_link import Outbox, RelaySink, alert_payload, apply_triage
from sigint.state import make_store

ALARMS = """
targets: {low: 80, normal: 15, high: 5}
records:
  - id: freezer-warm
    match: {monitor: "limits:temperature", asset: "*freezer*"}
    summary: "{name} is warm"
    cause: The door was left open or the freezer lost power
    consequence: The food spoils
    consequence_level: major
    response: Check the door and the power
    respond_within: 2h
  - id: battery-low
    match: {monitor: "limits:battery"}
    summary: "{name} battery is low"
    consequence_level: minor
"""


@pytest.fixture
def book(tmp_path) -> AlarmBook:
    p = tmp_path / "alarms.yaml"
    p.write_text(ALARMS)
    return AlarmBook.load(str(p))


# -- alarm records ---------------------------------------------------------------------------------------------
def test_priority_matrix():
    assert priority_of("minor", 600) == "normal"
    assert priority_of("major", 2 * 3600) == "normal"
    assert priority_of("major", 1800) == "high"
    assert priority_of("severe", 600) == "urgent"
    assert priority_of("severe", None) == "normal"
    with pytest.raises(ValueError):
        priority_of("bad", 1)


def test_records_classify(book):
    hit = book.classify(asset="lake-chest-freezer", monitor="limits:temperature", name="Chest Freezer")
    assert hit["record"] == "freezer-warm" and hit["class"] == "alarm" and hit["priority"] == "normal"
    assert hit["summary"] == "Chest Freezer is warm" and hit["respond_within_s"] == 7200
    assert book.classify(asset="x", monitor="limits:battery")["class"] == "notice"  # no response: not an alarm
    assert book.classify(asset="x", monitor="auto:robust_z")["class"] == "log"  # no record at all
    with pytest.raises(ValueError):
        AlarmRecord(id="r", klass="alarm")  # an alarm needs a response


def test_kpis_count_triage_labels(book):
    ev = [{"asset": "lake-chest-freezer", "monitor": "limits:temperature", "label": "true"},
          {"asset": "lake-chest-freezer", "monitor": "limits:temperature", "label": "false"},
          {"asset": "lake-chest-freezer", "monitor": "limits:temperature", "label": "consequential"},
          {"asset": "pump", "monitor": "auto:x", "label": None}]
    k = book.kpis(ev)
    assert k["alarms"] == 3 and k["events_without_a_record"] == 1
    fw = next(r for r in k["records"] if r["record"] == "freezer-warm")
    assert (fw["true"], fw["false"], fw["consequential"], fw["false_alarm_rate"]) == (1, 1, 1, 0.333)
    assert k["share_pct"]["normal"] == 100.0 and not k["against_targets"]["normal"]["ok"]


# -- alerts on Relay -------------------------------------------------------------------------------------------
def _alert(transition: str = "open", **kw: Any) -> Alert:
    base: dict[str, Any] = dict(id="ev-1", asset="lake-chest-freezer", detection="anomaly",
                                transition=transition, severity="high", start="2026-12-20 01:00:00", end=None,
                                peak_score=1.5, threshold=0.5, message="anomaly",
                                details={"asset": "lake-chest-freezer", "monitor": "limits:temperature",
                                         "entities": ["lt-538b57c98d"], "name": "Chest Freezer"})
    base.update(kw)
    return Alert(**base)


def test_alert_payload(book):
    kind, data, entities = alert_payload(_alert(), book)
    assert kind == "sigint.alert.opened" and entities == ["lt-538b57c98d"]
    assert data["class"] == "alarm" and data["priority"] == "normal" and data["severity"] == "critical"
    assert data["summary"] == "Chest Freezer is warm" and data["record"] == "freezer-warm"
    assert data["response"] == "Check the door and the power" and data["respond_within_s"] == 7200
    kind, data, _ = alert_payload(_alert("close", end="2026-12-20 02:00:00"), book)
    assert kind == "sigint.alert.closed"
    assert data == {"alert_id": "ev-1", "monitor": "limits:temperature", "asset": "lake-chest-freezer",
                    "reason": "cleared", "ended": "2026-12-20 02:00:00", "class": "alarm"}


def test_payloads_match_the_registered_kinds(book):
    relay = pytest.importorskip("relay")
    book.site = lambda asset, tags: "hewie"
    from sigint.relay_link import kinds_path

    r = relay.Relay("sigint", "lake", registry=relay.Registry.from_paths([kinds_path()]))
    reading = {"value": 57.2, "at": "2026-12-20T01:15:00+00:00", "side": "below", "limit": 60.0, "unit": "°F",
               "since": "2026-12-20T01:00:00+00:00"}
    kind, data, _ = alert_payload(_alert(details={**_alert().details, "reading": reading}), book)
    assert data["reading"] == reading
    r.check(r.envelope(kind, data))
    for tr in ("open", "escalate", "close"):
        kind, data, entities = alert_payload(_alert(tr, end="2026-12-20 02:00:00" if tr == "close" else None), book)
        r.check(r.envelope(kind, data, entities=entities))  # raises when the payload breaks its schema


class FakeLink:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.down = False
        self.site = "lake"

    def run(self, coro: Any, timeout: float = 15.0) -> Any:
        return asyncio.run(coro)

    async def publish(self, msg: dict[str, Any]) -> None:
        if self.down:
            raise ConnectionError("down")
        self.sent.append(msg)

    def close(self) -> None:
        pass


def test_sink_publishes_in_order_with_one_correlation(book, tmp_path):
    pytest.importorskip("relay")
    link = FakeLink()
    sink = RelaySink(link, Outbox(make_store(f"sqlite:///{tmp_path}/s.db", namespace="relay_outbox")), book)  # type: ignore[arg-type]
    sink.send(_alert("open"))
    sink.send(_alert("close", end="2026-12-20 02:00:00"))
    assert [m["kind"] for m in link.sent] == ["sigint.alert.opened", "sigint.alert.closed"]
    assert link.sent[0]["correlation"] is None and link.sent[1]["correlation"] == link.sent[0]["id"]
    assert not sink.outbox.pending()


def test_each_transition_names_the_one_before_it(book, tmp_path):
    pytest.importorskip("relay")
    link = FakeLink()
    sink = RelaySink(link, Outbox(make_store(f"sqlite:///{tmp_path}/s.db", namespace="relay_outbox")), book)  # type: ignore[arg-type]
    sink.send(_alert("open"))
    sink.send(_alert("escalate", severity="critical"))
    sink.send(_alert("close", end="2026-12-20 02:00:00"))
    sink.send(_alert("open", start="2026-12-20 03:00:00"))  # the same alert id again: a new episode, no cause
    opened, updated, closed, again = link.sent
    assert opened["causation"] is None and updated["causation"] == opened["id"] and closed["causation"] == updated["id"]
    assert again["causation"] is None


def test_sink_queues_while_relay_is_down(book, tmp_path):
    pytest.importorskip("relay")
    link = FakeLink()
    link.down = True
    sink = RelaySink(link, Outbox(make_store(f"sqlite:///{tmp_path}/s.db", namespace="relay_outbox")), book,  # type: ignore[arg-type]
                     retry_every=3600)
    with pytest.raises(ConnectionError):
        sink.send(_alert("open"))
    assert len(sink.outbox.pending()) == 1
    link.down = False
    assert sink.flush() == 1 and link.sent[0]["kind"] == "sigint.alert.opened"
    sink.close()


def test_apply_triage_labels_the_event():
    got: list[tuple[str, str, str]] = []

    def label(eid: str, lab: str, note: str) -> None:
        got.append((eid, lab, note))

    data = {"case_id": "c-1", "decision": "declined", "by": "adam", "label": "false", "reason": "door was open",
            "source": {"kind": "sigint.alert.opened", "ref": "ev-1", "service": "sigint", "site": "lake"}}
    assert apply_triage(data, label)
    assert got == [("ev-1", "false", "triage: declined by adam in case c-1: door was open")]
    assert not apply_triage({**data, "source": {"kind": "ha.state.changed", "ref": "x"}}, label)
    assert not apply_triage({**data, "label": "maybe"}, label)


def test_declined_case_labels_the_event_false(tmp_path):
    url = f"sqlite:///{tmp_path}/s.db"
    log = EventLog.from_url(url)
    idx = pd.date_range("2026-12-20", periods=3, freq="h")
    ev = pd.DataFrame({"start": [idx[0]], "end": [idx[1]], "peak_score": [1.5], "peak_time": [idx[0]], "n_points": [2]})
    (_, rec), *_ = log.record("a", "limits:temperature", ev, 0.5, through=idx[2])
    data = {"case_id": "c-1", "decision": "declined", "by": "adam", "label": "false",
            "source": {"kind": "sigint.alert.opened", "ref": rec.id}}
    assert apply_triage(data, lambda i, lab, n: log.set_label(i, lab, n))
    assert log.get(rec.id).label == "false"


# -- alerts at a quiet site (relay#110) -------------------------------------------------------------------------
def _open_event(log: EventLog, asset: str, tag: str, hours: int = 3, start: str = "2026-12-20") -> Any:
    idx = pd.date_range(start, periods=hours, freq="h")
    ev = pd.DataFrame({"start": [idx[0]], "end": [idx[-1]], "peak_score": [1.5], "peak_time": [idx[0]], "n_points": [hours]})
    log.record(asset, "limits:x", ev, 0.5, tags=[tag], through=idx[-1])
    [rec] = [r for r in log.all() if r.asset == asset]
    assert rec.open
    return rec


def test_open_alerts_at_a_quiet_site_are_stale(tmp_path):
    from sigint.assets import Asset
    from sigint.headless import watch_sites
    from sigint.panels import state_text

    log = EventLog.from_url(f"sqlite:///{tmp_path}/s.db")
    hewie, lake = _open_event(log, "sump", "hewie/sensor.sump"), _open_event(log, "freezer", "lake/sensor.freezer")
    named = _open_event(log, "panel", "PANEL.mains_v")  # its tag says nothing: assets.yaml does
    sink = RelaySink(FakeLink(), Outbox(make_store(None)), AlarmBook([]))  # type: ignore[arg-type]
    calls: list[Any] = []
    sink.watch_sites = calls.append  # type: ignore[method-assign]
    log.sinks = [sink]
    assert watch_sites(log, {"panel": Asset("panel", {"mains_v": "PANEL.mains_v"}, source={"site": "hewie"})}) == 1
    [stale] = calls

    since = "2026-12-20T03:00:00+00:00"
    stale("hewie", since)
    assert [log.get(e.id).stale_since for e in (hewie, named, lake)] == [since, since, None]
    assert state_text(log.get(hewie.id)).plain == "stale" and state_text(log.get(lake.id)).plain == "open"
    stale("hewie", None)
    assert log.get(hewie.id).stale_since is None and log.get(hewie.id).open

    stale("hewie", since)
    _open_event(log, "sump", "hewie/sensor.sump")  # the runner reads its overlap again: nothing new
    assert log.get(hewie.id).stale_since == since
    _open_event(log, "sump", "hewie/sensor.sump", hours=5)  # readings arrive all the same: it is known again
    assert log.get(hewie.id).stale_since is None and log.get(named.id).stale_since == since


# -- the Influx historian --------------------------------------------------------------------------------------
def test_influx_query_and_parse():
    assert split_tag("lake/sensor.x") == ("lake", "sensor.x") and split_tag("sensor.x") == (None, "sensor.x")
    q = flux("readings", ["lake/sensor.x"], pd.Timestamp("2026-12-20", tz="UTC"), pd.Timestamp("2026-12-21", tz="UTC"))
    assert 'r.ref == "sensor.x" and r.site == "lake"' in q and 'from(bucket: "readings")' in q
    csv = (",result,table,_time,_value,site,ref\n"
           ",_result,0,2026-12-20T00:00:00Z,-18.5,lake,sensor.x\n"
           ",_result,0,2026-12-20T00:01:00Z,-18.0,lake,sensor.x\n\n"
           ",result,table,_time,_value,site,ref\n"
           ",_result,1,2026-12-20T00:00:00Z,3.0,hewie,sensor.x\n")
    df = parse_csv(csv, ["lake/sensor.x"])
    assert list(df.columns) == ["lake/sensor.x"] and df["lake/sensor.x"].tolist() == [-18.5, -18.0]


# -- assets from Lattice ---------------------------------------------------------------------------------------
DEV, TEMP, BATT = "lt-dev", "lt-temp", "lt-batt"


class FakeLattice:
    """Answers the four reads Sigint makes, as Lattice shapes them."""

    def __init__(self) -> None:
        self.children = {TEMP: ("temperature", "lake/sensor.chest_freezer_temperature"),
                         BATT: ("battery", "lake/sensor.chest_freezer_battery")}
        self.calls: list[str] = []

    def __call__(self, url: str) -> Any:
        self.calls.append(url)
        path = url.split("/api/ns/home", 1)[1]
        if path.startswith("/lookup"):
            return {"entities": [DEV] if "d0f1" in path else []}
        if path.startswith(f"/entities/{DEV}/neighbors"):
            return {"root": DEV, "entities": [{"id": DEV, "kind": "device"}] + [
                {"id": i, "kind": "entity", "attributes": {"device_class": dc}} for i, (dc, _) in self.children.items()]}
        if path == f"/entities/{DEV}":
            return {"id": DEV, "name": "lake/Chest Freezer", "members": []}
        eid = path.rsplit("/", 1)[1]
        return {"id": eid, "members": [{"identifiers": [["ha_entity", self.children[eid][1]]]}]}


class _Keep:
    """A sink that keeps what it is sent."""

    def __init__(self, got: list[Alert]) -> None:
        self.got = got

    def send(self, al: Alert) -> None:
        self.got.append(al)


def _lattice(tmp_path, fake: FakeLattice, limits: dict | None = None) -> LatticeAssets:
    url = f"sqlite:///{tmp_path}/s.db"
    cfg = LatticeAssetConfig(url="http://lattice:8095", assets=[
        {"entity": "ha_device=lake/d0f1", "id": "lake-chest-freezer",
         "limits": limits or {"temperature": {"high": -10, "on_delay": "10min"}}},
        {"entity": "ha_device=lake/gone"}])
    return LatticeAssets(cfg, AssetRegistry.from_url(url), make_store(url), fetch=fake)


def test_lattice_sync_registers_assets_with_their_entity(tmp_path):
    la = _lattice(tmp_path, FakeLattice())
    rows = la.sync()
    assert rows[0] == {"asset": "lake-chest-freezer", "entity": DEV, "result": "added", "tags": 2, "monitors": 1,
                       "status": "active"}
    assert rows[1]["result"] == "not found"
    a = la.registry.get("lake-chest-freezer")
    assert a.entity == DEV and a.name == "Chest Freezer"
    assert a.tags == {"temperature": "lake/sensor.chest_freezer_temperature",
                      "battery": "lake/sensor.chest_freezer_battery"}
    assert [(m.name, m.status) for m in a.monitors] == [("limits:temperature", "fitted")]
    assert la.sync()[0]["result"] == "unchanged"


def test_lattice_sync_updates_and_pauses(tmp_path):
    fake = FakeLattice()
    la = _lattice(tmp_path, fake)
    la.sync()
    la.cfg.assets[0]["limits"] = {"temperature": {"high": -12}, "humidity": {"high": 90}}
    row = la.sync()[0]
    assert row["result"] == "updated" and row["status"] == "review" and "humidity" in row["note"]
    la.cfg.assets = la.cfg.assets[1:]
    assert any(r.get("result") == "paused" for r in la.sync())
    assert la.registry.get("lake-chest-freezer").status == "paused"


def test_warm_freezer_opens_and_clears_an_alert_naming_the_entity(tmp_path, book):
    la = _lattice(tmp_path, FakeLattice())
    la.sync()
    a = la.registry.get("lake-chest-freezer")
    tag = a.tags["temperature"]
    got: list[Alert] = []

    class Sink:
        def send(self, al: Alert) -> None:
            got.append(al)

    log = EventLog(make_store(f"sqlite:///{tmp_path}/s.db", namespace="events"), sinks=[Sink()])
    idx = pd.date_range(pd.Timestamp.now().floor("min"), periods=120, freq="1min")
    v = np.r_[np.full(40, -18.0), np.full(40, -5.0), np.full(40, -18.0)]
    for sl in (slice(0, 60), slice(60, 120)):
        run_asset(a, pd.DataFrame({tag: v[sl]}, index=idx[sl]), la.store, la.registry, events=log)
    assert [al.transition for al in got] == ["open", "close"]
    assert got[0].details["entities"] == [DEV] and got[0].details["name"] == "Chest Freezer"
    kind, data, entities = alert_payload(got[0], book)
    assert (kind, data["class"], data["summary"], entities) == ("sigint.alert.opened", "alarm",
                                                               "Chest Freezer is warm", [DEV])


@pytest.mark.parametrize("unit", ["°F", None])
def test_a_limits_alert_says_what_the_reading_is(tmp_path, book, unit):
    """What a person needs to hear is "57 °F, below 60 since 05:50", which a score doesn't say."""
    fake = _house()
    fake.things["t1"][2]["unit"] = unit
    la = _assets(tmp_path, fake, {**ROOM, "limits": {"temperature": {"low": 60, "high": 85, "on_delay": "10min"}}})
    la.sync()
    a = la.registry.get("lake-bedroom")
    got: list[Alert] = []
    log = EventLog(make_store(f"sqlite:///{tmp_path}/s.db", namespace="events"), sinks=[_Keep(got)])
    idx = pd.date_range("2026-12-22 11:00", periods=80, freq="1min")
    v = np.r_[np.full(20, 68.0), np.linspace(59.5, 57.0, 20), np.full(20, 68.0), np.full(20, 86.5)]
    for sl in (slice(0, 40), slice(40, 60), slice(60, 80)):
        run_asset(a, pd.DataFrame({a.tags["temperature"]: v[sl]}, index=idx[sl]), la.store, la.registry, events=log)
    sent = [alert_payload(al, book)[1] for al in got]
    assert [al.transition for al in got] == ["open", "close", "open"]
    u = {"unit": unit} if unit else {}
    assert sent[0]["reading"] == {"value": 57.0, "at": "2026-12-22T11:39:00+00:00", "side": "below", "limit": 60.0,
                                  "since": "2026-12-22T11:20:00+00:00", **u}
    assert "reading" not in sent[1]
    assert (sent[2]["reading"]["value"], sent[2]["reading"]["side"], sent[2]["reading"]["limit"]) == (86.5, "above", 85.0)


def test_only_a_limit_past_it_has_a_reading(tmp_path):
    """A forecast's alert is about a trend, and a limit's that is over isn't past it any more."""
    got: list[Alert] = []
    log = EventLog(make_store(f"sqlite:///{tmp_path}/s.db", namespace="events"), sinks=[_Keep(got)])
    t = pd.Timestamp("2026-12-22 11:00")
    ev = pd.DataFrame({"start": [t], "end": [t + pd.Timedelta("20min")], "peak_score": [1.2], "peak_time": [t], "n_points": [5]})
    reading = {"value": 57.0, "at": str(t), "side": "below", "limit": 60.0, "since": str(t), "whole": True}
    log.record("a", "limits:x", ev, 0.5, through=t + pd.Timedelta("1h"), reading=reading)
    assert [(al.transition, al.details["reading"]) for al in got] == [("open", None), ("close", None)]


@pytest.mark.parametrize(("runs", "since", "side"), [
    # past the limit across three runs: since the first of them, though the third run sees only its own readings
    ([[68, 57, 57], [57, 57], [57, 57]], 1, "below"),
    # back inside for a while, which is still the same alert (EventLog.merge_gap): since it went out again
    ([[68, 57, 57], [68, 68, 57, 57]], 5, "below"),
    ([[68, 57, 57], [68, 68], [57, 57]], 5, "below"),
    # out one side, then the other
    ([[68, 90, 90], [68, 57, 57]], 4, "below"),
    ([[68, 57, 57], [90, 90]], 3, "above"),
])
def test_since_when_is_this_time_and_not_an_earlier_one(tmp_path, runs, since, side):
    la = _assets(tmp_path, _house(), {**ROOM, "limits": {"temperature": {"low": 60, "high": 85}}})
    la.sync()
    a = la.registry.get("lake-bedroom")
    log = EventLog(make_store(f"sqlite:///{tmp_path}/s.db", namespace="events"))
    idx = pd.date_range("2026-12-22 11:00", periods=sum(map(len, runs)), freq="1min")
    at = 0
    for r in runs:
        run_asset(a, pd.DataFrame({a.tags["temperature"]: [float(x) for x in r]}, index=idx[at:at + len(r)]), la.store,
                  la.registry, events=log)
        at += len(r)
    [reading] = [e.reading for e in log.all() if e.open]
    assert (reading["since"], reading["side"]) == (f"2026-12-22T11:{since:02d}:00+00:00", side) and "whole" not in reading


def test_a_reading_that_isnt_a_number_doesnt_cost_the_alert():
    a = Asset(id="a", tags={"x": "t"}, setpoints={"x": {"low": 60}})
    m = MonitorEntry(name="limits:x", monitor_id="a:limits:x", source="limits", detector="range", kind="univariate",
                     columns=["t"])
    t = pd.DatetimeIndex(["2026-12-22 11:01", "2026-12-22 11:00", "2026-12-22 11:01", "2026-12-22 11:02"])
    r = _past_limit(a, m, pd.DataFrame({"t": [57.0, 68.0, 56.0, "bad"]}, index=t), t[-1])
    assert r is not None and (r["value"], r["since"]) == (56.0, "2026-12-22T11:01:00+00:00")


def test_a_unit_that_changes_in_lattice_refits_nothing(tmp_path):
    fake = _house()
    la = _assets(tmp_path, fake, ROOM)
    la.sync()
    before = la.registry.get("lake-bedroom")
    assert before.units == {}
    fake.things["t1"][2]["unit"] = "°F"
    assert la.sync()[0]["result"] == "updated"
    after = la.registry.get("lake-bedroom")
    assert after.units == {"lake/sensor.bedroom": "°F"} and after.monitors == before.monitors
    assert la.sync()[0]["result"] == "unchanged"


def test_a_short_excursion_raises_nothing(tmp_path):
    la = _lattice(tmp_path, FakeLattice())
    la.sync()
    a = la.registry.get("lake-chest-freezer")
    got: list[Alert] = []

    class Sink:
        def send(self, al: Alert) -> None:
            got.append(al)

    log = EventLog(make_store(f"sqlite:///{tmp_path}/s.db", namespace="events"), sinks=[Sink()])
    idx = pd.date_range(pd.Timestamp.now().floor("min"), periods=60, freq="1min")
    v = np.r_[np.full(20, -18.0), np.full(5, -5.0), np.full(35, -18.0)]  # the door open for five minutes
    run_asset(a, pd.DataFrame({a.tags["temperature"]: v}, index=idx), la.store, la.registry, events=log)
    assert got == []


def test_a_tag_polled_between_other_tags_still_alarms(tmp_path):
    """A historian joins tags polled at their own times: the limit sees only its own tag's polls, not the gaps."""
    la = _lattice(tmp_path, FakeLattice())
    la.sync()
    a = la.registry.get("lake-chest-freezer")
    got: list[Alert] = []

    class Sink:
        def send(self, al: Alert) -> None:
            got.append(al)

    log = EventLog(make_store(f"sqlite:///{tmp_path}/s.db", namespace="events"), sinks=[Sink()])
    idx = pd.date_range(pd.Timestamp.now().floor("min"), periods=120, freq="1min")
    temp = np.full(120, np.nan)
    temp[::15] = np.r_[np.full(3, -18.0), np.full(3, -5.0), np.full(2, -18.0)]  # polled every 15 min, warm for 45
    battery = np.full(120, 80.0)  # reported every minute, between the temperature polls
    df = pd.DataFrame({a.tags["temperature"]: temp, a.tags["battery"]: battery}, index=idx)
    run_asset(a, df, la.store, la.registry, events=log)
    assert [al.transition for al in got] == ["open", "close"]


# -- on a real Relay -------------------------------------------------------------------------------------------
NATS = os.environ.get("NATS_SERVER") or shutil.which("nats-server")


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.mark.skipif(NATS is None, reason="nats-server not on PATH (set NATS_SERVER)")
def test_relay_sink_on_nats(tmp_path, book, monkeypatch):
    pytest.importorskip("relay")
    port = _port()
    proc = subprocess.Popen([str(NATS), "-js", "-p", str(port), "-sd", str(tmp_path / "js")],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(0.5)
        monkeypatch.setenv("SIGINT_STATE_URL", f"sqlite:///{tmp_path}/s.db")

        async def setup() -> None:  # the stream Relay's service would make
            import nats

            nc = await nats.connect(f"nats://127.0.0.1:{port}")
            await nc.jetstream().add_stream(name="SIGINT", subjects=["sigint.>"])
            await nc.close()

        asyncio.run(setup())
        sink = RelaySink.from_url(f"relay+nats://127.0.0.1:{port}?site=lake&labels=off")
        sink.book = book
        sink.send(_alert("open"))

        async def read() -> list[Any]:
            import nats

            nc = await nats.connect(f"nats://127.0.0.1:{port}")
            js = nc.jetstream()
            sub = await js.subscribe("sigint.lake.alert.>", deliver_policy=nats.js.api.DeliverPolicy.ALL)
            msg = await sub.next_msg(timeout=5)
            await nc.close()
            return [msg.subject, msg.data]

        subject, body = asyncio.run(read())
        assert subject == "sigint.lake.alert.opened" and b"lt-538b57c98d" in body
        sink.close()
    finally:
        proc.terminate()
        proc.wait(5)


# -- knock-on alarms ---------------------------------------------------------------------------------------------
CHAIN = """
records:
  - {id: low, match: {monitor: "limits:*"}, summary: "{name} is low", consequence_level: major, response: Look,
     respond_within: 1h}
"""
T0 = pd.Timestamp("2026-12-20", tz="UTC")


class ChainLattice:
    """A unit feeds a header, the header feeds two wells: ``u`` upstream of ``h`` upstream of ``w1`` and ``w2``."""

    up = {"lt-u": [], "lt-h": ["lt-u"], "lt-w1": ["lt-h", "lt-u"], "lt-w2": ["lt-h", "lt-u"]}

    def __init__(self) -> None:
        self.down: Exception | None = None

    def __call__(self, url: str) -> Any:
        path = url.split("/api/ns/field", 1)[1]
        eid = path.split("/")[2].split("?")[0]
        if "/impact" in path:
            assert "direction=upstream" in path
            if self.down:
                raise self.down
            return {"entities": [{"id": i} for i in self.up[eid]]}
        if "/neighbors" in path:
            return {"entities": [{"id": f"{eid}.p"}]}
        return {"id": eid, "name": eid, "members": [{"identifiers": [["tag", eid]]}]}


def _chain(tmp_path, fake: ChainLattice | None = None) -> tuple[LatticeAssets, EventLog, list[Alert]]:
    url = f"sqlite:///{tmp_path}/s.db"
    # named so that the registry's own (alphabetical) order puts consequences before causes
    names = {"a-well-1": "lt-w1", "b-well-2": "lt-w2", "c-header": "lt-h", "d-unit": "lt-u"}
    cfg = LatticeAssetConfig(url="http://lattice", namespace="field", tag_scheme="tag", assets=[
        {"entity": e, "id": i, "limits": {"p": {"low": 10}}} for i, e in names.items()])
    la = LatticeAssets(cfg, AssetRegistry.from_url(url), make_store(url), fetch=fake or ChainLattice())
    la.sync()
    got: list[Alert] = []

    class Sink:
        book = AlarmBook.load(str(_write(tmp_path / "chain.yaml", CHAIN)))

        def send(self, al: Alert) -> None:
            got.append(al)

    return la, EventLog(make_store(url, namespace="events"), sinks=[Sink()]), got


def _write(p: Any, text: str) -> Any:
    p.write_text(text)
    return p


def _low_from(minutes: dict[str, int], n: int = 60, start: int = 0, until: dict[str, int] | None = None) -> pd.DataFrame:
    """Each entity's tag at 20, and at 5 from its minute on (until its other minute)."""
    t = np.arange(start, start + n)
    idx = T0 + pd.to_timedelta(t, unit="min")
    return pd.DataFrame({f"{e}.p": np.where((t >= minutes.get(e, 10**6)) & (t < (until or {}).get(e, 10**6)), 5.0, 20.0)
                         for e in ChainLattice.up}, index=idx)


def _marks(log: EventLog) -> dict[str, tuple[str | None, str | None]]:
    by_id = {e.id: e.asset for e in log.all()}
    return {e.asset: (by_id.get(e.consequence_of or ""), e.root_entity) for e in log.all()}


def test_knock_on_alarms_name_the_first_out(tmp_path):
    la, log, got = _chain(tmp_path)
    assert la.registry.get("a-well-1").upstream == ["lt-h", "lt-u"]
    # well 2 was low before the trip (a fault of its own); everything else follows the unit, all found in one run
    run_assets(_low_from({"lt-w2": 5, "lt-u": 20, "lt-h": 25, "lt-w1": 40}), la.registry, la.store, events=log)
    assert _marks(log) == {"d-unit": (None, None), "c-header": ("d-unit", "lt-u"), "a-well-1": ("d-unit", "lt-u"),
                           "b-well-2": (None, None)}
    assert len(got) == 4  # marked, never dropped
    well = next(a for a in got if a.details["asset"] == "a-well-1")
    _, data, _ = alert_payload(well, AlarmBook.load(str(tmp_path / "chain.yaml")))
    assert data["consequence_of"] == well.details["consequence_of"] and data["root_entity"] == "lt-u"
    k = AlarmBook.load(str(tmp_path / "chain.yaml")).kpis(log.all())
    assert k["records"][0]["consequential"] == 2


def test_a_cause_that_cleared_before_is_not_a_cause(tmp_path):
    la, log, _ = _chain(tmp_path)
    run_assets(_low_from({"lt-u": 5, "lt-w1": 30}, until={"lt-u": 15}), la.registry, la.store, events=log)
    assert _marks(log)["a-well-1"] == (None, None)


def test_the_chain_outlives_its_root(tmp_path):
    """The unit is back, but the header is still low: a well that drops now is still the trip's."""
    la, log, _ = _chain(tmp_path)
    run_assets(_low_from({"lt-u": 5, "lt-h": 10, "lt-w1": 30}, until={"lt-u": 20}), la.registry, la.store, events=log)
    assert _marks(log)["a-well-1"] == ("d-unit", "lt-u")


def test_what_nobody_was_told_about_is_no_cause(tmp_path):
    la, log, _ = _chain(tmp_path)
    run_assets(_low_from({"lt-u": 5}, n=20), la.registry, la.store, events=log)
    unit = log.all()[0]
    log.set_label(unit.id, "false")
    run_assets(_low_from({"lt-u": 0, "lt-w1": 25}, start=20, n=20), la.registry, la.store, events=log)
    assert _marks(log)["a-well-1"] == (None, None)
    log.set_label(unit.id, None)
    log._book = AlarmBook([])  # no record for the unit's limit: class event, which nobody sees
    run_assets(_low_from({"lt-u": 0, "lt-w1": 0, "lt-w2": 45}, start=40, n=20), la.registry, la.store, events=log)
    assert _marks(log)["b-well-2"] == (None, None)


def test_upstream_is_kept_when_lattice_is_out_of_reach(tmp_path):
    fake = ChainLattice()
    la, _, _ = _chain(tmp_path, fake)
    fake.down = ConnectionError("down")
    assert {r["result"] for r in la.sync()} == {"unchanged"}
    assert la.registry.get("a-well-1").upstream == ["lt-h", "lt-u"]
    fake.down = None
    fake.up = {**fake.up, "lt-w1": ["lt-h", "lt-u", "lt-new"]}
    assert next(r for r in la.sync() if r["asset"] == "a-well-1")["result"] == "updated"
    assert la.registry.get("a-well-1").monitors[0].status == "fitted"  # nothing refitted
    fake.down = urllib.error.HTTPError("u", 404, "no route", None, None)  # type: ignore[arg-type]
    la.sync()
    assert la.registry.get("a-well-1").upstream == []  # a Lattice from before the route


def test_the_sink_adds_the_roots_correlation(book, tmp_path):
    relay = pytest.importorskip("relay")
    from sigint.relay_link import kinds_path

    link = FakeLink()
    sink = RelaySink(link, Outbox(make_store(f"sqlite:///{tmp_path}/s.db", namespace="relay_outbox")), book)  # type: ignore[arg-type]
    sink.send(_alert("open"))
    knock_on = _alert("open", id="ev-2")
    knock_on.details |= {"consequence_of": "ev-1", "root_entity": "lt-538b57c98d"}
    sink.send(knock_on)
    data = link.sent[1]["data"]
    assert (data["consequence_of"], data["root_correlation"]) == ("ev-1", link.sent[0]["id"])
    assert link.sent[1]["correlation"] is None  # its own chain of messages: only the case joins them
    r = relay.Relay("sigint", "lake", registry=relay.Registry.from_paths([kinds_path()]))
    r.check(r.envelope("sigint.alert.opened", data, entities=["lt-1"]))


@pytest.mark.skipif(NATS is None, reason="nats-server not on PATH (set NATS_SERVER)")
def test_relay_sink_hears_of_quiet_sites(tmp_path, monkeypatch):
    relay = pytest.importorskip("relay")
    try:
        relay.Kind.parse("relay.site.quiet")
    except ValueError:
        pytest.skip("the installed relay-bus has no site liveness yet")
    port = _port()
    proc = subprocess.Popen([str(NATS), "-js", "-p", str(port), "-sd", str(tmp_path / "js")],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(0.5)
        monkeypatch.setenv("SIGINT_STATE_URL", f"sqlite:///{tmp_path}/s.db")

        async def say(streams: bool) -> None:
            async with relay.Relay("relay", "lake", servers=f"nats://127.0.0.1:{port}") as r:
                if streams:  # as Relay's service makes them at a hub
                    await r.js.add_stream(name="RELAY_RELAY", subjects=["relay.lake.site.quiet", "relay.lake.site.back"])
                quiet = await r.publish("relay.site.quiet", {"site": "hewie", "last_seen": "2026-12-20T03:00:00+00:00"})
                await r.publish("relay.site.back", {"site": "hewie"}, correlation=quiet.id)

        sink = RelaySink.from_url(f"relay+nats://127.0.0.1:{port}?site=lake&labels=off")
        asyncio.run(say(streams=True))
        got: list[tuple[str, str | None]] = []
        sink.watch_sites(lambda site, since: got.append((site, since)))
        end = time.time() + 10
        while len(got) < 2 and time.time() < end:
            time.sleep(0.1)
        assert got == [("hewie", "2026-12-20T03:00:00+00:00"), ("hewie", None)]
        sink.close()
    finally:
        proc.terminate()
        proc.wait(5)


# -- assets found by place and by kind (relay#101) ----------------------------------------------------------------
class GraphLattice:
    """A small Lattice: ``things`` as ``id: (kind, name, attributes, identifiers)`` and ``rels`` as ``(type, from, to)``."""

    def __init__(self, things: dict[str, tuple[str, str, dict, dict]], rels: list[tuple[str, str, str]]) -> None:
        self.things, self.rels = things, rels

    def _row(self, i: str) -> dict[str, Any]:
        kind, name, attrs, _ = self.things[i]
        return {"id": i, "kind": kind, "name": name, "attributes": attrs}

    def _rel(self, r: tuple[str, str, str]) -> dict[str, str]:
        return {"type": r[0], "from_entity": r[1], "to_entity": r[2]}

    def __call__(self, url: str) -> Any:
        u = urlsplit(url)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        path = u.path.split("/api/ns/home", 1)[1]
        if path == "/lookup":
            scheme, v = q["ref"].split("=", 1)
            return {"entities": [i for i, t in self.things.items() if t[3].get(scheme) == v]}
        if path == "/relations":
            hit = [r for r in self.rels if r[0] == q["type"] and q["entity"] in r[1:]]
            return {"relations": [self._rel(r) for r in hit]}
        if path == "/entities":
            rows = [self._row(i) for i, t in self.things.items() if t[0] == q["kind"]]
            return {"total": len(rows), "entities": rows[int(q["offset"]):][:2]}  # pages of two
        eid, _, what = path.removeprefix("/entities/").partition("/")
        if path.startswith("/entities/") and eid not in self.things:  # as Lattice says it of one that it had
            said = io.BytesIO(f"entity {eid} was retired: its records are gone".encode())
            raise urllib.error.HTTPError(url, 404, "Not Found", None, said)  # type: ignore[arg-type]
        if what == "impact":
            return {"entities": []}
        if what == "neighbors":
            seen, front, edges = [eid], [eid], []
            for _ in range(int(q.get("depth", 1))):
                step = [r for r in self.rels if r[0] in q["type"].split(",") and r[2] in front]
                edges += [r for r in step if r not in edges]
                front = [r[1] for r in step if r[1] not in seen]
                seen += front
            return {"entities": [self._row(i) for i in seen], "relations": [self._rel(r) for r in edges]}
        return self._row(eid) | {"members": [{"identifiers": [list(x) for x in self.things[eid][3].items()]}],
                                 "relations": [self._rel(r) for r in self.rels if eid in r[1:]]}


def _sensor(ref: str, dc: str = "temperature", platform: str = "zha") -> tuple[str, str, dict, dict]:
    return ("entity", f"lake/{ref}", {"device_class": dc, "platform": platform}, {"ha_entity": f"lake/sensor.{ref}"})


def _house() -> GraphLattice:
    return GraphLattice(
        {"room": ("area", "lake/Bedroom", {}, {"ha_area": "lake/bedroom"}),
         "guest": ("area", "lake/Guest Bedroom", {}, {"ha_area": "lake/guest_bedroom"}),
         "d1": ("device", "lake/Bedroom Sensor", {}, {}), "d2": ("device", "lake/Guest Sensor", {}, {}),
         "t1": _sensor("bedroom"), "o1": _sensor("bedroom_occupancy", "occupancy"), "t2": _sensor("guest")},
        [("located_in", "d1", "room"), ("located_in", "d2", "guest"), ("part_of", "t1", "d1"), ("part_of", "o1", "d1"),
         ("part_of", "t2", "d2")])


def _assets(tmp_path, fake: Any, *specs: dict[str, Any], **kw: Any) -> LatticeAssets:
    url = f"sqlite:///{tmp_path}/s.db"
    cfg = LatticeAssetConfig(url="http://lattice", assets=list(specs), **kw)
    return LatticeAssets(cfg, AssetRegistry.from_url(url), make_store(url), fetch=fake)


ROOM = {"place": "ha_area=lake/bedroom", "id": "lake-bedroom", "limits": {"temperature": {"low": 60}}}


def _add_sensor(fake: GraphLattice, n: str, **kw: Any) -> None:
    fake.things |= {f"d{n}": ("device", f"lake/New {n}", {}, {}), f"t{n}": _sensor(f"new_{n}", **kw)}
    fake.rels += [("located_in", f"d{n}", "room"), ("part_of", f"t{n}", f"d{n}")]


def _remove(fake: GraphLattice, *ids: str) -> None:
    fake.rels = [r for r in fake.rels if not set(ids) & set(r[1:])]
    for i in ids:
        del fake.things[i]


def test_a_place_finds_its_sensor_and_keeps_its_asset_when_the_sensor_is_swapped(tmp_path):
    fake = _house()
    la = _assets(tmp_path, fake, ROOM)
    assert la.sync()[0]["status"] == "active"
    a = la.registry.get("lake-bedroom")
    assert (a.entity, a.name, a.tags) == ("room", "Bedroom", {"temperature": "lake/sensor.bedroom"})  # not the guest room's
    _add_sensor(fake, "3")
    assert la.sync()[0]["result"] == "unchanged"  # both are there: the one it reads stays
    _remove(fake, "d1", "t1", "o1")
    assert la.sync()[0]["result"] == "updated"
    b = la.registry.get("lake-bedroom")
    assert (b.entity, b.status, b.tags) == ("room", "active", {"temperature": "lake/sensor.new_3"})


def test_a_place_with_two_sensors_waits_until_lattice_says_which_measures_it(tmp_path):
    fake = _house()
    _add_sensor(fake, "3")
    la = _assets(tmp_path, fake, ROOM)
    row = la.sync()[0]
    assert row["status"] == "review" and "lake/sensor.bedroom, lake/sensor.new_3" in row["note"]
    assert "lake/sensor.new_3" in la.sync()[0]["note"]  # still said on the next sync
    fake.rels.append(("measures", "t3", "room"))
    assert la.sync()[0]["status"] == "active"
    assert la.registry.get("lake-bedroom").tags == {"temperature": "lake/sensor.new_3"}


def test_where_narrows_a_places_sensors(tmp_path):
    fake = _house()
    _add_sensor(fake, "3", platform="eufy")
    la = _assets(tmp_path, fake, ROOM | {"where": {"platform": "zha"}})
    la.sync()
    assert la.registry.get("lake-bedroom").tags == {"temperature": "lake/sensor.bedroom"}


def test_one_sensor_reported_twice_is_one_sensor(tmp_path):
    """Two integrations see the same sensor, and Lattice has merged its two devices into one."""
    fake = _house()
    fake.things["t1b"] = _sensor("bedroom_cloud", platform="ecobee")
    fake.rels.append(("part_of", "t1b", "d1"))
    la = _assets(tmp_path, fake, ROOM)
    assert la.sync()[0]["status"] == "active"


def test_a_sensors_own_place_wins_over_its_devices(tmp_path):
    fake = _house()
    fake.things["probe"] = _sensor("probe")  # part of the bedroom's device, but its probe is in the guest room
    fake.rels += [("part_of", "probe", "d1"), ("located_in", "probe", "guest")]
    _remove(fake, "t1")
    la = _assets(tmp_path, fake, ROOM)
    assert la.sync()[0]["status"] == "review"


def _field() -> GraphLattice:
    wells = {f"w{i}": ("well", f"field/GL-0{i}", {}, {"el": f"GL-0{i}"}) for i in range(1, 5)}
    tags = {f"c{i}": ("tag", f"field/GL-0{i}.cp", {"attribute": "casing_p"}, {"scada": f"GL-0{i}.cp"}) for i in range(1, 5)}
    return GraphLattice({"glc": ("station", "field/GLC", {}, {"el": "GLC"}), **wells, **tags},
                        [("part_of", f"c{i}", f"w{i}") for i in range(1, 5)]
                        + [("lift_gas_from", f"w{i}", "glc") for i in range(1, 4)])  # w4 isn't on the station


def test_a_select_follows_the_register(tmp_path):
    fake = _field()
    la = _assets(tmp_path, fake,
                 {"select": {"kind": "well", "lift_gas_from": "el=GLC"}, "id": "{name}", "limits": {"casing_p": {"low": 920}}},
                 {"entity": "el=GL-02", "id": "gl-02", "limits": {"casing_p": {"low": 800}}},  # its own entry wins
                 tag_scheme="scada", role_attribute="attribute")
    assert {r["asset"]: r["status"] for r in la.sync()} == {"gl-01": "active", "gl-02": "active", "gl-03": "active"}
    assert la.registry.get("gl-02").setpoints == {"casing_p": {"low": 800}}
    assert la.registry.get("gl-01").tags == {"casing_p": "GL-01.cp"}
    fake.rels.append(("lift_gas_from", "w4", "glc"))
    fake.rels.remove(("lift_gas_from", "w3", "glc"))
    assert {r["asset"]: r["result"] for r in la.sync()} == {
        "gl-01": "unchanged", "gl-02": "unchanged", "gl-04": "added", "gl-03": "paused"}


@pytest.mark.parametrize("asset", [{}, {"entity": "a=1", "place": "b=2"}, {"select": {"lift_gas_from": "a=1"}},
                                   {"select": {"kind": "well"}, "id": "same-for-all"}])
def test_an_asset_entry_names_things_one_way(tmp_path, asset):
    p = tmp_path / "assets.yaml"
    p.write_text(json.dumps({"lattice": {"url": "http://x"}, "assets": [asset]}))
    with pytest.raises(ValueError, match="assets\\[0\\]"):
        LatticeAssetConfig.load(str(p))


# -- silent sensors (relay#154) -------------------------------------------------------------------------------------
class Historian:
    """A source whose one tag has a reading every 10 minutes, except in ``gaps``."""

    name = "fake"
    value = 68.0

    def __init__(self, *gaps: tuple[str, str]) -> None:
        self.gaps, self.down = [(pd.Timestamp(a, tz="UTC"), pd.Timestamp(b, tz="UTC")) for a, b in gaps], False

    def read(self, tags: list[str], start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
        if self.down:
            raise ConnectionError("down")
        idx = pd.date_range(start.ceil("10min"), end, freq="10min")
        idx = idx[[not any(a <= t < b for a, b in self.gaps) for t in idx]]
        return pd.DataFrame({t: np.full(len(idx), self.value) for t in tags}, index=idx)


def _silence(tmp_path, source: Historian, fake: GraphLattice | None = None, **reads: str
             ) -> tuple[Any, list[tuple[str, str]], Any]:
    from sigint.runner import Runner

    got: list[tuple[str, str]] = []

    class Sink:
        def send(self, al: Alert) -> None:
            got.append((al.transition, al.details["monitor"]))

    la = _assets(tmp_path, fake or _house(), ROOM | {"limits": {"temperature": {"low": 60, "silent_after": "6h"}}})
    la.sync()
    a = la.registry.get("lake-bedroom")
    a.watched_since = pd.Timestamp("2026-12-20", tz="UTC").timestamp()
    la.registry.put(a)
    log = EventLog(make_store(f"sqlite:///{tmp_path}/s.db", namespace="events"), sinks=[Sink()])
    r = Runner(la.registry, la.store, source, events=log, retries=0, **reads)  # type: ignore[arg-type]

    def run(*hours: float) -> list[tuple[str, str]]:
        got.clear()
        for h in hours:
            r.run_once(now=pd.Timestamp("2026-12-20", tz="UTC") + pd.Timedelta(hours=h))
        return list(got)

    return run, got, log


def test_a_sensor_that_stops_reporting_alerts_once_and_clears_when_it_returns(tmp_path):
    run, _, log = _silence(tmp_path, Historian(("2026-12-20 03:00", "2026-12-20 12:00")))
    assert run(1, 2, 3, 6, 8.8) == []  # quiet for less than six hours
    assert run(9, 10, 11) == [("open", "silent:temperature")]
    [e] = log.all()
    assert (e.entity, e.tags, e.start) == ("room", ["lake/sensor.bedroom"], "2026-12-20 08:50:00+00:00")
    assert run(12.5) == [("close", "silent:temperature")]


def test_a_sensor_that_never_reported_alerts(tmp_path):
    run, *_ = _silence(tmp_path, Historian(("2026-11-01", "2027-01-01")))
    assert run(5) == [] and run(7) == [("open", "silent:temperature")]


def test_a_silent_sensors_alert_says_when_it_last_reported(tmp_path):
    """No readings around the alert: InfluxDB's empty answer used to end in a TypeError where the chart should be."""
    from sigint.connectors.influx import parse_csv
    from sigint.ops import Ops, ansi

    class Influx(Historian):
        def read(self, tags: list[str], start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
            got = super().read(tags, start, end)
            return got if len(got) else parse_csv("", tags)

    source = Influx(("2026-12-20 03:00", "2027-01-01"))
    run, _, log = _silence(tmp_path, source)
    run(1, 2, 3)
    ops = Ops(f"sqlite:///{tmp_path}/s.db", source=source)
    a = ops.asset("lake-bedroom")
    a.setpoints["temperature"]["silent_after"] = "3D"
    ops.registry.put(a)
    assert run(76) == [("open", "silent:temperature")]
    [e] = log.all()
    said = "no readings from lake/sensor.bedroom since 2026-12-20 02:50"
    assert ops.explain(e.id)["notes"] == [said]
    shown = ansi(ops.view("event", id=e.id), 120)
    assert said in shown and "can't chart it" not in shown and "no data around" not in shown
    source.gaps = [(source.gaps[0][0], pd.Timestamp("2026-12-23 05:00", tz="UTC"))]  # it is back, and so is the chart
    assert "no readings" not in ansi(ops.view("event", id=e.id), 120)
    a.seen = {}  # one that never reported, or not since Sigint began to watch it
    ops.registry.put(a)
    forever = pd.Timestamp.now(tz="UTC") + pd.Timedelta("1D")  # Explore reads up to now, whatever the date is
    source.gaps = [(pd.Timestamp("2026-01-01", tz="UTC"), forever)]
    [note] = ops.explain(e.id)["notes"]
    assert note.startswith("no readings from lake/sensor.bedroom between 2026-12-22 ")
    with pytest.raises(LookupError, match="no data in range"):  # Explore, which reads the last 30 days
        ops.explore("asset:lake-bedroom")


def test_a_place_left_without_a_sensor_is_silent(tmp_path):
    fake = _house()
    _remove(fake, "d1", "t1", "o1")
    run, *_ = _silence(tmp_path, Historian(), fake)
    assert run(5) == [] and run(7, 8) == [("open", "silent:temperature")]


def test_a_historian_that_is_down_calls_nothing_silent(tmp_path):
    src = Historian()
    run, *_ = _silence(tmp_path, src)
    run(1)
    src.down = True
    assert run(9, 20) == []
    src.down = False
    assert run(21) == []  # the readings were there all along


def test_silent_after_must_be_a_duration():
    with pytest.raises(ValueError, match="silent_after"):
        LatticeAssetConfig(url="http://x", assets=[{"entity": "a=1", "limits": {"t": {"silent_after": "soon"}}}])


def test_a_second_excursion_soon_after_the_first_opens_again(tmp_path):
    la = _assets(tmp_path, _house(), ROOM | {"limits": {"temperature": {"low": 60, "on_delay": "15min"}}})
    la.sync()
    got: list[Any] = []

    class Sink:
        def send(self, a: Any) -> None:
            got.append((a.transition, a.id))

    log = EventLog(make_store(f"sqlite:///{tmp_path}/ev.db", namespace="events"), sinks=[Sink()])
    t = pd.Timestamp("2026-12-20")
    for i, v in enumerate([68] * 6 + [57] * 6 + [62] * 6 + [57] * 12 + [68] * 3):  # polled every 5 minutes
        df = pd.DataFrame({"lake/sensor.bedroom": [float(v)]}, index=[t + pd.Timedelta(minutes=5 * i)])
        run_asset(la.registry.get("lake-bedroom"), df, la.store, la.registry, events=log)
    assert [tr for tr, _ in got] == ["open", "close", "open", "close"]
    assert len({i for _, i in got}) == 1  # one event, opened twice


# -- forecasts of a limit (relay#114) ----------------------------------------------------------------------------------
WELL = {"entity": "el=GL-01", "id": "gl-01"}
FORECAST = {"forecast": {"casing_p": {"low": 300, "horizon": "6h", "on_delay": "45min"}}}


def _loading(hours: float = 12, start: float = 3, rate: float = 38, seed: int = 0) -> pd.Series:
    """A well read every 5 minutes: steady near 520, then falling ``rate`` an hour from ``start`` hours in."""
    idx = pd.date_range("2026-12-20", periods=int(hours * 12), freq="5min")
    h = np.arange(len(idx)) / 12
    noise = np.random.default_rng(seed).normal(0, 8, len(idx))
    return pd.Series(520 - rate * np.clip(h - start, 0, None) + noise, index=idx)


def _watch(tmp_path, spec: dict[str, Any], values: pd.Series, every: int = 3) -> tuple[list[Alert], EventLog, list[Any]]:
    """Run one well over ``values``, ``every`` readings at a time; the alerts sent, the log, and when each was sent."""
    la = _assets(tmp_path, _field(), WELL | spec, tag_scheme="scada", role_attribute="attribute")
    assert la.sync()[0]["status"] == "active"
    got: list[Alert] = []
    at: list[Any] = []

    class Sink:
        book = AlarmBook([AlarmRecord(id="casing", match={"monitor": "*:casing_p"}, consequence_level="major", response="Look",
                                      respond_within="4h")])

        def send(self, a: Alert) -> None:
            got.append(a)
            at.append(now)

    log = EventLog(make_store(f"sqlite:///{tmp_path}/ev.db", namespace="events"), sinks=[Sink()])
    for i in range(0, len(values), every):
        part = values.iloc[i:i + every]
        now = part.index[-1]
        run_asset(la.registry.get("gl-01"), part.to_frame("GL-01.cp"), la.store, la.registry, events=log)
    return got, log, at


def test_a_slow_decline_alarms_hours_before_its_limit(tmp_path, book):
    v = _loading()
    got, log, at = _watch(tmp_path, FORECAST | {"limits": {"casing_p": {"low": 300, "on_delay": "30min"}}}, v)
    opened = {a.details["monitor"]: (a, t) for a, t in zip(got, at) if a.transition == "open"}
    first, when = opened["forecast:casing_p"]
    crossed = v.index[v.to_numpy() < 300][0]
    assert crossed - when > pd.Timedelta(hours=2.5)
    assert first.kind == "forecast" and "crosses its threshold in" in first.message
    left = pd.Timedelta(seconds=alert_payload(first, book)[1]["time_to_threshold_s"])
    assert abs(when + left - crossed) < pd.Timedelta(hours=1.5)
    limit, _ = opened["limits:casing_p"]  # the same problem, not a second one
    assert limit.details["consequence_of"] == first.id and limit.details["root_entity"] == "w1"
    assert [e.monitor for e in log.all() if e.open and not e.consequence_of] == ["forecast:casing_p"]


def test_a_forecast_ends_when_the_value_turns_back(tmp_path):
    down = _loading(hours=6)
    level = float(down.iloc[-12:].mean())
    flat = pd.Series(level + np.random.default_rng(1).normal(0, 8, 60),
                     index=pd.date_range(down.index[-1], periods=61, freq="5min")[1:])
    got, *_ = _watch(tmp_path, FORECAST, pd.concat([down, flat]))
    assert [a.transition for a in got if a.transition != "escalate"] == ["open", "close"]


def test_steady_noise_and_a_step_are_not_a_trend(tmp_path):
    steady = _loading(hours=24 * 7, rate=0) - 180  # a week at 340, noise of 8, threshold 300
    step = steady.copy()
    step.iloc[1000:] += 160
    assert _watch(tmp_path, FORECAST, steady, every=2000)[0] == []
    (tmp_path / "b").mkdir()
    assert _watch(tmp_path / "b", FORECAST, step.iloc[::-1].set_axis(step.index), every=2000)[0] == []


def test_a_sudden_loss_is_the_limits_alarm_only(tmp_path):
    v = _loading(rate=0)
    v.iloc[60:] = 0.0
    got, *_ = _watch(tmp_path, FORECAST | {"limits": {"casing_p": {"low": 300, "on_delay": "30min"}}}, v)
    assert [(a.transition, a.details["monitor"], a.details["consequence_of"]) for a in got] == [
        ("open", "limits:casing_p", None)]


def test_a_fast_decline_is_one_problem_whichever_alerts_first(tmp_path):
    got, *_ = _watch(tmp_path, FORECAST | {"limits": {"casing_p": {"low": 300}}}, _loading(hours=6, rate=200))
    first, second = [a for a in got if a.transition == "open"]
    assert (first.details["monitor"], second.details["monitor"]) == ("limits:casing_p", "forecast:casing_p")
    assert first.details["consequence_of"] is None and second.details["consequence_of"] == first.id


@pytest.mark.parametrize("gap", [slice(80, 90), slice(130, 142)])  # while it falls, and once it is past the limit
def test_a_gap_in_the_readings_does_not_end_a_forecast(tmp_path, gap):
    v = _loading()
    got, log, _ = _watch(tmp_path, FORECAST, v.drop(v.index[gap]))
    assert [a.transition for a in got if a.transition != "escalate"] == ["open"] and log.all()[0].open


def test_a_wandering_value_well_clear_of_its_limit_is_not_a_trend(tmp_path):
    rng, x = np.random.default_rng(1), [0.0]
    for _ in range(288 * 14):  # each reading close to the last: a drift that comes back within the hour
        x.append(0.9 * x[-1] + rng.normal(0, 8 * (1 - 0.81) ** 0.5))
    v = pd.Series(380 + np.array(x), index=pd.date_range("2026-12-01", periods=len(x), freq="5min"))
    assert _watch(tmp_path, FORECAST, v, every=2000)[0] == []


def test_a_forecast_takes_its_limits_threshold_and_a_new_one_refits(tmp_path):
    spec = {"limits": {"casing_p": {"low": 300}}, "forecast": {"casing_p": {"horizon": "6h"}}}
    la = _assets(tmp_path, _field(), WELL | spec, tag_scheme="scada", role_attribute="attribute")
    la.sync()
    assert [m.name for m in la.registry.get("gl-01").monitors] == ["forecast:casing_p", "limits:casing_p"]
    assert la.sync()[0]["result"] == "unchanged"
    la.cfg.assets[0]["limits"]["casing_p"]["low"] = 320
    assert la.sync()[0]["result"] == "updated"
    assert la.registry.get("gl-01").source["forecast"]["casing_p"]["low"] == 320


def test_a_place_can_have_only_a_forecast(tmp_path):
    la = _assets(tmp_path, _house(), {k: v for k, v in ROOM.items() if k != "limits"}
                 | {"forecast": {"temperature": {"low": 60, "horizon": "6h"}}})
    assert la.sync()[0]["status"] == "active"
    assert [m.name for m in la.registry.get("lake-bedroom").monitors] == ["forecast:temperature"]


@pytest.mark.parametrize("fc, says", [({"horizon": "6h"}, "low or a high"), ({"low": 1}, "needs a horizon"),
                                      ({"low": 1, "horizon": "soon"}, "duration"), ({"low": 1, "horizon": 6}, "duration"),
                                      (300, "needs a horizon"),
                                      ({"low": 1, "horizon": "6h", "windw": "1h"}, "no windw")])
def test_a_forecast_that_cannot_work_is_refused(fc, says):
    with pytest.raises(ValueError, match=says):
        LatticeAssetConfig(url="http://x", assets=[{"entity": "a=1", "forecast": {"t": fc}}])


# -- alerts whose monitor is gone (#50) --------------------------------------------------------------------------------
COLD = {"limits": {"temperature": {"low": 70}}, "forecast": {"temperature": {"low": 69, "horizon": "6h"}}}


def _cold_room(tmp_path, limits: dict[str, Any] | None = None, source: Historian | None = None) -> tuple[Any, ...]:
    """A room at 68 with a low limit of 70, so its limit alerts from the first run."""
    from sigint.runner import Runner

    got: list[Alert] = []

    class Sink:
        def send(self, al: Alert) -> None:
            got.append(al)

    la = _assets(tmp_path, _house(), ROOM | COLD | ({"limits": limits} if limits else {}))
    la.sync()
    r = Runner.from_url(f"sqlite:///{tmp_path}/s.db", source or Historian(), sinks=[Sink()], retries=0)

    def run(hours: float) -> list[tuple[str, str]]:
        got.clear()
        r.run_once(now=pd.Timestamp("2026-12-20", tz="UTC") + pd.Timedelta(hours=hours))
        return [(al.transition, al.details["monitor"]) for al in got]

    return la, run, got, r


def test_an_alert_closes_when_its_monitor_is_removed(tmp_path, book):
    la, run, got, r = _cold_room(tmp_path)
    run(1)
    before = {e.monitor for e in r.events.all() if e.open}
    assert "limits:temperature" in before
    del la.cfg.assets[0]["limits"]
    la.sync()
    assert run(3) == [("close", "limits:temperature")]
    [closed] = got
    assert closed.end and "no longer watched" in closed.message
    assert alert_payload(closed, book)[1]["reason"] == "monitor_removed"
    assert {e.monitor for e in r.events.all() if e.open} == before - {"limits:temperature"}
    assert run(4) == []  # once


def test_an_alert_closes_when_its_role_loses_its_tag(tmp_path):
    fake = _house()
    la, run, *_ = _cold_room(tmp_path)
    la.fetch = fake
    run(1)
    _remove(fake, "d1", "t1", "o1")
    la.sync()
    assert la.registry.get("lake-bedroom").status == "review"
    assert ("close", "limits:temperature") in run(2)


def test_a_silent_alert_closes_when_silent_after_is_removed(tmp_path):
    la, run, _, r = _cold_room(tmp_path, {"temperature": {"low": 60, "silent_after": "6h"}},
                               Historian(("2026-12-20 03:00", "2027-01-01")))
    run(1)
    run(2.9)
    assert ("open", "silent:temperature") in run(10)
    assert run(11) == []  # still silent, so still open
    del la.cfg.assets[0]["limits"]["temperature"]["silent_after"]
    la.sync()
    assert ("close", "silent:temperature") in run(12)


def test_an_alert_closes_when_its_asset_is_deleted_but_not_when_it_is_paused(tmp_path):
    la, run, _, r = _cold_room(tmp_path)
    run(1)
    la.registry.set_status("lake-bedroom", "paused")
    assert run(2) == []
    la.registry.delete("lake-bedroom", monitor_store=la.store)
    assert ("close", "limits:temperature") in run(3)
    assert not [e for e in r.events.all() if e.open]


def test_an_alert_closes_when_its_asset_leaves_the_config(tmp_path):
    la, run, _, r = _cold_room(tmp_path)
    run(1)
    spec = la.cfg.assets.pop()
    la.sync()
    assert ("close", "limits:temperature") in run(2)
    assert la.registry.get("lake-bedroom").status == "paused" and not [e for e in r.events.all() if e.open]
    la.cfg.assets.append(spec)
    assert la.sync()[0]["result"] == "resumed"
    assert ("open", "limits:temperature") in run(5)  # still cold
    assert run(6) == []


def test_an_alert_closes_when_a_paused_asset_leaves_the_config(tmp_path):
    la, run, *_ = _cold_room(tmp_path)
    run(1)
    la.registry.set_status("lake-bedroom", "paused")
    assert run(2) == []  # a person paused it, and may resume it
    la.cfg.assets.pop()
    la.sync()
    assert ("close", "limits:temperature") in run(3)


def test_a_partly_watched_asset_that_left_is_watched_again_when_it_is_back(tmp_path):
    la, run, *_ = _cold_room(tmp_path, {"temperature": {"low": 70}, "humidity": {"high": 90}})  # no humidity sensor
    assert ("open", "limits:temperature") in run(1)
    spec = la.cfg.assets.pop()
    la.sync()
    assert ("close", "limits:temperature") in run(2)
    la.cfg.assets.append(spec)
    row = la.sync()[0]
    assert row["result"] == "resumed" and "humidity" in row["note"]
    assert la.registry.get("lake-bedroom").status == "review"
    assert ("open", "limits:temperature") in run(5)


def test_an_alert_closes_when_its_sites_setup_is_taken_away(tmp_path, monkeypatch):
    from sigint.setups import Setups

    monkeypatch.setenv("LATTICE_URL", "http://lattice")
    la, run, *_ = _cold_room(tmp_path)
    la.registry.delete("lake-bedroom", monitor_store=la.store)
    s = Setups(f"sqlite:///{tmp_path}/s.db", la.registry, la.store, fetch=_house())
    s.put("lake", {"assets": [ROOM | {"limits": {"temperature": {"low": 70}}}]})
    assert run(1) == [("open", "limits:temperature")]
    s.remove("lake")
    assert run(2) == [("close", "limits:temperature")]


def test_an_onboarded_asset_in_review_waits_for_a_person():
    from sigint.assets import Asset, MonitorEntry, runnable

    m = MonitorEntry("m", "x:m", "template", "range", "univariate", None, status="fitted")
    a = Asset(id="x", tags={"t": "x"}, status="review", reasons=["template guessed from tag names"], monitors=[m])
    assert not runnable(a)
    a.source = {"lattice": "home"}
    assert runnable(a)


def test_an_asset_that_a_person_paused_stays_paused(tmp_path):
    la, run, *_ = _cold_room(tmp_path)
    run(1)

    def status() -> str:
        return la.registry.get("lake-bedroom").status

    la.registry.set_status("lake-bedroom", "paused")
    assert la.sync()[0]["result"] == "unchanged" and status() == "paused"
    la.cfg.assets[0]["limits"] = {"temperature": {"low": 71}}  # a new limit is taken in, and waits too
    assert la.sync()[0]["status"] == "paused" and status() == "paused"
    assert la.registry.get("lake-bedroom").setpoints == {"temperature": {"low": 71}}
    assert run(2) == []
    spec = la.cfg.assets.pop()
    la.sync()
    la.cfg.assets.append(spec)  # it left, and came back
    assert "paused by a person" in la.sync()[0]["note"]
    la.sync()
    assert status() == "paused" and not la.registry.get("lake-bedroom").dropped
    la.registry.set_status("lake-bedroom", "active")
    la.sync()
    assert status() == "active"
    before = la.registry.get("lake-bedroom").cursor
    assert run(5) == []  # the same alert, open all along
    assert la.registry.get("lake-bedroom").cursor > before
    la.cfg.assets[0]["limits"] = {"temperature": {"low": 72}}
    assert la.sync()[0]["status"] == "active" and status() == "active"


def test_a_pause_or_a_resume_during_a_sync_is_kept(tmp_path, monkeypatch):
    la, *_ = _cold_room(tmp_path)
    spec = la.cfg.assets.pop()
    la.registry.set_status("lake-bedroom", "paused")
    la.sync()
    la.cfg.assets.append(spec)
    read = la.upstream_of

    def meanwhile(status: str) -> None:
        def upstream_of(eid: str, known: list[str]) -> list[str]:
            la.registry.set_status("lake-bedroom", status)
            return read(eid, known)

        monkeypatch.setattr(la, "upstream_of", upstream_of)

    meanwhile("active")
    la.sync()
    assert la.registry.get("lake-bedroom").status == "active"
    meanwhile("paused")
    spec["limits"] = {"temperature": {"low": 72}}
    la.sync()
    assert la.registry.get("lake-bedroom").status == "paused"


def test_a_pause_during_a_run_is_kept(tmp_path):
    class Pausing(Historian):
        def read(self, tags: list[str], start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
            if end.hour == 2:
                la.registry.set_status("lake-bedroom", "paused")
            return super().read(tags, start, end)

    la, run, *_ = _cold_room(tmp_path, source=Pausing())
    run(1)
    run(2)
    la.sync()
    assert la.registry.get("lake-bedroom").status == "paused"


def test_a_drop_during_a_run_is_kept(tmp_path):
    class Dropping(Historian):
        def read(self, tags: list[str], start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
            if la.cfg.assets and end.hour == 2:
                la.cfg.assets.pop()
                la.sync()
            return super().read(tags, start, end)

    la, run, *_ = _cold_room(tmp_path, source=Dropping())
    run(1)
    run(2)
    assert la.registry.get("lake-bedroom").status == "paused"
    assert ("close", "limits:temperature") in run(3)


def test_the_other_roles_are_watched_when_one_loses_its_tag(tmp_path):
    fake = _house()
    limits = {"temperature": {"low": 70}, "occupancy": {"high": 100}}
    source = Historian()
    la, run, _, r = _cold_room(tmp_path, limits, source)
    la.fetch = fake
    run(1)
    _remove(fake, "o1")
    row = la.sync()[0]
    assert row["status"] == "review" and "occupancy" in row["note"]  # a person still has to look
    assert ("close", "limits:temperature") not in run(2)
    source.value = 75.0
    assert ("close", "limits:temperature") in run(3)  # read, and warm again
    source.value = 60.0
    assert ("open", "limits:temperature") in run(5)
    la.registry.set_status("lake-bedroom", "active")
    la.registry.set_status("lake-bedroom", "review")  # sent back by a person: wait for them
    source.value = 75.0
    assert run(6) == []


def test_only_the_asset_that_lost_the_monitor_is_closed_and_only_told_to_who_knew(tmp_path):
    got: list[tuple[str, str]] = []

    class Sink:
        def send(self, al: Alert) -> None:
            got.append((al.transition, al.details["asset"]))

    log = EventLog(make_store(f"sqlite:///{tmp_path}/e.db", namespace="events"), sinks=[Sink()])

    def flag(asset: str, hours: int, peak: float, notify: bool) -> None:
        t = pd.Timestamp("2026-12-20", tz="UTC")
        end = t + pd.Timedelta(hours=hours)
        ev = pd.DataFrame({"start": [t], "end": [end], "peak_score": [peak], "peak_time": [end], "n_points": [2]})
        log.record(asset, "m", ev, 1.0, through=end, notify=notify)

    flag("a", 1, 1.1, True)
    flag("quiet", 1, 1.1, False)  # provisional: nobody was told
    flag("later", 1, 1.1, False)
    flag("later", 2, 50.0, True)  # no longer provisional, and worse: now they were
    flag("b", 1, 1.1, True)
    got.clear()
    for asset in ("a", "quiet", "later"):
        assert [r.asset for r in log.close_unwatched(asset, {"other"})] == [asset]
    assert got == [("close", "a"), ("close", "later")]
    assert [r.asset for r in log.all() if r.open] == ["b"]


def test_a_monitor_that_comes_back_opens_its_alert_again(tmp_path, book):
    la, run, got, _ = _cold_room(tmp_path)
    run(1)
    limits = la.cfg.assets[0].pop("limits")
    la.sync()
    run(1.2)
    la.cfg.assets[0]["limits"] = limits
    la.sync()
    assert ("open", "limits:temperature") in run(1.5)
    la.cfg.assets[0]["limits"] = {"temperature": {"low": 60}}
    la.sync()
    assert ("close", "limits:temperature") in run(2)
    back = next(al for al in got if al.details["monitor"] == "limits:temperature")
    assert alert_payload(back, book)[1]["reason"] == "cleared"  # the value is inside the new limit


def test_an_asset_that_is_running_elsewhere_keeps_its_alerts_until_the_next_run(tmp_path):
    la, run, *_ = _cold_room(tmp_path)
    run(1)
    del la.cfg.assets[0]["limits"]
    la.sync()
    with la.store.lease("asset/lake-bedroom", ttl=60, owner="another runner"):
        assert run(2) == []
    assert run(3) == [("close", "limits:temperature")]


def test_a_busy_asset_isnt_a_failed_read_of_lattice(tmp_path, monkeypatch):
    from sigint.assets import Asset

    la, run, *_ = _cold_room(tmp_path)
    run(1)
    la.wait = 0
    la.registry.put(Asset(id="gone", tags={}, source={"lattice": la.cfg.namespace, "ref": "x=y"}))
    la.cfg.assets[0]["limits"] = {"temperature": {"low": 60}}
    with la.store.lease("asset/lake-bedroom", ttl=60, owner="another runner"):
        for _ in range(4):
            assert [r["result"] for r in la.sync()] == ["waiting"]  # and nothing is paused meanwhile
            assert la.tries == 0 and la.due()

    fetch = la.fetch

    def down(url):
        raise OSError("connection refused")

    la.fetch = down
    la.sync()
    now = la.last_sync
    monkeypatch.setattr("sigint.lattice_assets.time.time", lambda: now + 59)
    assert la.tries == 1 and not la.due()
    monkeypatch.setattr("sigint.lattice_assets.time.time", lambda: now + 61)
    assert la.due()
    la.fetch = fetch
    assert sorted(r["result"] for r in la.sync()) == ["paused", "updated"]


# -- limits on tags that report only changes --------------------------------------------------------------------------
class Door:
    """A source with only the readings it is given: a door says something when it moves, and then nothing."""

    name = "fake"

    def __init__(self, tag: str = "lake/binary_sensor.front") -> None:
        self.tag, self.said, self.down = tag, {}, False

    def says(self, clock: str, value: float) -> None:
        self.said[pd.Timestamp(f"2026-12-20 {clock}", tz="UTC")] = value

    def read(self, tags: list[str], start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
        if self.down:
            raise ConnectionError("down")
        s = pd.Series(self.said, dtype=float).sort_index()
        return pd.DataFrame({self.tag: s[(s.index >= start) & (s.index <= end)]}) if len(s) else pd.DataFrame()

    def last(self, tags: list[str], before: pd.Timestamp, after: pd.Timestamp | None = None) -> pd.DataFrame:
        if after is not None and after >= before:
            raise ValueError("cannot query an empty range")  # as InfluxDB does
        return self.read(tags, after or pd.Timestamp(0, tz="UTC"), before - pd.Timedelta("1ns")).tail(1)


def _front_door(tmp_path, source: Door, **limit: Any) -> tuple[Any, Any, LatticeAssets]:
    from sigint.runner import Runner

    fake = GraphLattice({"d": ("device", "lake/Front Door", {}, {"ha_device": "lake/d"}),
                         "s": ("entity", "lake/front", {"device_class": "door"}, {"ha_entity": "lake/binary_sensor.front"})},
                        [("part_of", "s", "d")])
    la = _assets(tmp_path, fake, {"entity": "ha_device=lake/d", "id": "front-door",
                                  "limits": {"door": {"high": 0.5, "on_delay": "10min", "holds": True} | limit}})
    assert la.sync()[0]["status"] == "active"
    got: list[str] = []

    class Sink:
        def send(self, al: Alert) -> None:
            got.append(al.transition)

    log = EventLog(make_store(f"sqlite:///{tmp_path}/s.db", namespace="events"), sinks=[Sink()])

    def run(*clocks: str) -> list[str]:
        got.clear()
        for c in clocks:  # a new runner each time, as after a restart: what it knows is in the store
            Runner(la.registry, la.store, source, events=log, retries=0).run_once(now=pd.Timestamp(f"2026-12-20 {c}", tz="UTC"))
        return list(got)

    return run, log, la


def test_a_door_left_open_alerts_though_it_says_nothing_more(tmp_path):
    door = Door()
    run, log, _ = _front_door(tmp_path, door)
    door.says("08:00", 0)
    door.says("09:01", 1)
    assert run("08:05", "09:05", "09:10") == []
    assert run("09:15", "09:20", "13:00") == ["open"]
    [e] = log.all()
    assert (e.monitor, e.start, e.tags) == ("limits:door", "2026-12-20 09:01:00+00:00", [door.tag])
    door.says("13:02", 0)
    assert run("13:05", "13:10") == ["close"]
    assert log.all()[0].end == "2026-12-20 13:02:00+00:00"


@pytest.mark.parametrize("unit", ["°F", None])
def test_a_held_limits_alert_says_what_the_reading_is(tmp_path, unit):
    """A thermometer that settles says so once, and the page about it still needs the number. A door's 1 doesn't."""
    from sigint.runner import Runner

    fake = _house()
    fake.things["t1"][2]["unit"] = unit
    la = _assets(tmp_path, fake, {**ROOM, "limits": {"temperature": {"low": 60, "high": 85, "on_delay": "10min", "holds": True}}})
    la.sync()
    room = Door(la.registry.get("lake-bedroom").tags["temperature"])
    got: list[Alert] = []
    log = EventLog(make_store(f"sqlite:///{tmp_path}/s.db", namespace="events"), sinks=[_Keep(got)])

    def run(*clocks: str) -> dict[str, Any] | None:
        for c in clocks:
            Runner(la.registry, la.store, room, events=log, retries=0).run_once(now=pd.Timestamp(f"2026-12-20 {c}", tz="UTC"))
        return log.all()[0].reading if log.all() else None

    said = {"value": 56.0, "at": "2026-12-20T09:03:00+00:00", "side": "below", "limit": 60.0,
            "since": "2026-12-20T09:01:00+00:00", "unit": unit} if unit else None
    room.says("08:00", 68)
    room.says("09:01", 58)
    room.says("09:03", 56)
    assert run("09:05", "09:15") == said
    assert [(al.transition, al.details["reading"]) for al in got] == [("open", said)]
    assert run("09:20", "12:00") == said  # it says nothing more, and is still cold
    room.says("12:01", 90)
    assert (run("12:05") or {}).get("since") == ("2026-12-20T12:01:00+00:00" if unit else None)  # now it is too warm
    room.says("12:06", 68)
    assert run("12:10") is None and [al.transition for al in got] == ["open", "close"]


def test_a_door_used_all_day_alerts_never(tmp_path):
    door = Door()
    run, log, _ = _front_door(tmp_path, door)
    for h in range(8, 20):
        door.says(f"{h:02}:00", 1)
        door.says(f"{h:02}:03", 0)
    assert run(*(f"{h:02}:{m:02}" for h in range(8, 20) for m in (1, 5, 30))) == [] and not log.all()


def test_a_door_that_says_open_again_has_been_open_since_the_first_time(tmp_path):
    door = Door()  # as when Home Assistant restarts: unavailable is no reading, then it says what it is again
    run, log, _ = _front_door(tmp_path, door)
    door.says("09:00", 1)
    assert run("09:05") == []
    door.says("09:08", 1)
    assert run("09:10") == ["open"]
    assert log.all()[0].start == "2026-12-20 09:00:00+00:00"


def test_a_close_that_the_historian_got_late_still_counts(tmp_path):
    door = Door()
    run, *_ = _front_door(tmp_path, door)
    door.says("09:00", 1)
    assert run("09:05", "09:30") == ["open"]
    door.says("09:12", 0)  # written only now, and older than the last run
    assert run("09:35") == ["close"]


def test_a_door_opened_days_ago_is_still_open_when_sigint_starts(tmp_path):
    door = Door()
    door.said[pd.Timestamp("2026-12-17 09:00", tz="UTC")] = 1
    run, *_ = _front_door(tmp_path, door)
    assert run("09:00") == ["open"]


def test_a_door_opened_weeks_ago_is_still_open_when_sigint_starts(tmp_path):
    door = Door()
    door.said[pd.Timestamp("2026-11-28 09:00", tz="UTC")] = 1  # longer ago than any first read goes back
    run, log, la = _front_door(tmp_path, door)
    assert run("09:00", "09:05") == ["open"]
    assert log.all()[0].start == "2026-11-28 09:00:00+00:00"
    assert la.registry.get("front-door").last_data == "2026-11-28 09:00:00+00:00"
    door.says("09:07", 0)
    assert run("09:10") == ["close"]


def test_a_door_opened_while_sigint_was_down_for_weeks_is_still_open(tmp_path):
    door = Door()
    door.said[pd.Timestamp("2026-11-20 09:00", tz="UTC")] = 0
    run, _, la = _front_door(tmp_path, door)
    a = la.registry.get("front-door")
    a.cursor = "2026-11-20 09:00:00+00:00"
    a.holding = {door.tag: {"value": 0.0, "at": a.cursor, "through": a.cursor, "since": None}}
    la.registry.put(a)
    door.said[pd.Timestamp("2026-11-28 09:00", tz="UTC")] = 1
    ask, door.last = door.last, lambda *a: 1 / 0  # the first time it can't be asked
    assert run("08:55") == []
    door.last = ask
    assert run("09:00") == ["open"]


def test_one_limit_that_fails_stops_nothing_and_loses_nothing(tmp_path, monkeypatch):
    from sigint import assets

    door = Door()
    run, log, la = _front_door(tmp_path, door)
    a = la.registry.get("front-door")
    a.watched_since = pd.Timestamp("2026-12-20 07:00", tz="UTC").timestamp()
    la.registry.put(a)
    door.says("08:00", 0)
    run("08:05")
    door.says("09:00", 1)
    door.says("09:30", 0)
    with monkeypatch.context() as m:
        m.setattr(assets, "_check_held", lambda *a: 1 / 0)
        assert run("11:00") == []
        assert "ZeroDivisionError" in la.registry.get("front-door").last_run["monitors"]["limits:door"]["error"]
    assert run("11:05") == ["open", "close"]


def test_an_opening_over_before_it_was_watched_is_not_sent_though_it_said_open_twice(tmp_path):
    door = Door()
    run, log, la = _front_door(tmp_path, door)
    for clock, v in (("2026-12-18 08:00", 1), ("2026-12-18 09:30", 1), ("2026-12-19 10:00", 0)):
        door.said[pd.Timestamp(clock, tz="UTC")] = v
    a = la.registry.get("front-door")
    a.watched_since = pd.Timestamp("2026-12-20 08:59", tz="UTC").timestamp()
    la.registry.put(a)
    assert run("09:00", "09:05") == []
    assert [(e.sent, e.open) for e in log.all()] == [(False, False)]


def test_an_open_door_at_a_quiet_site_stays_stale_until_it_says_something(tmp_path):
    door = Door()
    run, log, _ = _front_door(tmp_path, door)
    door.says("09:00", 1)
    run("09:15")
    log.set_stale("2026-12-20 09:20:00+00:00", lambda r: True)
    run("09:25")
    assert log.all()[0].state == "stale"
    door.says("09:27", 1)
    run("09:30")
    assert log.all()[0].state == "open"


def test_on_delay_must_be_a_duration():
    with pytest.raises(ValueError, match="on_delay"):
        LatticeAssetConfig(url="http://x", assets=[{"entity": "a=1", "limits": {"t": {"high": 1, "on_delay": "10 minuts"}}}])


def test_a_held_on_delay_needs_a_unit():
    with pytest.raises(ValueError, match="on_delay"):
        LatticeAssetConfig(url="http://x", assets=[{"entity": "a", "limits": {"t": {"high": 1, "on_delay": 10, "holds": True}}}])


def test_only_the_newest_of_a_tags_series_is_its_last_reading(tmp_path):
    door = Door()
    run, log, la = _front_door(tmp_path, door)
    a = la.registry.get("front-door")
    a.watched_since = 0.0
    la.registry.put(a)
    two = pd.DataFrame({door.tag: [1.0, 0.0]}, index=pd.to_datetime(["2026-12-01", "2026-12-04"], utc=True))
    door.last = lambda *_: two  # as when its Lattice entity changed between them
    assert run("09:00", "09:05") == [] and not log.all()


def test_a_late_reading_counts_though_another_tag_moved_on(tmp_path):
    door = Door()
    run, _, la = _front_door(tmp_path, door)
    door.says("08:00", 0)
    run("08:05")
    a = la.registry.get("front-door")
    a.tags["temperature"], a.cursor = "lake/sensor.t", "2026-12-20 11:55:00+00:00"
    la.registry.put(a)
    door.says("10:00", 1)  # written two hours late
    assert run("12:00") == ["open"]


def test_a_door_beside_another_tag_is_read_without_errors(tmp_path):
    door = Door()
    run, _, la = _front_door(tmp_path, door)
    a = la.registry.get("front-door")
    a.tags["temperature"] = "lake/sensor.t"
    la.registry.put(a)
    door.says("08:00", 0)
    door.says("08:50", 1)
    assert run("08:55", "09:00", "09:05") == ["open"]
    door.says("09:07", 0)
    assert run("09:10", "09:15", "12:00") == ["close"]
    a = la.registry.get("front-door")
    assert (a.last_run["errors"], a.cursor) == (0, "2026-12-20 09:07:00+00:00")


def test_influx_is_asked_for_the_last_reading_however_old():
    from sigint.connectors.influx import flux

    at = pd.Timestamp("2026-12-20", tz="UTC")
    q = flux("readings", ["lake/binary_sensor.front"], None, at, last=True)
    assert "range(start: 0, stop: 2026-12-20T00:00:00+00:00)" in q and "|> last()\n" in q
    assert "last()" not in flux("readings", ["x"], at, at)


def test_a_historian_that_is_down_opens_no_door(tmp_path):
    door = Door()
    run, *_ = _front_door(tmp_path, door)
    door.says("09:00", 1)
    run("09:01")
    door.down = True
    assert run("09:30") == []
    door.down = False
    assert run("09:35") == ["open"]


def test_a_lock_alerts_below_its_limit_and_a_quiet_one_is_not_stale(tmp_path):
    from sigint.incidents import health
    from sigint.runner import Runner

    lock = Door()
    run, _, la = _front_door(tmp_path, lock, high=None, low=0.5)
    lock.says("01:00", 1)
    assert run("01:05", "20:00") == []
    assert Runner(la.registry, la.store, lock).run_once(now=pd.Timestamp("2026-12-20 20:00", tz="UTC")).stale == []
    h = health(la.registry, [], None, now=pd.Timestamp("2026-12-20 20:00", tz="UTC"))
    assert h["assets"][0]["state"] == "ok"
    lock.says("20:01", 0)
    assert run("20:05", "20:15") == ["open"]


def test_a_changed_limit_keeps_what_the_door_last_said(tmp_path):
    door = Door()
    run, _, la = _front_door(tmp_path, door, on_delay="1h")
    door.says("09:00", 1)
    assert run("09:30") == []
    la.cfg.assets[0]["limits"]["door"]["on_delay"] = "10min"
    la.sync()
    assert run("09:35") == ["open"]


def test_what_was_over_before_an_asset_was_watched_is_kept_but_not_sent(tmp_path):
    door = Door()
    run, log, la = _front_door(tmp_path, door)
    a = la.registry.get("front-door")
    a.watched_since = pd.Timestamp("2026-12-20 12:00", tz="UTC").timestamp()
    la.registry.put(a)
    door.says("03:00", 1)
    door.says("04:00", 0)
    assert run("12:05") == []
    [e] = log.all()
    assert (e.sent, e.open) == (False, False)
    door.says("11:30", 1)  # but one that is still going is news
    assert run("12:10") == ["open"]


def test_a_cold_night_before_it_was_watched_is_not_sent(tmp_path):
    run, got, log = _silence(tmp_path, src := Historian())
    src.value = 50.0  # below the limit all day
    assert run(0.5)[0] == ("open", "limits:temperature")
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    run, got, log = _silence(fresh, src := Historian())
    night = pd.to_datetime(["2026-12-19 20:00", "2026-12-19 21:00", "2026-12-19 22:00"], utc=True)
    src.read = lambda tags, start, end: pd.DataFrame({t: [50.0, 50.0, 68.0] for t in tags}, index=night)  # type: ignore
    assert run(0.5) == [] and [e.sent for e in log.all()] == [False]


def _cold_spell(tmp_path, since: str, until: str, upto: str = "2026-12-20 00:20") -> tuple[Any, Any]:
    """A house of ten days, cold from ``since`` until ``until``. It is watched from the 20th, and read two days at a time."""
    run, _, log = _silence(tmp_path, src := Historian(), first_lookback="10D", max_window="2D", max_lookback="10D")
    at = pd.date_range("2026-12-10", upto, freq="10min", tz="UTC")
    cold = (at >= pd.Timestamp(since, tz="UTC")) & (at < pd.Timestamp(until, tz="UTC"))

    def read(tags: list[str], start: Any, end: Any) -> pd.DataFrame:
        got = (at >= start) & (at <= end)
        return pd.DataFrame({t: [50.0 if c else 68.0 for c in cold[got]] for t in tags}, index=at[got])

    src.read = read  # type: ignore[method-assign]
    return run, log


def test_trouble_that_a_read_of_the_past_cuts_in_two_is_not_sent_either(tmp_path):
    run, log = _cold_spell(tmp_path, "2026-12-15 20:00", "2026-12-16 04:00")  # the pieces of the first read end at 00:20
    assert run(0.34) == []
    assert [(e.sent, e.open, e.held) for e in log.all() if e.monitor == "limits:temperature"] == [(False, False, False)]
    assert run(0.4) == []


def test_old_trouble_that_a_read_of_the_past_cuts_twice_is_not_sent(tmp_path):
    run, log = _cold_spell(tmp_path, "2026-12-13 20:00", "2026-12-18 04:00")
    assert run(0.34) == [] and [e.sent for e in log.all()] == [False]


def test_old_trouble_that_is_still_on_is_sent_once(tmp_path):
    run, log = _cold_spell(tmp_path, "2026-12-15 20:00", "2027-01-01")
    assert run(0.34) == [("open", "limits:temperature")] and run(0.4) == []
    [e] = [e for e in log.all() if e.monitor == "limits:temperature"]
    assert e.sent and e.open and e.start.startswith("2026-12-15 20:00")


def test_old_trouble_that_ended_since_it_was_watched_is_sent(tmp_path):
    run, _ = _cold_spell(tmp_path, "2026-12-15 20:00", "2026-12-20 00:10")
    assert run(0.34) == [("open", "limits:temperature"), ("close", "limits:temperature")]


def test_trouble_that_a_sensor_ended_its_readings_with_is_sent(tmp_path):
    run, log = _cold_spell(tmp_path, "2026-12-15 20:00", "2027-01-01", upto="2026-12-16 00:20")  # and nothing since
    assert ("open", "limits:temperature") in run(0.34)
    assert run(0.4) == [] and [(e.sent, e.open) for e in log.all() if e.monitor == "limits:temperature"] == [(True, True)]


def test_one_sensor_of_a_device_that_has_several(tmp_path):
    fake = _house()
    fake.things["dew"] = _sensor("bedroom_dew_point")  # a temperature too, on the same device
    fake.rels.append(("part_of", "dew", "d1"))
    spec = {"entity": "ha_entity=lake/sensor.bedroom", "id": "bedroom", "limits": {"temperature": {"low": 60}}}
    la = _assets(tmp_path, fake, spec)
    assert la.sync()[0]["status"] == "active"
    a = la.registry.get("bedroom")
    assert (a.entity, a.tags) == ("t1", {"temperature": "lake/sensor.bedroom"})


def test_a_limit_may_only_watch_for_silence(tmp_path):
    la = _assets(tmp_path, _house(), ROOM | {"limits": {"temperature": {"silent_after": "6h"}}})
    assert la.sync()[0]["status"] == "active"
    r = run_asset(la.registry.get("lake-bedroom"), pd.DataFrame({"lake/sensor.bedroom": [68.0, -40.0]}, index=pd.date_range(
        "2026-12-20", periods=2, freq="1h")), la.store)
    assert (r["events"], r["errors"]) == (0, 0)


def test_holds_must_be_true_or_false():
    with pytest.raises(ValueError, match="holds"):
        LatticeAssetConfig(url="http://x", assets=[{"entity": "a=1", "limits": {"t": {"holds": "10min"}}}])


# -- a state store that fails (#76) --------------------------------------------------------------------------------
class FailingWrites:
    """Counts the state store's writes, and refuses the ``at``-th, or everything from it on."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from sigint.state import SQLiteStore

        self.n, self.at, self.only = 0, 0, True
        for name in ("put", "delete", "acquire", "release"):
            monkeypatch.setattr(SQLiteStore, name, self._refusing(getattr(SQLiteStore, name)))

    def _refusing(self, write: Any) -> Any:
        def tried(*a: Any, **kw: Any) -> Any:
            self.n += 1
            if self.at and (self.n == self.at if self.only else self.n >= self.at):
                raise OSError("database is locked")
            return write(*a, **kw)

        return tried

    def set(self, at: int = 0, only: bool = True) -> None:
        self.n, self.at, self.only = 0, at, only


def _two_excursions(tmp_path, **limit: Any) -> tuple[Any, Any]:
    """A tag read every 5 minutes that is past its limit twice between two runs, the second time still so. All of it is
    within the hour that the next run reads again."""
    door = Door()
    for k in range(6 * 12):
        t = pd.Timestamp("2026-12-20", tz="UTC") + pd.Timedelta(minutes=5 * k)
        door.says(t.strftime("%H:%M"), float(35 <= 5 * k < 50 or 5 * k >= 65))
    run, log, la = _front_door(tmp_path, door, **limit)
    a = la.registry.get("front-door")
    a.watched_since = 1.0  # before the readings, so none of it was over by then
    la.registry.put(a)
    run("00:30")
    return run, log


@pytest.mark.parametrize("only", [True, False], ids=["one write", "every write from then on"])
@pytest.mark.parametrize("holds", [False, True], ids=["limit", "limit that holds"])
def test_no_alert_is_lost_wherever_the_store_fails(tmp_path, monkeypatch, only, holds):
    writes = FailingWrites(monkeypatch)
    (tmp_path / "clean").mkdir()
    run, log = _two_excursions(tmp_path / "clean", holds=holds)
    writes.set()
    assert run("01:25") == ["open", "close", "open"]
    n = writes.n
    assert run("01:30", "02:00") == [] and n >= 4
    events = [(e.start, e.end, e.open) for e in log.query()]
    for at in range(1, n + 1):
        d = tmp_path / str(at)
        d.mkdir()
        run, log = _two_excursions(d, holds=holds)
        writes.set(at, only)
        try:
            got = run("01:25")
        finally:
            writes.set()
        got += run("01:30", "02:00")
        if holds:  # one of these may be told twice (#72), but never not at all
            assert got.count("open") >= 2 and "close" in got and got[-1] == "open", at
        else:
            assert got == ["open", "close", "open"], at
        assert [(e.start, e.end, e.open) for e in log.query()] == events, at


def test_what_could_not_be_saved_is_sent_though_the_sensor_has_gone_quiet(tmp_path, monkeypatch):
    run, log = _two_excursions(tmp_path, holds=False)
    commit = EventLog.commit
    monkeypatch.setattr(EventLog, "commit", lambda *a: 1 / 0)
    assert run("01:25") == [] and log.query() == []
    monkeypatch.setattr(EventLog, "commit", commit)
    monkeypatch.setattr(Door, "read", lambda self, tags, start, end: pd.DataFrame())
    assert run("01:30") == ["open", "close", "open"]
    assert run("01:35") == []


def test_a_site_can_go_quiet_while_an_alert_is_being_sent():
    """A silent sensor's event is sent as it is recorded. Relay's listener, which the sink waits for, needs the log too."""
    ok: list[bool] = []

    class Sink:
        def send(self, al: Alert) -> None:
            th = threading.Thread(target=lambda: log.set_stale("2026-12-20T05:00:00Z", lambda r: True), daemon=True)
            th.start()
            th.join(5)
            ok.append(not th.is_alive())

    log = EventLog(make_store(None), sinks=[Sink()])
    _open_event(log, "a", "lake/x")
    assert ok and all(ok) and log.query()[0].state == "stale"


def test_a_label_given_while_what_was_owed_is_sent_reaches_the_monitor(tmp_path, monkeypatch):
    run, log = _two_excursions(tmp_path, holds=False)
    commit, emit = EventLog.commit, log._emit
    monkeypatch.setattr(EventLog, "commit", lambda *a: 1 / 0)
    run("01:25")
    monkeypatch.setattr(EventLog, "commit", commit)
    store, seen = make_store(f"sqlite:///{tmp_path}/s.db"), []

    def label(sent: list[Any]) -> None:
        if sent and not seen:
            seen.append(sent[0][1])
            log.set_label(sent[0][1].id, "false", monitor_store=store)
        emit(sent)

    monkeypatch.setattr(log, "_emit", label)
    run("01:30", "02:00")
    from sigint.state import Monitor

    assert [x["label"] for x in Monitor(seen[0].monitor_id, store=store).state["labels"]] == ["false"]


def test_a_label_can_be_given_while_its_alert_is_being_sent(tmp_path, monkeypatch):
    from sigint.state import Monitor

    run, log = _two_excursions(tmp_path, holds=False)
    monkeypatch.setattr(Monitor, "_hold", partialmethod(Monitor._hold, wait=0.1))
    done: list[str] = []

    def label(sent: list[Any]) -> None:  # as Dispatch's triage does, from another thread, while the sink waits for it
        rec = sent[0][1]
        store = make_store(f"sqlite:///{tmp_path}/s.db")
        th = threading.Thread(target=lambda: done.append(log.set_label(rec.id, "false", monitor_store=store).label))
        th.start()
        th.join(10)

    monkeypatch.setattr(log, "_emit", label)
    run("01:25")
    assert done == ["false"]


def test_a_new_events_label_survives_saving_it_again():
    log = EventLog(make_store(None))
    t = pd.Timestamp("2026-12-20", tz="UTC")
    ev = pd.DataFrame({"start": [t], "end": [t + pd.Timedelta("1h")], "peak_score": [2.0]})
    plan = log.record("a", "limits:x", ev, 0.5, through=ev["end"][0], plan=True)
    (_, rec), = log.commit(plan)
    log.set_label(rec.id, "false", "a test")
    log.commit(plan)  # that it was done couldn't be saved
    assert (log.get(rec.id).label, log.get(rec.id).label_note) == ("false", "a test")


def test_a_date_or_numpy_number_in_an_alert_does_not_hold_up_the_queue(tmp_path):
    pytest.importorskip("relay")
    import datetime

    link, book = FakeLink(), AlarmBook([AlarmRecord(id="x", match={"asset": "*"}, response="Look")])
    sink = RelaySink(link, Outbox(make_store(None)), book)  # type: ignore[arg-type]
    reading = {"value": np.int64(3), "at": datetime.date(2026, 12, 20)}
    sink.send(_alert("open", peak_score=np.float64(2.0), details={**_alert().details, "reading": reading}))
    sink.send(_alert("close", end="2026-12-20 02:00:00"))
    assert [m["kind"] for m in link.sent] == ["sigint.alert.opened", "sigint.alert.closed"]
    assert link.sent[0]["data"]["reading"] == {"value": 3, "at": "2026-12-20"}
    sink.close()


def test_a_label_given_while_an_event_waits_to_be_saved_is_kept():
    log = EventLog(make_store(None))
    _open_event(log, "a", "lake/x")
    rec = log.query()[0]
    ev = pd.DataFrame({"start": [pd.Timestamp(rec.start)], "end": [pd.Timestamp(rec.end) + pd.Timedelta("1h")],
                       "peak_score": [2.0]})
    plan = log.record("a", "limits:x", ev, 0.5, through=ev["end"][0], plan=True)
    assert log.get(rec.id).end == rec.end  # planned, not written
    log.set_label(rec.id, "false", "a test")
    log.set_stale("2026-12-20T05:00:00Z", lambda r: True)
    for _ in range(2):  # doing it again changes nothing
        assert [tr for tr, _ in log.commit(plan)] == ["escalate"]
        got = log.get(rec.id)
        assert (got.label, got.label_note, got.stale_since) == ("false", "a test", "2026-12-20T05:00:00Z")
        assert got.end == str(ev["end"][0]) and got.points == log.get(rec.id).points


@pytest.mark.parametrize("at", range(1, 5))
def test_sink_keeps_what_the_state_store_could_not_take(book, tmp_path, monkeypatch, at):
    pytest.importorskip("relay")
    writes, link = FailingWrites(monkeypatch), FakeLink()
    sink = RelaySink(link, Outbox(make_store(f"sqlite:///{tmp_path}/s.db", namespace="relay_outbox")), book,  # type: ignore[arg-type]
                     retry_every=0.05)
    writes.set(at, only=False)
    with pytest.raises(OSError):
        sink.send(_alert("open"))
    with pytest.raises(OSError):
        sink.send(_alert("close", end="2026-12-20 02:00:00"))
    writes.set()
    for _ in range(200):
        if len({m["id"] for m in link.sent}) == 2 and not sink.outbox.pending():
            break
        time.sleep(0.05)
    sent = list({m["id"]: m for m in link.sent}.values())  # Relay stores an id once
    assert [m["kind"] for m in sent] == ["sigint.alert.opened", "sigint.alert.closed"]  # by itself, in order
    assert sent[0]["correlation"] is None and sent[1]["correlation"] == sent[0]["id"]
    sink.close()


def test_the_sink_test_says_what_relay_did(book, tmp_path):
    pytest.importorskip("relay")
    from sigint.alerts import check_sinks

    link = FakeLink()
    sink = RelaySink(link, Outbox(make_store(f"sqlite:///{tmp_path}/s.db", namespace="relay_outbox")), book,  # type: ignore[arg-type]
                     retry_every=3600)
    [took] = check_sinks([("relay+nats://nats:4222", sink)])
    assert (took["delivered"], took["error"]) == (True, "") and len(link.sent) == 1
    link.down = True
    [lost] = check_sinks([("relay+nats://nats:4222", sink)])
    assert not lost["delivered"] and "queued" in lost["error"]
    taken = [True, False, False]  # Relay takes the older one, and is gone before the next

    async def flaky(msg):
        if not taken.pop(0):
            raise ConnectionError("down")
        link.sent.append(msg)

    link.publish = flaky  # type: ignore[method-assign]
    [behind] = check_sinks([("relay+nats://nats:4222", sink)])
    sink.stopped.set()
    assert len(link.sent) == 2 and not behind["delivered"] and "queued" in behind["error"]
