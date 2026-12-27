"""An alarm record can say what is lost while its alarm stands (areed145/relay#350)."""

from __future__ import annotations

from typing import Any

import pytest

from sigint.alarm_records import AlarmBook, AlarmRecord
from sigint.alerts import Alert
from sigint.relay_link import alert_payload
from sigint.setups import records_of

LOW: dict[str, Any] = {"id": "low", "match": {"monitor": "limits:casing_p"}, "summary": "{name} is low", "response": "Look"}


def book(**loss: Any) -> AlarmBook:
    return AlarmBook([AlarmRecord.from_dict(LOW | {"loss": loss} if loss else LOW)])


def sent(b: AlarmBook, asset: str, transition: str = "open") -> dict[str, Any]:
    a = Alert(id="a1", asset=asset, detection="limits", start="2026-12-20T00:00:00Z", end="2026-12-20T01:00:00Z", peak_score=1.0,
              threshold=0.5, severity="warning", message="", transition=transition,
              details={"monitor": "limits:casing_p", "asset": asset, "entities": ["lt-1"]})
    return alert_payload(a, b)[1]


def test_the_alert_says_what_is_lost_at_its_asset():
    b = book(value=90, unit="bbl/d", each={"gl-07": 410})
    assert sent(b, "gl-07")["loss"] == {"value": 410.0, "unit": "bbl/d"}
    assert sent(b, "gl-08")["loss"] == {"value": 90.0, "unit": "bbl/d"}
    assert sent(b, "gl-07")["priority"] == sent(book(), "gl-07")["priority"]  # it never outranks safety


def test_an_alert_whose_loss_nobody_said_has_none():
    assert "loss" not in sent(book(), "gl-07")
    only = book(unit="bbl/d", each={"gl-07": 0})
    assert "loss" not in sent(only, "gl-08") and sent(only, "gl-07")["loss"]["value"] == 0.0


def test_what_is_sent_fits_its_kind():
    from relay import Envelope, Registry, Source

    from sigint.relay_link import kinds_path

    data = sent(book(value=90, unit="bbl/d"), "gl-07")
    source = Source(service="sigint", site="northfield")
    schemas = Registry.from_paths([kinds_path()])
    schemas.check(Envelope(source=source, kind="sigint.alert.opened", schema=3, entities=["lt-1"], data=data))
    with pytest.raises(ValueError):  # the schema knows it
        wrong = data | {"loss": {"value": "90", "unit": "bbl/d"}}
        schemas.check(Envelope(source=source, kind="sigint.alert.opened", schema=3, entities=["lt-1"], data=wrong))


@pytest.mark.parametrize("loss", [
    90, {"value": 90}, {"value": 90, "unit": ""}, {"unit": "bbl/d"}, {"value": 1, "unit": "bbl/d", "per": 1},
    {"value": "90", "unit": "bbl/d"}, {"value": "", "unit": "bbl/d"}, {"value": True, "unit": "bbl/d"},
    {"value": -1, "unit": "bbl/d"}, {"value": float("nan"), "unit": "bbl/d"},
    {"value": 1, "unit": "bbl/d", "each": ["gl-07"]}, {"unit": "bbl/d", "each": {"gl-07": None}},
])  # fmt: skip
def test_a_loss_that_cannot_be_added_up_is_refused(loss):
    with pytest.raises(ValueError, match="alarm record 'low': loss"):
        records_of("northfield", {"records": [LOW | {"loss": loss}]})


def test_a_site_counts_in_one_unit(tmp_path):
    rows = [LOW | {"loss": {"value": 90, "unit": "bbl/d"}}, LOW | {"id": "gas", "loss": {"value": 2, "unit": "MMscf/d"}}]
    with pytest.raises(ValueError, match="one unit"):
        records_of("northfield", {"records": rows})
    import yaml

    (tmp_path / "alarms.yaml").write_text(yaml.safe_dump({"records": rows}))
    with pytest.raises(ValueError, match="one unit"):
        AlarmBook.load(str(tmp_path / "alarms.yaml"))


def test_a_record_reads_back_as_it_was_written():
    r = AlarmRecord.from_dict(LOW | {"loss": {"value": 90, "unit": "bbl/d"}})
    assert AlarmRecord.from_dict(r.to_dict()).loss == r.loss and "loss" not in AlarmRecord.from_dict(LOW).to_dict()
