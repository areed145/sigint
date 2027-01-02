"""Many records are read at once, so that an answer beside a run doesn't wait for its turn once for each of them (#233)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from sigint import state
from sigint.assets import Asset, AssetRegistry
from sigint.events import EventLog, EventRecord
from sigint.state import FileStore, MemoryStore, SQLiteStore, StateStore


@pytest.fixture(params=["memory", "files", "sqlite"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> StateStore:
    made = {"memory": MemoryStore, "files": lambda: FileStore(tmp_path), "sqlite": lambda: SQLiteStore(tmp_path / "s.db")}
    return made[request.param]()


def test_everything_or_some_of_it_in_one_read(store: StateStore) -> None:
    for i in range(1200):
        store.put(f"k{i}", str(i).encode())
    assert store.items() == {f"k{i}": str(i).encode() for i in range(1200)}
    some = [f"k{i}" for i in range(1100, 0, -1)]
    assert list(store.items([*some, "gone"]).items()) == [(k, k[1:].encode()) for k in some], "in the order that was asked"
    assert store.items([]) == {}


def test_the_assets_and_the_events_take_one_connection_however_many(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assets = AssetRegistry(SQLiteStore(tmp_path / "s.db", table="assets"))
    log = EventLog(SQLiteStore(tmp_path / "s.db", table="events"))
    for i in range(30):
        assets.put(Asset(f"P-{i:02}", {"level": "L"}))
        log.store.put(f"e{i}", json.dumps(vars(EventRecord(f"e{i}", f"P-{i:02}", "level", "m", "a", "b", 1.0))).encode())
    opened = []
    connect = sqlite3.connect
    monkeypatch.setattr(state.sqlite3, "connect", lambda *a, **kw: opened.append(a) or connect(*a, **kw))
    assert [a.id for a in assets.all()] == [f"P-{i:02}" for i in range(30)] and len(opened) == 1
    opened.clear()
    assert len(log.all()) == 30 and len(opened) == 1
