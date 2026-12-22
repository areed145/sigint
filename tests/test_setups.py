"""A site's assets and alarm records over the API (areed145/relay#115)."""

from __future__ import annotations

from typing import Any

import pytest
from test_ops_os import FakeLattice, _house

from sigint.alarm_records import AlarmBook
from sigint.assets import AssetRegistry
from sigint.lattice_assets import LatticeAssetConfig, LatticeAssets
from sigint.setups import Setups, alarm_book
from sigint.state import make_store

ROOM = {"place": "ha_area=lake/bedroom", "id": "bedroom", "limits": {"temperature": {"low": 60}}}
GUEST = {"place": "ha_area=lake/guest_bedroom", "id": "guest", "limits": {"temperature": {"low": 60}}}
COLD = {"id": "room-cold", "match": {"monitor": "limits:temperature"}, "severity": "major", "respond_within": "2h",
        "response": "Check the heating"}  # fmt: skip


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
    got = s.put("cabin", {"namespace": "home", "assets": [GUEST, ROOM]})
    assert [r["result"] for r in got["assets"]] == ["error", "error"]
    assert "already in lake's setup" in got["warnings"][0] and "Sigint's own" in got["warnings"][1]


def test_a_setups_records_judge_only_its_own_assets(state):
    s = _setups(state)
    book = alarm_book(state)
    s.books = [book]
    s.put("lake", {"assets": [ROOM], "records": [COLD]})
    s.put("cabin", {"assets": [GUEST], "records": [COLD | {"id": "guest-cold", "respond_within": "10min"}]})
    for b in (book, alarm_book(state)):  # the one in use, and one opened after
        assert b.classify(asset="bedroom", monitor="limits:temperature")["record"] == "room-cold"
        assert b.classify(asset="guest", monitor="limits:temperature")["record"] == "guest-cold"
        assert b.classify(asset="other", monitor="limits:temperature")["class"] == "event"
    s.remove("lake")
    assert book.classify(asset="bedroom", monitor="limits:temperature")["class"] == "event"


def test_the_files_records_come_first(state, tmp_path):
    f = tmp_path / "alarms.yaml"
    f.write_text("records: [{id: any-cold, match: {monitor: 'limits:temperature'}}]")
    s = _setups(state)
    s.books = [AlarmBook.load(str(f))]
    s.put("lake", {"assets": [ROOM], "records": [COLD]})
    assert s.books[0].classify(asset="bedroom", monitor="limits:temperature")["record"] == "any-cold"
    with pytest.raises(LookupError, match="alarm records file"):
        s.put("lake", {"records": [COLD | {"id": "any-cold"}]})
    with pytest.raises(LookupError, match="lake's setup"):
        s.put("cabin", {"records": [COLD]})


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
        {"records": [COLD | {"severity": "bad"}]},
        {"records": [COLD | {"respond_within": "soon"}]},
        {"records": [COLD, COLD]},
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
    monkeypatch.delenv("LATTICE_URL")
    with pytest.raises(LookupError, match="LATTICE_URL"):
        _setups(state).put("lake", {"assets": [ROOM]})


def test_lattice_down_at_one_site_does_not_stop_the_others(state):
    s = _setups(state)
    s.put("lake", {"assets": [ROOM]})

    def down(url: str) -> Any:
        raise ConnectionError("down")

    s.fetch = down
    s._readers.clear()
    assert s.sync()["lake"][0]["result"] == "error"
    assert s.registry.get("bedroom").status == "active"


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
    assert c.get("/ops/assets/freezer").json()["entity"] == "lt-dev"
    assert c.put("/ops/setups/lake", json=body | {"url": "http://elsewhere"}).status_code == 422
    assert c.put("/ops/setups/lake", json={"records": [{"id": "r"}]}).status_code == 422
    assert c.delete("/ops/setups/lake").status_code == 200
    assert c.get("/ops/setups/lake").status_code == 404
