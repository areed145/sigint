"""An important alarm takes two people to turn off, and comes back by itself (areed145/relay#748)."""

from __future__ import annotations

from typing import Any

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from test_setups import COLD, GUEST, ROOM, _setups
from test_site_alarms import SILENT, WATCHED

from sigint import second_person
from sigint.second_person import Listed, SecondPerson, time_of, weaker
from sigint.setups import Stale

LIMIT = "bedroom:limits:temperature"
TWO = {"second_person": {"alarms": ["room-*"], "longest": "12h"}}
LAKE = {"assets": [WATCHED, GUEST], "records": [COLD]} | TWO
OVER = second_person.over
OFF = {"on": False, "why": "The sensor is being swapped"}


@pytest.fixture
def state(tmp_path, monkeypatch) -> str:
    monkeypatch.setenv("LATTICE_URL", "http://lattice")
    monkeypatch.delenv("SIGINT_ALARMS", raising=False)
    return f"sqlite:///{tmp_path}/s.db"


@pytest.fixture
def s(state) -> Any:
    got = _setups(state)
    got.said = []
    got.say = lambda kind, data, entities, chain: got.said.append((kind, data))
    got.put("lake", LAKE, by="adam")
    return got


def _later(monkeypatch: Any, hours: float) -> None:
    now = pd.Timestamp.now(tz="UTC") + pd.Timedelta(hours=hours)
    real = OVER
    monkeypatch.setattr("sigint.setups.over", lambda until, at=None: real(until, now))
    monkeypatch.setattr(second_person, "over", lambda until, at=None: real(until, now))


def _limit(s: Any) -> Any:
    return s.registry.get("bedroom").source["limits"]["temperature"].get("low")


def test_without_a_list_one_person_turns_it_off_as_before(state):
    s = _setups(state)
    s.put("lake", {"assets": [WATCHED], "records": [COLD]})
    got = s.change_alarm(LIMIT, {"on": False}, 0, by="adam")
    assert got["changed"] and not got["on"] and not got["second_person"] and "asked" not in got
    assert got["weakened"] == {"how": "off", "by": "adam", "why": "", "at": got["at"], "until": None, "agreed_by": []}
    assert s.remove("lake", by="adam")["site"] == "lake" and s.all() == []


def test_a_listed_alarm_stays_on_until_somebody_else_agrees(s):
    got = s.change_alarm(LIMIT, OFF, 0, by="adam")
    assert got["asked"] and not got["changed"] and got["on"] and got["version"] == 0 and _limit(s) == 60
    w = got["waiting"]
    assert (w["by"], w["why"], w["needs"]) == ("adam", "The sensor is being swapped", 1) and w["until"]
    assert [a["id"] for a in w["alarms"]] == [LIMIT] and s.waiting_changes() == [w]
    for who in ("adam", " Adam ", "agent:seer", "service:conn", "api", None):
        with pytest.raises(PermissionError):
            s.agree(w["id"], who)
    assert s.agree(w["id"], "sam")["made"] and s.waiting_changes() == []
    row = s.site_alarm(LIMIT)
    assert not row["on"] and row["waiting"] is None and _limit(s) is None
    assert row["weakened"] | {"at": ""} == {"how": "off", "by": "adam", "why": "The sensor is being swapped", "at": "",
                                            "until": w["until"], "agreed_by": ["sam"]}  # fmt: skip
    assert [k for k, _ in s.said] == ["sigint.alarm_change.asked", "sigint.alarm.weakened", "sigint.alarm_change.agreed"]


def test_it_comes_back_by_itself_and_whoever_turned_it_off_is_named(s, monkeypatch):
    s.agree(s.change_alarm(LIMIT, OFF, 0, by="adam")["waiting"]["id"], "sam")
    _later(monkeypatch, 11.9)
    s.sync()
    assert not s.site_alarm(LIMIT)["on"]
    _later(monkeypatch, 12.1)
    s.sync()
    row = s.site_alarm(LIMIT)
    assert row["on"] and row["weakened"] is None and _limit(s) == 60 and row["version"] == 2
    kind, said = s.said[-1]
    assert kind == "sigint.alarm.restored" and (said["how"], said["weakened_by"]) == ("expired", "adam")
    s.sync()
    assert s.said[-1] == (kind, said) and len(s.said) == 4  # said once


def test_any_change_that_ends_comes_back_listed_or_not(state, monkeypatch):
    s = _setups(state)
    s.put("lake", {"assets": [WATCHED], "records": [COLD]})
    until = pd.Timestamp.now(tz="UTC") + pd.Timedelta("3h")
    assert s.change_alarm(LIMIT, {"low": 50, "until": until.isoformat()}, 0, by="adam")["weakened"]["how"] == "looser"
    _later(monkeypatch, 4)
    s.sync()
    assert _limit(s) == 60 and s.site_alarm(LIMIT)["on"]


def test_only_what_weakens_it_waits(s):
    assert s.change_alarm(LIMIT, {"low": 62, "on_delay": "5min"}, 0, by="adam")["changed"] and _limit(s) == 62
    assert s.change_alarm(LIMIT, {"low": 61}, 1, by="adam")["changed"]  # looser than that, and no looser than the site's
    assert s.change_alarm(LIMIT, {"summary": "Cold"}, 2, by="adam")["changed"]
    for change in ({"low": 59}, {"on_delay": "11min"}):
        got = s.change_alarm(LIMIT, change | {"why": "x"}, 3, by="adam")
        assert got["asked"] and not got["changed"]
        s.turn_down(got["waiting"]["id"], "adam")
    assert s.change_alarm(SILENT, {"on": False}, 0, by="adam")["changed"]  # not on the list
    assert s.change_alarm(LIMIT, {"on": False, "why": "x"}, 3, dry_run=True, by="adam")["waits"] and s.waiting_changes() == []


def test_a_change_says_who_why_and_an_end_that_is_not_too_far(s):
    far = (pd.Timestamp.now(tz="UTC") + pd.Timedelta("13h")).isoformat()
    for change, by in (({"on": False}, "adam"), (OFF, None), (OFF, "api"), (OFF | {"until": far}, "adam"),
                       (OFF | {"until": "2020-01-01T00:00:00Z"}, "adam"), (OFF | {"until": "soon"}, "adam")):  # fmt: skip
        with pytest.raises(ValueError):
            s.change_alarm(LIMIT, change, 0, by=by)
    assert s.waiting_changes() == []


def test_longer_is_agreed_again_and_shorter_is_not(s):
    now = pd.Timestamp.now(tz="UTC")
    s.agree(s.change_alarm(LIMIT, OFF | {"until": (now + pd.Timedelta("2h")).isoformat()}, 0, by="adam")["waiting"]["id"], "sam")
    assert s.change_alarm(LIMIT, OFF | {"until": (now + pd.Timedelta("3h")).isoformat()}, 1, by="adam")["asked"]
    s.turn_down(s.waiting_changes()[0]["id"], "sam", "Long enough")
    got = s.change_alarm(LIMIT, OFF | {"until": (now + pd.Timedelta("1h")).isoformat()}, 1, by="adam")
    assert got["changed"] and got["weakened"]["until"] < (now + pd.Timedelta("90min")).isoformat()
    got = s.change_alarm(LIMIT, {"low": 50, "why": "x"}, 2, by="adam")  # less than off, and it keeps its end
    assert got["changed"] and got["weakened"]["how"] == "looser" and got["weakened"]["until"]


def test_somebody_else_turns_it_on_only_with_a_reason_and_the_first_is_named(s):
    s.agree(s.change_alarm(LIMIT, OFF, 0, by="adam")["waiting"]["id"], "sam")
    for more in ({}, {"override": True}, {"why": "It is back"}):
        with pytest.raises(PermissionError, match="adam turned this off"):
            s.restore_alarm(LIMIT, 1, by="sam", **more)
    assert s.restore_alarm(LIMIT, 1, by="sam", override=True, why="It is back")["on"]
    kind, said = s.said[-1]
    assert (said["how"], said["by"], said["weakened_by"], said["why"]) == ("overridden", "sam", "adam", "It is back")
    s.agree(s.change_alarm(LIMIT, OFF, 2, by="adam")["waiting"]["id"], "sam")
    assert s.restore_alarm(LIMIT, 3, by="adam")["on"] and s.said[-1][1]["how"] == "restored"


def test_an_agent_may_ask_and_then_two_people_agree(s):
    with pytest.raises(PermissionError):
        s.change_alarm(LIMIT, {"low": 70}, 0, by="agent:seer", only_ask=True)
    with pytest.raises(PermissionError):
        s.change_alarm(SILENT, {"on": False}, 0, by="agent:seer", only_ask=True)
    w = s.change_alarm(LIMIT, OFF, 0, by="agent:seer", only_ask=True)["waiting"]
    assert w["needs"] == 2
    got = s.agree(w["id"], "adam")
    assert not got["made"] and got["waiting"]["needs"] == 1 and s.site_alarm(LIMIT)["on"]
    with pytest.raises(PermissionError):
        s.agree(w["id"], "Adam")
    assert s.agree(w["id"], "sam")["made"] and not s.site_alarm(LIMIT)["on"]


def test_one_change_waits_at_a_time_and_lapses(s, monkeypatch):
    w = s.change_alarm(LIMIT, OFF, 0, by="adam")["waiting"]
    with pytest.raises(Stale, match="adam asked"):
        s.change_alarm(LIMIT, OFF, 0, by="sam")
    mine = s.change_alarm(LIMIT, {"low": 50, "why": "Cold snap"}, 0, by="adam")["waiting"]  # in place of the first
    assert mine["id"] != w["id"] and len(s.waiting_changes()) == 1
    s.change_alarm(LIMIT, {"low": 65}, 0, by="sam")
    with pytest.raises(Stale, match="changed since"):
        s.agree(mine["id"], "sam")
    assert s.waiting_changes() == [] and _limit(s) == 65
    with pytest.raises(KeyError):
        s.agree(mine["id"], "sam")
    w = s.change_alarm(LIMIT, OFF, 1, by="adam")["waiting"]
    _later(monkeypatch, 25)
    with pytest.raises(KeyError):
        s.agree(w["id"], "sam")
    s.sync()
    assert s.said[-1][0] == "sigint.alarm_change.lapsed" and s.site_alarm(LIMIT)["on"]


def test_somebody_else_turns_it_down_with_a_reason(s):
    w = s.change_alarm(LIMIT, OFF, 0, by="agent:seer", only_ask=True)["waiting"]
    with pytest.raises(ValueError):
        s.turn_down(w["id"], "sam")
    with pytest.raises(PermissionError):
        s.turn_down(w["id"], "agent:other", "no")
    s.turn_down(w["id"], "sam", "Swap it on Monday")
    assert s.said[-1][0] == "sigint.alarm_change.turned_down" and s.said[-1][1]["why"] == "Swap it on Monday"
    s.turn_down(s.change_alarm(LIMIT, OFF, 0, by="agent:seer", only_ask=True)["waiting"]["id"], "agent:seer")
    assert s.said[-1][0] == "sigint.alarm_change.withdrawn"


@pytest.mark.parametrize(
    "new",
    [
        LAKE | {"assets": [GUEST]},
        LAKE | {"assets": [WATCHED | {"limits": {"temperature": {"low": 50, "on_delay": "10min", "holds": True}}}, GUEST]},
        LAKE | {"assets": [WATCHED | {"place": "ha_area=lake/guest_bedroom"}, GUEST]},
        LAKE | {"records": [COLD | {"response": ""}]},
        LAKE | {"records": [COLD | {"id": "other"}]},
        LAKE | {"records": [COLD | {"modes": ["away"]}]},
        LAKE | {"records": [{"id": "first", "match": {"monitor": "limits:*"}}, COLD]},
        LAKE | {"second_person": {"alarms": [], "longest": "12h"}},
        LAKE | {"second_person": {"alarms": ["room-cold"], "longest": "13h"}},
        {k: v for k, v in LAKE.items() if k != "second_person"},
        None,
    ],
)
def test_a_setup_is_no_way_around_it(s, new):
    def send(by: str) -> dict[str, Any]:
        return s.remove("lake", by=by) if new is None else s.put("lake", new, by=by)

    w = send("service:deploy")["waiting"]
    assert w["needs"] == 2 and any(a["id"] == LIMIT for a in w["alarms"]) and s.get("lake").setup == LAKE and _limit(s) == 60
    s.turn_down(w["id"], "service:deploy")
    w = send("adam")["waiting"]
    assert send("adam")["waiting"]["id"] == w["id"] and w["change"] in ({}, None)  # sent again, it is the same one
    assert s.agree(w["id"], "sam")["made"]
    assert [x.setup for x in s.all()] == ([new] if new else [])


def test_a_setup_that_weakens_nothing_goes_in_at_once(s):
    more = ROOM | {"id": "third", "place": "ha_area=lake/bedroom"}
    tighter = WATCHED | {"limits": {"temperature": {"low": 61, "holds": True}}}
    two = {"second_person": {"alarms": ["room-*", "other"], "longest": "6h"}}
    assert s.put("lake", LAKE | {"assets": [tighter, GUEST, more]} | two, by="adam")["changed"] and _limit(s) == 61
    w = s.put("lake", LAKE, by="adam")["waiting"]  # back again
    s.put("lake", LAKE | {"assets": [tighter, GUEST, more], "refresh": "2h"} | two, by="sam")
    with pytest.raises(Stale):
        s.agree(w["id"], "sam")


def test_an_alarm_made_on_its_own_is_held_to_it_too(s):
    hot = {"place": "ha_area=lake/bedroom", "role": "temperature", "limit": {"high": 80}, "summary": "Hot", "response": "Look"}
    s.put("lake", LAKE | {"second_person": {"alarms": ["room-*", "hot"], "longest": "12h"}}, by="adam")
    s.put_alarm("hot", hot, by="adam")
    assert s.alarm("hot")["second_person"] and s.put_alarm("hot", hot | {"limit": {"high": 75}}, 1, by="adam")["changed"]
    got = s.put_alarm("hot", hot | {"limit": {"high": 90}}, 2, by="adam", why="A heat wave")
    assert got["asked"] and got["alarm"]["limit"]["high"] == 75 and got["version"] == 2
    s.agree(got["waiting"]["id"], "sam")
    assert s.alarm("hot")["alarm"]["limit"]["high"] == 90 and s.alarm("hot")["version"] == 3
    got = s.remove_alarm("hot", 3, by="adam", why="Not needed")
    assert got["asked"] and len(s.alarms()) == 1
    s.agree(got["waiting"]["id"], "sam")
    assert s.alarms() == []


def test_the_files_list_counts_too(state, tmp_path, monkeypatch):
    file = tmp_path / "alarms.yaml"
    file.write_text("records: []\nsecond_person: {alarms: ['bedroom:limits:*']}\n")
    monkeypatch.setenv("SIGINT_ALARMS", str(file))
    s = _setups(state)
    s.put("lake", {"assets": [WATCHED], "records": [COLD]})
    assert s.site_alarm(LIMIT)["longest"] == "24h" and not s.site_alarm(SILENT)["second_person"]
    for bad in ("[a]", "{alarms: a}", "{alarms: [1]}", "{longest: soon}", "{who: me}"):
        file.write_text(f"records: []\nsecond_person: {bad}\n")
        with pytest.raises(ValueError, match="second_person"):
            _setups(state).site_alarms()


def test_a_direct_entry_does_not_take_a_selects_asset_over(state):
    s = _setups(state)
    wide = {k: v for k, v in WATCHED.items() if k != "id"}
    setup = {"assets": [wide], "records": [COLD]} | TWO
    s.put("lake", setup, by="adam")
    [mine] = [r["id"] for r in s.site_alarms() if "limits" in r["id"]]
    low = WATCHED | {"id": mine.partition(":")[0], "limits": {"temperature": {"low": -50}}}
    assert s.put("lake", setup | {"assets": [wide, low]}, by="adam")["asked"]
    other = {"place": "ha_area=lake/guest_bedroom", "id": "guest", "limits": {"temperature": {"low": 40}}}
    assert s.put("lake", setup | {"assets": [wide, other]}, by="sam", dry_run=True).get("waits") is None


def test_an_entry_that_names_the_same_thing_or_the_same_id_does_not_take_it_over(state):
    s = _setups(state)
    low = {"temperature": {"low": -50}}
    select = {"select": {"kind": "area"}, "id": "{name}", "limits": {"temperature": {"low": 60}}}
    setup = {"assets": [select], "records": [COLD], "second_person": {"alarms": ["bedroom:*"]}}
    s.put("lake", setup, by="adam")
    mine = {"entity": "ha_area=lake/bedroom", "id": "mine", "limits": low}
    assert s.put("lake", setup | {"assets": [select, mine]}, by="adam")["asked"]
    one = _setups(state.replace("s.db", "other.db"))
    named = WATCHED | {"id": "lake-bedroom"}
    setup = {"assets": [named], "records": [COLD], "second_person": {"alarms": ["lake-bedroom:*"]}}
    one.put("lake", setup, by="adam")
    nameless = {"place": WATCHED["place"], "limits": low}
    assert one.put("lake", setup | {"assets": [nameless, named]}, by="adam")["asked"]


def test_a_records_file_that_breaks_does_not_turn_its_list_off(state, tmp_path, monkeypatch):
    from sigint.ops import Ops

    file = tmp_path / "alarms.yaml"
    file.write_text("records: []\nsecond_person: {alarms: ['bedroom:*']}\n")
    monkeypatch.setenv("SIGINT_ALARMS", str(file))
    s = _setups(state)
    s.put("lake", {"assets": [WATCHED], "records": [COLD]})
    s.sync()
    file.write_text("records: [\n")
    with pytest.raises(Listed):
        Ops(state).set_status("bedroom", "paused")
    assert _setups(state).takes_two(LIMIT)
    file.write_text("records: []\n")
    s.sync()
    assert not _setups(state).takes_two(LIMIT)


@pytest.mark.parametrize("listed", ["room-cold", "bedroom:forecast:*"])
def test_an_end_from_before_it_was_listed_is_no_later_than_the_list_allows(state, listed):
    s = _setups(state)
    setup = {"assets": [WATCHED | {"forecast": FORECAST}], "records": [COLD]}
    s.put("lake", setup, by="adam")
    s.change_alarm(LIMIT, {"low": 50, "until": "2099-01-01T00:00:00Z"}, 0, by="adam")
    s.put("lake", setup | {"second_person": {"alarms": [listed]}}, by="adam")
    s.sync()
    until = pd.Timestamp(s.site_alarm(LIMIT)["weakened"]["until"])
    assert until < pd.Timestamp.now(tz="UTC") + pd.Timedelta("25h")


def test_whoever_sets_alarms_up_need_not_work_cases_too(state, tmp_path, monkeypatch):
    from sigint.headless import build

    file = tmp_path / "access.yaml"
    file.write_text("callers:\n  - {name: installer, token: one, may: [setup]}\n")
    monkeypatch.setenv("SIGINT_ACCESS", str(file))
    _setups(state).put("lake", {"assets": [WATCHED], "records": [COLD]})
    c = TestClient(build(state).app)
    got = c.put(f"/ops/site-alarms/{LIMIT}?version=0", json={"on": False}, headers={"X-API-Key": "one"})
    assert got.status_code == 200 and not got.json()["on"]


FORECAST = {"temperature": {"horizon": "6h", "window": "2h"}}


def test_a_forecasts_window_and_the_limit_it_follows(state, monkeypatch):
    s = _setups(state)
    s.said, asset = [], WATCHED | {"forecast": FORECAST}
    s.say = lambda kind, data, entities, chain: s.said.append((kind, data))
    setup = {"assets": [asset], "records": [COLD], "second_person": {"alarms": ["bedroom:forecast:*"], "longest": "12h"}}
    s.put("lake", setup, by="adam")
    longer = asset | {"forecast": {"temperature": {"horizon": "6h", "window": "3650D"}}}
    assert s.put("lake", setup | {"assets": [longer]}, by="adam", dry_run=True)["waits"]
    w = s.change_alarm(LIMIT, {"low": 50, "why": "x"}, 0, by="adam")["waiting"]
    s.agree(w["id"], "sam")
    assert s.site_alarm("bedroom:forecast:temperature")["weakened"]["agreed_by"] == ["sam"]
    with pytest.raises(ValueError, match="12h at most"):
        s.change_alarm(LIMIT, {"low": 50, "why": "x", "until": "2099-01-01T00:00:00Z"}, 1, by="adam")
    with pytest.raises(PermissionError):
        s.restore_alarm(LIMIT, 1, by="sam")
    _later(monkeypatch, 13)
    s.sync()
    assert [k for k, _ in s.said][-3:] == ["sigint.alarm.weakened", "sigint.alarm_change.agreed", "sigint.alarm.restored"]
    assert s.said[-1][1]["id"] == "bedroom:forecast:temperature"


def test_an_asset_that_is_about_another_site_is_still_its_setups(state):
    s = _setups(state)
    got = s.put("lake", LAKE | {"assets": [WATCHED | {"site": "shed"}], "second_person": {"alarms": ["room-cold", "gone"]}})
    assert s.site_alarm(LIMIT)["second_person"] and "'gone'" in " ".join(got["warnings"])
    assert "room-cold" not in " ".join(got["warnings"])


def test_a_records_file_that_is_not_there_stops_nothing(state, monkeypatch):
    from sigint.ops import Ops

    s = _setups(state)
    s.put("lake", {"assets": [WATCHED], "records": [COLD]})
    monkeypatch.setenv("SIGINT_ALARMS", "/nowhere/alarms.yaml")
    assert Ops(state).set_status("bedroom", "paused").status == "paused" and s.remove("lake")["site"] == "lake"


def test_a_change_that_is_kept_is_made_though_its_asset_cannot_be_refitted_yet(s, monkeypatch):
    def broken(a: Any) -> None:
        raise OSError("disk")

    w = s.change_alarm(LIMIT, OFF, 0, by="adam")["waiting"]
    with monkeypatch.context() as m:
        m.setattr(s, "_rework", broken)
        assert s.agree(w["id"], "sam")["made"] and s.site_alarm(LIMIT)["pending"]
    s.sync()
    assert not s.site_alarm(LIMIT)["pending"] and _limit(s) is None
    assert "sigint.alarm.weakened" in [k for k, _ in s.said]


def test_one_that_was_off_before_it_was_listed_ends_too(state, monkeypatch):
    s = _setups(state)
    s.put("lake", {"assets": [WATCHED, GUEST], "records": [COLD]}, by="adam")
    s.change_alarm(LIMIT, {"on": False}, 0, by="adam")
    s.sync()
    assert s.site_alarm(LIMIT)["weakened"]["until"] is None
    s.put("lake", LAKE, by="adam")
    s.sync()
    assert s.site_alarm(LIMIT)["weakened"]["until"]
    _later(monkeypatch, 13)
    s.sync()
    assert s.site_alarm(LIMIT)["on"]


def test_what_another_process_was_asked_is_told_by_the_one_that_can(s, state):
    _setups(state).change_alarm(LIMIT, OFF, 0, by="agent:seer", only_ask=True)
    assert s.said == []
    s.sync()
    s.sync()
    assert [k for k, _ in s.said] == ["sigint.alarm_change.asked"]


def test_its_asset_and_its_monitors_are_no_way_around_it(s, state):
    from sigint.ops import Ops
    from sigint.service.core import MonitorService

    ops = Ops(state)
    monitor = ops.registry.get("bedroom").monitors[0]
    for fn in (lambda: ops.set_status("bedroom", "paused"), lambda: ops.remove("bedroom"),
               lambda: ops.apply_threshold("bedroom", monitor.name, 99)):  # fmt: skip
        with pytest.raises(Listed):
            fn()
    svc = MonitorService(state)
    svc.refuse = ops.setups.refuse_monitor
    for fn in (lambda: svc.delete(monitor.monitor_id), lambda: svc.tune(monitor.monitor_id),
               lambda: svc.maintenance(monitor.monitor_id, "2026-01-01", "2030-01-01")):  # fmt: skip
        with pytest.raises(Listed):
            fn()
    ops.set_status("bedroom", "active")


def test_the_routes(state, tmp_path, monkeypatch):
    from sigint.headless import build

    access = tmp_path / "access.yaml"
    callers = [("adam", "[work, setup]"), ("sam", "[work, setup]"), ("kim", "[work]"), ("agent:seer", "[work]")]
    lines = [f"  - {{name: '{n}', token: 't-{n}', may: {m}}}" for n, m in callers]
    access.write_text("callers:\n" + "\n".join(lines))
    monkeypatch.setenv("SIGINT_ACCESS", str(access))
    h = build(state, ui=False)
    _setups(state).put("lake", LAKE)
    c = TestClient(h.app)

    def ask(method: str, path: str, who: str, **kw: Any) -> Any:
        return c.request(method, f"/ops{path}", headers={"X-API-Key": f"t-{who}"}, **kw)

    url = f"/site-alarms/{LIMIT}?version=0"
    assert ask("PUT", url, "adam", json={"on": False}).status_code == 422
    assert ask("PUT", url, "kim", json={"low": 65}).status_code == 403
    assert ask("PUT", "/site-alarms/nothing:limits:x?version=7", "kim", json={"on": False}).status_code == 403
    got = ask("PUT", url, "adam", json=OFF)
    assert got.status_code == 202 and got.json()["on"]
    w = got.json()["waiting"]["id"]
    assert [x["id"] for x in ask("GET", "/waiting-changes", "kim").json()] == [w]
    agree = f"/waiting-changes/{w}/agree"
    assert [ask("POST", agree, who, json={}).status_code for who in ("adam", "kim", "agent:seer")] == [403, 403, 403]
    assert ask("POST", agree, "adam", json={"by": "sam"}).status_code == 403
    assert ask("POST", f"/waiting-changes/{w}/turn-down", "kim", json={"why": "no"}).status_code == 403
    assert ask("POST", agree, "sam", json={}).json()["made"]
    assert ask("POST", agree, "sam", json={}).status_code == 404
    assert ask("DELETE", f"/site-alarms/{LIMIT}?version=1", "sam").status_code == 403
    assert ask("DELETE", f"/site-alarms/{LIMIT}?version=1&override=true&why=back", "sam").json()["on"]
    w = ask("PUT", f"/site-alarms/{LIMIT}?version=2", "agent:seer", json=OFF).json()["waiting"]
    assert w["needs"] == 2 and ask("POST", f"/waiting-changes/{w['id']}/turn-down", "agent:seer", json={}).status_code == 200
    assert ask("POST", "/assets/bedroom/status", "adam", json={"status": "paused"}).status_code == 409
    monitor = h.ops.registry.get("bedroom").monitors[0].monitor_id
    assert c.delete(f"/monitors/{monitor}", headers={"X-API-Key": "t-adam"}).status_code == 409
    assert ask("DELETE", "/setups/lake", "adam").status_code == 202
    assert ask("PUT", "/setups/lake", "adam", json=LAKE | {"second_person": None}).status_code == 202


def test_an_agent_asks_over_mcp(s, state, monkeypatch):
    from test_mcp_callers import CALLERS, Client, bear

    from sigint.ops import Ops
    from sigint.service.callers import Access, Door
    from sigint.service.core import MonitorService
    from sigint.service.mcp_server import build_server, http_app

    monkeypatch.setenv("SEER", "s33r")
    server = build_server(MonitorService(state), ops=Ops(state))
    args = {"alarm_id": LIMIT, "change": {"on": False}, "version": 0, "why": "It is wrong since Monday"}
    door = Door(Access.model_validate({"callers": CALLERS}))
    with TestClient(http_app(server, door=door), base_url="http://127.0.0.1:8001") as h:
        c = Client(h)
        assert not c.call("ask_alarm_change", args | {"change": {"low": 70}}, bear("s33r"))[0]
        assert not c.call("ask_alarm_change", args, bear("w4ll"))[0]  # it may only read
        assert not c.call("ask_alarm_change", args | {"by": "adam"}, bear("s33r"))[0]
        assert c.call("ask_alarm_change", args, bear("s33r"))[0]
        [w] = s.waiting_changes()
        assert (w["by"], w["needs"]) == ("agent:seer", 2) and w["id"] in c.call("list_waiting_changes", {}, bear("w4ll"))[1]


def test_what_it_says_fits_its_kinds(s):
    relay = pytest.importorskip("relay")
    from sigint.relay_link import kinds_path

    s.agree(s.change_alarm(LIMIT, OFF, 0, by="adam")["waiting"]["id"], "sam")
    s.restore_alarm(LIMIT, 1, by="adam")
    s.turn_down(s.change_alarm(LIMIT, OFF, 2, by="adam")["waiting"]["id"], "sam", "no")
    s.turn_down(s.remove("lake", by="adam")["waiting"]["id"], "adam")
    r = relay.Relay("sigint", "lake", registry=relay.Registry.from_paths([kinds_path()]))
    for kind, data in s.said:
        r.check(r.envelope(kind, data))
    assert len({k for k, _ in s.said}) == 6


def test_a_message_is_tied_to_those_before_it():
    pytest.importorskip("relay")
    from sigint.relay_link import Outbox
    from sigint.state import MemoryStore

    box = Outbox(MemoryStore())
    for kind in ("asked", "agreed"):
        box.say(f"sigint.alarm_change.{kind}", {}, [], "change_1")
    first, then = (m for _, m in box.pending())
    assert first["correlation"] is None and then["correlation"] == then["causation"] == first["id"]


def test_what_counts_as_weaker():
    assert weaker("limits:x", {"high": 5}, None) and not weaker("limits:x", None, {"high": 5})
    assert weaker("limits:x", {"low": 1, "high": 5}, {"high": 5}) and not weaker("limits:x", {"high": 5}, {"low": 1, "high": 5})
    assert weaker("silent:x", {"silent_after": "60min"}, {"silent_after": "2h"})
    assert not weaker("silent:x", {"silent_after": "60min"}, {"silent_after": "1h"})
    assert weaker("forecast:x", {"horizon": "6h"}, {"horizon": "5h"})
    assert not weaker("forecast:x", {"horizon": "6h"}, {"horizon": "7h"})
    assert SecondPerson.parse(None) == SecondPerson() and time_of(None) is None
