"""An alert Relay refuses is set aside where it can be seen, and the ones behind it go out (#81)."""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import threading
import time
from typing import Any

import pytest

from sigint.alarm_records import AlarmBook, AlarmRecord
from sigint.alerts import Alert
from sigint.relay_link import KINDS, Outbox, RelayLink, RelaySink, kinds_path
from sigint.state import make_store

relay = pytest.importorskip("relay")
NATS = shutil.which("nats-server")


class Broker:
    """JetStream as the client sees it: what was stored, and a switch that takes it away."""

    def __init__(self) -> None:
        self.stored: list[tuple[str, dict[str, Any], dict[str, str]]] = []
        self.down = self.no_dead_letters = False

    async def publish(self, subject: str, body: bytes, headers: Any = None, timeout: Any = None) -> None:
        if self.down or (self.no_dead_letters and subject.startswith("relay.dlq.")):
            raise ConnectionError("down")
        self.stored.append((subject, json.loads(body), headers))

    def on(self, prefix: str) -> list[tuple[str, dict[str, Any], dict[str, str]]]:
        return [m for m in self.stored if m[0].startswith(prefix)]


class RealRelay(relay.Relay):
    """Relay's own client and schema check, on a ``Broker``."""

    connected = True

    def __init__(self, broker: Broker) -> None:
        super().__init__("sigint", "lake", registry=relay.Registry.from_paths([kinds_path()]))
        self._js = broker


@pytest.fixture
def broker():
    return Broker()


@pytest.fixture
def sink(broker, tmp_path):
    link = RelayLink([], "lake", relay=RealRelay(broker))
    store = make_store(f"sqlite:///{tmp_path}/s.db", namespace="relay_outbox")
    s = RelaySink(link, Outbox(store), AlarmBook([]), retry_every=3600)
    yield s
    s.close()


def _alert(i: str, tr: str = "open", **kw: Any) -> Alert:
    base: dict[str, Any] = {"id": i, "asset": "kitchen", "detection": "limits:temperature", "transition": tr,
                            "severity": "warning", "start": "2026-12-20 00:00:00", "end": None, "peak_score": 1.5,
                            "threshold": 0.5, "message": "cold",
                            "details": {"asset": "kitchen", "monitor": "limits:temperature", "entities": ["lt-1"]}}
    return Alert(**base | kw)


def _bad(i: str) -> Alert:
    """One the schema refuses: its reading lacks everything but the value."""
    a = _alert(i)
    a.details["reading"] = {"value": 57}
    return a


def test_an_alert_relay_refuses_does_not_hold_up_the_ones_behind_it(sink, broker, caplog):
    broker.down = True
    for a in (_alert("ev-1"), _bad("ev-2"), _alert("ev-3"), _alert("ev-1", "close", end="2026-12-20 02:00:00")):
        with pytest.raises(ConnectionError):
            sink.send(a)
    assert len(sink.outbox.pending()) == 4 and not sink.outbox.set_aside()  # nothing is judged by an outage
    broker.down = False
    with caplog.at_level(logging.ERROR, "sigint.relay"):
        assert sink.flush() == 3
    assert [(s.rpartition(".")[2], m["data"]["alert_id"]) for s, m, _ in broker.on("sigint.")] == [
        ("opened", "ev-1"), ("opened", "ev-3"), ("closed", "ev-1")]
    assert not sink.outbox.pending()
    [kept] = sink.outbox.set_aside()
    assert kept["data"]["alert_id"] == "ev-2" and "'side' is a required property" in kept["why"]
    [line] = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert "ev-2" in line and "kitchen" in line and "'side' is a required property" in line


def test_a_refused_alert_is_a_dead_letter_on_relay(sink, broker):
    with pytest.raises(ValueError, match="set aside"):  # so that whoever sent it hears it did not go out
        sink.send(_bad("ev-2"))
    [(subject, body, headers)] = broker.stored
    assert subject == "relay.dlq.lake.sigint.lake.alert.opened"  # what Relay's console lists, and the site may publish
    assert body["data"]["alert_id"] == "ev-2" and body["kind"] == KINDS["open"] and body["entities"] == ["lt-1"]
    assert headers["Relay-Dlq-Subject"] == "sigint.lake.alert.opened" and headers["Relay-Dlq-Id"] == body["id"]
    assert "'side' is a required property" in headers["Relay-Dlq-Reason"] and "\n" not in headers["Relay-Dlq-Reason"]
    sink.send(_alert("ev-3"))
    assert len(broker.on("relay.dlq.")) == 1  # said once


def test_a_dead_letter_that_did_not_go_out_is_sent_with_the_next_alert(sink, broker):
    broker.no_dead_letters = True
    with pytest.raises(ValueError, match="set aside"):
        sink.send(_bad("ev-2"))
    sink.send(_alert("ev-3"))
    assert [m["data"]["alert_id"] for _, m, _ in broker.stored] == ["ev-3"]
    broker.no_dead_letters = False
    sink.send(_alert("ev-4"))
    assert [m["data"]["alert_id"] for _, m, _ in broker.on("relay.dlq.")] == ["ev-2"]
    assert [a["data"]["alert_id"] for a in sink.outbox.set_aside()] == ["ev-2"]


def test_an_alert_that_cannot_be_put_together_is_set_aside_too(sink, broker, monkeypatch):
    def broken(*a: Any) -> Any:
        raise TypeError("no such thing")

    monkeypatch.setattr("sigint.relay_link.alert_payload", broken)
    with pytest.raises(ValueError, match="no such thing"):
        sink.send(_alert("ev-2"))
    monkeypatch.undo()
    sink.send(_alert("ev-3"))
    assert [m["data"]["alert_id"] for _, m, _ in broker.on("sigint.")] == ["ev-3"]
    [(_, body, _)] = broker.on("relay.dlq.")
    assert body["data"] == {"alert_id": "ev-2", "monitor": "limits:temperature", "asset": "kitchen", "summary": "cold"}


def test_a_failure_that_is_not_the_alerts_own_still_keeps_the_queue(sink, broker, monkeypatch):
    def elsewhere(env: Any) -> None:
        raise relay.RelayError("sigint@lake cannot publish as site 'hewie'")

    monkeypatch.setattr(sink.link._relay, "check", elsewhere)
    with pytest.raises(ConnectionError):
        sink.send(_alert("ev-1"))
    assert len(sink.outbox.pending()) == 1 and not sink.outbox.set_aside()


def test_sinks_say_what_was_set_aside(tmp_path, broker, monkeypatch):
    from sigint.ops import Ops

    url = f"sqlite:///{tmp_path}/s.db"
    monkeypatch.setenv("SIGINT_STATE_URL", url)
    out = Outbox(make_store(url, namespace="relay_outbox"))
    ops = Ops(url, sinks=["relay+nats://127.0.0.1:1?site=lake", "log"])
    assert [s.get("set_aside") for s in ops.sinks()] == [[], None]
    s = RelaySink(RelayLink([], "lake", relay=RealRelay(broker)), out, AlarmBook([]))
    with pytest.raises(ValueError, match="set aside"):
        s.send(_bad("ev-2"))
    s.close()
    [row] = ops.sinks()[0]["set_aside"]
    assert (row["alert_id"], row["asset"], row["kind"]) == ("ev-2", "kitchen", KINDS["open"]) and "side" in row["why"]


@pytest.mark.parametrize(("field", "value"), [
    ("response", 5), ("response", ["Look"]), ("summary", 5), ("cause", {"a": 1}), ("consequence", 1.5), ("id", 7),
    ("respond_within", 30), ("respond_within", "soon"), ("respond_within", "30"), ("respond_within", "-5min"),
    ("summary", "{name.x.y}"), ("consequence_level", 3), ("class", 4), ("match", "limits:*"),
])  # fmt: skip
def test_a_wrong_type_in_an_alarm_record_is_refused_when_the_file_is_read(tmp_path, field, value):
    rec = {"id": "cold", "match": {"monitor": "limits:*"}, "response": "Look", field: value}
    path = tmp_path / "alarms.yaml"
    path.write_text(json.dumps({"records": [{"id": "fine"}, rec]}))
    with pytest.raises(ValueError, match=field) as e:
        AlarmBook.load(str(path))
    assert "alarm record" in str(e.value)


def test_an_unquoted_date_in_an_alarm_record_is_refused(tmp_path):
    path = tmp_path / "a.yaml"
    path.write_text("records:\n  - {id: x, match: {asset: '*'}, response: 2026-12-20}\n")
    with pytest.raises(ValueError, match="response must be text"):
        AlarmBook.load(str(tmp_path / "a.yaml"))


def test_what_an_alarm_record_leaves_empty_is_still_fine(tmp_path):
    path = tmp_path / "a.yaml"
    path.write_text("records:\n  - {id: x, match: {asset: '*'}, cause:, summary:, response:, respond_within: 1h}\n")
    [r] = AlarmBook.load(str(tmp_path / "a.yaml")).records
    assert (r.cause, r.summary, r.response, r.cls, r.respond_within_s) == ("", "", "", "notice", 3600)
    assert AlarmRecord(id="y").respond_within_s is None


@pytest.mark.skipif(NATS is None, reason="nats-server not on PATH")
def test_a_refused_alert_reaches_a_real_dead_letter_stream(tmp_path, monkeypatch):
    import asyncio
    import socket

    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        port = so.getsockname()[1]
    proc = subprocess.Popen([str(NATS), "-js", "-p", str(port), "-sd", str(tmp_path / "js")],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(0.5)

        async def on_server(streams: bool) -> list[tuple[str, Any]]:
            async with relay.Relay("relay", "lake", servers=f"nats://127.0.0.1:{port}") as r:
                if streams:
                    await r.js.add_stream(name="DLQ_LAKE", subjects=["relay.dlq.lake.>"])
                    await r.js.add_stream(name="SITE", subjects=["sigint.lake.*.*"])
                    return []
                got = []
                for name in ("SITE", "DLQ_LAKE"):
                    n = (await r.js.stream_info(name)).state.messages
                    got += [(m.subject, dict(m.headers or {})) for i in range(n) for m in [await r.js.get_msg(name, i + 1)]]
                return got

        asyncio.run(on_server(True))
        monkeypatch.setenv("SIGINT_STATE_URL", f"sqlite:///{tmp_path}/s.db")
        sink = RelaySink.from_url(f"relay+nats://127.0.0.1:{port}?site=lake&labels=off")
        with pytest.raises(ValueError, match="set aside"):
            sink.send(_bad("ev-2"))
        sink.send(_alert("ev-3"))
        sink.close()
        [good, dead] = asyncio.run(on_server(False))
        assert good[0] == "sigint.lake.alert.opened" and dead[0] == "relay.dlq.lake.sigint.lake.alert.opened"
        assert "required property" in dead[1]["Relay-Dlq-Reason"]
    finally:
        proc.terminate()
        proc.wait(5)


def test_an_alert_is_kept_when_the_state_store_fails_as_it_is_put_together(sink, broker):
    calls = []

    def locked(asset: str) -> None:
        calls.append(asset)
        if len(calls) == 1:
            raise OSError("database is locked")

    sink.book.owner = locked
    with pytest.raises(OSError):
        sink.send(_alert("ev-1"))
    sink.send(_alert("ev-2"))
    assert [m["data"]["alert_id"] for _, m, _ in broker.stored] == ["ev-1", "ev-2"]


def test_one_that_cannot_be_put_together_is_kept_when_the_state_store_fails(sink, broker, monkeypatch, caplog):
    put = sink.outbox.store.put
    monkeypatch.setattr("sigint.relay_link.alert_payload", lambda *a: [][0])

    def locked(*a: Any) -> None:
        raise OSError("database is locked")

    monkeypatch.setattr(sink.outbox.store, "put", locked)
    with pytest.raises(OSError):
        sink.send(_alert("ev-1"))
    assert not [r for r in caplog.records if "NOT sent" in r.getMessage()]  # not said until it is so
    monkeypatch.setattr(sink.outbox.store, "put", put)
    sink.flush()
    assert [m["data"]["alert_id"] for m in sink.outbox.set_aside()] == ["ev-1"]


def test_an_alert_too_large_for_relay_is_set_aside(sink, broker):
    with pytest.raises(ValueError, match="larger than Relay takes"):
        sink.send(_alert("ev-1", message="x" * 1_000_001))
    [(subject, body, _)] = broker.stored
    assert subject.startswith("relay.dlq.") and body["data"] == {"alert_id": "ev-1"}


def test_a_summary_can_name_an_entity_that_an_asset_lacks(sink, broker):
    sink.book.records.append(AlarmRecord(id="r", match={"asset": "*"}, summary="{name} {entity:>3}|"))
    a = _alert("ev-1")
    a.details["entities"] = []
    sink.send(a)
    assert broker.stored[0][1]["data"]["summary"] == "kitchen    |"


@pytest.mark.parametrize("way", ["serve", "once"])
def test_a_wrong_alarms_file_stops_sigint_at_start_whatever_its_sinks(tmp_path, monkeypatch, way):
    from sigint import headless

    (tmp_path / "a.yaml").write_text("records: [{id: x, match: {asset: '*'}, response: 5}]")
    monkeypatch.setenv("SIGINT_ALARMS", str(tmp_path / "a.yaml"))
    monkeypatch.setenv("SIGINT_STATE_URL", f"sqlite:///{tmp_path}/s.db")
    url, sinks = f"sqlite:///{tmp_path}/s.db", [f"jsonl:{tmp_path}/out.jsonl"]
    with pytest.raises(ValueError, match="response must be text"):
        if way == "serve":
            headless.build(url, "influx+http://127.0.0.1:1?org=h&bucket=r", sinks=sinks)
        else:
            headless.once(url, "influx+http://127.0.0.1:1?org=h&bucket=r", sinks=sinks)


def test_an_alarm_kept_with_a_false_field_still_lists():
    assert AlarmRecord.from_dict({"id": "x", "response": False, "cause": 0}).response == ""


# -- what was waiting when Sigint stopped (#95) --------------------------------------------------------------------
def _until(done: Any, wait: float = 5.0) -> bool:
    end = time.time() + wait
    while not done() and time.time() < end:
        time.sleep(0.02)
    return bool(done())


def _serve(tmp_path: Any, monkeypatch: Any, sink: RelaySink) -> Any:
    """Sigint as ``sigint serve`` builds it, with ``sink``, and nothing to watch."""
    from sigint import alerts, headless

    (tmp_path / "d.csv").write_text("timestamp,x\n2026-01-01,1.0\n")
    monkeypatch.setattr(alerts, "load_sinks", lambda *a, **kw: [("relay", sink)])
    sink.labels = False
    monkeypatch.setattr(sink, "watch_sites", lambda f: None)
    monkeypatch.setattr(sink, "watch_modes", lambda f: None)
    return headless.build(f"sqlite:///{tmp_path}/s.db", source=f"file:{tmp_path}/d.csv")


def _left_waiting(sink: RelaySink, broker: Broker) -> None:
    """Two alerts that a Sigint which then stopped couldn't send."""
    broker.down = True
    for a in (_alert("ev-1"), _alert("ev-2")):
        sink._queue(relay.new_id(), a)
    assert sink.flush() == 0 and len(sink.outbox.pending()) == 2


def test_alerts_that_waited_through_a_restart_go_out_at_start(sink, broker, tmp_path, monkeypatch):
    _left_waiting(sink, broker)
    broker.down = False
    h = _serve(tmp_path, monkeypatch, sink)
    assert not broker.stored  # nothing runs until it starts
    h.start(max_runs=0)
    try:
        assert _until(lambda: len(broker.stored) == 2)
        assert [m["data"]["alert_id"] for _, m, _ in broker.stored] == ["ev-1", "ev-2"]
    finally:
        h.close()


def test_they_are_tried_again_when_relay_is_down_at_start(sink, broker, tmp_path, monkeypatch):
    _left_waiting(sink, broker)
    sink.retry_every = 0.05
    h = _serve(tmp_path, monkeypatch, sink)
    h.start(max_runs=0)
    try:
        time.sleep(0.2)
        assert len(sink.outbox.pending()) == 2
        broker.down = False
        assert _until(lambda: not sink.outbox.pending())
        assert [m["data"]["alert_id"] for _, m, _ in broker.stored] == ["ev-1", "ev-2"]
    finally:
        h.close()


def test_one_pass_sends_what_waited_too(sink, broker, tmp_path, monkeypatch):
    from sigint import headless

    _left_waiting(sink, broker)
    broker.down = False
    _serve(tmp_path, monkeypatch, sink)
    headless.once(f"sqlite:///{tmp_path}/s.db", f"file:{tmp_path}/d.csv")
    assert [m["data"]["alert_id"] for _, m, _ in broker.stored] == ["ev-1", "ev-2"]  # before it returns


def test_an_alert_queued_as_the_retries_end_is_still_retried(sink, broker, monkeypatch):
    """The retry thread saw an empty queue and is about to end when another alert can't be sent."""
    sink.retry_every = 0.05
    pending, ending = sink.outbox.pending, []

    def seen() -> list[Any]:
        got = pending()
        if not got and not ending and threading.current_thread().name == "sigint-relay-retry":
            ending.append(threading.Thread(target=late))
            ending[0].start()
            time.sleep(0.3)  # long enough for the alert to be queued and refused by the outage
        return got

    def late() -> None:
        broker.down = True
        with pytest.raises(ConnectionError):
            sink.send(_alert("ev-2"))

    broker.down = True
    with pytest.raises(ConnectionError):
        sink.send(_alert("ev-1"))
    monkeypatch.setattr(sink.outbox, "pending", seen)
    broker.down = False
    assert _until(lambda: bool(ending))
    ending[0].join(5)
    broker.down = False
    assert _until(lambda: [m["data"]["alert_id"] for _, m, _ in broker.stored] == ["ev-1", "ev-2"])


def test_retries_start_again_after_a_thread_could_not_be_made(sink, broker, monkeypatch):
    sink.retry_every = 0.05
    _left_waiting(sink, broker)

    def full(self: Any) -> None:
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as m:
        m.setattr(threading.Thread, "start", full)
        with pytest.raises(RuntimeError):
            sink.resume()
    broker.down = False
    sink.resume()
    assert _until(lambda: not sink.outbox.pending())
