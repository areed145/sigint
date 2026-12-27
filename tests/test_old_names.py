"""What was saved or sent before the names changed still reads: ``severity`` for an alarm's ``consequence_level``, the classes
``alert`` and ``event`` for ``notice`` and ``log``, and ``source`` and ``kind`` on an alert (areed145/sigint#140)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from sigint.alarm_records import AlarmBook, AlarmRecord, current
from sigint.alerts import Alert
from sigint.assets import AssetRegistry
from sigint.health import _alert_factors
from sigint.setups import Setups, alarm_book, records_of
from sigint.state import MemoryStore

OLD = {"id": "damp", "match": {"monitor": "limits:humidity"}, "summary": "Damp", "severity": "severe", "class": "alert"}


def test_a_file_with_the_old_names_reads_the_same(tmp_path):
    for name, words in (("old", "severity: severe, class: alert"), ("new", "consequence_level: severe, class: notice")):
        (tmp_path / name).write_text(f"records: [{{id: damp, match: {{monitor: '*'}}, {words}, respond_within: 1h}}]")
    old, new = (AlarmBook.load(str(tmp_path / n)).records[0] for n in ("old", "new"))
    assert old == new and (new.cls, new.priority, new.consequence_level) == ("notice", "urgent", "severe")
    assert "severity" not in new.to_dict() and new.to_dict()["class_effective"] == "notice"
    assert AlarmRecord(id="x", klass="event").cls == "log"


def test_both_names_must_agree():
    assert current({"severity": "major", "consequence_level": "major"}) == {"consequence_level": "major"}
    assert current({"severity": None, "consequence_level": "minor"}) == {"consequence_level": "minor"}
    with pytest.raises(ValueError, match="alarm record 'damp'.*differ"):
        records_of("lake", {"records": [OLD | {"consequence_level": "minor"}]})


def test_a_record_can_still_match_on_kind():
    book = AlarmBook([AlarmRecord(id="old", match={"kind": "forecast"}, summary="a {kind}"),
                      AlarmRecord(id="new", match={"detection": "limits"})])
    got = book.classify(asset="a", detection="forecast")
    assert (got["record"], got["summary"]) == ("old", "a forecast")
    assert book.classify(asset="a", detection="limits")["record"] == "new"


def _kept(site: str, **more: Any) -> bytes:
    return json.dumps({"site": site, "at": "2026-12-20T00:00:00Z", "seq": 1, "version": 3, **more}).encode()


def test_a_kept_setup_and_a_kept_alarm_with_the_old_names_still_work(tmp_path):
    url = f"sqlite:///{tmp_path}/s.db"
    s = Setups(url, AssetRegistry(MemoryStore()), MemoryStore(), fetch=lambda *a: {})
    s.store.put("lake", _kept("lake", setup={"assets": [], "records": [OLD]}))
    draft = {"stage": "draft", "summary": "Damp", "severity": "minor", "class": "alert"}
    s.alarm_store.put("alarm:cellar", _kept("alarm:cellar", setup={"assets": [], "records": []}, alarm=draft))
    [record] = [r for r in alarm_book(url).records if r.id == "damp"]
    assert (record.cls, record.consequence_level) == ("notice", "severe")
    shown = s.alarm("cellar")["alarm"]
    assert (shown["class"], shown["consequence_level"], shown["severity"]) == ("notice", "minor", "minor")  # and for old readers
    # the same thing again, in either words or as it was given, changes nothing
    for again in (draft, {k: v for k, v in shown.items() if k != "severity"}, shown):
        assert s.put_alarm("cellar", again)["changed"] is False
    assert s.put("lake", {"assets": [], "records": [OLD]})["changed"] is False
    # what was shown, with one of its two names changed: that is the one that counts
    assert s.put_alarm("cellar", shown | {"severity": "severe"}, version=3)["alarm"]["consequence_level"] == "severe"
    shown = s.alarm("cellar")["alarm"]
    assert s.put_alarm("cellar", shown | {"consequence_level": "minor"}, version=4)["alarm"]["severity"] == "minor"
    with pytest.raises(ValueError, match="differ"):
        s.put_alarm("cellar", shown | {"consequence_level": "major", "severity": "severe"}, version=5)
    kept = s.put_alarm("cellar", draft | {"severity": "major"}, version=5)
    assert kept["changed"] and "severity" not in json.loads(s.alarm_store.get("alarm:cellar"))["alarm"]


def test_an_alert_sends_its_old_names_beside_the_new_ones():
    a = Alert("ev-1", "kitchen", "limits:temperature", "open", "warning", "2026-12-20", None, 1.5, 0.5, "",
              {"asset": "kitchen", "monitor": "limits:temperature"})  # fmt: skip
    sent = a.to_dict()
    assert (sent["asset"], sent["detection"]) == ("kitchen", "limits:temperature")
    assert (sent["source"], sent["kind"]) == ("kitchen / limits:temperature", "limits:temperature")


def test_health_reads_an_alert_kept_with_the_old_names():
    import pandas as pd

    old = {"source": "kitchen", "kind": "drift", "severity": "warning", "transition": "open"}
    new = {"asset": "kitchen", "detection": "drift", "severity": "warning", "transition": "open"}
    weights = {"recent_alert": 1.0, "recent_alert_cap": 5.0}
    one, two = (_alert_factors([x], None, pd.Timedelta("7D"), weights) for x in (old, new))
    assert one == two and one[0].name == "alert: drift"


def test_an_alert_queued_before_the_names_changed_goes_out_with_the_new_one():
    relay = pytest.importorskip("relay")
    from sigint.relay_link import RelayLink, kinds_path

    sent = []

    class Broker(relay.Relay):
        connected = True

        async def publish_envelope(self, env: Any) -> None:
            sent.append(env)

    link = RelayLink([], "lake", relay=Broker("sigint", "lake", registry=relay.Registry.from_paths([kinds_path()])))
    data = {"alert_id": "ev-1", "monitor": "m", "severity": "warning", "class": "alert", "priority": "low"}
    msg = {"id": relay.new_id(), "kind": "sigint.alert.opened", "data": data, "entities": [], "correlation": None}
    try:
        link.run(link.publish(msg))
    finally:
        link._relay = None
        link.close()
    assert (sent[0].data["class"], sent[0].schema_version, sent[0].id) == ("notice", 3, msg["id"])
