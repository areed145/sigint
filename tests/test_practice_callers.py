"""A caller for exercises sets up its own sites, and does nothing else (areed145/sigint#201)."""

from __future__ import annotations

import re
from typing import Any

import pytest
from test_callers import CALLERS, bear, client  # noqa: F401
from test_ops_os import _house
from test_setups import COLD, ROOM, _setups
from test_single_alarms import state  # noqa: F401

from sigint.service.callers import Access, Door

ONBOARD = {"name": "service:onboard", "token": "0nb", "may": ["setup"], "exercises": ["field", "harbor"]}
FIELD: dict[str, Any] = {"namespace": "field", "exercise": True, "historian": "practice", "assets": [], "records": []}


@pytest.fixture
def c(client: Any) -> Any:  # noqa: F811
    c = client({"callers": [*CALLERS, ONBOARD, {"name": "service:setup", "token": "s", "may": ["setup"]}]})
    c.ops.setups.historians = {"practice", "homes"}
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
    ("field", {"historian": "homes"}, "isn't a historian of one"),
    ("field", {"historian": "nowhere"}, "isn't a historian of one"),
    ("field", {"assets": [ROOM | {"id": "x", "site": "lake"}]}, "lake isn't one it may speak for"),
])  # fmt: skip
def test_it_sets_up_nothing_real(c: Any, site: str, change: dict[str, Any], why: str) -> None:
    c.put("/ops/setups/cabin", json={"namespace": "house", "historian": "homes"}, headers=bear("s"))
    for dry in ("", "?dry_run=true"):
        r = c.put(f"/ops/setups/{site}{dry}", json=FIELD | change, headers=bear("0nb"))
        assert r.status_code == 403 and why in r.json()["detail"], r.text


def test_a_site_that_is_real_stays_so(c: Any) -> None:
    assert c.put("/ops/setups/harbor", json={"namespace": "port"}, headers=bear("s")).status_code == 200
    me = bear("0nb")
    assert c.get("/ops/setups/harbor", headers=me).status_code == 404
    assert c.delete("/ops/setups/harbor", headers=me).status_code == 404
    assert c.put("/ops/setups/harbor", json=FIELD | {"namespace": "air"}, headers=me).status_code == 403
    for change in ({"namespace": "port"}, {"assets": [ROOM | {"id": "x", "site": "harbor"}]}):
        assert c.put("/ops/setups/field", json=FIELD | change, headers=me).status_code == 403


def test_a_refusal_doesnt_say_who_has_an_id(c: Any) -> None:
    for change in ({"assets": [ROOM | {"id": "bedroom"}]}, {"records": [COLD]}):
        r = c.put("/ops/setups/field", json=FIELD | change, headers=bear("0nb"))
        assert r.status_code == 409 and "lake" not in r.text and "log says which" in r.text


def test_what_a_real_site_no_longer_names_isnt_there_to_take(c: Any) -> None:
    assert c.put("/ops/setups/lake", json={}, headers=bear("s")).status_code == 200
    r = c.put("/ops/setups/field", json=FIELD | {"assets": [ROOM]}, headers=bear("0nb"))
    assert r.status_code == 409 and "taken already" in r.text


def _field(prefix: str = "field") -> Any:
    """The house's Lattice, as the project of the exercise has it, with each tag of the site ``prefix``."""
    fake = _house()
    fake.things = {k: (kind, name, attrs, {n: v if n == "ha_area" else v.replace("lake/", f"{prefix}/") for n, v in ids.items()})
                   for k, (kind, name, attrs, ids) in fake.things.items()}  # fmt: skip
    return lambda url: fake(url.replace("/ns/field/", "/ns/home/"))


PLACE = {"place": "ha_area=lake/bedroom", "limits": {"temperature": {"low": 60}}}


def test_an_exercise_speaks_for_its_own_site_also_once_its_setup_is_gone(state: str) -> None:  # noqa: F811
    setups = _setups(state, _field())
    setups.historians = {"practice"}
    got = setups.put("field", FIELD | {"assets": [PLACE | {"id": "x"}]})
    assert not got["warnings"], got
    x = setups.registry.get("x")
    assert x is not None and x.source["site"] == "field" and set(x.tags.values()) == {"field/sensor.bedroom"}
    setups.remove("field")
    x = setups.registry.get("x")
    assert x is not None and x.dropped and x.source["site"] == "field"


def test_an_exercise_watches_no_tag_of_another_site(state: str) -> None:  # noqa: F811
    setups = _setups(state, _field("lake"))
    setups.historians = {"practice"}
    setups.put("lake", {})
    got = setups.put("field", FIELD | {"assets": [PLACE | {"id": "x"}]})
    assert "another site's" in str(got["warnings"]) and setups.registry.get("x") is None
    assert setups._strange("field", ["lake/t", "field/t", "t"], True) == ["lake/t", "t"]


def test_who_has_an_id_that_lattice_gave_isnt_said(state: str) -> None:  # noqa: F811
    _setups(state).put("lake", {"assets": [ROOM | {"id": "lake-bedroom"}]})
    setups = _setups(state, _field())
    setups.historians = {"practice"}
    got = setups.put("field", FIELD | {"assets": [PLACE]})
    assert "taken already" in str(got) and "lake's" not in str(got)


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
