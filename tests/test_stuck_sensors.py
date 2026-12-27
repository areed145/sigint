"""A sensor that is stuck is found however often it is read, by a monitor that keeps little between runs (#174)."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
import pytest

from sigint.assets import AssetRegistry, onboard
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


@pytest.mark.parametrize(
    "kw",
    [
        {},
        {"columns": ["a"]},
        {"resample": {"freq": "1min", "method": "last"}},
        {"resample": {"freq": "1min", "method": "interpolate", "max_gap": "10min"}},
    ],
)
def test_a_run_longer_than_the_context_is_found(kw: dict[str, Any]) -> None:
    data = readings(14, a=(2, 12), **({"b": (1, 14)} if kw.get("columns") else {}))  # one that isn't asked about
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
        sizes.append((len(mon.state["tail"]), 0 if mon.state["held"] is None else len(mon.state["held"])))
    assert max(t for t, _ in sizes) <= 500 and max(h for _, h in sizes) == 2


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


@pytest.mark.parametrize("bad", ["Bad", np.nan])
@pytest.mark.parametrize("fitted", [True, False])
def test_only_bad_values_so_far(bad: Any, fitted: bool) -> None:
    data = readings(20, a=(8, 18)).astype(object)
    data.iloc[:700] = bad
    mon = Monitor("m", stuck(), store=MemoryStore(), reset=True)
    if fitted:
        mon.fit(data.iloc[:600])
        data = data.iloc[600:]
    assert 14 <= hours(found(mon, data)[0]) <= 14.4


@pytest.mark.parametrize("every", [0, 2880])
def test_a_tag_that_is_silent_or_slow_is_not_waited_for(every: int) -> None:
    """Its last reading is far behind the others. One it no longer keeps readings of holds nothing back."""
    data = readings(40)
    slow = data["b"].copy()
    data["b"] = np.nan
    data.iloc[[5] if not every else range(0, len(data), every), 1] = slow.iloc[0]
    mon = Monitor("m", stuck(), store=MemoryStore(), reset=True)
    waited = []
    for t in pd.date_range(T0 + pd.Timedelta("30min"), data.index[-1], freq="30min"):
        if mon.process(data[t - pd.Timedelta("30min") : t]).details["waiting_on"]:
            waited.append(hours(t))
    assert not [t for t in waited if 6 < t < 24 or 30 < t]


def test_a_shadow_sees_as_far_back() -> None:
    data = readings(14, a=(2, 12))
    mon = Monitor("m", stuck(), store=MemoryStore(), reset=True)
    mon.process(data[: T0 + pd.Timedelta("1h")])
    mon.start_shadow(data[: T0 + pd.Timedelta("1h")])
    assert found(mon, data[T0 + pd.Timedelta("1h") :])
    shadow = mon.state["shadow"]
    assert shadow["flagged"] == shadow["live_flagged"] > 0 and "error" not in shadow


def test_a_slow_tag_whose_new_value_comes_late_is_not_stuck() -> None:
    """``b`` has a new value every day, and each arrives 15 minutes after what ``a`` read at the same time."""
    data = readings(80)
    data["b"] = np.where(np.arange(len(data)) % 2880 == 0, 1.0 + np.arange(len(data)) // 2880, np.nan)
    mon = Monitor("m", stuck(), store=MemoryStore(), reset=True)
    late = pd.Timedelta("15min")
    for t in pd.date_range(T0 + pd.Timedelta("10min"), data.index[-1], freq="10min"):
        a = data.loc[t - pd.Timedelta("10min") : t, ["a"]]
        b = data.loc[t - pd.Timedelta("10min") - late : t - late, ["b"]].dropna()
        assert not len(mon.process(a.join(b, how="outer")).details["events"]), t


def test_a_late_reading_of_one_tag_does_not_restart_another() -> None:
    data = readings(14, a=(2, 12))
    mon = Monitor("m", stuck(), store=MemoryStore(), reset=True)
    before = data.loc[T0 + pd.Timedelta("90min") : T0 + pd.Timedelta("90min"), ["b"]]
    assert found(mon, data[: T0 + pd.Timedelta("7h")]) == []
    mon.process(pd.concat([before, data[T0 + pd.Timedelta("7h") : T0 + pd.Timedelta("7.1h")]]))
    assert hours(found(mon, data[T0 + pd.Timedelta("7.1h") :])[0]) <= 8.5


def test_many_tags_take_one_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """Joining them one at a time took half a minute for 500."""
    data = pd.concat([readings(3, seed=s, a=(1, 3)).add_suffix(str(s)) for s in range(40)], axis=1)
    calls: list[int] = []
    once = pd.DataFrame.combine_first
    monkeypatch.setattr(pd.DataFrame, "combine_first", lambda self, other: calls.append(1) or once(self, other))
    mon = Monitor("m", stuck(), store=MemoryStore(), reset=True)
    mon.state["lookback"] = 50
    mon.process(data[: T0 + pd.Timedelta("2h")])
    assert len(mon.state["held"].columns) == 40
    mon.process(data[T0 + pd.Timedelta("2h") :])
    assert len(calls) == 1


LEARN = {"learn": True}


def day(**frozen: tuple[float, float]) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Two days to learn from, and what comes after."""
    data = readings(52, **frozen)
    cut = T0 + pd.Timedelta("48h")
    return data[:cut], data[cut:]


def learned(past: pd.DataFrame, params: dict[str, Any] | None = None) -> dict[str, dict[str, float]]:
    return stuck({**LEARN, **(params or {})}).fit(past).detector.learned_


def after(past: pd.DataFrame, new: pd.DataFrame, params: dict[str, Any] | None = None) -> list[float]:
    """Hours after the history at which something was found, by a monitor that reads every 2 minutes."""
    mon = Monitor("m", stuck({**LEARN, **(params or {})}), store=MemoryStore(), reset=True)
    mon.fit(past)
    return [hours(t) - 48 for t in found(mon, new, "2min")]


def test_a_noisy_tag_that_stops_is_found_within_minutes() -> None:
    past, new = day(a=(49, 49.5))
    when = after(past, new)
    assert 1 + 10 / 60 <= when[0] <= 1 + 15 / 60 and when[-1] <= 1.6
    assert after(past, new, {"learn": False}) == []


def test_a_tag_that_often_holds_still_gets_longer() -> None:
    past, _ = day()
    past = past.assign(a=past["a"].iloc[::20].reindex(past.index).ffill())  # a new value every 10 minutes
    got = learned(past)
    assert got["a"]["seconds"] == pytest.approx(3 * 19 * 30) and got["b"]["seconds"] == 600


def test_a_reading_that_is_not_usual_gets_the_fixed_duration() -> None:
    """Equipment that is off reads 0, which says nothing about its sensors."""
    past, new = day()
    new = new.assign(a=new["a"].where(new.index < T0 + pd.Timedelta("49h"), 0.0))
    assert 1 + 2 <= after(past, new, {"min_duration": "2h"})[0] <= 1 + 2.1


def test_a_setpoint_or_a_switch_does_not_hide_a_stuck_sensor() -> None:
    """The threshold is one for all tags, so what a still one scored used to raise it for the others."""
    past, new = day(a=(49, 51))
    i = np.arange(len(past) + len(new))
    for name, values in {"setpoint": np.full(len(i), 7.0), "switch": (i // 700) % 2, "recipe": 10.0 + i // 1500}.items():
        past, new = past.assign(**{name: values[: len(past)]}), new.assign(**{name: values[len(past) :]})
    got = learned(past)
    assert got["setpoint"]["seconds"] == got["switch"]["seconds"] == np.inf
    assert got["recipe"]["seconds"] == pytest.approx(3 * 1499 * 30)
    when = after(past, new)
    assert 1 + 10 / 60 <= when[0] <= 1.25 and when[-1] <= 3.1


def month(seed: int = 1) -> pd.DataFrame:
    """Thirty days, a reading a minute."""
    return readings(24 * 30, freq="1min", seed=seed)


def held(data: pd.DataFrame, tag: str, at: list[float], long: float, value: float | None = None) -> pd.DataFrame:
    """``tag`` held for ``long`` hours from each of ``at``, at what it read then or at ``value``."""
    data = data.copy()
    for start in at:
        i = int(start * 60)
        data.iloc[i : i + int(long * 60), data.columns.get_loc(tag)] = data[tag].iloc[i] if value is None else value
    return data


def flagged(pipe: Pipeline, new: pd.DataFrame) -> dict[str, float]:
    """Hours that each tag of ``new`` was called stuck."""
    flags = pd.DataFrame(pipe.detect(new).flags)
    return {str(c): round(float(flags[c].sum()) / 60, 1) for c in flags if flags[c].any()}


@pytest.mark.parametrize("fixed", ["2h", "6h"])
def test_a_long_stop_in_the_past_says_nothing_against_a_short_one(fixed: str) -> None:
    pipe = stuck({**LEARN, "min_duration": fixed}).fit(held(month(), "a", [300], 8, 0.0))
    new = month(2)[: T0 + pd.Timedelta("4D")]
    assert flagged(pipe, held(new, "a", [10, 30, 50], 0.5, 0.0)) == {}
    assert flagged(pipe, held(new, "a", [10], 1.0)) == {"a": 1.0}  # and while it runs it is found as before


def test_equipment_that_is_often_off_is_watched_while_it_runs() -> None:
    past = held(month(), "a", [50, 150, 250, 350, 450, 550], 8, 0.0)
    past["slow"] = past["b"].iloc[::45].reindex(past.index).ffill().where(past["a"] != 0, 0.0)
    pipe = stuck({**LEARN, "min_duration": "2h"}).fit(past)
    new = month(2)[: T0 + pd.Timedelta("4D")]
    new["slow"] = new["b"].iloc[::45].reindex(new.index).ffill()
    assert flagged(pipe, held(held(new, "a", [10], 8, 0.0), "slow", [10], 8, 0.0)) == {}
    assert set(flagged(pipe, held(new, "slow", [40], 12))) == {"slow"}


@pytest.mark.parametrize(("times", "long"), [(3, 3), (6, 3), (8, 2.5), (12, 2.2)])
def test_a_tag_that_froze_before_does_not_hide_the_others(times: int, long: float) -> None:
    past = held(month(), "a", [40 + 50 * k for k in range(times)], long)
    pipe = stuck({**LEARN, "min_duration": "2h"}).fit(past)
    assert pipe.current_threshold == 1.0
    assert flagged(pipe, held(month(2)[: T0 + pd.Timedelta("4D")], "b", [20], 1)) == {"b": 1.0}


def test_a_tag_that_was_quiet_before_may_be_again() -> None:
    pipe = stuck({**LEARN, "min_duration": "2h"}).fit(held(month(), "a", [100, 400], 3))
    assert flagged(pipe, held(month(2)[: T0 + pd.Timedelta("4D")], "a", [20, 50], 0.5)) == {}


@pytest.mark.parametrize("past", [readings(20), readings(48, freq="30min")])
def test_too_little_history_says_nothing(past: pd.DataFrame) -> None:
    """Under a day of it, or too few changes."""
    assert learned(past)["a"]["seconds"] == 6 * 3600


def test_seldom_read_tags_need_several_equal_readings() -> None:
    past = readings(24 * 9, freq="10min")
    assert learned(past)["a"]["seconds"] == 3600


def test_what_was_learned_is_saved(tmp_path: Any) -> None:
    from sigint.state import FileStore

    past, _ = day()
    past = past.assign(setpoint=7.0)
    Monitor("m", stuck(LEARN), store=FileStore(tmp_path), reset=True).fit(past)
    assert Monitor("m", store=FileStore(tmp_path)).pipeline.detector.learned_ == learned(past)
    old = stuck().detector
    del old.learn, old.shortest  # as one saved before is
    assert len(old.score(past)) == len(past)


def test_it_learns_without_a_pipeline_too() -> None:
    past, new = day(a=(49, 50))
    det = stuck(LEARN).detector.clone()
    text = past.astype(object)
    text.iloc[5, 0] = "Bad"
    assert det.clone().fit(text).learned_["a"]["seconds"] == 600
    alone = det.clone().fit(past["a"].rename(None))
    assert alone.score(new["a"].rename(None)).max() > 1
    assert det.clone().fit(past.to_numpy()).learned_ == {}


def test_a_slow_coarse_reading_that_holds_for_hours_now_and_then_is_not_stuck() -> None:
    """Its holds are of every length, and a few are longer than the fixed duration."""
    walk = np.random.default_rng(3).normal(0, 0.02, 44 * 1440).cumsum()
    idx = pd.date_range(T0, periods=len(walk), freq="1min")
    data = pd.DataFrame({"a": np.round(20 + 3 * np.sin(np.arange(len(walk)) / 230) + 0.1 * np.sin(walk))}, index=idx)
    past, new = data[: 30 * 1440], data[30 * 1440 :]
    runs = (past["a"] != past["a"].shift()).cumsum().value_counts() / 60
    assert runs.max() > 2 and learned(past, {"min_duration": "2h"})["a"]["seconds"] >= 3 * 3600 * 2
    assert flagged(stuck({**LEARN, "min_duration": "2h"}).fit(past), new) == {}


@pytest.mark.parametrize(("times", "minutes"), [(0, 0), (1, 50), (3, 20), (10, 15)])
def test_short_stops_in_the_past_say_nothing_against_a_longer_one(times: int, minutes: int) -> None:
    past = held(month(), "a", [50 + 60 * k for k in range(times)], minutes / 60, 0.0)
    pipe = stuck(LEARN).fit(past)
    new = month(2)[: T0 + pd.Timedelta("4D")]
    for start, long in ((10, 1), (30, 2), (50, 3)):
        new = held(new, "a", [start], long, 0.0)
    assert flagged(pipe, new) == {}
    assert flagged(pipe, held(new, "a", [70], 1)) == {"a": 1.0}  # and none of it is held against it while it runs


@pytest.mark.parametrize(("times", "minutes"), [(1, 20), (1, 50), (3, 20), (10, 40)])
def test_a_valve_that_rested_partway_may_rest_longer(times: int, minutes: int) -> None:
    """Where it rests, it also moves through."""
    pipe = stuck(LEARN).fit(held(month(), "a", [50 + 60 * k for k in range(times)], minutes / 60, 50.0))
    new = month(2)[: T0 + pd.Timedelta("4D")]
    for start, long in ((10, 1), (30, 2), (50, 3)):
        new = held(new, "a", [start], long, 50.0)
    assert flagged(pipe, new) == {}
    assert flagged(pipe, held(new, "a", [60], 7, 50.0)) == {"a": 7.0}


def test_equipment_that_does_not_read_the_same_each_time_it_is_off() -> None:
    past = month()
    for k in range(12):
        past = held(past, "a", [30 + 55 * k], 8, 0.1 * (k % 2))
    pipe = stuck({**LEARN, "min_duration": "2h"}).fit(past)
    new = month(2)[: T0 + pd.Timedelta("4D")]
    assert flagged(pipe, held(new, "a", [10], 8, 0.05)) == {}
    assert flagged(pipe, held(new, "a", [40], 1)) == {"a": 1.0}


def test_a_coarse_reading_that_moves_all_the_time_is_no_switch() -> None:
    rng = np.random.default_rng(5)
    coarse = month().assign(a=rng.integers(20, 23, 24 * 30 * 60 + 1).astype(float))
    pipe = stuck({**LEARN, "min_duration": "2h"}).fit(coarse)
    assert flagged(pipe, held(coarse[: T0 + pd.Timedelta("2D")], "a", [10], 3)) == {"a": 3.0}


def limit(mon: Monitor) -> float:
    """Hours that tag ``a`` may hold still."""
    return float(mon.pipeline.detector.learned_["a"]["seconds"]) / 3600


@pytest.mark.parametrize(("found_after", "unit"), [(0, "ns"), (1 / 6, "s"), (2, "us"), (6, "ns")])
def test_a_trial_model_does_not_learn_a_labeled_freeze(found_after: float, unit: Any) -> None:
    """Nor the time it took to find it, which comes before the alert that was labeled."""
    past = held(month(), "a", [200], 8).tz_convert("America/Chicago")
    past.index = pd.DatetimeIndex(past.index).as_unit(unit)
    mon = Monitor("m", stuck(LEARN)).fit(past)
    assert limit(mon) > 6
    mon.label(T0 + pd.Timedelta(hours=200 + found_after, milliseconds=1), T0 + pd.Timedelta(hours=208), "true")
    mon.start_shadow(past)
    mon.promote_shadow()
    assert limit(mon) == pytest.approx(1 / 6)
    assert limit(Monitor("m", stuck(LEARN), store=mon.store).fit(past)) == pytest.approx(1 / 6)


def test_a_tag_that_often_rests_does_not_learn_its_labeled_freeze() -> None:
    """Its limit is longer than the fixed time, so it is found later than that."""
    past = held(held(month(), "a", [24 * d for d in range(20)], 3), "a", [600], 20)
    registry, store = AssetRegistry(MemoryStore()), MemoryStore()
    onboard(past[: T0 + pd.Timedelta(hours=590)], registry, store, asset_id="P-1", template="")
    name = next(m.monitor_id for m in registry.get("P-1").monitors if m.detector == "flatline")
    mon = Monitor(name, store=store)
    before = limit(mon)
    assert 8 < before < 10
    mon.label(T0 + pd.Timedelta(hours=600 + before), T0 + pd.Timedelta(hours=620), "true")
    onboard(past, registry, store, asset_id="P-1", template="", refit=True)
    assert limit(Monitor(name, store=store)) == pytest.approx(before)


def test_a_freeze_that_ended_in_silence_is_not_learned() -> None:
    """The alert goes on until the next reading."""
    past = held(month(), "a", [200], 8)
    past.loc[T0 + pd.Timedelta(hours=208) : T0 + pd.Timedelta(hours=210), "a"] = np.nan
    mon = Monitor("m", stuck(LEARN))
    mon.label(T0 + pd.Timedelta(hours=206), T0 + pd.Timedelta(hours=210), "true")
    assert limit(mon.fit(past)) == pytest.approx(1 / 6)


def test_a_freeze_of_half_the_history_is_left_out_as_far_as_it_was_labeled() -> None:
    past = held(month()[: T0 + pd.Timedelta("3D")], "a", [20], 37)
    mon = Monitor("m", stuck(LEARN))
    mon.label(T0 + pd.Timedelta(hours=26), T0 + pd.Timedelta(hours=57), "true")
    assert limit(mon.fit(past)) < 24


def test_the_last_label_of_an_event_counts_and_one_without_a_time_does_not() -> None:
    past = held(month(), "a", [200], 8)
    mon = Monitor("m", stuck(LEARN))
    mon.label("some day", "None", "true")
    mon.label(T0, "NaT", "true")
    for label in ("true", "false"):
        mon.label(T0 + pd.Timedelta(hours=201), T0 + pd.Timedelta(hours=208), label)
    assert limit(mon.fit(past)) > 6


def test_a_setpoint_beside_a_labeled_freeze_does_not_take_its_history_away() -> None:
    past = held(held(month(), "a", [200], 8), "b", [100], 300, 70.0)
    mon = Monitor("m", stuck(LEARN)).fit(past)
    mon.label(T0 + pd.Timedelta(hours=206), T0 + pd.Timedelta(hours=208), "true")
    mon.start_shadow(past)
    left = mon._without_faults(past, mon.pipeline)
    assert len(past) - len(left) == pytest.approx(8 * 60, abs=2)


def test_onboarding_again_does_not_learn_a_labeled_freeze() -> None:
    past = held(month(), "a", [200], 8)
    registry, store = AssetRegistry(MemoryStore()), MemoryStore()
    onboard(past, registry, store, asset_id="P-1", template="")
    name = next(m.monitor_id for m in registry.get("P-1").monitors if m.detector == "flatline")
    mon = Monitor(name, store=store)
    assert limit(mon) > 2
    mon.label(T0 + pd.Timedelta(hours=202), T0 + pd.Timedelta(hours=208), "true", "bad transmitter", peak=4.0)
    onboard(past, registry, store, asset_id="P-1", template="", refit=True)
    mon = Monitor(name, store=store)
    assert limit(mon) == pytest.approx(1 / 6)
    assert [(lab["note"], lab["peak"]) for lab in mon.state["labels"]] == [("bad transmitter", None)]


def test_onboarding_again_works_when_the_old_state_cannot_be_read(caplog: pytest.LogCaptureFixture) -> None:
    registry, store = AssetRegistry(MemoryStore()), MemoryStore()
    onboard(readings(48), registry, store, asset_id="P-1", template="")
    ids = [m.monitor_id for m in registry.get("P-1").monitors]
    for name in ids:
        store.put(name, b"not a state")
    onboard(readings(48), registry, store, asset_id="P-1", template="", refit=True)
    assert {m.status for m in registry.get("P-1").monitors} == {"fitted"}
    assert ids[0] in caplog.text
