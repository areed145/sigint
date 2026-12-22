"""Forecast developing issues: when will a tag reach its alarm setpoint?

Most plants alarm on fixed setpoints (HI / HIHI / LO / LOLO). By the time a
slowly developing problem (fouling, bearing wear, filter plugging, declining
suction, rising water cut) trips the alarm it is often late. The
:class:`SetpointForecaster` tracks level *and* trend with a Kalman filter that
respects irregular sampling, then estimates

* ``eta_*``  - expected time until each setpoint is crossed at the current trend,
* ``p_*``    - probability of crossing within ``horizon`` (accounts for noise
  and trend uncertainty),

for every configured setpoint. As a detector its score is the highest
crossing probability (0..1), so ``detect`` flags "developing" excursions
before the alarm would fire; :meth:`SetpointForecaster.forecast` returns a
human/agent-readable status for the latest state.

:class:`TrendForecaster` answers the same question with nothing to learn first: a straight line through the
last ``window`` of readings. It is what an asset from Lattice gets when it asks for a ``forecast``.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import norm

from .base import StreamingDetector, to_seconds
from .detectors.kalman import KalmanDetector


class SetpointForecaster(KalmanDetector):
    """Probability that a tag crosses its alarm setpoints within ``horizon``.

    Parameters
    ----------
    high, high_high, low, low_low:  alarm setpoints (any subset).
    horizon:   look-ahead (duration on time-indexed data, else samples).
    q, r:      Kalman noise (estimated if ``None``).
    slope_timescale: how long a trend is expected to persist (default: the
               horizon). Shorter = the slope reacts faster but noisier.
    """

    name = "setpoint_forecast"
    default_threshold = 0.5

    def __init__(self, high: float | None = None, high_high: float | None = None, low: float | None = None,
                 low_low: float | None = None, horizon: Any = "24h", q: float | None = None, r: float | None = None,
                 warmup: int = 50, gate: float = 6.0, max_reject: int = 5, n_eval: int = 12,
                 slope_timescale: Any = None):
        self.high = high
        self.high_high = high_high
        self.low = low
        self.low_low = low_low
        self.horizon = horizon
        self.n_eval = n_eval
        super().__init__(trend=True, q=q, r=r, warmup=warmup, gate=gate, max_reject=max_reject,
                         slope_timescale=slope_timescale if slope_timescale is not None else horizon)

    def get_params(self) -> dict[str, Any]:
        p = super().get_params()
        p.pop("trend", None)
        p.pop("direction", None)
        return p

    def _h(self, t: float | None) -> float:
        if isinstance(self.horizon, (int, float)):
            return float(self.horizon)
        return pd.Timedelta(self.horizon).total_seconds() if t is not None else float(self.n_eval)

    def _setpoints(self) -> dict[str, tuple[float, int]]:
        sp = {}
        for name, sign in (("high", 1), ("high_high", 1), ("low", -1), ("low_low", -1)):
            v = getattr(self, name)
            if v is not None:
                sp[name] = (float(v), sign)
        return sp

    def _crossing(self, H: float) -> dict[str, dict[str, float]]:
        l, b = self._s_x
        p00, p01, p11 = self._s_P
        q, r = self._s_q, self._s_r
        hs = np.linspace(H / self.n_eval, H, self.n_eval)
        mean = l + b * hs
        qs = self._s_qs or 0.0
        var = p00 + 2 * hs * p01 + hs * hs * p11 + q * hs + qs * hs**3 / 3.0 + r
        sd = np.sqrt(np.maximum(var, 1e-18))
        out = {}
        for name, (v, sign) in self._setpoints().items():
            z = (v - mean) / sd if sign > 0 else (mean - v) / sd
            prob = float(np.max(norm.sf(z)))
            already = (l >= v) if sign > 0 else (l <= v)
            rate_toward = b * sign
            eta = 0.0 if already else ((v - l) * sign / rate_toward if rate_toward > 0 else math.inf)
            out[name] = {"setpoint": v, "p_within_horizon": 1.0 if already else prob, "eta_seconds": eta}
        return out

    def update(self, x: Any, t: Any = None) -> float:
        t_s = to_seconds(t)
        super().update(x, t_s)
        if self._s_x is None or self._s_q is None:
            return math.nan
        cr = self._crossing(self._h(t_s))
        return max((c["p_within_horizon"] for c in cr.values()), default=math.nan)

    def forecast(self, X: pd.Series | None = None) -> dict[str, Any]:
        """Status from the current state (optionally after consuming ``X``)."""
        if X is not None:
            self.score(X)
        if self._s_x is None:
            return {"status": "insufficient_data"}
        t = self._s_t
        H = self._h(t)
        l, b = self._s_x
        cr = self._crossing(H)
        per_hour = 3600.0 if t is not None else 1.0
        for c in cr.values():
            eta = c["eta_seconds"]
            far = t is not None and eta > 100 * 365 * 86400  # beyond any useful horizon
            c["eta"] = (None if not math.isfinite(eta) or far else
                        (pd.Timestamp(t + eta, unit="s", tz="UTC").isoformat() if t is not None else eta))
        worst = max(cr.values(), key=lambda c: c["p_within_horizon"], default=None)
        if worst is None:
            status = "no_setpoints"
        elif any(c["eta_seconds"] == 0.0 for c in cr.values()):
            status = "in_alarm"
        elif worst["p_within_horizon"] >= 0.5:
            status = "developing"
        elif worst["p_within_horizon"] >= 0.1:
            status = "watch"
        else:
            status = "ok"
        return {
            "status": status,
            "level": l,
            "slope_per_hour" if t is not None else "slope_per_sample": b * per_hour,
            "as_of": pd.Timestamp(t, unit="s", tz="UTC").isoformat() if t is not None else None,
            "horizon": str(self.horizon),
            "setpoints": cr,
        }

    def predict_path(self, steps: int = 24, every: Any = "1h") -> pd.DataFrame:
        """Forecast mean and 90% band going forward from the current state."""
        l, b = self._s_x
        p00, p01, p11 = self._s_P
        if self._s_t is not None:
            dt = pd.Timedelta(every).total_seconds()
        else:
            dt = float(every) if isinstance(every, (int, float)) else 1.0
        hs = np.arange(1, steps + 1) * dt
        mean = l + b * hs
        qs = self._s_qs or 0.0
        sd = np.sqrt(p00 + 2 * hs * p01 + hs * hs * p11 + self._s_q * hs + qs * hs**3 / 3 + self._s_r)
        idx = (pd.to_datetime(self._s_t + hs, unit="s", utc=True) if self._s_t is not None else pd.RangeIndex(steps))
        return pd.DataFrame({"mean": mean, "lo90": mean - 1.645 * sd, "hi90": mean + 1.645 * sd}, index=idx)


class TrendForecaster(StreamingDetector):
    """Will a tag cross ``low`` or ``high`` within ``horizon``, if its recent trend goes on? Needs no history.

    The trend is the median slope between the last ``window`` of readings (Theil-Sen), so an outlier or a single
    step doesn't look like one. A forecast starts when even the slowest trend the readings support (``z`` standard
    errors slower than the median) crosses within ``horizon``, and lasts until the median trend no longer does, so
    random noise doesn't start it or make it flicker. It never starts once the value is past the threshold, which a
    :class:`~sigint.detectors.univariate.RangeCheck` says better, but one that started before goes on until the
    value is back.

    The score is ``horizon`` over the time left, from 1 (the whole horizon) to 4 (a quarter of it or less, or
    already past), and 0 without a forecast.

    Parameters
    ----------
    low, high: the thresholds (either or both).
    horizon:   how far ahead to look.
    window:    how much of the past makes the trend (default: a quarter of the horizon). Longer than the tag's
               normal cycles, and long enough to hold a dozen readings or more.
    z:         how sure to be that it is a trend.
    """

    name = "trend_forecast"
    default_threshold = 0.5
    _MIN_READINGS = 6
    _MAX_POINTS = 60  # a longer window is averaged down to this many points: every pair of them is compared

    def __init__(self, low: float | None = None, high: float | None = None, horizon: Any = "6h", window: Any = None,
                 z: float = 3.0):
        self.low = low
        self.high = high
        self.horizon = horizon
        self.window = window
        self.z = z
        self.reset()

    def reset(self) -> None:
        self._s_buf: list = []  # [seconds, value], the last window
        self._s_on = False
        self._s_eta: float | None = None  # seconds left at the median trend, while a forecast is on
        self._s_n = 0
        self._s_at: float | None = None  # when the trend was last worked out, and the score then
        self._s_score = 0.0
        self._s_held: float | None = None  # since when a forecast has gone on without enough readings to judge it

    def _seconds(self, v: Any) -> float:
        return float(v) if isinstance(v, (int, float)) else pd.Timedelta(v).total_seconds()

    def update(self, x: Any, t: Any = None) -> float:
        y = float(x) if x is not None else math.nan
        if not math.isfinite(y):
            return math.nan
        ts = to_seconds(t)
        self._s_n += 1
        now = ts if ts is not None else float(self._s_n)
        horizon = self._seconds(self.horizon)
        window = self._seconds(self.window) if self.window is not None else horizon / 4
        buf = self._s_buf
        buf.append([now, y])
        old = 0
        while buf[old][0] <= now - window:
            old += 1
        del buf[:old]
        if self._s_at is not None and 0 <= now - self._s_at < window / (2 * self._MAX_POINTS):
            return self._s_score  # read every second: nothing has changed since the last look
        self._s_at = now
        self._s_score = self._judge(now, window, horizon)
        return self._s_score

    def _judge(self, now: float, window: float, horizon: float) -> float:
        recent = float(np.median([p[1] for p in self._s_buf[-3:]]))
        if (self.low is not None and recent <= self.low) or (self.high is not None and recent >= self.high):
            self._s_held = None
            self._s_eta = 0.0 if self._s_on else None
            return 4.0 if self._s_on else 0.0
        if len(self._s_buf) < self._MIN_READINGS or self._s_buf[-1][0] - self._s_buf[0][0] < window * 2 / 3:
            # just started, or back from a gap: too little to start a forecast on, or, for a window, to end one
            if self._s_on and self._s_held is None:
                self._s_held = now
            if self._s_held is not None and now - self._s_held <= window:
                return 1.0
            self._s_on, self._s_eta, self._s_held = False, None, None
            return 0.0
        self._s_held = None
        buf = np.asarray(self._s_buf, dtype=float)
        level, slope, slowest = self._trend(buf, now)
        eta = self._eta(level, slope)
        self._s_on = eta <= horizon if self._s_on else self._eta(level, slowest) < horizon
        self._s_eta = eta if self._s_on else None
        return min(4.0, max(1.0, horizon / max(eta, 1e-9))) if self._s_on else 0.0

    def _trend(self, buf: np.ndarray, now: float) -> tuple[float, float, float]:
        """``(level now, median slope, the slowest slope the readings support)``; the last is 0 if they support none."""
        if len(buf) > self._MAX_POINTS:
            buf = np.array([part.mean(axis=0) for part in np.array_split(buf, self._MAX_POINTS)])
        t, y = buf[:, 0] - now, buf[:, 1]
        i, j = np.triu_indices(len(t), 1)
        dt = t[j] - t[i]
        slopes = np.sort((y[j] - y[i])[dt > 0] / dt[dt > 0])
        n, pairs = len(t), len(slopes)
        slope = float(np.median(slopes))
        # Readings that wander (each close to the one before) say less than as many independent ones: widen by how alike
        # neighbors are once the trend is taken out (an AR(1) correction, as for Mann-Kendall on correlated data).
        rest = y - slope * t
        rest = rest - rest.mean()
        power = float(rest @ rest)
        alike = min(max(float(rest[1:] @ rest[:-1]) / power, 0.0), 0.95) if power > 1e-12 * float(y @ y) else 0.0
        # the confidence interval of a median slope, from the spread of Kendall's S under no trend
        half = self.z * math.sqrt(n * (n - 1) * (2 * n + 5) / 18 * (1 + alike) / (1 - alike)) / 2
        lo = slopes[max(0, math.floor(pairs / 2 - half))]
        hi = slopes[min(pairs - 1, math.ceil(pairs / 2 + half))]
        slowest = float(lo) if lo > 0 else (float(hi) if hi < 0 else 0.0)
        return float(np.median(y - slope * t)), slope, slowest

    def _eta(self, level: float, slope: float) -> float:
        """Seconds until ``level`` crosses the threshold it is heading for, or infinity."""
        if slope < 0 and self.low is not None:
            return max(level - self.low, 0.0) / -slope
        if slope > 0 and self.high is not None:
            return max(self.high - level, 0.0) / slope
        return math.inf

    @property
    def time_to_threshold(self) -> float | None:
        """Seconds until the threshold is crossed as of the last reading (0 when past it); None without a forecast."""
        return self._s_eta
