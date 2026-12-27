"""What is open is found from a small list of marks, and what matters to a run from what is known of each event, not by
reading every event Sigint has kept (#165, #172)."""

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


T0 = pd.Timestamp("2026-01-01", tz="UTC")


def ran(log: EventLog, start: float, end: float, asset: str = "P-1", monitor: str = "limits:t", through: float | None = None,
        **kw: Any) -> list[tuple[str, EventRecord]]:
    """A run in which ``monitor`` found one event, between these hours."""
    a, b = T0 + pd.Timedelta(hours=start), T0 + pd.Timedelta(hours=end)
    found = pd.DataFrame([{"start": a, "end": b, "peak_score": 2.0, "peak_time": a, "n_points": 5}])
    now = b if through is None else T0 + pd.Timedelta(hours=through)
    return list(log.record(asset, monitor, found, 1.0, through=now, entity=asset, **kw))


def nothing(log: EventLog, through: float, asset: str = "P-1") -> list[tuple[str, EventRecord]]:
    return list(log.record(asset, "limits:t", None, 1.0, through=T0 + pd.Timedelta(hours=through)))


def reads(log: EventLog, do: Callable[[], Any]) -> int:
    log.store.reads = 0  # type: ignore[attr-defined]
    do()
    return int(log.store.reads)  # type: ignore[attr-defined]


def test_a_run_reads_only_the_events_that_can_matter_to_it() -> None:
    log = EventLog(Counting(), marks=Counting())
    for i in range(600):
        log.put(rec(i, asset=f"P-{i % 3}"))
    nothing(log, 700)  # the first run reads them all, once
    assert reads(log, lambda: nothing(log, 701)) == 1
    assert reads(log, lambda: ran(log, 701, 702, upstream=["P-2"])) < 10
    assert reads(log, log.releasable) < 10
    assert reads(log, lambda: log.release("P-1")) < 10


def test_dropping_the_oldest_reads_only_those() -> None:
    log = EventLog(Counting(), marks=Counting(), keep=300)
    for i in range(300):
        log.put(rec(i))
    nothing(log, 400)
    assert reads(log, lambda: ran(log, 401, 402)) < 10
    assert rec(0).id not in log.store.keys() and len(log.store.keys()) == 300


@pytest.fixture
def every_alarm_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without alarm records nothing may be called a consequence."""
    monkeypatch.setattr(EventLog, "_raised", lambda self, e: True)


@pytest.mark.usefixtures("every_alarm_counts")
def test_a_run_sees_what_another_process_did_since() -> None:
    log, other = pair()
    first = ran(log, 1, 2)[0][1]
    nothing(other, 3)  # closed there
    assert nothing(log, 3) == []
    ran(other, 2.5, 5)  # and carried on there
    assert [(tr, r.id) for tr, r in ran(log, 5.5, 6)] == []
    again = log.get(first.id)
    assert again is not None and again.open and pd.Timestamp(again.end) == T0 + pd.Timedelta(hours=6)
    knock_on = ran(other, 5.9, 6.5, asset="P-2", upstream=["P-1"])[0][1]
    assert knock_on.consequence_of == first.id
    assert ran(log, 6.4, 7, asset="P-3", upstream=["P-2"])[0][1].consequence_of == first.id
    log.store.delete(first.id)
    assert ran(other, 8, 9)[0][1].id != first.id


@pytest.mark.usefixtures("every_alarm_counts")
@pytest.mark.parametrize("then", [False, True])
def test_a_cause_that_another_process_carried_on_is_found(then: bool) -> None:
    log, other = pair()
    cause = ran(log, 1, 2, through=2.5)[0][1]  # over by then
    ran(other, 2.6, 6, through=6.5)
    if then:  # and its monitor has found something else since
        ran(other, 10, 11)
    assert ran(log, 5, 7, asset="P-2", upstream=["P-1"])[0][1].consequence_of == cause.id


@pytest.mark.usefixtures("every_alarm_counts")
@pytest.mark.parametrize("first", ["label", "stale", "owed", "error"])
def test_a_cause_is_found_when_this_process_first_wrote_the_newer_one(first: str) -> None:
    log, other = pair()
    cause = ran(log, 1, 2, through=2.5)[0][1]
    ran(other, 2.6, 8, through=8.5)
    if first == "owed":  # the other process died before it saved what it found
        begins, ends = T0 + pd.Timedelta("10h"), T0 + pd.Timedelta("11h")
        found = pd.DataFrame([{"start": begins, "end": ends, "peak_score": 2.0}])
        log.commit(other.record("P-1", "limits:t", found, 1.0, through=ends, entity="P-1", plan=True))
    else:
        newer = ran(other, 10, 11)[0][1]
    if first == "label":
        log.set_label(newer.id, "known")
    if first == "stale":
        assert log.set_stale("2026-01-02", lambda r: True) == [newer.id]
    if first == "error":
        read, log.store.get = log.store.get, lambda key: 1 / 0 if key == cause.id else read(key)  # type: ignore
        with pytest.raises(ZeroDivisionError):
            ran(log, 6, 7, asset="P-2", upstream=["P-1"])
        log.store.get = read  # type: ignore[method-assign]
    assert ran(log, 6, 7, asset="P-2", upstream=["P-1"])[0][1].consequence_of == cause.id


def test_an_event_that_another_process_carried_on_is_not_the_oldest() -> None:
    log, other = pair()
    kept = ran(log, 1, 2, asset="P-1")[0][1]
    old = ran(log, 3, 4, asset="P-2")[0][1]
    ran(other, 2.5, 9, asset="P-1")
    log.keep = 2
    ran(log, 8, 9, asset="P-3")
    assert kept.id in log.store.keys() and old.id not in log.store.keys()


def test_an_event_without_a_time_does_not_stop_the_dropping() -> None:
    log = EventLog(MemoryStore(), keep=1)
    odd = rec(1)
    odd.end = "NaT"
    log.put(odd)
    ran(log, 3, 4)
    ran(log, 8, 9)
    assert len(log.store.keys()) == 1


@pytest.mark.parametrize("then", [False, True])
def test_what_another_process_held_back_is_told(then: bool) -> None:
    class Mistaken:
        """A mode that turns out not to have been on."""

        def __call__(self, rec: EventRecord, start: Any, end: Any) -> dict[str, Any]:
            return {"mode": "maintenance"}

        def wrongly(self, rec: EventRecord) -> bool:
            return True

    log, other = pair()
    first = ran(log, 1, 2, through=2.5)[0][1]
    other.hold = log.hold = Mistaken()
    ran(other, 2.6, 6)
    ran(other, 6, 7, through=7.5)
    if then:
        ran(other, 10, 11, through=11.5)
    assert first.id in ids(log.releasable())
