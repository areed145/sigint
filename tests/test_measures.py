"""How many alarms Sigint raises, and which never clear or keep coming back (#145)."""

from __future__ import annotations

import json
from typing import Any

import pandas as pd
import pytest
import yaml
from fastapi.testclient import TestClient

from sigint.alarm_records import AlarmBook, AlarmRecord
from sigint.events import EventLog, EventRecord
from sigint.headless import build
from sigint.measures import measure

NOW = pd.Timestamp("2026-12-20T12:00Z")
RECORDS = [
    {"id": "cold", "match": {"monitor": "limits:temperature"}, "summary": "{name} is cold", "response": "Look at the heater",
     "consequence_level": "major", "respond_within": "10min"},
    {"id": "damp", "match": {"monitor": "limits:humidity"}, "response": "Open a window", "consequence_level": "minor"},
    {"id": "seen", "match": {"monitor": "limits:seen"}, "summary": "Worth seeing"},
]
BOOK = AlarmBook([AlarmRecord.from_dict(r) for r in RECORDS])


def event(ago: str, asset: str = "bedroom", lasted: str = "5min", role: str = "temperature", **kw: Any) -> EventRecord:
    start = NOW - pd.Timedelta(ago)
    monitor = f"limits:{role}"
    return EventRecord(id=f"{asset}-{role}-{ago}", asset=asset, monitor=monitor, monitor_id=monitor, start=start.isoformat(),
                       end=(start + pd.Timedelta(lasted)).isoformat(), peak_score=1.0, **kw)


def of(*events: EventRecord, **kw: Any) -> dict[str, Any]:
    return measure(events, BOOK.classify, now=NOW, **kw)


def test_only_alarms_that_somebody_was_told_of_count():
    held = {"mode": "guests"}
    m = of(event("1h"), event("2h", label="false"), event("3h", consequence_of="x", asset="hall"), event("4h", role="humidity"),
           event("5h", role="seen"), event("6h", role="unrecorded"),  # a notice, and one with no record
           event("7h", sent=False), event("8h", sent=False, suppressed=held),  # a trial's, and one held back by a mode
           event("9h", sent=False, suppressed=held | {"silent": True}), event("8D"))  # held, but nobody would have heard anyway
    assert (m["alarms"], m["knock_ons"], m["false"], m["held"]) == (4, 1, 1, 1)
    assert m["by_priority"] == {"low": 1, "normal": 0, "high": 3, "urgent": 0}
    assert m["per_day"] == round(4 / 7, 2) and of(event("8D"), days=9)["alarms"] == 1


def test_an_alarm_that_is_seen_two_ways_counts_once():
    m = of(event("2h", open=True), event("1h", role="humidity", open=True, same_as="bedroom-temperature-2h", consequence_of="x"))
    assert (m["alarms"], m["knock_ons"], m["on_now"], m["most_in_10min"]) == (1, 0, 1, 1)


@pytest.mark.parametrize(("first", "alarms"), [("2D", 1), ("9D", 0)])
def test_an_alarm_stands_for_as_long_as_one_of_two_ways_sees_it(first, alarms):
    cleared = event(first, lasted="3h")
    m = of(cleared, event("47h", role="humidity", open=True, same_as=cleared.id, consequence_of=cleared.id))
    assert (m["alarms"], m["on_now"], m["standing"]) == (alarms, 1, 1)
    assert m["longest_standing"][0]["since"] == cleared.start  # since the first one began
    held = event("2h", open=True, suppressed={"mode": "guests"})  # it opened again, and nobody was told
    assert of(held, event("1h", role="humidity", open=True, same_as=held.id))["on_now"] == 1
    m = of(event("1h", open=True, same_as="long gone"))
    assert (m["alarms"], m["on_now"]) == (1, 1)  # what it names isn't kept any more


def test_a_held_alarm_counts_from_when_it_was_told():
    began = event("8D", open=True, suppressed={"mode": "guests", "until": (NOW - pd.Timedelta("2h")).isoformat()})
    m = of(began)
    assert (m["alarms"], m["on_now"], m["standing"], m["held"]) == (1, 1, 0, 0)


def test_a_flood_is_more_than_ten_in_ten_minutes():
    ten = [event(f"{60 + i}min", asset=f"a{i}") for i in range(10)]
    m = of(*ten)
    assert (m["most_in_10min"], m["floods"], m["in_flood_pct"]) == (10, 0, 0)
    m = of(*ten, event("65min", asset="b"))
    assert (m["most_in_10min"], m["floods"]) == (11, 1)
    assert m["in_flood_pct"] == pytest.approx(100 * 10 / (7 * 24 * 60), abs=0.001)
    at_once = of(*(event("60min", asset=f"a{i}") for i in range(40)))  # as when the power goes
    assert (at_once["most_in_10min"], at_once["floods"], at_once["in_flood_pct"]) == (40, 1, m["in_flood_pct"])
    an_hour = of(*(event(f"{60 + i // 2}min", asset=f"a{i}") for i in range(121)))
    assert an_hour["in_flood_pct"] == pytest.approx(100 * 60 / (7 * 24 * 60), abs=0.001)  # from its first alarm to its last


def test_a_persons_word_on_what_caused_an_alarm_wins():
    m = of(event("1h", label="consequential"), event("2h", label="true", consequence_of="x"), event("3h", consequence_of="x"))
    assert m["knock_ons"] == 2


def test_what_never_clears_and_what_keeps_coming_back():
    m = of(event("20D", asset="attic", open=True, stale_since="2026-12-19T00:00Z"), event("25h", asset="hall", open=True),
           event("2h", asset="new", open=True), *(event(f"{h}h", name="Bedroom") for h in (1, 9, 17)),
           *(event(f"{d}D", role="humidity") for d in (1, 3, 5)))
    assert (m["on_now"], m["standing"]) == (3, 2)
    assert [(s["asset"], s["stale"]) for s in m["longest_standing"]] == [("attic", True), ("hall", False)]
    assert m["alarms"] == 8  # the one on for 20 days began before these, and still stands
    first, second = m["most_frequent"][:2]
    assert {(r["monitor"], r["alarms"], r["repeating"]) for r in (first, second)} == {
        ("limits:temperature", 3, True), ("limits:humidity", 3, False)}
    assert m["repeating"] == 1 and next(r for r in (first, second) if r["repeating"])["summary"] == "Bedroom is cold"


def test_nothing_is_no_alarms_and_days_have_a_limit():
    m = of()
    assert (m["alarms"], m["most_in_10min"], m["floods"], m["in_flood_pct"], m["most_frequent"]) == (0, 0, 0, 0, [])
    for days in (0, 91):
        with pytest.raises(ValueError):
            of(days=days)


def test_over_http_and_the_command_line(tmp_path, monkeypatch, capsys):
    from sigint.cli import main

    (tmp_path / "alarms.yaml").write_text(yaml.safe_dump({"records": RECORDS}))
    monkeypatch.setenv("SIGINT_ALARMS", str(tmp_path / "alarms.yaml"))
    url = f"sqlite:///{tmp_path}/s.db"
    log, start = EventLog.from_url(url), pd.Timestamp.now(tz="UTC") - pd.Timedelta("1h")
    for site in ("lake", "hewie"):
        e = event("0h", asset=site, tags=[f"{site}/sensor.t"], open=True)
        e.start = e.end = start.isoformat()
        log.put(e)
    http = TestClient(build(url).app)
    got = http.get("/ops/measures").json()
    # Conn reads these names
    assert (got["alarms"], got["on_now"], got["days"], got["site"]) == (2, 2, 7, None)
    assert {"per_day", "most_in_10min", "floods", "in_flood_pct", "standing", "longest_standing", "most_frequent", "repeating",
            "held", "false", "knock_ons", "by_priority"} <= set(got)
    lake = http.get("/ops/measures", params={"site": "lake", "days": 1}).json()
    assert [r["asset"] for r in lake["most_frequent"]] == ["lake"]
    assert http.get("/ops/measures", params={"days": 91}).status_code == 422
    assert main(["ops", "--state", url, "measures", "--days", "1", "--site", "lake"]) in (0, None)
    assert json.loads(capsys.readouterr().out)["alarms"] == 1
