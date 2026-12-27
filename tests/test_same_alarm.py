"""One alarm seen two ways, such as by a limit here and by the site's control system, is one alarm (areed145/relay#347)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

from sigint.alarm_records import AlarmBook, AlarmRecord
from sigint.alerts import Alert
from sigint.events import EventLog
from sigint.relay_link import alert_payload
from sigint.setups import records_of
from sigint.state import make_store

T0 = pd.Timestamp("2026-12-20", tz="UTC")
TRIP = {"id": "trip", "match": {"monitor": ["limits:speed", "limits:trip"]}, "summary": "{name} tripped", "response": "Look"}
LOW = {"id": "low", "match": {"monitor": ["limits:casing_p", "limits:low_alarm"]}, "summary": "{name} is low", "response": "Look"}
OTHER = {"id": "other", "match": {"monitor": "limits:*"}, "summary": "{name}", "response": "Look"}


class Log:
    """An event log with a unit and the well it feeds, and what its sink was sent."""

    def __init__(self, records: list[dict[str, Any]] | None = None) -> None:
        self.got: list[Alert] = []
        self.book = AlarmBook([AlarmRecord.from_dict(r) for r in records or [TRIP, LOW, OTHER]])
        sink = SimpleNamespace(book=self.book, send=self.got.append)
        self.log = EventLog(make_store(None), sinks=[sink])

    def see(self, asset: str, role: str, start: int, end: int, through: int | None = None) -> Any:
        """An event from one minute to another. It is still open unless more was read, ``through`` a later minute."""
        ev = pd.DataFrame([{"start": self.at(start), "end": self.at(end), "peak_score": 1.0, "n_points": 1}])
        up = ["lt-unit"] if asset == "well" else []
        self.log.record(asset, f"limits:{role}", ev, 0.5, through=self.at(end if through is None else through),
                        entity=f"lt-{asset}", asset_name=asset, upstream=up)
        return max(self.log.query(asset=asset, monitor=f"limits:{role}"), key=lambda e: e.first_seen)

    @staticmethod
    def at(minute: int) -> pd.Timestamp:
        return T0 + pd.Timedelta(minutes=minute)


@pytest.mark.parametrize("order", [("speed", "trip"), ("trip", "speed")])
def test_whichever_way_alerts_second_names_the_first(order):
    x = Log()
    first, second = x.see("unit", order[0], 3, 10), x.see("unit", order[1], 0, 10)
    assert first.same_as is None and first.consequence_of is None
    assert (second.same_as, second.consequence_of, second.root_entity) == (first.id, first.id, "lt-unit")
    assert [a.transition for a in x.got] == ["open", "open"]  # marked, never dropped
    data = [alert_payload(a, x.book)[1] for a in x.got]
    assert "same_as" not in data[0] and data[1]["same_as"] == first.id
    [trip] = [r for r in x.book.kpis(x.log.all())["records"] if r["record"] == "trip"]
    assert trip["events"] == 1


def test_a_well_that_both_see_names_what_set_it_off():
    x = Log()
    trip = x.see("unit", "trip", 0, 60)
    low, alarm = x.see("well", "casing_p", 20, 60), x.see("well", "low_alarm", 25, 60)
    assert low.consequence_of == trip.id and low.same_as is None
    assert (alarm.same_as, alarm.consequence_of, alarm.root_entity) == (low.id, trip.id, "lt-unit")


def test_a_fault_older_than_the_trip_stays_its_own_when_the_other_sees_it_later():
    x = Log()
    low = x.see("well", "casing_p", 0, 60)
    x.see("unit", "trip", 20, 60)
    alarm = x.see("well", "low_alarm", 30, 60)
    assert (alarm.same_as, alarm.consequence_of, alarm.root_entity) == (low.id, low.id, "lt-well")


def test_only_the_same_alarm_on_the_same_thing_at_the_same_time():
    x = Log()
    x.see("unit", "speed", 0, 5, through=30)
    assert x.see("unit", "trip", 20, 30).same_as is None  # the other was over
    assert x.see("unit", "heat", 20, 30).same_as is None  # another record's
    assert x.see("spare", "speed", 20, 30).same_as is None  # another unit's


def test_one_that_opens_again_while_the_other_stands_names_it():
    x = Log()
    low = x.see("well", "casing_p", 0, 2, through=5)
    alarm = x.see("well", "low_alarm", 20, 22)
    assert not low.open and alarm.same_as is None  # the first was over
    again = x.see("well", "casing_p", 25, 30)
    assert again.id == low.id and again.open
    assert (again.same_as, again.consequence_of) == (alarm.id, alarm.id)
    assert x.got[-1].transition == "open" and x.got[-1].details["same_as"] == alarm.id


def test_one_that_opens_again_does_not_name_what_came_and_went_meanwhile():
    x = Log()
    x.see("well", "casing_p", 0, 2, through=5)
    x.see("unit", "trip", 18, 21, through=30)
    assert x.see("well", "low_alarm", 20, 22, through=30).consequence_of  # the trip's
    again = x.see("well", "casing_p", 40, 45)
    assert again.open and (again.same_as, again.consequence_of) == (None, None)  # a low well of its own


def test_one_that_opens_again_alone_loses_its_mark():
    x = Log()
    trip, speed = x.see("unit", "trip", 5, 10), x.see("unit", "speed", 5, 10)
    assert speed.same_as == trip.id
    x.see("unit", "trip", 5, 10, through=30)
    x.see("unit", "speed", 5, 10, through=30)
    again = x.see("unit", "speed", 40, 45)
    assert again.open and (again.same_as, again.consequence_of, again.root_entity) == (None, None, None)


def test_one_that_opens_again_alone_keeps_what_set_it_off():
    x = Log()
    trip = x.see("unit", "trip", 0, 60)
    x.see("well", "casing_p", 5, 10)
    assert x.see("well", "low_alarm", 5, 10).same_as
    x.see("well", "casing_p", 5, 10, through=30)
    x.see("well", "low_alarm", 5, 10, through=30)
    again = x.see("well", "low_alarm", 40, 45)
    assert (again.same_as, again.consequence_of, again.root_entity) == (None, trip.id, "lt-unit")


@pytest.mark.parametrize("told_by", ["a run", "a release"])
def test_one_that_opens_again_while_held_does_not_name_what_came_and_went(told_by):
    x = Log()
    x.see("well", "casing_p", 0, 2, through=5)
    x.see("well", "low_alarm", 20, 22, through=30)
    x.log.hold = lambda e, s, t: {"mode": "workover", "since": str(T0)}
    low = x.see("well", "casing_p", 40, 45)
    assert low.held
    x.log.hold = None
    if told_by == "a run":
        low = x.see("well", "casing_p", 45, 50)
    else:
        x.log.release("well")
        low = x.log.get(low.id)
    assert low.open and not low.held and low.same_as is None and "again" not in low.suppressed


def test_a_pattern_that_covers_two_sensors_does_not_make_them_one_alarm():
    x = Log([OTHER])
    x.see("unit", "fridge", 0, 10)
    assert x.see("unit", "freezer", 0, 10).same_as is None
    x = Log([OTHER | {"match": {"monitor": ["limits:*", "silent:*"]}}])
    x.see("unit", "fridge", 0, 10)
    assert x.see("unit", "freezer", 0, 10).same_as is None


def test_one_that_a_person_called_false_does_not_speak_for_the_other():
    x = Log()
    x.log.set_label(x.see("unit", "speed", 0, 10).id, "false")
    assert x.see("unit", "trip", 5, 10).same_as is None


def test_both_held_back_by_a_mode_are_one_alarm_once_it_ends():
    x, held = Log(), True
    x.log.hold = lambda e, s, t: {"mode": "workover", "since": str(T0)} if held else None
    x.see("well", "casing_p", 0, 10)
    assert x.see("well", "low_alarm", 0, 10).same_as is None and not x.got  # nobody was told of either
    held = False
    x.log.release("well")
    first, second = (x.log.get(a.id) for a in x.got)
    assert first.same_as is None and second.same_as == first.id
    assert x.got[1].details["same_as"] == first.id


@pytest.mark.parametrize("ways", [[], [""], [1], "", {"a": 1}])
def test_a_records_ways_are_checked(ways):
    with pytest.raises(ValueError, match="trip"):
        records_of("field", {"records": [TRIP | {"match": {"monitor": ways}}]})


def test_a_setup_takes_a_list_of_ways():
    [r] = records_of("field", {"records": [TRIP]})
    assert r.to_dict()["match"] == TRIP["match"]
    with pytest.raises(ValueError, match="needs a match"):  # only the monitor can be seen in several ways
        records_of("field", {"records": [TRIP | {"match": {"asset": ["a", "b"]}}]})
