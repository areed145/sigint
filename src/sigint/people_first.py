"""A run lets what a person waits for go first (#236).

A run over hundreds of assets keeps the processor busy for many seconds, in the process that also answers every screen. Python
runs one thread at a time, so an answer that takes half a second by itself took four beside a run. So a run stops before each
asset while somebody waits for an answer. It has :data:`MOST` seconds to spend on that, so that many open screens can't hold up
the alarms.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

MOST = 10.0  # seconds that one run stands aside, all told
AT_ONCE = 2.0  # seconds before one asset


class PeopleFirst:
    def __init__(self) -> None:
        self._free, self._waiting = threading.Condition(), 0

    @contextmanager
    def asked(self) -> Iterator[None]:
        """Somebody waits for what is done in here."""
        with self._free:
            self._waiting += 1
        try:
            yield
        finally:
            with self._free:
                self._waiting -= 1
                if not self._waiting:
                    self._free.notify_all()

    def stand_aside(self, most: float) -> None:
        """Until nobody waits, for ``most`` seconds at the longest."""
        with self._free:
            self._free.wait_for(lambda: not self._waiting, timeout=max(most, 0.0))


PEOPLE_FIRST = PeopleFirst()


class Patience:
    """What one run has left to stand aside. Its workers stand aside together, so time that passes for all of them counts once."""

    def __init__(self, most: float = MOST, gate: PeopleFirst = PEOPLE_FIRST) -> None:
        self._left, self._gate, self._lock = most, gate, threading.Lock()
        self._until = 0.0  # up to when it has been counted

    def stand_aside(self) -> None:
        began = time.monotonic()
        self._gate.stand_aside(min(AT_ONCE, self._left))
        ended = time.monotonic()
        with self._lock:
            self._left = max(0.0, self._left - max(0.0, ended - max(began, self._until)))
            self._until = max(self._until, ended)
