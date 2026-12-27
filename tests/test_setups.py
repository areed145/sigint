"""A site's assets and alarm records over the API (areed145/relay#115)."""

from __future__ import annotations

import io
import json
import threading
import time
from typing import Any

import pandas as pd
import pytest
from test_ops_os import FakeLattice, _house

from sigint.alarm_records import AlarmBook
from sigint.alerts import Alert
from sigint.assets import Asset, AssetRegistry
from sigint.headless import build
from sigint.lattice_assets import LatticeAssetConfig, LatticeAssets, http_fetch
from sigint.relay_link import alert_payload
from sigint.runner import FrameSource, Runner
from sigint.setups import Setups, alarm_book
from sigint.state import make_store

ROOM = {"place": "ha_area=lake/bedroom", "id": "bedroom", "limits": {"temperature": {"low": 60}}}
GUEST = {"place": "ha_area=lake/guest_bedroom", "id": "guest", "limits": {"temperature": {"low": 60}}}
COLD = {"id": "room-cold", "match": {"monitor": "limits:temperature"}, "consequence_level": "major", "respond_within": "2h",
        "response": "Check the heating"}  # fmt: skip


def _down(url: str) -> Any:
    raise ConnectionError("down")


class _Reading:
    """A historian that lets something happen while it is being read."""

    name = "fake"
    during: Any = None
    wait_for: Any = None

    def read(self, tags: list[str], start: Any, end: Any) -> pd.DataFrame:
        self.during()
        idx = pd.date_range("2026-12-20", periods=60, freq="1min", tz="UTC")
        return pd.DataFrame(dict.fromkeys(tags, 70.0), index=idx)


@pytest.fixture
def state(tmp_path, monkeypatch) -> str:
    monkeypatch.setenv("LATTICE_URL", "http://lattice")
    monkeypatch.delenv("SIGINT_ALARMS", raising=False)
    return f"sqlite:///{tmp_path}/s.db"


def _setups(state: str, fake: Any = None) -> Setups:
    return Setups(state, AssetRegistry.from_url(state), make_store(state), fetch=fake or _house())


def test_a_setup_registers_its_assets_and_the_same_one_changes_nothing(state):
    s = _setups(state)
    got = s.put("lake", {"assets": [ROOM], "records": [COLD]})
    assert got["changed"] and got["records"] == ["room-cold"] and got["warnings"] == []
    assert [(r["asset"], r["result"], r["status"]) for r in got["assets"]] == [("bedroom", "added", "active")]
    again = _setups(state).put("lake", {"assets": [ROOM], "records": [COLD]})  # after a restart too
    assert not again["changed"] and [r["result"] for r in again["assets"]] == ["unchanged"]


def test_a_new_setup_replaces_the_old_one_whole(state):
    s = _setups(state)
    s.put("lake", {"assets": [ROOM, GUEST]})
    s.put("lake", {"assets": [GUEST]})
    assert {a.id: a.status for a in s.registry.all()} == {"bedroom": "paused", "guest": "active"}
    s.remove("lake")
    assert {a.status for a in s.registry.all()} == {"paused"} and s.all() == []
    with pytest.raises(KeyError):
        s.remove("lake")


def test_a_dry_run_only_checks(state):
    s = _setups(state)
    assert s.put("lake", {"assets": [ROOM], "records": [COLD]}, dry_run=True)["changed"]
    assert s.all() == [] and s.registry.all() == []


def test_what_lattice_lacks_is_a_warning(state):
    got = _setups(state).put("lake", {"assets": [{"entity": "ha_device=lake/nowhere"}]})
    assert got["warnings"] == ["ha_device=lake/nowhere: Lattice has no single entity for it"]


def test_the_files_assets_and_each_setups_are_apart(state):
    s = _setups(state)
    file = LatticeAssets(LatticeAssetConfig(url="http://lattice", assets=[ROOM]), s.registry, s.monitors, fetch=_house())
    file.sync()
    s.put("lake", {"namespace": "home", "assets": [GUEST]})
    file.sync()
    s.sync()
    assert {a.id: a.status for a in s.registry.all()} == {"bedroom": "active", "guest": "active"}  # neither paused the other's
    s.lattice = file.cfg
    for dry in (True, False):  # a check says so too
        with pytest.raises(LookupError, match="already in lake's setup"):
            s.put("cabin", {"assets": [GUEST]}, dry_run=dry)
        with pytest.raises(LookupError, match="Sigint's own"):
            s.put("cabin", {"assets": [ROOM]}, dry_run=dry)
    s.lattice = None  # the file is gone after a restart: what it named is free to move to a setup
    assert s.put("cabin", {"assets": [ROOM]})["assets"][0]["result"] == "updated"


def test_an_alert_says_which_site_it_is_about(state):
    """One Sigint watches several sites, and Relay's subject names only where it runs (areed145/relay#453)."""
    s = _setups(state)
    s.put("lake", {"assets": [ROOM | {"id": "far", "site": "shed"}]})
    s.put("cabin", {"assets": [GUEST]})
    s.registry.put(Asset(id="by-hand", name="By hand", tags=["cabin/t1"]))

    def about(asset: str, transition: str = "open", tags: tuple[str, ...] = ()) -> Any:
        a = Alert(id="ev-1", asset=asset, detection="anomaly", transition=transition, severity="high", start="2026-12-20",
                  end=None, peak_score=1.0, threshold=0.5, message="", details={"asset": asset, "tags": list(tags)})
        return alert_payload(a, alarm_book(state))[1].get("site")

    assert about("guest") == about("guest", "escalate") == about("guest", "close") == "cabin"  # its setup's
    assert about("far") == "shed"  # what its entry says goes first
    assert about("by-hand", tags=("cabin/t1", "cabin/t2")) == "cabin"
    assert about("by-hand", tags=("unit7/t1",)) is None  # a slash in a tag of another historian names no site
    assert about("by-hand", tags=("cabin/t1", "lake/t1")) is None and about("gone") is None


def test_a_setups_records_judge_only_its_own_assets(state):
    s = _setups(state)
    book = alarm_book(state)
    s.books = lambda: [book]
    s.put("lake", {"assets": [ROOM], "records": [COLD]})
    s.put("cabin", {"assets": [GUEST], "records": [COLD | {"id": "guest-cold", "respond_within": "10min"}]})
    for b in (book, alarm_book(state)):  # the one in use, and one opened after
        assert b.classify(asset="bedroom", monitor="limits:temperature")["record"] == "room-cold"
        assert b.classify(asset="guest", monitor="limits:temperature")["record"] == "guest-cold"
        assert b.classify(asset="other", monitor="limits:temperature")["class"] == "log"
    s.remove("lake")
    assert book.classify(asset="bedroom", monitor="limits:temperature")["class"] == "log"


def test_the_files_records_come_first(state, tmp_path):
    f = tmp_path / "alarms.yaml"
    f.write_text("records: [{id: any-cold, match: {monitor: 'limits:temperature'}}]")
    s = _setups(state)
    file = AlarmBook.load(str(f))
    s.books = lambda: [file]
    s.put("lake", {"assets": [ROOM], "records": [COLD]})
    assert file.classify(asset="bedroom", monitor="limits:temperature")["record"] == "any-cold"
    with pytest.raises(LookupError, match="alarm records file"):
        s.put("lake", {"records": [COLD | {"id": "any-cold"}]})
    with pytest.raises(LookupError, match="lake's setup"):
        s.put("cabin", {"records": [COLD]})
    file.records[0].loss = {"value": 1, "unit": "kW"}  # and it counts what is lost in the file's unit
    s.put("cabin", {"records": [COLD | {"id": "cold-cabin", "loss": {"value": 2, "unit": "kW"}}]})
    with pytest.raises(ValueError, match="one unit"):
        s.put("cabin", {"records": [COLD | {"id": "cold-cabin", "loss": {"value": 2, "unit": "bbl/d"}}]})


@pytest.mark.parametrize(
    "setup",
    [
        {"assets": [{"id": "x"}]},
        {"assets": [ROOM | {"limits": {"temperature": 60}}]},
        {"assets": [ROOM | {"limits": {"temperature": {"silent_after": "soon"}}}]},
        {"refresh": "often"},
        {"records": [{"match": {"monitor": "x"}}]},
        {"records": [{"id": "r"}]},
        {"records": [COLD | {"respond_withn": "2h"}]},
        {"records": [COLD | {"consequence_level": "bad"}]},
        {"records": [COLD | {"respond_within": "soon"}]},
        {"records": [COLD, COLD]},
        {"records": [COLD | {"id": {"a": 1}}]},
        {"records": [COLD | {"match": "limits:temperature"}]},
        {"records": [COLD | {"match": {"asset": ["freezer"]}}]},  # only a monitor may be a list: ways to see one alarm
        {"records": [COLD | {"match": {"monitor": []}}]},
        {"records": [COLD | {"match": {"monitor": ["limits:temperature", 5]}}]},
        {"records": [COLD | {"summary": "{asset"}]},
        {"records": [COLD | {"summary": "{asset.x}"}]},
        {"records": [COLD | {"summary": 5}]},
        {"records": [COLD | {"respond_within": "nan"}]},
        {"records": [COLD | {"respond_within": 7200}]},
        {"records": [COLD | {"match": {"monitr": "limits:temperature"}}]},
        {"refresh": "3600"},
        {"assets": [ROOM | {"limits": {"temperature": {"low": 60, "on_delay": 10}}}]},
        {"assets": [ROOM | {"limits": {"temperature": {"low": 60, "silent_after": 600}}}]},
        {"assets": [ROOM, GUEST | {"id": "bedroom"}]},
        {"assets": [ROOM | {"limits": {"temperature": {"low": "60"}}}]},
        {"assets": [ROOM | {"limits": {"temperature": {"lo": 60}}}]},
        {"assets": [ROOM | {"limits": {"temperature": {"low": 60, "on_delay": "soon"}}}]},
    ],
)
def test_a_setup_that_cant_work_is_refused_whole(state, setup):
    s = _setups(state)
    with pytest.raises(ValueError):
        s.put("lake", setup)
    assert s.all() == []


def test_a_site_id_and_a_lattice_are_needed(state, monkeypatch):
    with pytest.raises(ValueError):
        _setups(state).put("The Lake", {})
    with pytest.raises(ValueError):
        _setups(state).put("lake\n", {})
    monkeypatch.delenv("LATTICE_URL")
    with pytest.raises(LookupError, match="LATTICE_URL"):
        _setups(state).put("lake", {"assets": [ROOM]})


def test_lattice_down_at_one_site_does_not_stop_the_others(state):
    s = _setups(state)
    s.put("lake", {"assets": [ROOM]})

    s.fetch = _down
    s._readers.clear()
    assert s.sync()["lake"][0]["result"] == "error"
    assert s.registry.get("bedroom").status == "active"


def test_nothing_is_paused_while_lattice_cant_be_read(state):
    s = _setups(state)
    everything = {"select": {"kind": "area"}, "limits": {"temperature": {"low": 60}}}
    s.put("lake", {"assets": [everything]})
    assert len(s.registry.all()) == 2
    s.fetch = _down
    upstairs = everything | {"select": {"kind": "area", "located_in": "ha_area=lake/bedroom"}}
    s.put("lake", {"assets": [upstairs]})  # nobody can say which of the two it still finds
    assert {a.status for a in s.registry.all()} <= {"active", "review"}
    s.fetch = _house()
    s._readers.clear()
    s.sync()
    assert {a.status for a in s.registry.all()} == {"paused"}


def test_a_restart_while_cut_off_from_lattice_goes_on_watching(state, monkeypatch, tmp_path):
    """relay#355: what was read is kept, and one wait for Lattice is enough for all of it."""
    before = _setups(state)
    before.put("lake", {"assets": [ROOM], "records": [COLD]})
    before.put("cabin", {"assets": [GUEST]})
    entity = before.registry.get("bedroom").entity
    waited = _cut_off(monkeypatch)
    h = build(state)  # as a new process would, with nothing but the store
    h.sync_assets()
    assert sum(waited) == 18  # one question, and one more to see whether it is only that one
    assert {a.id: a.status for a in h.ops.setups.registry.all()} == {"bedroom": "active", "guest": "active"}

    idx = pd.date_range("2026-12-20", periods=60, freq="1min", tz="UTC")
    tags = [t for a in h.ops.setups.registry.all() for t in a.tags.values()]
    source = FrameSource(pd.DataFrame(dict.fromkeys(tags, 40.0), index=idx))
    runner = Runner.from_url(state, source, sinks=[])
    runner.run_once(now=idx[-1])
    [cold] = [e for e in runner.events.all() if e.asset == "bedroom"]
    assert cold.open and cold.entity == entity


def test_only_a_lattice_that_answers_nothing_is_taken_to_be_away(monkeypatch):
    waited = _cut_off(monkeypatch, only="/slow")
    get = http_fetch()
    for _ in range(2):  # one entity that takes too long doesn't keep the others from being read
        with pytest.raises(TimeoutError):
            get("http://lattice/slow")
        assert get("http://lattice/y") == {}
    assert waited == [15, 15]

    waited = _cut_off(monkeypatch)
    with pytest.raises(TimeoutError):
        get("http://lattice/x")
    with pytest.raises(ConnectionError, match="a moment ago: timed out"):
        get("http://lattice/y")
    _cut_off(monkeypatch, only="/slow", away_s=21)
    assert get("http://lattice/y") == {}


def _cut_off(monkeypatch: pytest.MonkeyPatch, only: str = "", away_s: float = 0) -> list[float]:
    """Lattice at an address that nothing answers, or only not ``only``, by a clock of its own. Returns each wait."""
    waited: list[float] = []
    if not away_s:
        monkeypatch.setattr("sigint.lattice_assets._away", {})
    monkeypatch.setattr(time, "monotonic", lambda: 100.0 + 18 * bool(away_s) + away_s + sum(waited))

    def urlopen(req: Any, timeout: float) -> Any:
        if only not in req.full_url:
            return io.BytesIO(b"{}")
        waited.append(timeout)
        raise TimeoutError("timed out")

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    return waited


def test_a_failed_read_is_tried_again_soon_and_then_less_and_less(state, monkeypatch):
    s = _setups(state, _down)
    s.put("lake", {"assets": [ROOM], "refresh": "10min"})
    reader, clock = s._readers["lake"][1], [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    waits = []
    for _ in range(6):
        minutes = 0
        while not reader.due():
            clock[0] += 60
            minutes += 1
        waits.append(minutes)
        reader.sync()
    assert waits == [1, 2, 4, 8, 10, 10]  # never longer than its refresh
    s.fetch = reader.fetch = _house()
    reader.sync()
    assert reader.tries == 0 and not reader.due()


def test_an_asset_another_site_has_isnt_a_failed_read(state, monkeypatch):
    s = _setups(state)
    every = {"select": {"kind": "area"}, "id": "{name}", "limits": {"temperature": {"low": 60}}}
    s.put("lake", {"assets": [every]})
    s.put("cabin", {"assets": [every]})
    reader, now = s._readers["cabin"][1], time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    for _ in range(5):
        reader.sync()
    monkeypatch.setattr(time, "time", lambda: now + 300)
    assert reader.tries == 0 and not reader.due()  # it isn't asked for every minute
    reader.fetch = _down
    reader.sync()
    monkeypatch.setattr(time, "time", lambda: now + 361)
    assert reader.tries == 1 and reader.due()


def test_an_asset_that_moved_to_another_sites_select_goes_with_it(state):
    house = _house()
    house.rels += [("fed_by", "room", "d1")]
    house.things["d1"][3]["x"] = "a"
    house.things["d2"][3]["x"] = "b"
    s = _setups(state, house)
    for site, x in (("lake", "a"), ("cabin", "b")):
        s.put(site, {"assets": [{"select": {"kind": "area", "fed_by": f"x={x}"}, "limits": {"temperature": {"low": 60}}}]})
    [a] = s.registry.all()
    assert a.source["setup"] == "lake"
    house.rels[-1] = ("fed_by", "room", "d2")
    s.sync()
    s.sync()
    [a] = s.registry.all()
    assert a.source["setup"] == "cabin" and a.status != "paused"


def test_a_second_claim_is_refused_before_lattice_has_been_read(state):
    s = _setups(state, _down)
    s.put("lake", {"assets": [ROOM]})
    with pytest.raises(LookupError, match="already in lake's setup"):
        s.put("cabin", {"assets": [ROOM]}, dry_run=True)


def test_a_persons_own_asset_is_never_taken_paused_or_not(state):
    s = _setups(state)
    s.registry.put(Asset(id="bedroom", tags={"t": "x"}, status="paused"))
    with pytest.raises(LookupError, match="Sigint's own"):
        s.put("lake", {"assets": [ROOM]})
    assert s.registry.get("bedroom").tags == {"t": "x"}


def test_a_change_waits_for_the_run_that_has_the_asset(state):
    """The runner writes the asset it began with back when it ends, so a change made meanwhile would be undone."""
    s = _setups(state)
    s.put("lake", {"assets": [ROOM]})
    colder = ROOM | {"limits": {"temperature": {"low": 65}}}
    source, sent = _Reading(), []

    def change() -> None:
        t = threading.Thread(target=lambda: sent.append(s.put("lake", {"assets": [colder]})))
        t.start()
        source.wait_for = t
        time.sleep(0.5)  # long enough to have changed it, if nothing held it back

    source.during = change
    Runner(s.registry, s.monitors, source).run_once(now="2026-12-20 02:00", ids=["bedroom"])
    source.wait_for.join(10)
    assert sent[0]["assets"][0]["result"] == "updated"
    assert s.registry.get("bedroom").setpoints == {"temperature": {"low": 65}}


def test_a_change_that_waited_too_long_is_made_at_the_next_sync(state):
    s = _setups(state)
    s.put("lake", {"assets": [ROOM]})
    kept = LatticeAssets.__init__

    def soon(self: LatticeAssets, *a: Any, **k: Any) -> None:
        kept(self, *a, **k)
        self.wait = 0.0

    with pytest.MonkeyPatch.context() as m, s.monitors.lease("asset/bedroom", owner="a run"):
        m.setattr(LatticeAssets, "__init__", soon)
        got = s.put("lake", {"assets": [ROOM | {"limits": {"temperature": {"low": 65}}}]})
    assert (
        got["assets"][0]["result"] == "waiting"
        and "being run now" in got["warnings"][0]
        and s.registry.get("bedroom").status == "active"
    )
    assert s.sync(due_only=True)["lake"][0]["result"] == "updated"


def test_a_missing_records_file_doesnt_stop_the_service(state, tmp_path, monkeypatch):
    from sigint.headless import build

    pd.DataFrame({"x": [1.0]}, index=pd.date_range("2026-01-01", periods=1, name="timestamp")).to_csv(tmp_path / "d.csv")
    monkeypatch.setenv("SIGINT_ALARMS", str(tmp_path / "gone.yaml"))
    h = build(state, source=f"file:{tmp_path}/d.csv")
    with pytest.raises(LookupError, match="can't read its alarm records file"):
        h.ops.setups.put("lake", {"records": [COLD]})


def test_the_routes(state, monkeypatch):
    from fastapi.testclient import TestClient

    from sigint.headless import build

    monkeypatch.setenv("SIGINT_API_KEY", "k3y")
    h = build(state)
    h.ops.setups.fetch = FakeLattice()
    c = TestClient(h.app)
    body = {"assets": [{"entity": "ha_device=lake/d0f1", "id": "freezer", "limits": {"temperature": {"high": -10}}}],
            "records": [COLD]}  # fmt: skip
    assert c.put("/ops/setups/lake", json=body).status_code == 401
    c.headers["X-API-Key"] = "k3y"
    assert c.put("/ops/setups/lake?dry_run=true", json=body).json()["changed"]
    assert c.get("/ops/setups").json() == []
    assert c.put("/ops/setups/lake", json=body).json()["assets"][0]["status"] == "active"
    assert c.get("/ops/setups/lake").json()["setup"]["records"] == [COLD]
    assert c.get("/ops/setups/lake").json()["assets"][0]["asset"] == "freezer"
    assert c.get("/health/scheduler").json()["setups"] == {"sites": 1, "errors": 0}  # no names without a key
    assert c.get("/ops/assets/freezer").json()["entity"] == "lt-dev"
    assert c.put("/ops/setups/lake", json=body | {"url": "http://elsewhere"}).status_code == 422
    assert c.put("/ops/setups/lake", json={"records": [{"id": "r"}]}).status_code == 422
    assert c.delete("/ops/setups/lake").status_code == 200
    assert c.get("/ops/setups/lake").status_code == 404


def test_an_asset_that_a_person_paused_stays_with_its_site(state):
    s = _setups(state)
    every = {"select": {"kind": "area"}, "id": "{name}", "limits": {"temperature": {"low": 60}}}
    s.put("lake", {"assets": [every]})
    s.registry.set_status("bedroom", "paused")
    got = s.put("cabin", {"assets": [every]})  # both sites' selects find it
    assert {r["result"] for r in got["assets"]} == {"error"}
    a = s.registry.get("bedroom")
    assert a.source["setup"] == "lake" and a.status == "paused"


def test_the_assets_file_takes_over_from_a_setup_that_is_gone_but_not_from_one_that_names_it(state, tmp_path):
    p = tmp_path / "assets.yaml"
    p.write_text(json.dumps({"lattice": {"url": "http://lattice"}, "assets": [ROOM]}))
    file = LatticeAssets.from_file(str(p), state)
    file.fetch = _house()
    s = _setups(state)
    s.put("lake", {"assets": [ROOM]})
    s.registry.set_status("bedroom", "paused")
    assert "already in lake's setup" in file.sync()[0]["note"]
    s.remove("lake")
    s.registry.set_status("bedroom", "paused")  # paused again by a person: nobody marks it as dropped any more
    assert file.sync()[0]["result"] == "updated"
    a = s.registry.get("bedroom")
    assert "setup" not in a.source and a.status == "paused"
