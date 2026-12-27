"""A sensor that is stuck is found however often it is read, by a monitor that keeps little between runs (#174)."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
import pytest

from sigint.pipeline import Pipeline
from sigint.state import MemoryStore, Monitor

T0 = pd.Timestamp("2026-01-01", tz="UTC")


def readings(hours: float, freq: str = "30s", seed: int = 1, **frozen: tuple[float, float]) -> pd.DataFrame:
    """Two noisy tags, ``a`` and ``b``, each held at one value between the hours given for it."""
    idx = pd.date_range(T0, T0 + pd.Timedelta(hours=hours), freq=freq)
    rng = np.random.default_rng(seed)
    out = pd.DataFrame({c: 50 + rng.normal(0, 1, len(idx)) for c in "ab"}, index=idx)
    for c, (start, end) in frozen.items():
        during = (idx >= T0 + pd.Timedelta(hours=start)) & (idx < T0 + pd.Timedelta(hours=end))
        out.loc[during, c] = out.loc[during, c].iloc[0]
    return out


def stuck(params: dict[str, Any] | None = None, **kw: Any) -> Pipeline:
    return Pipeline.from_config({"detector": {"name": "flatline", "params": {"min_duration": "6h", **(params or {})}}, **kw})


def found(mon: Monitor, data: pd.DataFrame, step: str = "10min") -> list[pd.Timestamp]:
    """When each run that found something ended, reading ``data`` in steps."""
    out = []
    for t in pd.date_range(data.index[0] + pd.Timedelta(step), data.index[-1], freq=step):
        if len(mon.process(data[t - pd.Timedelta(step) : t]).details["events"]):
            out.append(t)
    return out


def hours(t: pd.Timestamp) -> float:
    return (t - T0) / pd.Timedelta("1h")


@pytest.mark.parametrize("kw", [{}, {"columns": ["a", "b"]}, {"resample": {"freq": "1min"}}])
def test_a_run_longer_than_the_context_is_found(kw: dict[str, Any]) -> None:
    data = readings(14, a=(2, 12))
    mon = Monitor("m", stuck(**kw), store=MemoryStore(), reset=True)
    when = found(mon, data)
    assert 8 <= hours(when[0]) <= 8.4
    assert 12 <= hours(when[-1]) <= 12.4  # and it is over once the value moves


def test_what_is_kept_does_not_grow_with_the_run() -> None:
    mon = Monitor("m", stuck(), store=MemoryStore(), reset=True)
    sizes = []
    data = readings(20, a=(2, 20), b=(3, 20))
    for t in pd.date_range(T0, data.index[-1], freq="1h"):
        mon.process(data[t : t + pd.Timedelta("1h")])
        sizes.append(len(mon.state["tail"]))
    assert max(sizes) <= 500 + 2


def test_a_monitor_saved_before_is_helped_too() -> None:
    store, data = MemoryStore(), readings(14, a=(2, 12))
    Monitor("m", stuck(), store=store, reset=True).process(data[: T0 + pd.Timedelta("1h")])
    mon = Monitor("m", store=store)
    assert mon.state["lookback"] == 500
    assert 8 <= hours(found(mon, data[T0 + pd.Timedelta("1h") :])[0]) <= 8.4


def test_one_tag_that_holds_says_nothing_about_another() -> None:
    """``b`` was at the same value once, when ``a`` began to hold, and has moved since."""
    data = readings(9, a=(2, 7.5))
    at = data.index.get_loc(T0 + pd.Timedelta(hours=2))
    data["b"] = np.where(np.arange(len(data)) % 2, 51.0, 50.0)
    data.iloc[at, 1] = 50.0
    data.loc[T0 + pd.Timedelta(hours=7.4) :, "b"] = 50.0  # still, but not for long
    assert found(Monitor("m", stuck(), store=MemoryStore(), reset=True), data) == []


def test_a_value_that_creeps_within_the_tolerance_is_still() -> None:
    data = readings(14)[["a"]]
    i = np.arange(len(data))
    data["a"] = np.where(i > 240, 50 + 0.01 * i, data["a"])
    when = found(Monitor("m", stuck({"tolerance": 0.02}), store=MemoryStore(), reset=True), data)
    assert when and 8 <= hours(when[0]) <= 8.4


def test_a_count_of_readings_longer_than_the_context() -> None:
    mon = Monitor("m", stuck({"min_duration": 700}), store=MemoryStore(), reset=True)
    when = found(mon, readings(14, a=(2, 12)))
    assert 2 + 700 / 120 <= hours(when[0]) <= 2 + 700 / 120 + 0.4


def test_bad_values_and_gaps_do_not_end_a_run() -> None:
    data = readings(14, a=(2, 12)).astype(object)
    data.iloc[600:620, 0] = "Bad"
    data = data.drop(data.index[900:1000])
    assert 8 <= hours(found(Monitor("m", stuck(), store=MemoryStore(), reset=True), data)[0]) <= 8.4
