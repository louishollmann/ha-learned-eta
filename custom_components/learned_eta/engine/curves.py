"""Learn the air change model from recorded decay curves.

A curve is the exponential part of one airing: CO2 samples plus the series of
indoor temperature, outdoor temperature and wind speed that went with it. The
model `lambda(t) = k * f * sqrt(dT(t) + c * v(t)^2)` is simulated along the
recorded inputs (so a gusty or changing wind counts as it happened, not as one
value at the start) and k, c and the factor f per coupling are chosen so that
the simulated CO2 follows the measured curve best.
"""

from __future__ import annotations

import math
from typing import Any

C_CANDIDATES = [0.0, 0.25, 0.5, 1.0, 2.0, 4.0, 8.0]
K_MIN, K_MAX = 0.008, 0.4
F_MIN, F_MAX = 0.2, 5.0
COARSE_POINTS = 24
FINE_POINTS = 13
MIN_WIND_RANGE = 2.0  # m/s between curves before c is fitted at all


def _input_at(inputs: list[list[Any]], t: float, index: int) -> tuple[int, list[Any]]:
    """The last input row at or before t (rows are sorted by time)."""
    while index + 1 < len(inputs) and inputs[index + 1][0] <= t:
        index += 1
    return index, inputs[index]


def prepare(curve: dict[str, Any]) -> list[tuple[float, float, float, float]] | None:
    """Per interval: (dt_min, g_dT, wind, measured_end) with k, c, f still open."""
    co2 = curve.get("co2") or []
    inputs = curve.get("inputs") or []
    if len(co2) < 3 or not inputs:
        return None
    rows = []
    idx = 0
    for (t0, _), (t1, c1) in zip(co2, co2[1:]):
        if t1 <= t0:
            continue
        idx, row = _input_at(inputs, t0, idx)
        indoor, outdoor, wind = row[1], row[2], row[3]
        dt = abs(indoor - outdoor) if indoor is not None and outdoor is not None else 15.0
        rows.append(((t1 - t0) / 60.0, max(dt, 0.5), float(wind or 0.0), float(c1)))
    return rows or None


def curve_sse(
    curve: dict[str, Any],
    rows: list[tuple[float, float, float, float]],
    k: float,
    c: float,
    factor: float,
    baseline: float,
) -> float:
    """Squared error of the simulated against the measured curve."""
    level = float(curve["co2"][0][1])
    eq = max(float(curve.get("eq", baseline)), baseline - 20.0)
    sse = 0.0
    for dt_min, d_t, wind, measured in rows:
        lam = k * factor * math.sqrt(d_t + c * wind * wind)
        level = eq + (level - eq) * math.exp(-lam * dt_min)
        sse += (level - measured) ** 2
    return sse


def _best(values: list[float], cost) -> float:
    return min(values, key=cost)


def _grid(low: float, high: float, points: int) -> list[float]:
    step = (math.log(high) - math.log(low)) / (points - 1)
    return [math.exp(math.log(low) + i * step) for i in range(points)]


def _search(low: float, high: float, cost) -> float:
    """Coarse log grid, then a fine one around the best value."""
    best = _best(_grid(low, high, COARSE_POINTS), cost)
    span = (high / low) ** (1 / (COARSE_POINTS - 1))
    return _best(_grid(max(best / span, low), min(best * span, high), FINE_POINTS), cost)


def wind_range(curves: list[dict[str, Any]]) -> float:
    winds = [r[3] or 0.0 for curve in curves for r in curve.get("inputs") or [] if len(r) > 3]
    return max(winds) - min(winds) if winds else 0.0


def fit_model(
    curves: list[dict[str, Any]], baseline: float, c_now: float
) -> tuple[float, float, int] | None:
    """k and c from closed-door curves; None without usable curves."""
    prepared = [(cv, prepare(cv)) for cv in curves]
    prepared = [(cv, rows) for cv, rows in prepared if rows]
    if not prepared:
        return None
    candidates = (
        C_CANDIDATES if wind_range([cv for cv, _ in prepared]) > MIN_WIND_RANGE else [c_now]
    )
    best: tuple[float, float, float] | None = None
    for c in candidates:

        def cost(k: float, c: float = c) -> float:
            return sum(curve_sse(cv, rows, k, c, 1.0, baseline) for cv, rows in prepared)

        k = _search(K_MIN, K_MAX, cost)
        total = cost(k)
        if best is None or total < best[0]:
            best = (total, k, c)
    assert best is not None
    return best[1], best[2], len(prepared)


def fit_factor(
    curves: list[dict[str, Any]], baseline: float, k: float, c: float
) -> tuple[float, int] | None:
    """The factor on the closed-door model that fits these curves best."""
    prepared = [(cv, prepare(cv)) for cv in curves]
    prepared = [(cv, rows) for cv, rows in prepared if rows]
    if not prepared:
        return None

    def cost(f: float) -> float:
        return sum(curve_sse(cv, rows, k, c, f, baseline) for cv, rows in prepared)

    return _search(F_MIN, F_MAX, cost), len(prepared)
