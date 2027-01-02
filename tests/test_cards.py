"""The cards about a thing (areed145/sigint#225), in the shape of Relay's docs/reference/cards.md."""

from __future__ import annotations

from typing import Any

import pandas as pd
import pytest
from test_story import NOW, START, _alert, _asset, _garage_past, _Past
from test_things import _garage, state  # noqa: F401

from sigint import ops as ops_module
from sigint.cards import _watch, number


@pytest.fixture
def client(state, monkeypatch) -> Any:  # noqa: F811
    from fastapi.testclient import TestClient

    from sigint.headless import build

    monkeypatch.delenv("SIGINT_API_KEY", raising=False)
    h = build(state)
    h.ops.setups.fetch, h.ops.source, h.ops.now = _garage(), _Past(_garage_past()), NOW
    _asset(h.ops.setups)
    c = TestClient(h.app)
    c.ops = h.ops  # type: ignore[attr-defined]
    return c


def _cards(c: Any, entity: str, *inside: str) -> dict[str, dict[str, Any]]:
    got = c.get("/api/cards", params={"entity": entity, "inside": list(inside)})
    assert got.status_code == 200
    return {x["id"]: x for x in got.json()["cards"]}


def test_what_is_open_comes_first_then_the_readings_then_what_was(client):
    client.ops.event_log.put(_alert(reading={"value": 21.4, "limit": 15, "side": "above"}))
    old = _alert(start=START - pd.Timedelta("3D"), end=START - pd.Timedelta("3D") + pd.Timedelta("2h"), open=False, label="false")
    old.id = "old"
    client.ops.event_log.put(old)
    got = _cards(client, "garage", "freezer")
    assert [(c["id"], c["rank"]) for c in got.values()] == [("alerts", "act"), ("readings", "know"), ("past-alerts", "reference")]
    [alert] = got["alerts"]["rows"]
    assert alert["text"] == "Freezer: temperature past its limit" and alert["tone"] == "warning"
    assert "at 21.4, and its limit is 15" in alert["note"] and alert["at"].endswith("+00:00")
    first = got["readings"]["rows"][0]
    assert first["label"] == "Freezer Temperature" and first["text"].endswith("°F") and first["tone"] == "warning"
    assert "alarm above 15 °F" in first["note"] and first["to"] == {"kind": "entity", "id": "freezer"}
    assert any("no alarm watches it" in r["note"] for r in got["readings"]["rows"])
    [was] = got["past-alerts"]["rows"]
    assert was["note"] == "warning, lasted 2 hours, a false alarm"


def test_a_switch_is_told_in_its_own_words(client):
    door = {"limits": [{"kind": "limits", "low": None, "high": 0.5, "held": None}], "watched": [], "unit": None}
    assert _watch(door | {"states": ["shut", "open"]}) == "alarm when open"
    assert _watch(door | {"states": None}) == "alarm above 0.5"


def test_a_thing_it_has_nothing_on_has_no_cards(client):
    client.ops.event_log.put(_alert())
    assert _cards(client, "nowhere") == {}


def test_what_nobody_was_told_of_or_is_no_problem_is_left_out(client):
    client.ops.event_log.put(_alert(sent=False))
    assert "alerts" not in _cards(client, "freezer")
    client.ops.event_log.put(_alert(label="known"))
    assert "alerts" not in _cards(client, "freezer")


def test_the_alerts_are_there_when_the_readings_are_not(client, monkeypatch):
    client.ops.event_log.put(_alert())

    def down(*_: Any, **__: Any) -> Any:
        raise ConnectionError("Lattice can't be read: gone")

    monkeypatch.setattr(client.ops.setups, "things", down)
    got = _cards(client, "freezer")
    assert got["alerts"]["rows"] and got["no-readings"]["rows"][0]["text"].startswith("The readings can't be read now: Lattice")

    import time

    monkeypatch.setattr(ops_module, "CARDS_WAIT", 0.05)
    monkeypatch.setattr(client.ops.setups, "things", lambda *_, **__: time.sleep(0.3))
    assert "take too long" in _cards(client, "freezer")["no-readings"]["rows"][0]["text"]


def test_numbers_as_people_read_them():
    assert [number(v) for v in (1240.4, 61.27, 7.0, 0.04212, -3.456)] == ["1,240", "61.3", "7", "0.0421", "-3.46"]
