"""The alarms a site came with, listed and changed by a person (areed145/sigint#105)."""

from __future__ import annotations

from typing import Any

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from test_ops_os import _house
from test_setups import COLD, GUEST, ROOM, _down, _setups

from sigint.events import EventLog
from sigint.lattice_assets import LatticeAssetConfig, LatticeAssets
from sigint.runner import Runner
from sigint.setups import Stale, alarm_book
from sigint.state import make_store

LIMIT, SILENT = "bedroom:limits:temperature", "bedroom:silent:temperature"
WATCHED = ROOM | {"limits": {"temperature": {"low": 60, "on_delay": "10min", "holds": True, "silent_after": "6h"}}}
SAYS = COLD | {"summary": "{name} is below 60"}


@pytest.fixture
def state(tmp_path, monkeypatch) -> str:
    monkeypatch.setenv("LATTICE_URL", "http://lattice")
    monkeypatch.delenv("SIGINT_ALARMS", raising=False)
    return f"sqlite:///{tmp_path}/s.db"


class _Sink:
    name = "list"

    def __init__(self) -> None:
        self.sent: list[Any] = []

    def send(self, alert: Any) -> None:
        self.sent.append(alert)


class _Historian:
    name = "fake"
    value = 57.0

    def read(self, tags: list[str], start: Any, end: Any) -> pd.DataFrame:
        idx = pd.date_range(start, end, freq="1min")
        return pd.DataFrame(dict.fromkeys(tags, self.value), index=idx)


def test_every_alarm_is_listed_with_what_the_site_says(state):
    s = _setups(state)
    s.put("lake", {"assets": [WATCHED, GUEST], "records": [SAYS]})
    s.put_alarm("hot", {"place": "ha_area=lake/bedroom", "role": "temperature", "limit": {"high": 80}, "summary": "Hot"})
    rows = {r["id"]: r for r in s.site_alarms()}
    assert set(rows) == {LIMIT, SILENT, "guest:limits:temperature"}  # not the one a person made
    r = rows[LIMIT]
    assert r["settings"] == r["own"] == {"low": 60, "on_delay": "10min", "summary": "Bedroom is below 60"}
    assert (r["on"], r["change"], r["version"], r["class"], r["from"], r["holds"]) == (True, None, 0, "alarm", "lake", True)
    assert r["tag"] == s.registry.get("bedroom").tags["temperature"]
    assert rows[SILENT]["settings"] == {"silent_after": "6h", "summary": ""} and rows[SILENT]["class"] == "log"


def test_a_change_is_put_to_work_at_once_and_outlives_the_setup(state):
    s = _setups(state)
    s.put("lake", {"assets": [WATCHED], "records": [SAYS]})
    got = s.change_alarm(LIMIT, {"low": 55, "on_delay": "10min", "summary": "The bedroom is below 55"}, 0, by="adam")
    assert (got["changed"], got["version"], got["by"], got["pending"]) == (True, 1, "adam", False)
    assert got["settings"] == {"low": 55, "on_delay": "10min", "summary": "The bedroom is below 55"} and got["own"]["low"] == 60
    want = {"temperature": {"low": 55, "on_delay": "10min", "holds": True, "silent_after": "6h"}}
    assert s.registry.get("bedroom").setpoints == want
    says = alarm_book(state).classify(asset="bedroom", monitor="limits:temperature", name="x")
    assert says["summary"] == "The bedroom is below 55" and says["class"] == "alarm"
    again = _setups(state)  # after a restart
    assert [r["result"] for r in again.put("lake", {"assets": [WATCHED], "records": [SAYS]})["assets"]] == ["unchanged"]
    colder = WATCHED | {"limits": {"temperature": {"low": 50, "on_delay": "30min"}}}
    again.put("lake", {"assets": [colder], "records": [SAYS]})  # the site says something else now
    r = again.site_alarm(LIMIT)
    assert r["own"]["low"] == 50 and r["settings"]["low"] == 55 and r["settings"]["on_delay"] == "30min"
    got = again.restore_alarm(LIMIT, 1)
    assert got["change"] is None and got["settings"]["low"] == 50 and got["version"] == 2
    assert again.registry.get("bedroom").setpoints == {"temperature": {"low": 50, "on_delay": "30min"}}


def test_the_files_alarms_change_too_and_lattice_is_not_needed(state):
    s = _setups(state)

    def file(fetch: Any) -> LatticeAssets:
        cfg = LatticeAssetConfig(url="http://lattice", assets=[WATCHED])
        return LatticeAssets(cfg, s.registry, s.monitors, fetch=fetch, changes=s.changes_to)

    file(_house()).sync()
    before = s.registry.get("bedroom")
    s.fetch = _down
    assert s.site_alarm(LIMIT)["from"] is None
    assert not s.change_alarm(LIMIT, {"on": False}, 0)["pending"]
    a = s.registry.get("bedroom")
    assert a.setpoints == {"temperature": {"silent_after": "6h"}} and a.status == "active"
    assert a.watching() == {"silent:temperature"} and a.reasons == []
    s.change_alarm(SILENT, {"on": False}, 0)
    a = s.registry.get("bedroom")
    assert a.watching() == set() and a.status == "active" and a.quiet_is_normal and a.reasons == []
    assert [r["result"] for r in file(_house()).sync()] == ["unchanged"]
    assert [r["on"] for r in s.site_alarms()] == [False, False]
    s.restore_alarm(LIMIT, 1)
    s.restore_alarm(SILENT, 1)
    after = s.registry.get("bedroom")
    assert (after.setpoints, after.source, after.tags) == (before.setpoints, before.source, before.tags)


def test_turning_one_off_closes_its_alert_and_tells_nobody_after(state):
    s, sink, src = _setups(state), _Sink(), _Historian()
    s.put("lake", {"assets": [WATCHED], "records": [SAYS]})
    r = Runner(s.registry, s.monitors, src, events=EventLog.from_url(state, sinks=[sink]))
    r.run_once(now=pd.Timestamp("2026-12-20 08:00", tz="UTC"))
    assert [x.transition for x in sink.sent] == ["open"]
    s.change_alarm(LIMIT, {"on": False}, 0)
    r.run_once(now=pd.Timestamp("2026-12-20 09:00", tz="UTC"))
    assert [x.transition for x in sink.sent] == ["open", "close"]
    src.value = 40.0
    r.run_once(now=pd.Timestamp("2026-12-20 10:00", tz="UTC"))
    assert len(sink.sent) == 2


def test_a_forecast_follows_its_limit_and_can_be_off_alone(state):
    s = _setups(state)
    s.put("lake", {"assets": [WATCHED | {"forecast": {"temperature": {"horizon": "6h"}}}]})
    fc = "bedroom:forecast:temperature"
    assert s.site_alarm(fc)["settings"] == {"low": 60, "horizon": "6h", "summary": ""}
    s.change_alarm(LIMIT, {"low": 55}, 0)
    assert s.site_alarm(fc)["settings"]["low"] == 55
    assert s.registry.get("bedroom").source["forecast"]["temperature"]["low"] == 55
    s.change_alarm(LIMIT, {"on": False}, 1)
    assert s.registry.get("bedroom").source["forecast"] == {"temperature": {"horizon": "6h", "low": 60}}
    assert s.change_alarm(fc, {"on_delay": "0min"}, 0, dry_run=True)["changed"]  # at once
    s.change_alarm(fc, {"horizon": "3h"}, 0)
    assert s.registry.get("bedroom").source["forecast"] == {"temperature": {"horizon": "3h", "low": 60}}
    s.change_alarm(fc, {"on": False}, 1)
    assert s.registry.get("bedroom").watching() == {"silent:temperature"} and not any(r["pending"] for r in s.site_alarms())


def test_joined_conditions_can_be_off_and_on_again(state):
    s = _setups(state)
    leaf = {"place": "ha_area=lake/bedroom", "role": "temperature", "low": 40}
    s.put("lake", {"assets": [{"place": "ha_area=lake/bedroom", "id": "cold", "conditions": {"all": [leaf]}}]})
    before = s.registry.get("cold")
    [one] = s.site_alarm("cold:conditions")["readings"]
    assert one["tag"] == before.conditions["all"][0]["tag"] and one["role"] == "temperature" and one["name"]
    s.change_alarm("cold:conditions", {"on": False}, 0)
    a = s.registry.get("cold")
    assert a.conditions is None and a.watching() == set() and a.status == "active"
    assert s.site_alarm("cold:conditions")["conditions"] == before.source["conditions"]
    s.restore_alarm("cold:conditions", 1)
    a = s.registry.get("cold")
    assert (a.conditions, a.tags, a.source) == (before.conditions, before.tags, before.source)


def test_a_change_that_makes_no_sense_or_is_late_is_refused(state):
    s = _setups(state)
    s.put("lake", {"assets": [WATCHED | {"limits": {"temperature": {"low": 60, "high": 80, "silent_after": "6h"}}}]})
    for bad in ({"low": 90}, {"on_delay": "10"}, {"silent_after": "6h"}, {"on_delay": "soon"}, {"low": float("nan")}):
        for dry in (True, False):
            with pytest.raises(ValueError):
                s.change_alarm(LIMIT, bad, 0, dry_run=dry)
    assert s.change_alarm(LIMIT, {"low": 55}, 0, dry_run=True)["changed"] and s.site_alarm(LIMIT)["change"] is None
    with pytest.raises(KeyError):
        s.change_alarm("bedroom:limits:humidity", {"on": False}, 0)
    with pytest.raises(PermissionError):
        s.change_alarm(LIMIT, {"on": False}, 0, by="agent:seer")
    s.change_alarm(LIMIT, {"low": 55}, 0)
    with pytest.raises(Stale):
        s.change_alarm(LIMIT, {"low": 50}, 0)
    assert not s.change_alarm(LIMIT, {"low": 55}, 0)["changed"]  # its answer was lost, so it was sent twice
    s.restore_alarm(LIMIT, 1)
    with pytest.raises(Stale):
        s.change_alarm(LIMIT, {"low": 50}, 1)
    assert s.change_alarm(LIMIT, {"low": 50}, 2)["version"] == 3


def test_a_change_while_a_run_has_the_asset_waits_for_the_next_sync(state, monkeypatch):
    s = _setups(state)
    s.put("lake", {"assets": [WATCHED]})
    monkeypatch.setattr("sigint.setups.CHANGE_WAIT", 0.1)
    with make_store(state).lease("asset/bedroom", owner="a run") as ok:
        assert ok and s.change_alarm(LIMIT, {"on": False}, 0)["pending"]
    s.sync(due_only=True)
    assert not s.site_alarm(LIMIT)["pending"] and s.registry.get("bedroom").watching() == {"silent:temperature"}


def test_one_turned_on_while_a_run_has_its_asset_is_watched_by_the_next_look_at_what_is_due(state, monkeypatch):
    s = _setups(state)
    s.put("lake", {"assets": [WATCHED], "records": [COLD]})
    s.change_alarm(LIMIT, {"on": False}, 0)
    monkeypatch.setattr("sigint.setups.CHANGE_WAIT", 0.1)
    with s.monitors.lease("asset/bedroom") as ok:
        assert ok
        s.restore_alarm(LIMIT, 1)
        assert s.site_alarm(LIMIT)["pending"]
    s.sync(due_only=True)
    assert not s.site_alarm(LIMIT)["pending"] and "limits:temperature" in s.registry.get("bedroom").watching()


def test_the_routes(tmp_path, monkeypatch):
    from sigint.headless import build

    monkeypatch.setenv("LATTICE_URL", "http://lattice")
    monkeypatch.setenv("SIGINT_API_KEY", "k")
    h = build(f"sqlite:///{tmp_path}/s.db")
    h.ops.setups.fetch = _house()
    h.ops.setups.put("lake", {"assets": [WATCHED], "records": [SAYS]})
    c = TestClient(h.app)
    assert c.get("/ops/site-alarms").status_code == 401
    c.headers["X-API-Key"] = "k"
    url = f"/ops/site-alarms/{LIMIT}"
    assert [r["id"] for r in c.get("/ops/site-alarms").json()] == [LIMIT, SILENT] and c.get(url).json()["version"] == 0
    assert c.put(url, json={"on": False}).status_code == 422  # it has to say which version
    assert c.put(f"{url}?version=0", json={"hi": 1}).status_code == 422
    assert c.put(f"{url}?version=0&by=adam", json={"on": False}).json()["by"] == "adam"
    assert c.put(f"{url}?version=0", json={"low": 1}).status_code == 409
    assert c.put(f"{url}?version=1&by=agent:seer", json={"low": 1}).status_code == 403
    assert c.delete(f"{url}?version=1").json()["on"] and c.delete(f"{url[:-1]}?version=1").status_code == 404


def test_a_limit_that_is_off_leaves_its_silence_and_its_forecast_alone(state):
    s = _setups(state)
    s.put("lake", {"assets": [WATCHED | {"forecast": {"temperature": {"horizon": "6h"}}}]})
    s.change_alarm(LIMIT, {"on": False}, 0)
    assert s.change_alarm(SILENT, {"silent_after": "12h"}, 0)["settings"]["silent_after"] == "12h"
    a = s.registry.get("bedroom")
    assert a.setpoints == {"temperature": {"silent_after": "12h"}}
    assert a.source["forecast"] == {"temperature": {"horizon": "6h", "low": 60}}
    assert s.put("lake", {"assets": [WATCHED]})["assets"][0]["result"] == "updated"


def test_one_threshold_of_a_forecast_leaves_the_other(state):
    s = _setups(state)
    band = {"limits": {"temperature": {"low": 60, "high": 80}}, "forecast": {"temperature": {"horizon": "6h"}}}
    s.put("lake", {"assets": [ROOM | band]})
    s.change_alarm("bedroom:forecast:temperature", {"low": 55}, 0)
    assert s.registry.get("bedroom").source["forecast"] == {"temperature": {"horizon": "6h", "low": 55, "high": 80}}


def test_a_change_does_not_bring_back_an_alarm_the_site_took_away(state):
    s = _setups(state)
    s.put("lake", {"assets": [WATCHED]})
    s.change_alarm(LIMIT, {"low": 55}, 0)
    s.change_alarm(SILENT, {"silent_after": "12h"}, 0)
    s.put("lake", {"assets": [ROOM | {"limits": {"temperature": {"silent_after": "6h"}}}]})
    assert s.registry.get("bedroom").setpoints == {"temperature": {"silent_after": "12h"}}
    s.put("lake", {"assets": [ROOM | {"limits": {"temperature": {"low": 60}}}]})
    assert s.registry.get("bedroom").setpoints == {"temperature": {"low": 55}}


def test_what_is_off_has_to_make_sense_too(state):
    s = _setups(state)
    s.put("lake", {"assets": [WATCHED]})
    for bad in ({"low": float("nan")}, {"high": 50}, {"on_delay": "soon"}):
        with pytest.raises(ValueError):
            s.change_alarm(LIMIT, {"on": False} | bad, 0)
    assert s.site_alarm(LIMIT)["version"] == 0


def test_a_change_that_no_longer_fits_gives_way_to_the_site_and_says_so(state):
    s = _setups(state)
    s.put("lake", {"assets": [ROOM | {"limits": {"temperature": {"low": 60}}}]})
    s.change_alarm(LIMIT, {"low": 65}, 0)
    s.put("lake", {"assets": [ROOM | {"limits": {"temperature": {"low": 40, "high": 64}}}]})
    r = s.site_alarm(LIMIT)
    assert (r["settings"]["low"], r["settings"]["high"]) == (40, 64) and "no longer fits" in r["note"]
    assert s.registry.get("bedroom").setpoints == {"temperature": {"low": 40, "high": 64}}


def test_a_sensor_that_only_speaks_up_on_a_change_is_not_stale_with_its_limit_off(state):
    s = _setups(state)
    s.put("lake", {"assets": [WATCHED | {"limits": {"temperature": {"high": 0.5, "holds": True, "silent_after": "30D"}}}]})
    before = s.registry.get("bedroom").quiet_is_normal
    s.change_alarm(LIMIT, {"on": False}, 0)
    assert s.registry.get("bedroom").quiet_is_normal == before is True


def test_putting_a_joined_alarm_back_still_says_what_is_missing(state):
    s = _setups(state)
    at = {"place": "ha_area=lake/bedroom"}
    joined = {"all": [at | {"role": "temperature", "low": 40}, at | {"role": "humidity", "high": 90}]}
    s.put("lake", {"assets": [at | {"id": "cold", "conditions": joined}]})
    before = s.registry.get("cold")
    assert before.status == "review" and before.reasons
    s.change_alarm("cold:conditions", {"on": False}, 0)
    s.restore_alarm("cold:conditions", 1)
    after = s.registry.get("cold")
    assert (after.status, after.reasons, after.units) == ("review", before.reasons, before.units)


def test_another_sites_alarm_of_the_same_id_starts_as_that_site_has_it(state):
    s = _setups(state)
    s.put("lake", {"assets": [WATCHED], "records": [SAYS]})
    book = alarm_book(state)
    s.books = lambda: [book]
    s.change_alarm(LIMIT, {"on": False, "summary": "Mine"}, 0)
    s.remove("lake")
    s.put("cabin", {"assets": [WATCHED], "records": [SAYS]})
    r = s.site_alarm(LIMIT)
    assert (r["on"], r["change"], r["from"]) == (True, None, "cabin") and r["settings"]["summary"] == "Bedroom is below 60"
    assert "limits:temperature" in s.registry.get("bedroom").watching() and r["version"] == 1
    about = {"asset": "bedroom", "monitor": "limits:temperature", "name": "Bedroom"}
    assert s.books()[0].classify(**about)["summary"] == "Bedroom is below 60"  # the book that pages go by, too


def test_an_alarm_without_a_record_says_what_a_person_wrote(state):
    s = _setups(state)
    s.put("lake", {"assets": [WATCHED]})
    s.change_alarm(LIMIT, {"summary": "Bedroom is cold"}, 0)
    assert alarm_book(state).classify(asset="bedroom", monitor="limits:temperature")["summary"] == "Bedroom is cold"
