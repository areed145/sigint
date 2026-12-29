"""Who is asking, and what an agent may not do (areed145/relay#222)."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest
from test_alarm_stages import soon
from test_setups import _setups
from test_single_alarms import DAMP, state  # noqa: F401

pytest.importorskip("fastapi")
jwt = pytest.importorskip("jwt")

from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from jwt.algorithms import RSAAlgorithm  # noqa: E402

from sigint.console import no_password  # noqa: E402
from sigint.id_token import ProviderDown, SignInError  # noqa: E402
from sigint.ops import Ops  # noqa: E402
from sigint.service.app import create_app, exposure_warning  # noqa: E402
from sigint.service.callers import Access, Door  # noqa: E402
from sigint.service.ops_api import ops_router  # noqa: E402
from sigint.setups import Setups  # noqa: E402

ISSUER = "https://id.example.net"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER = rsa.generate_private_key(public_exponent=65537, key_size=2048)
CALLERS = [
    {"name": "agent:seer", "token": "${SEER}"},
    {"name": "service:conn", "token": "c0nn", "may": ["work", "setup"]},
    {"name": "service:wall", "token": "w4ll", "may": []},
]
SIGN_IN = {"issuer": ISSUER, "audience": ["conn"], "roles": {"house": ["ops"]}, "setup": ["ops"]}


def signed(name: str | None = "bea", key: Any = KEY, kid: str = "k1", **over: Any) -> str:
    t = int(time.time())
    claims = {"iss": ISSUER, "aud": "conn", "sub": "1", "iat": t, "exp": t + 3600, "preferred_username": name,
              "groups": ["house"]} | over  # fmt: skip
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, key, algorithm="RS256", headers={"kid": kid})


def provider(url: str, timeout: float) -> Any:
    if url.endswith("openid-configuration"):
        return {"issuer": ISSUER, "jwks_uri": f"{ISSUER}/keys"}
    return {"keys": [json.loads(RSAAlgorithm.to_jwk(KEY.public_key())) | {"kid": "k1"}, {"kty": "AKP", "kid": "new"}]}


def bear(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def client(state, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SEER", "s33r")
    monkeypatch.setenv("SIGINT_API_KEY", "shared")
    monkeypatch.setenv("SIGINT_STATE_URL", state)

    def make(access: dict[str, Any] | None = None, get: Any = provider) -> TestClient:
        known = Access.model_validate(access if access is not None else {"callers": CALLERS})
        app: FastAPI = create_app(access=Access())
        app.state.door = Door(known, get)
        ops = Ops(state)
        ops.setups = _setups(state)
        app.include_router(ops_router(ops))
        c = TestClient(app)
        c.ops = ops
        return c

    return make


def test_an_alarm_says_who_saved_it_and_an_agent_only_drafts(client):
    c, seer, conn, url = client(), bear("s33r"), bear("c0nn"), "/ops/alarms/hot"
    trial = DAMP | {"stage": "trial", "trial_until": soon()}
    for body in (DAMP, trial):
        r = c.put(url, json=body, headers=seer)
        assert r.status_code == 403 and "may only change a draft" in r.json()["detail"]
    assert c.get("/ops/alarms", headers=seer).json() == []
    got = c.put(url, json=DAMP | {"stage": "draft"}, headers=seer).json()
    assert (got["by"], got["version"]) == ("agent:seer", 1)
    got = c.put(f"{url}?version=1", json=trial, headers=conn).json()
    assert (got["by"], got["stage"]) == ("service:conn", "trial")
    # nor may it stop a trial that a person started, by the alarm or by what it watches
    assert c.put(f"{url}?version=2", json=DAMP | {"stage": "draft"}, headers=seer).status_code == 403
    assert c.delete(f"{url}?version=2", headers=seer).status_code == 403
    on = f"/ops/assets/{got['asset']}"
    assert c.post(f"{on}/status", json={"status": "paused"}, headers=seer).status_code == 403
    assert c.delete(on, headers=seer).status_code == 403
    assert c.post(f"{on}/monitors/m/threshold", json={"value": 1e9}, headers=seer).status_code == 403
    assert c.delete(f"{url}?version=2", headers=conn).status_code == 200


def test_reading_opens_no_file_and_an_agent_onboards_nothing(client, tmp_path):
    c, wall, seer = client(), bear("w4ll"), bear("s33r")
    secret = tmp_path / ".env"
    secret.write_text("A=1\nSIGINT_API_KEY=supersecret\n")
    for who in (wall, seer):
        for path in ("explore", "explore/tune", "view/explore"):
            r = c.get(f"/ops/{path}", params={"target": f"file:{secret}"}, headers=who)
            assert r.status_code == 403 and "supersecret" not in r.text
    for path, body in (("onboard", {"source": "x"}), ("onboard/plan", {"source": "x"}), ("onboard/p/fit", {}),
                       ("onboard/p/replan", {"asset": "a"}), ("sinks/test", {})):  # fmt: skip
        assert c.post(f"/ops/{path}", json=body, headers=seer).status_code == 403


def test_a_socket_needs_someone_who_may_change_a_monitor(client):
    from starlette.websockets import WebSocketDisconnect

    c = client({"callers": CALLERS, "sign_in": SIGN_IN})
    for token in ("c0nn", signed()):
        with c.websocket_connect("/monitors/x/ws", headers=bear(token)):
            pass
    for token in ("w4ll", "s33r", "shared", "junk"):
        with pytest.raises(WebSocketDisconnect), c.websocket_connect("/monitors/x/ws", headers=bear(token)):
            pass


def test_an_agent_cant_quiet_an_alarm_by_its_monitor(client):
    from starlette.websockets import WebSocketDisconnect

    c, seer, conn = client(), bear("s33r"), bear("c0nn")
    c.put("/ops/alarms/hot", json=DAMP, headers=conn)
    [m] = [m["monitor_id"] for m in c.get("/ops/assets/alarm-hot", headers=seer).json()["monitors"]]
    new = {"series_id": "x", "pipeline": {"detector": "robust_z"}, "replace": True}
    for method, path in [(r.methods, r.path) for r in c.app.routes if getattr(r, "methods", None) and "/monitors" in r.path]:
        for verb in method - {"GET", "HEAD"}:
            if path.startswith("/monitors"):
                assert c.request(verb, path.replace("{series_id:path}", m), json=new, headers=seer).status_code == 403, path
    with pytest.raises(WebSocketDisconnect), c.websocket_connect(f"/monitors/{m}/ws", headers=seer):
        pass
    assert c.get("/monitors", headers=seer).status_code == 200
    assert c.delete(f"/monitors/{m}", headers=conn).status_code == 204


def test_a_source_is_shown_without_its_secrets():
    assert no_password("influx+http://me:pw@db:8086/x?org=a&token=abc&q=1") == "influx+http://db:8086/x?org=a&token=…&q=1"


def test_a_name_that_is_only_given(client):
    c, url = client(), "/ops/alarms/hot"
    c.headers["X-API-Key"] = "shared"
    assert c.put(f"{url}?by=agent:seer", json=DAMP).status_code == 403  # taken at its word
    assert c.put(f"{url}?by=adam", json=DAMP).json()["by"] == "adam"
    assert c.put(f"{url}?by=bea&version=1", json=DAMP).json()["by"] == "adam"  # the same again changes nothing
    assert c.put(f"{url}?by=adam", json=DAMP, headers=bear("c0nn") | {"X-API-Key": "c0nn"}).status_code == 403
    assert c.put("/ops/setups/lake?by=agent:seer", json={}).status_code == 403
    assert c.delete("/ops/setups/lake?by=agent:seer").status_code == 403


def test_what_each_caller_may_do(client, state):  # noqa: F811
    c = client()
    assert c.get("/ops/alarms").status_code == 401 and c.get("/ops/alarms", headers=bear("no")).status_code == 401
    wall, seer = bear("w4ll"), bear("s33r")
    assert c.get("/ops/alarms", headers=wall).status_code == 200
    for ask in ("/ops/sinks/test", "/monitors/m/labels"):
        assert "may only read" in c.post(ask, json={}, headers=wall).json()["detail"]
    assert c.put("/ops/alarms/hot", json=DAMP | {"stage": "draft"}, headers=wall).status_code == 403
    assert c.put("/ops/setups/lake", json={}, headers=seer).status_code == 403
    assert c.put("/ops/setups/lake", json={}, headers=bear("c0nn")).status_code == 200
    assert _setups(state).get("lake").by == "service:conn"


def test_people_sign_in(client):
    c, url = client({"sign_in": SIGN_IN}), "/ops/alarms/hot"
    assert c.get("/ops/alarms", headers={"X-API-Key": "shared"}).status_code == 200
    r = c.put(url, json=DAMP, headers={"X-API-Key": "shared"})
    assert r.status_code == 403 and "shared key may only read" in r.json()["detail"]
    r = c.put(url, json=DAMP, headers=bear(signed(groups=["guests"])))
    assert r.status_code == 403 and "bea may only change a draft" in r.json()["detail"]
    assert c.put(url, json=DAMP | {"stage": "draft"}, headers=bear(signed(groups=["guests"]))).json()["by"] == "bea"
    assert c.put(f"{url}?version=1", json=DAMP, headers=bear(signed("adam"))).json()["by"] == "adam"
    bad = [signed(key=OTHER), signed(aud="x"), signed(iss="https://else.net"), signed(None), signed("agent:seer"),
           signed(exp=1), signed(kid="k9"), "junk"]  # fmt: skip
    assert {c.get("/ops/alarms", headers=bear(t)).status_code for t in bad} == {401}


def test_a_provider_that_is_down_is_not_a_bad_sign_in(client):
    def down(url: str, timeout: float) -> Any:
        raise OSError("down")

    c = client({"sign_in": SIGN_IN, "callers": CALLERS}, down)
    assert c.get("/ops/alarms", headers=bear(signed())).status_code == 503
    assert c.get("/ops/alarms", headers=bear("s33r")).status_code == 200
    door = Door(Access.model_validate({"sign_in": SIGN_IN}), down)
    with pytest.raises(ProviderDown):
        door.who(signed())
    with pytest.raises(SignInError):
        door.who("junk")


@pytest.mark.parametrize("callers", [
    [{"name": "agent:seer", "token": "t", "may": ["setup"]}],
    [{"name": "a", "token": "t"}, {"name": "b", "token": "t"}],
    [{"name": "a"}, {"name": "a"}],
    [{"name": " ", "token": "t"}],
    [{"name": "a", "tokens": "t"}],
])  # fmt: skip
def test_a_file_that_cant_be_right_is_refused(callers):
    with pytest.raises(ValueError):
        Access.model_validate({"callers": callers})


@pytest.mark.parametrize("token", ["hunter2-${SEER}", "${SEER}-hunter2", "${SEER:-hunter2}"])
def test_a_token_with_text_around_its_variable_is_refused(tmp_path, monkeypatch, token):
    monkeypatch.delenv("SEER", raising=False)
    path = tmp_path / "access.yaml"
    path.write_text(f'callers: [{{name: "agent:seer", token: "{token}"}}]')
    with pytest.raises(ValueError, match="has to be the whole value") as e:
        Access.load(str(path))
    assert "hunter2" not in str(e.value) and "token" in str(e.value)


def test_the_file_and_what_has_no_token(tmp_path, monkeypatch):
    monkeypatch.delenv("SIGINT_API_KEY", raising=False)
    monkeypatch.delenv("SEER", raising=False)
    path = tmp_path / "access.yaml"
    path.write_text('callers: [{name: "agent:seer", token: "${SEER}"}]')
    monkeypatch.setenv("SIGINT_ACCESS", str(path))
    door = Door(Access.load())
    assert not door.open and door.who("") is None and door.who("${SEER}") is None
    assert exposure_warning("0.0.0.0") is None
    path.write_text("")
    assert Door(Access.load()).open and "no SIGINT_API_KEY" in exposure_warning("0.0.0.0")
    monkeypatch.delenv("SIGINT_ACCESS")
    assert Door(Access.load()).open


def test_what_a_newer_sigint_kept_can_still_be_read(state):  # noqa: F811
    s = _setups(state)
    s.put_alarm("hot", DAMP, by="adam")
    raw = json.loads(s.alarm_store.get("alarm:hot"))
    s.alarm_store.put("alarm:hot", json.dumps(raw | {"later": 1}).encode())
    assert Setups(state, s.registry, s.monitors).alarm("hot")["by"] == "adam"
