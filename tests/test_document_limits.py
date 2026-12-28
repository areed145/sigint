"""The limits that documents give, beside Sigint's own, and what a person says about them (areed145/relay#591)."""

from __future__ import annotations

import io
import urllib.error
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_ops_os import _house
from test_setups import ROOM, _setups

from sigint.document_limits import DocumentLimits
from sigint.setups import Stale

SITE_ALARM = "bedroom:limits:temperature"


@pytest.fixture
def state(tmp_path, monkeypatch) -> str:
    monkeypatch.setenv("LATTICE_URL", "http://lattice")
    monkeypatch.setenv("DOSSIER_URL", "http://dossier/")
    monkeypatch.delenv("SIGINT_ALARMS", raising=False)
    return f"sqlite:///{tmp_path}/s.db"


def says(value: float, way: str = "low", **more: Any) -> dict[str, Any]:
    about = {"id": f"lim_{way}", "namespace": "home", "site": "lake", "entity": "room", "entity_name": "lake/Bedroom"}
    about |= {"reading": "temperature", "way": way, "value": value, "unit": None, "called": "ALARM"}
    return about | {"cite": "Drawing 1, version 1, page 1", "fact_id": "f", "document_id": "d"} | more


class Dossier:
    """Its one route that Sigint reads, two limits at a time."""

    def __init__(self, *limits: dict[str, Any]) -> None:
        self.limits = list(limits)

    def __call__(self, url: str) -> Any:
        assert url.startswith("http://dossier/api/limits?")
        at = int(url.rpartition("offset=")[2])
        return {"items": self.limits[at : at + 2], "total": len(self.limits)}


@pytest.fixture
def house(state):
    s = _setups(state)
    s.put("lake", {"assets": [ROOM]})  # low: 60
    return s


def beside(s: Any, *limits: dict[str, Any]) -> tuple[DocumentLimits, Dossier]:
    dossier = Dossier(*limits)
    return DocumentLimits(s, s_url(s), fetch=dossier), dossier


def s_url(s: Any) -> str:
    return f"sqlite:///{s.store.path}"


def test_each_limit_is_beside_sigints_own(house):
    d, _ = beside(house, says(50), says(60, id="lim_b"), says(90, "high"), says(1, id="lim_x", namespace="elsewhere"))
    got = d.all()
    assert [(r["id"], r["state"]) for r in got["items"]] == [("lim_low", "differs"), ("lim_b", "same"), ("lim_high", "missing")]
    assert (got["total"], got["states"]) == (3, {"differs": 1, "same": 1, "missing": 1})
    row = got["items"][0]
    assert row["cite"] == "Drawing 1, version 1, page 1" and row["answer"] is None
    [own] = row["own"]
    assert (own["alarm"], own["value"], own["stage"]) == (SITE_ALARM, 60, "on")
    assert d.all(state="missing")["total"] == 1 and d.all(project="field")["total"] == 0


def test_turned_down_stays_so_until_the_document_says_something_else(house):
    d, dossier = beside(house, says(50))
    row = d.answer("lim_low", False, 50, by="sam", why="We want to know sooner")
    assert row["state"] == "turned_down" and house.site_alarm(SITE_ALARM)["settings"]["low"] == 60
    assert {k: row["answer"][k] for k in ("by", "why", "value", "was")} == {
        "by": "sam",
        "why": "We want to know sooner",
        "value": 50,
        "was": 60,
    }
    assert beside(house, says(50))[0].all()["items"][0]["state"] == "turned_down"  # after a restart too
    dossier.limits = [says(45)]
    [row] = d.all()["items"]
    assert row["state"] == "differs" and row["answer"]["value"] == 50  # what was said then is still there to read
    with pytest.raises(Stale, match="says 45 now, not 50"):
        d.answer("lim_low", True, 50, by="sam")


def test_taking_one_changes_the_sites_alarm_and_leaves_what_else_was_changed(house):
    house.change_alarm(SITE_ALARM, {"on_delay": "20min"}, 0, by="sam")
    d, _ = beside(house, says(50))
    row = d.answer("lim_low", True, 50, by="sam")
    assert row["state"] == "same" and row["answer"]["alarm"] == SITE_ALARM
    now = house.site_alarm(SITE_ALARM)
    assert (now["settings"]["low"], now["settings"]["on_delay"], now["by"]) == (50, "20min", "sam")
    with pytest.raises(LookupError, match="already"):
        d.answer("lim_low", True, 50, by="sam")
    house.restore_alarm(SITE_ALARM, now["version"])
    assert d.all()["items"][0]["state"] == "differs"  # it is asked again, since it isn't so any more


def test_taking_one_that_sigint_lacks_makes_a_draft_that_wakes_nobody(house):
    d, _ = beside(house, says(90, "high"))
    row = d.answer("lim_high", True, 90, by="sam")
    assert (row["state"], row["answer"]["alarm"]) == ("drafted", "bedroom-temperature-high")
    a = house.alarm("bedroom-temperature-high")
    assert (a["stage"], a["status"]) == ("draft", "draft") and "summary" in a["note"]
    assert (a["alarm"]["entity"], a["alarm"]["limit"]) == ("room", {"high": 90})
    assert d.answer("lim_high", True, 90, by="sam")["answer"]["alarm"] == "bedroom-temperature-high"  # and not a second one
    on = {k: v for k, v in a["alarm"].items() if k != "entity"} | {"place": "ha_area=lake/bedroom", "stage": "on"}
    on |= {"summary": "Hot", "response": "Open a window"}
    house.put_alarm(
        a["id"], on, version=a["version"], by="sam"
    )
    assert d.all()["items"][0]["state"] == "same"
    house.remove_alarm(a["id"], house.alarm(a["id"])["version"], by="sam")
    assert d.all()["items"][0]["state"] == "missing"


def test_an_alarm_made_on_its_own_can_be_the_one(house):
    alarm = {"place": "ha_area=lake/bedroom", "role": "temperature", "limit": {"high": 80, "on_delay": "5min"}, "summary": "Hot"}
    house.put_alarm("hot", alarm, by="sam")
    house.put_alarm("hotter", alarm | {"limit": {"high": 99}}, by="sam")
    d, _ = beside(house, says(90, "high"))
    with pytest.raises(ValueError, match="hot at 80, hotter at 99"):
        d.answer("lim_high", True, 90, by="sam")
    assert d.answer("lim_high", True, 90, by="sam", alarm="hot")["state"] == "same"
    assert house.alarm("hot")["alarm"]["limit"] == {"high": 90, "on_delay": "5min"}
    assert house.alarm("hotter")["alarm"]["limit"] == {"high": 99}


def test_a_limit_in_another_unit_can_only_be_turned_down(house):
    a = house.registry.get("bedroom")
    a.units = {a.tags["temperature"]: "degF"}
    house.registry.put(a)
    assert beside(house, says(60, unit="°F"))[0].all()["items"][0]["state"] == "same"
    d, _ = beside(house, says(60, unit="°C"))
    [row] = d.all()["items"]
    assert row["state"] == "differs" and "degF" in row["note"]
    with pytest.raises(ValueError, match="nothing is converted"):
        d.answer("lim_low", True, 60, by="sam")
    assert d.answer("lim_low", False, 60, by="sam")["state"] == "turned_down"


def test_an_agent_answers_nothing_and_a_dossier_that_is_away_is_said(house, monkeypatch):
    d, _ = beside(house, says(50))
    with pytest.raises(PermissionError):
        d.answer("lim_low", False, 50, by="agent:seer")
    with pytest.raises(KeyError):
        d.answer("lim_none", False, 50, by="sam")

    def refuses(url: str) -> Any:
        raise urllib.error.HTTPError(url, 401, "no", {}, io.BytesIO())  # type: ignore[arg-type]

    def down(url: str) -> Any:
        raise OSError("down")

    for fetch, why in ((refuses, "answered 401"), (down, "can't be read: down")):
        d.fetch = fetch
        with pytest.raises(ConnectionError, match=why):
            d.all()
    monkeypatch.delenv("DOSSIER_URL")
    with pytest.raises(LookupError, match="DOSSIER_URL"):
        d.all()


def test_the_routes(state, monkeypatch):
    from sigint.headless import build

    monkeypatch.setenv("SIGINT_API_KEY", "k")
    h = build(state)
    h.ops.setups.fetch = _house()
    h.ops.setups.put("lake", {"assets": [ROOM]})
    h.ops.document_limits.fetch = Dossier(says(50))
    c = TestClient(h.app)
    assert c.get("/ops/document-limits").status_code == 401
    c.headers["X-API-Key"] = "k"
    assert c.get("/ops/document-limits", params={"state": "differs"}).json()["total"] == 1
    assert c.get("/ops/document-limits", params={"state": "odd"}).status_code == 422
    url = "/ops/document-limits/lim_low/answer?by=sam"
    assert c.post(url, json={"take": True, "value": 51}).status_code == 409
    assert c.post(url.replace("sam", "agent:seer"), json={"take": True, "value": 50}).status_code == 403
    assert c.post(url, json={"take": True, "value": 50}).json()["state"] == "same"
