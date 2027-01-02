"""What a person waits for goes before a run, which would otherwise hold it up for seconds (#236)."""

from __future__ import annotations

import threading
import time

from sigint.people_first import Patience, PeopleFirst


def _later(after: float, gate: PeopleFirst) -> threading.Event:
    """Somebody who waits for an answer that takes ``after`` seconds."""
    there = threading.Event()

    def ask() -> None:
        with gate.asked():
            there.set()
            time.sleep(after)

    threading.Thread(target=ask, daemon=True).start()
    there.wait(5)
    return there


def test_a_run_goes_on_at_once_when_nobody_waits_and_after_the_answer_when_somebody_does() -> None:
    gate = PeopleFirst()
    began = time.monotonic()
    Patience(gate=gate).stand_aside()
    assert time.monotonic() - began < 0.1
    _later(0.2, gate)
    Patience(gate=gate).stand_aside()
    assert 0.1 < time.monotonic() - began < 1.5


def test_many_open_screens_hold_a_run_up_only_so_long_and_its_workers_count_once() -> None:
    gate, began = PeopleFirst(), time.monotonic()
    _later(5, gate)
    patience = Patience(0.3, gate)

    def work() -> None:
        for _ in range(3):
            patience.stand_aside()

    workers = [threading.Thread(target=work) for _ in range(4)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    assert 0.25 < time.monotonic() - began < 1.5
