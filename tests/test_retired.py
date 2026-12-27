"""What was retired in Lattice is no longer watched, soon after Lattice says so (areed145/relay#381)."""

import io
import threading
import time
import urllib.error
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pandas as pd
import pytest
from test_ops_os import ROOM, FakeLink, GraphLattice, _add_sensor, _assets, _house, _remove, _sensor

from sigint.alarm_records import AlarmBook
from sigint.alerts import Alert
from sigint.headless import Headless, watch_things
from sigint.relay_link import Outbox, RelaySink, alert_payload
from sigint.runner import Runner
from sigint.state import make_store


class Lattice(GraphLattice):
    """One that answers for ids as Lattice does: reading one that is gone is a 404 that says so, and any other isn't there."""

    HAD = {"lt-d1", "lt-t1"}

    def __call__(self, url: str) -> Any:
        u = urlsplit(url)
        ref = parse_qs(u.query).get("ref", [""])[0]
        if u.path.endswith("/lookup") and "=" not in ref:
            return {"entities": [ref] if ref in self.things else []}
        eid = u.path.partition("/entities/")[2].partition("/")[0]
        if eid and eid not in self.things:
            why = f"entity {eid} was retired: its records are gone" if eid in self.HAD else f"no entity {eid}"
            raise urllib.error.HTTPError(url, 404, "Not Found", None, io.BytesIO(why.encode()))  # type: ignore[arg-type]
        return super().__call__(url)


class Hot:
    name = "hot"

    def read(self, tags: list[str], start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
        idx = pd.date_range(start.ceil("min"), end, freq="1min")
        return pd.DataFrame({t: 50.0 for t in tags}, index=idx)


def lattice() -> Lattice:
    h = _house()
    h.things["lt-d1"], h.things["lt-t1"] = h.things.pop("d1"), h.things.pop("t1")
    ids = {"d1": "lt-d1", "t1": "lt-t1"}
    return Lattice(h.things, [(t, ids.get(a, a), ids.get(b, b)) for t, a, b in h.rels])


BY_ID = {"entity": "lt-d1", "id": "by-id", "limits": {"temperature": {"low": 60}}}


def watched(tmp_path: Any, fake: Lattice, *specs: dict[str, Any]) -> tuple[Any, Runner, list[Alert]]:
    got: list[Alert] = []
    la = _assets(tmp_path, fake, *specs)
    la.sync()
    runner = Runner.from_url(f"sqlite:///{tmp_path}/s.db", Hot(), sinks=[SimpleNamespace(send=got.append)], retries=0)
    runner.run_once()
    assert {a.asset for a in got if a.transition == "open"} == {s["id"] for s in specs}
    got.clear()
    return la, runner, got


def test_an_asset_named_by_its_lattice_id_is_let_go_when_that_is_retired(tmp_path):
    fake = lattice()
    la, runner, got = watched(tmp_path, fake, BY_ID, ROOM)
    _remove(fake, "lt-d1", "lt-t1")
    rows = {r.get("asset") or r["entity"]: r for r in la.sync()}
    assert rows["lt-d1"]["result"] == "not found"
    assert (rows["by-id"]["result"], rows["by-id"]["note"]) == ("paused", "retired in Lattice")
    a, room = la.registry.get("by-id"), la.registry.get("lake-bedroom")
    assert a.dropped and a.retired and not room.dropped and not room.retired
    assert not la.due()  # Lattice answered, so there is nothing to try again
    runner.run_once()
    reasons = {x.asset: alert_payload(x, AlarmBook([]))[1]["reason"] for x in got if x.transition == "close"}
    assert reasons == {"by-id": "retired", "lake-bedroom": "retired"}  # the room is there, without its sensor
    assert "was retired" in next(x.message for x in got if x.asset == "by-id")


def test_an_asset_that_left_the_config_was_not_retired(tmp_path):
    fake = lattice()
    la, runner, got = watched(tmp_path, fake, BY_ID)
    la.cfg.assets = []
    assert la.sync()[0]["note"] == "no longer in Lattice or the config"
    runner.run_once()
    assert [alert_payload(x, AlarmBook([]))[1]["reason"] for x in got] == ["monitor_removed"]


@pytest.mark.parametrize("what", ["lookup", "both"])
def test_a_lattice_that_cannot_say_retires_nothing(tmp_path, what):
    fake = lattice()
    la, _, _ = watched(tmp_path, fake, BY_ID)

    def no_namespace(url: str) -> Any:
        if what == "both" or "/lookup" in url or "/entities/lt-d1" in url:
            raise urllib.error.HTTPError(url, 404, "no such namespace", None, None)  # type: ignore[arg-type]
        return fake(url)

    la.fetch = no_namespace
    assert la.sync()[0]["result"] == "error"
    a = la.registry.get("by-id")
    assert a.status == "active" and not a.dropped


def test_a_lattice_that_was_rebuilt_pauses_nothing_it_is_still_asked_for(tmp_path, monkeypatch):
    fake = lattice()
    fake.things["lt-d1"] = ("device", "lake/Bedroom Sensor", {}, {"ha_device": "lake/d1"})
    by_ref = BY_ID | {"entity": "ha_device=lake/d1"}
    la, _, _ = watched(tmp_path, fake, by_ref)
    _remove(fake, "lt-d1", "lt-t1")
    monkeypatch.setattr(Lattice, "HAD", set())
    assert [r["result"] for r in la.sync()] == ["not found", "error"] and la.tries == 1
    assert la.registry.get("by-id").status == "active"
    fake.things |= {"lt-n": ("device", "lake/Other", {}, {"ha_device": "lake/d1"}), "lt-m": _sensor("bedroom")}
    fake.rels.append(("part_of", "lt-m", "lt-n"))
    la.cfg.assets[0]["id"] = "renamed"
    la.sync()
    assert la.registry.get("by-id").status == "active"  # its other sensor isn't there yet
    fake.rels.append(("part_of", "o1", "lt-n"))
    la.sync()  # it is all there again, as another asset: one problem is one alarm
    assert (la.registry.get("by-id").status, la.registry.get("renamed").status) == ("paused", "active")


def test_a_reference_lattice_cannot_be_asked_about_pauses_nothing(tmp_path):
    fake = lattice()
    fake.things["lt-d1"] = ("device", "lake/Bedroom Sensor", {}, {"ha_device": "lake/d1"})
    la, _, _ = watched(tmp_path, fake, BY_ID | {"entity": "ha_device=lake/d1"})

    def restarting(url: str) -> Any:
        if "/lookup" in url:
            return {"entities": []}
        raise urllib.error.HTTPError(url, 503, "starting", None, None)  # type: ignore[arg-type]

    la.fetch = restarting
    assert [r["result"] for r in la.sync()] == ["not found", "error"]
    assert la.registry.get("by-id").status == "active"
    la.fetch = fake
    la.cfg.assets.clear()  # taken out of the config, it isn't asked for any more
    assert la.sync()[0]["result"] == "paused"


def test_a_lattice_that_never_had_it_retires_nothing(tmp_path, monkeypatch):
    """One that was rebuilt, or restored from before, has other ids for the same things: every alarm would end at once."""
    fake = lattice()
    la, runner, got = watched(tmp_path, fake, BY_ID)
    _remove(fake, "lt-d1", "lt-t1")
    monkeypatch.setattr(Lattice, "HAD", set())
    assert la.sync()[0]["result"] == "error"
    a = la.registry.get("by-id")
    assert a.status == "active" and not a.dropped
    runner.run_once()
    assert not [x for x in got if x.transition == "close"]


@pytest.mark.parametrize(("there", "reason"), [(False, "retired"), (True, "monitor_removed")])
def test_a_room_that_lost_its_sensor_says_whether_that_is_gone(tmp_path, there, reason):
    fake = lattice()
    la, runner, got = watched(tmp_path, fake, ROOM)
    if there:
        fake.rels = [r for r in fake.rels if r[:2] != ("located_in", "lt-d1")]  # moved out of the room
    else:
        _remove(fake, "lt-d1", "lt-t1")
    assert la.sync()[0]["status"] == "review"
    assert la.sync()[0]["result"] == "unchanged"  # said again, it is still known
    runner.run_once()
    assert [alert_payload(x, AlarmBook([]))[1]["reason"] for x in got if x.transition == "close"] == [reason]
    a = la.registry.get("lake-bedroom")
    assert a.lost == ([] if there else ["temperature"]) and not a.dropped
    _add_sensor(fake, "3")
    la.sync()
    assert la.registry.get("lake-bedroom").lost == []


def test_a_run_does_not_wait_while_the_assets_are_read(tmp_path):
    la = _assets(tmp_path, lattice(), BY_ID)
    h = Headless(app=None, url="", lattice=la)
    with h._syncing:
        assert h.sync_assets(due_only=True) is None
    assert la.last_sync is None and h.sync_assets(due_only=True)


def test_one_that_is_back_is_watched_again(tmp_path):
    fake = lattice()
    la, runner, got = watched(tmp_path, fake, BY_ID)
    had, rels = dict(fake.things), list(fake.rels)
    _remove(fake, "lt-d1", "lt-t1")
    la.sync()
    fake.things, fake.rels = had, rels
    assert la.sync()[0]["result"] == "resumed"
    a = la.registry.get("by-id")
    assert a.status == "active" and not a.dropped and not a.retired


def _said(kind: str, **data: Any) -> Any:
    return SimpleNamespace(kind=f"lattice.entity.{kind}", data={"id": "lt-d1", **data})


def test_a_retirement_said_on_relay_is_acted_on_at_once(tmp_path):
    fake = lattice()
    la, runner, got = watched(tmp_path, fake, BY_ID)
    link = FakeLink()
    sink = RelaySink(link, Outbox(make_store(None)), AlarmBook([]))  # type: ignore[arg-type]
    heard: dict[str, Any] = {}

    async def consume(pattern: str, durable: str, handler: Any) -> None:
        heard[pattern] = handler

    link.consume = consume  # type: ignore[attr-defined]
    h = Headless(app=None, url="", runner=runner, every="1h", lattice=la, settle=0.05)
    assert watch_things([sink], h.reread) == 1
    on = heard["lattice.*.entity.*"]
    synced = threading.Event()
    h.start(on_run=lambda rep: synced.set())
    try:
        assert synced.wait(20)
        had, rels = dict(fake.things), list(fake.rels)
        _remove(fake, "lt-d1", "lt-t1")
        link.run(on(_said("minted")))  # a new thing waits for the next refresh
        time.sleep(1.3)
        assert not la.registry.get("by-id").dropped
        h.settle = 1.0
        link.run(on(_said("minted")))
        time.sleep(1.5)  # it was heard, and what it is about has the time to settle
        link.run(on(_said("retired")))
        end = time.monotonic() + 20
        while not [x for x in got if x.transition == "close"] and time.monotonic() < end:
            time.sleep(0.05)
        assert [x.details["close_reason"] for x in got if x.transition == "close"] == ["retired"]
        fake.things, fake.rels = had, rels  # what replaced it is new to Lattice, and the asset that misses it is read again
        link.run(on(_said("minted")))
        while la.registry.get("by-id").dropped and time.monotonic() < end:
            time.sleep(0.05)
        assert not la.registry.get("by-id").dropped
        asked: list[bool] = []
        h.reread = asked.append  # type: ignore[method-assign,assignment]
        watch_things([sink], h.reread)
        for x in (_said("minted"), _said("merged"), _said("split"), _said("minted", returned=True), _said("retired")):
            link.run(heard["lattice.*.entity.*"](x))
        assert asked == [False, False, False, True, True]
    finally:
        h.close()


def test_relay_being_down_at_the_start_is_tried_again(tmp_path):
    sink = RelaySink(FakeLink(), Outbox(make_store(None)), AlarmBook([]))  # type: ignore[arg-type]
    tries: list[Any] = []
    caught_up = threading.Event()

    def watch(changed: Any) -> None:
        tries.append(changed)
        if len(tries) < 3:
            raise ConnectionError("down")

    sink.watch_things = watch  # type: ignore[method-assign]
    assert watch_things([sink], lambda sure: caught_up.set(), again=0.01) == 0
    assert caught_up.wait(5) and len(tries) == 3  # and reads once, for what was said meanwhile
