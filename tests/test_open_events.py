"""What is open is found from a small list of marks, not by reading every event Sigint has kept (#165)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from sigint.events import EventLog, EventRecord
from sigint.state import MemoryStore


class Counting(MemoryStore):
    """A store that counts what is read, and can do something around its next write or delete, or fail to write."""

    def __init__(self) -> None:
        super().__init__()
        self.reads = 0
        self.before_put: Callable[[], Any] | None = None
        self.after_put: Callable[[], Any] | None = None
        self.before_delete: Callable[[], Any] | None = None
        self.after_delete: Callable[[], Any] | None = None
        self.broken = False

    def get(self, key: str) -> bytes | None:
        self.reads += 1
        return super().get(key)

    def put(self, key: str, value: bytes) -> None:
        self._now("before_put")
        if self.broken:
            raise OSError("disk full")
        super().put(key, value)
        self._now("after_put")

    def delete(self, key: str) -> None:
        self._now("before_delete")
        if self.broken:
            raise OSError("disk full")
        super().delete(key)
        self._now("after_delete")

    def _now(self, when: str) -> None:
        do, _ = getattr(self, when), setattr(self, when, None)
        if do is not None:
            do()


def rec(i: int, is_open: bool = False, asset: str = "P-1") -> EventRecord:
    t = pd.Timestamp("2026-01-01", tz="UTC") + pd.Timedelta(hours=i)
    return EventRecord(id=f"{i:010x}", asset=asset, monitor="limits:t", monitor_id="m", start=str(t),
                       end=str(t + pd.Timedelta("10min")), peak_score=2.0, open=is_open)


def pair() -> tuple[EventLog, EventLog]:
    """Two processes' logs on one store, both past their first look."""
    store, marks = Counting(), Counting()
    logs = EventLog(store, marks=marks), EventLog(store, marks=marks)
    for x in logs:
        x.all()
    return logs


def ids(recs: list[EventRecord]) -> set[str]:
    return {r.id for r in recs}


def truth(log: EventLog) -> set[str]:
    """What the records say, without putting the marks right."""
    return ids([r for r in EventLog(log.store).all() if r.open])


def test_asking_for_the_open_ones_does_not_read_the_closed_ones() -> None:
    log = EventLog(Counting(), marks=Counting())
    for i in range(500):
        log.put(rec(i, is_open=i in (3, 400)))
    log.query(open_only=True)
    log.store.reads = 0  # type: ignore[attr-defined]
    assert ids(log.query(open_only=True)) == {rec(3).id, rec(400).id}
    assert log.store.reads == 2  # type: ignore[attr-defined]
    log.put(rec(3))
    assert ids(log.query(open_only=True)) == {rec(400).id}


@pytest.mark.parametrize("url", ["sqlite:///{}/s.db", "file://{}/s"])
def test_events_kept_by_an_older_sigint_are_found(tmp_path: Path, url: str) -> None:
    url = url.format(tmp_path)
    old = EventLog(EventLog.from_url(url).store)  # it marks nothing
    old.put(rec(1, is_open=True))
    old.put(rec(2))
    log = EventLog.from_url(url)
    assert ids(log.query(open_only=True)) == {rec(1).id}
    assert ids(log.query(open_only=True)) == {rec(1).id}  # and from the marks
    old.put(rec(1))  # gone back to the older one for a while
    old.put(rec(3, is_open=True))
    assert ids(EventLog.from_url(url).query(open_only=True)) == {rec(3).id}
    assert ids(log.all()) == {rec(i).id for i in (1, 2, 3)}  # a mark is never taken for an event
    assert ids(log.query(open_only=True)) == {rec(3).id}  # and reading them all put this one right too


def test_a_log_without_marks_still_answers() -> None:
    log = EventLog(MemoryStore())
    log.put(rec(1, is_open=True))
    log.put(rec(2))
    assert ids(log.query(open_only=True)) == {rec(1).id}


def test_filters_and_the_limit_apply_to_the_open_ones() -> None:
    log = EventLog(MemoryStore(), marks=MemoryStore())
    for i, asset in enumerate(["P-1", "P-2", "P-1"]):
        log.put(rec(i, is_open=True, asset=asset))
    assert [r.id for r in log.query(open_only=True)] == [rec(i).id for i in (2, 1, 0)]
    assert [r.id for r in log.query(open_only=True, asset="P-1", limit=1)] == [rec(2).id]


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize(
    ("opens", "where", "what"),
    [(True, "store", "put"), (True, "marks", "put"), (False, "store", "put"), (False, "marks", "delete")],
)
def test_two_that_write_at_once_never_lose_an_open_event(when: str, opens: bool, where: str, what: str) -> None:
    """One opens and the other closes the same event, the second one in the middle of the first one's writing."""
    a, b = pair()
    a.put(rec(1, is_open=not opens))
    hooked = getattr(a, where)
    setattr(hooked, f"{when}_{what}", lambda: b.put(rec(1, is_open=not opens)))
    a.put(rec(1, is_open=opens))
    assert getattr(hooked, f"{when}_{what}") is None  # it did happen
    assert ids(a.query(open_only=True)) == truth(a) == ids(b.query(open_only=True))


def test_an_event_that_opens_while_all_are_read_keeps_its_mark() -> None:
    a, b = pair()
    a.put(rec(1, is_open=True))
    raws, a.store.get = a.store.get, lambda key: None  # type: ignore[method-assign]  # read before it was written
    check = a._check_marks

    def later(open_ids: set[str]) -> None:
        a.store.get = raws  # type: ignore[method-assign]
        a.marks.after_delete = lambda: pytest.fail("its mark was away for a moment")  # type: ignore[union-attr]
        check(open_ids)

    a._check_marks = later  # type: ignore[method-assign]
    assert a.all() == []
    assert ids(b.query(open_only=True)) == {rec(1).id}


class Sink:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def send(self, alert: Any) -> None:
        self.sent.append(alert.transition)


def test_an_alert_goes_out_when_the_marks_cannot_be_written() -> None:
    sink = Sink()
    log = EventLog(Counting(), marks=Counting(), sinks=[sink])
    log.all()
    log.marks.broken = True  # type: ignore[union-attr]
    t = pd.Timestamp("2026-01-01", tz="UTC")
    row = pd.DataFrame([{"start": t, "end": t + pd.Timedelta("1h"), "peak_score": 2.0}])
    log.record("P-1", "limits:t", row, through=t + pd.Timedelta("1h"))
    assert sink.sent == ["open"]
    assert not log._marked  # so whoever asks reads every record
    assert len(log.query(open_only=True)) == 1
    log.marks.broken = False  # type: ignore[union-attr]
    log.all()
    assert log._marked and len(log.query(open_only=True)) == 1


def test_a_close_is_saved_when_its_mark_cannot_be_taken_away() -> None:
    log = pair()[0]
    log.put(rec(1, is_open=True))
    log.marks.broken = True  # type: ignore[union-attr]
    log.put(rec(1))
    assert not log._marked
    assert log.query(open_only=True) == []


def test_one_dropped_for_its_age_is_not_open() -> None:
    log = EventLog(MemoryStore(), marks=MemoryStore(), keep=1)
    log.put(rec(1, is_open=True))
    log.put(rec(2, is_open=True))
    log._prune()
    assert ids(log.query(open_only=True)) == {rec(2).id}
    assert log.marks is not None and log.marks.keys() == [rec(2).id]
