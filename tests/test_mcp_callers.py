"""Who may do what through the MCP server over HTTP (#89): the same callers as the REST service."""

from __future__ import annotations

import json
from typing import Any

import pytest

pytest.importorskip("mcp")
pytest.importorskip("fastapi")
pytest.importorskip("jwt")

from starlette.testclient import TestClient  # noqa: E402
from test_callers import CALLERS, SIGN_IN, bear, provider, signed  # noqa: E402

from sigint.service.callers import Access, Door  # noqa: E402
from sigint.service.core import MonitorService  # noqa: E402
from sigint.service.mcp_server import build_server, http_app, main  # noqa: E402

NEW = {"series_id": "p1", "pipeline": {"detector": "robust_z"}}
SPAN = {"series_id": "p1", "start": "2026-01-01", "end": "2026-01-02"}
CHANGES = {"create_monitor": NEW | {"replace": True}, "process_monitor": {"series_id": "p1", "data": {"records": []}},
           "label_event": SPAN | {"label": "false"}, "add_maintenance_window": SPAN, "delete_monitor": {"series_id": "p1"}}
READS = ["list_detectors", "profile_data", "detect_anomalies", "monitor_info", "forecast_setpoint", "assess_control_loop",
         "discover_process", "infer_running_condition", "qc_tag_mapping", "virtual_well_tests", "remaining_life",
         "analyze_alarm_floods", "deferment_accounting", "instrument_air", "batch_compare", "entity_health", "alarm_system_kpis",
         "list_asset_templates", "monitor_drift", "shadow_report", "list_monitors",
         "list_projects", "list_events", "event_info", "explain_event", "list_alarms", "alarm_info", "list_site_alarms",
         "list_document_limits", "list_waiting_changes"]
ASKS = ["ask_alarm_change"]  # changes nothing until people agree (test_second_person)
HELLO = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}


class Client:
    """One MCP session, whose every request can carry a token of its own."""

    def __init__(self, http: TestClient) -> None:
        self.http, self.session = http, {}

    def post(self, method: str, params: dict[str, Any], who: dict[str, str]) -> Any:
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        return self.http.post("/mcp", json=body, headers={"Accept": "application/json, text/event-stream"} | self.session | who)

    def call(self, tool: str, args: dict[str, Any], who: dict[str, str]) -> tuple[bool, str]:
        """Whether it was done, and what the tool said."""
        if not self.session:
            r = self.post("initialize", HELLO, who)
            assert r.status_code == 200, r.text
            self.session = {"Mcp-Session-Id": r.headers["mcp-session-id"]}
        r = self.post("tools/call", {"name": tool, "arguments": args}, who)
        assert r.status_code == 200, r.text
        [line] = [x[5:] for x in r.text.splitlines() if x.startswith("data:") and x[5:].strip()]
        got = json.loads(line)["result"]
        return not got.get("isError"), " ".join(c["text"] for c in got["content"])


@pytest.fixture
def serve(monkeypatch):
    monkeypatch.setenv("SEER", "s33r")
    monkeypatch.delenv("SIGINT_API_KEY", raising=False)
    monkeypatch.delenv("SIGINT_ACCESS", raising=False)
    svc = MonitorService("memory://")
    open_: list[TestClient] = []

    def make(access: dict[str, Any] | None = None, get: Any = provider) -> Client:
        door = Door(Access.model_validate(access if access is not None else {"callers": CALLERS}), get)
        http = TestClient(http_app(build_server(svc), door=door), base_url="http://127.0.0.1:8001")
        http.__enter__()
        open_.append(http)
        return Client(http)

    make.svc = svc  # type: ignore[attr-defined]
    yield make
    for http in open_:
        http.__exit__(None, None, None)


def test_a_request_without_a_good_token_gets_nothing(serve):
    c = serve()
    for who in ({}, bear("junk"), {"X-API-Key": "junk"}):
        r = c.post("initialize", HELLO, who)
        assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    ok, _ = c.call("list_monitors", {}, {"X-API-Key": "s33r"})
    assert ok
    assert c.post("tools/call", {"name": "list_monitors", "arguments": {}}, {}).status_code == 401  # nor in an open session


def test_an_agent_reads_and_changes_no_monitor(serve):
    c = serve()
    serve.svc.create("p1", NEW["pipeline"], None, None, False)
    for who, why in ((bear("s33r"), "is an agent"), (bear("w4ll"), "may only read")):
        assert c.call("list_monitors", {}, who) == (True, "p1")
        for tool, args in CHANGES.items():
            ok, said = c.call(tool, args, who)
            assert not ok and why in said, (tool, said)
    assert serve.svc.list() == ["p1"]


def test_every_tool_that_changes_a_monitor_asks(serve):
    """A new tool belongs in ``READS``, ``ASKS`` or ``CHANGES``, and the test above tries each of ``CHANGES``."""
    import anyio

    names = [t.name for t in anyio.run(build_server(serve.svc).list_tools)]
    assert sorted(names) == sorted([*READS, *ASKS, *CHANGES])


@pytest.mark.parametrize("transport, path", [("streamable-http", "/mcp"), ("sse", "/sse")])
def test_the_command_asks_over_both_transports(serve, monkeypatch, tmp_path, transport, path):
    import uvicorn

    access = tmp_path / "access.yaml"
    access.write_text("callers: [{name: 'agent:seer', token: s33r}]")
    monkeypatch.setenv("SIGINT_ACCESS", str(access))
    monkeypatch.setenv("SIGINT_STATE_URL", "memory://")
    ran: list[Any] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: ran.append(app))
    main(transport)
    with TestClient(ran[0], base_url="http://127.0.0.1:8001") as http:
        assert http.get(path).status_code == http.post("/messages/", json={}).status_code == 401
        assert http.post("/messages/", json={}, headers=bear("s33r")).status_code in (400, 404)  # let in, with no session


def test_each_call_is_judged_by_its_own_token(serve):
    c = serve()
    assert c.call("create_monitor", NEW, bear("c0nn"))[0]
    ok, said = c.call("delete_monitor", {"series_id": "p1"}, bear("s33r"))  # in the session that service:conn opened
    assert not ok and "agent:seer is an agent" in said
    assert c.call("delete_monitor", {"series_id": "p1"}, bear("c0nn")) == (True, "deleted p1")


def test_a_person_and_the_shared_key(serve, monkeypatch):
    monkeypatch.setenv("SIGINT_API_KEY", "shared")
    c = serve({"callers": CALLERS, "sign_in": SIGN_IN})
    assert c.call("create_monitor", NEW, bear(signed()))[0]
    ok, said = c.call("delete_monitor", {"series_id": "p1"}, {"X-API-Key": "shared"})
    assert not ok and "may only read" in said
    r = c.post("initialize", HELLO, bear(signed(exp=1)))
    assert r.status_code == 401 and "not accepted" in r.json()["detail"]

    def down(url: str, timeout: float) -> Any:
        raise OSError("down")

    assert serve({"sign_in": SIGN_IN}, down).post("initialize", HELLO, bear(signed())).status_code == 503


def test_with_nobody_set_up_it_is_open_as_the_service_is(serve):
    c = serve({})
    assert c.call("create_monitor", NEW, {})[0]
    assert serve.svc.list() == ["p1"]


def test_a_server_run_without_the_guard_only_reads(serve):
    with TestClient(build_server(serve.svc).streamable_http_app(), base_url="http://127.0.0.1:8001") as http:
        c = Client(http)
        assert c.call("list_monitors", {}, {})[0]
        ok, said = c.call("create_monitor", NEW, {})
        assert not ok and "may only read" in said
