"""A caller for exercises sets up its own sites, and does nothing else (areed145/sigint#201)."""

from __future__ import annotations

import re
from typing import Any

import pytest
from test_callers import CALLERS, bear, client  # noqa: F401
from test_setups import COLD, ROOM
from test_single_alarms import state  # noqa: F401

from sigint.service.callers import Access, Door

ONBOARD = {"name": "service:onboard", "token": "0nb", "may": ["setup"], "exercises": ["field", "harbor"]}
FIELD: dict[str, Any] = {"namespace": "field", "exercise": True, "historian": "practice", "assets": [], "records": []}


@pytest.fixture
def c(client: Any) -> Any:  # noqa: F811
    c = client({"callers": [*CALLERS, ONBOARD, {"name": "service:setup", "token": "s", "may": ["setup"]}]})
    c.ops.setups.historians = {"practice"}
    assert c.put("/ops/setups/lake", json={"assets": [ROOM], "records": [COLD]}, headers=bear("s")).status_code == 200
    return c


def test_it_sets_up_its_own(c: Any) -> None:
    me = bear("0nb")
    assert c.put("/ops/setups/field?dry_run=true", json=FIELD, headers=me).status_code == 200
    assert c.get("/ops/setups/field", headers=me).status_code == 404
    r = c.put("/ops/setups/field", json=FIELD, headers=me)
    assert r.status_code == 200, r.text
    assert c.get("/ops/setups/field", headers=me).json()["by"] == "service:onboard"
    assert c.delete("/ops/setups/field", headers=me).status_code == 200


@pytest.mark.parametrize(("site", "change", "why"), [
    ("lake", {}, "not for lake"),
    ("hewie", {}, "not for hewie"),
    ("field", {"exercise": False}, "isn't one's"),
    ("field", {"namespace": "home"}, "another site's project"),
    ("field", {"namespace": "house"}, "another site's project"),
    ("field", {"historian": None}, "which historian"),
    ("field", {"assets": [ROOM | {"id": "x", "site": "lake"}]}, "not for lake"),
])  # fmt: skip
def test_it_sets_up_nothing_real(c: Any, site: str, change: dict[str, Any], why: str) -> None:
    c.put("/ops/setups/cabin", json={"namespace": "house"}, headers=bear("s"))
    for dry in ("", "?dry_run=true"):
        r = c.put(f"/ops/setups/{site}{dry}", json=FIELD | change, headers=bear("0nb"))
        assert r.status_code == 403 and why in r.json()["detail"], r.text


def test_a_site_that_is_real_stays_so(c: Any) -> None:
    assert c.put("/ops/setups/harbor", json={"namespace": "port"}, headers=bear("s")).status_code == 200
    me = bear("0nb")
    assert c.get("/ops/setups/harbor", headers=me).status_code == 404
    assert c.delete("/ops/setups/harbor", headers=me).status_code == 404
    assert c.put("/ops/setups/harbor", json=FIELD | {"namespace": "air"}, headers=me).status_code == 403


def test_a_refusal_doesnt_say_who_has_an_id(c: Any) -> None:
    for change in ({"assets": [ROOM | {"id": "bedroom"}]}, {"records": [COLD]}):
        r = c.put("/ops/setups/field", json=FIELD | change, headers=bear("0nb"))
        assert r.status_code == 409 and "lake" not in r.text and "log says which" in r.text


def test_it_reaches_nothing_else(c: Any) -> None:
    for route in c.app.routes:
        path = getattr(route, "path", "")
        if not path.startswith(("/ops", "/monitors")) or path == "/ops/setups/{site}":
            continue
        for how in (getattr(route, "methods", None) or set()) - {"HEAD"}:
            url = re.sub(r"\{[^}]+\}", "bedroom", path)
            assert c.request(how, url, headers=bear("0nb")).status_code == 403, (how, path)


def test_another_door_doesnt_know_it() -> None:
    door = Door(Access.model_validate({"callers": [ONBOARD]}))
    assert door.who("0nb") is None and door.who("0nb", practice=True) is not None


@pytest.mark.parametrize("may", [None, [], ["work", "setup"]])
def test_it_may_only_set_up(may: Any) -> None:
    with pytest.raises(ValueError, match="only set up"):
        Access.model_validate({"callers": [ONBOARD | {"may": may}]})
