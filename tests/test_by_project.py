"""One project at a time: the homes, and an oilfield that isn't real, in one Sigint (areed145/relay#551)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from sigint.assets import Asset, AssetRegistry
from sigint.events import EventLog
from sigint.headless import build
from sigint.ops import Ops
from sigint.setups import Setups
from sigint.state import make_store


def _asset(i: str, tag: str, **source: Any) -> Asset:
    return Asset(id=i, tags={"v": tag}, source=source)


@pytest.fixture
def state(tmp_path, monkeypatch) -> str:
    monkeypatch.delenv("SIGINT_API_KEY", raising=False)
    url = f"sqlite:///{tmp_path}/s.db"
    reg = AssetRegistry.from_url(url)
    reg.put(_asset("freezer", "lake/sensor.freezer", lattice="home", setup="lake"))
    reg.put(_asset("hall", "hewie/sensor.hall", lattice="home", setup="hewie"))
    reg.put(_asset("by-hand", "PLC1.TEMP"))
    reg.put(_asset("well-7", "northfield/GL-07.casing_p", lattice="field", setup="northfield"))
    kept = Setups(url, reg, make_store(url)).store
    for i, (site, more) in enumerate({"lake": {"namespace": "home"}, "hewie": {"namespace": "home"},
                                      "northfield": {"namespace": "field", "exercise": True}}.items()):  # fmt: skip
        kept.put(site, json.dumps({"site": site, "setup": more, "at": "2026-12-28T00:00:00Z", "seq": i}).encode())
    log = EventLog.from_url(url)
    for i, (asset, tag) in enumerate([("freezer", "lake/sensor.freezer"), ("gone", "northfield/GL-09.casing_p"),
                                      ("well-7", "northfield/GL-07.casing_p"), ("gone-too", "PLC2.TEMP")]):  # fmt: skip
        _open(log, asset, tag, i)
    return url


def _open(log: EventLog, asset: str, tag: str, i: int) -> None:
    from sigint.events import EventRecord

    at = f"2026-12-28 00:0{i}:00+00:00"
    log.store.put(f"e{i:07}", json.dumps(EventRecord(
        id=f"e{i:07}", asset=asset, monitor="limits", monitor_id=f"{asset}:limits", start=at, end=at, peak_score=2.0,
        severity="critical", tags=[tag], open=True).to_dict()).encode())  # fmt: skip


def test_every_asset_and_alert_is_in_one_project(state):
    ops = Ops(state)
    home, field = ops.projects()
    assert home == {"name": "home", "sites": ["hewie", "lake"], "exercise": False, "own": True, "open": 2, "urgent": 2}
    assert field == {"name": "field", "sites": ["northfield"], "exercise": True, "own": False, "open": 2, "urgent": 2}
    assert {a.id for a in ops.assets("home")} == {"freezer", "hall", "by-hand"}  # what nobody placed is this Sigint's own
    assert [e.asset for e in ops.events(project="field")] == ["well-7", "gone"]  # by its tags, when its asset is gone
    assert [e.asset for e in ops.events(project="home", limit=1)] == ["gone-too"]  # the limit is of that project's
    assert {a["asset"] for a in ops.health(project="field")["assets"]} == {"well-7"}
    assert sum(ops.health(project="field")["counts"].values()) == 1
    assert ops.assets("no-such") == [] and len(ops.assets()) == 4


def test_the_api_takes_a_project(state):
    from fastapi.testclient import TestClient

    http = TestClient(build(state).app)
    assert [p["name"] for p in http.get("/ops/projects").json()] == ["home", "field"]
    assert [a["id"] for a in http.get("/ops/assets?project=field").json()] == ["well-7"]
    assert len(http.get("/ops/events?project=home&open=true").json()) == 2
    assert len(http.get("/ops/health?project=field").json()["assets"]) == 1
    drawn = http.get("/ops/view/home?project=home&width=100").text
    assert "freezer" in drawn and "well-7" not in drawn


def test_the_console_opens_on_its_own_project_and_n_picks_another(state):
    pytest.importorskip("textual")
    from textual.widgets import DataTable

    from sigint.projects import ALL
    from sigint.tui import SigintTUI

    async def drive() -> None:
        app = SigintTUI(state, refresh=0, splash=False, tab="alerts")
        async with app.run_test(size=(120, 40)) as pilot:

            def line() -> str:
                return str(app.query_one("#alerts > .choices").render())

            await pilot.pause()
            assert {e.asset for e in app.events} == {"freezer", "gone-too"} and "home ▾" in line() and "●" not in line()
            await pilot.press("N", "down", "enter")
            await pilot.pause()
            assert {e.asset for e in app.events} == {"well-7", "gone"} and [a.id for a in app.assets] == ["well-7"]
            assert "field ▾" in line() and "● home: 2 alerts are open" in line()
            assert app.query_one("#assets-table", DataTable).row_count == 1
            app.action_show_project(ALL)
            await pilot.pause()
            assert len(app.events) == len(app.assets) == 4 and "●" not in line()

    asyncio.run(drive())


def test_one_project_looks_as_it_did(tmp_path):
    pytest.importorskip("textual")
    from sigint.tui import SigintTUI

    async def drive() -> None:
        app = SigintTUI(f"sqlite:///{tmp_path}/one.db", refresh=0, splash=False)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.press("N")
            assert len(app.screen_stack) == 1 and not app.query_one("#home > .choices").display

    asyncio.run(drive())
