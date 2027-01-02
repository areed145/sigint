"""A state store in SQLite leaves no file open: a connection that is only dropped stays open until the garbage
collector comes by."""

import gc
import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from sigint import state
from sigint.assets import AssetRegistry, onboard
from sigint.events import EventLog
from sigint.runner import FrameSource, Runner
from sigint.state import make_store

WORKERS = 8
MOST = 3 * 2 * WORKERS + 16  # the files that may be open at once: a database, its WAL and its index, twice for each worker


class Opened:
    """The connections that are open, and the most there were at once."""

    def __init__(self) -> None:
        self.now, self.most, self.lock = 0, 0, threading.Lock()

    def connect(self, *args, **kw):
        opened = self

        class Connection(sqlite3.Connection):
            def close(self) -> None:
                super().close()
                with opened.lock:
                    opened.now -= 1

        with self.lock:
            self.now += 1
            self.most = max(self.most, self.now)
        return sqlite3.connect(*args, factory=Connection, **kw)

    def __getattr__(self, name):
        return getattr(sqlite3, name)


@pytest.fixture
def opened(monkeypatch):
    """Counts what is closed on purpose, with the garbage collector off so that it closes nothing by chance."""
    got = Opened()
    monkeypatch.setattr(state, "sqlite3", got)
    gc.disable()
    yield got
    gc.enable()


@contextmanager
def few_files(path: Path):
    """No more open files than there are now, and a few more."""
    resource = pytest.importorskip("resource")
    if not Path("/proc/self/fd").is_dir():
        pytest.skip("needs /proc to count the open files")
    was = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (max(map(int, os.listdir("/proc/self/fd"))) + 1 + MOST, was[1]))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, was)
    left = [os.readlink(f) for f in Path("/proc/self/fd").iterdir() if f.is_symlink()]
    assert not [f for f in left if f.startswith(str(path))]


def test_a_round_over_many_assets_stays_under_a_small_limit_and_leaves_nothing_open(tmp_path, opened):
    url, n = f"sqlite:///{tmp_path}/s.db", 120
    idx = pd.date_range("2026-01-01", "2026-01-04", freq="15min")
    noise = np.random.default_rng(0).normal(50, 1, (len(idx), n))
    data = pd.DataFrame(noise, index=idx, columns=[f"ESP-{i:03d}.rate" for i in range(n)])
    reg, store = AssetRegistry.from_url(url), make_store(url)
    hist = data.loc[:"2026-01-03"]
    for tag in hist:
        onboard(hist[[tag]], reg, store, asset_id=tag.partition(".")[0])
    assert len(reg.all()) == n
    runner = Runner(reg, store, FrameSource(data), workers=WORKERS, events=EventLog.from_url(url),
                    run_log=make_store(url, "runs"))
    with few_files(tmp_path):
        rep = runner.run_once(now="2026-01-04")
    assert rep.failed == [] and len(rep.rows) == n
    assert opened.now == 0 and opened.most <= 2 * WORKERS


def test_a_store_closes_its_file_after_each_thing_it_does_also_one_that_fails(tmp_path, opened):
    s = make_store(f"sqlite:///{tmp_path}/s.db")
    s.put("a", b"1")
    assert s.get("a") == b"1" and s.keys() == ["a"]
    with s.lease("a") as ok:
        assert ok and s.holder("a")
    s.delete("a")
    with pytest.raises(sqlite3.Error):
        s.put("a", object())
    (tmp_path / "bad.db").write_bytes(b"not a database, and long enough to be read as the start of one" * 20)
    with pytest.raises(sqlite3.Error):
        make_store(f"sqlite:///{tmp_path}/bad.db")
    assert opened.now == 0 and opened.most == 1


def test_a_change_to_what_a_store_has_is_kept_or_not_made_at_all(tmp_path, opened):
    s = make_store(f"sqlite:///{tmp_path}/s.db")
    with pytest.raises(ZeroDivisionError), s._conn() as c:
        c.execute("INSERT INTO state VALUES ('a', 'x', 0)")
        1 / 0  # noqa: B018
    assert s.get("a") is None and opened.now == 0
