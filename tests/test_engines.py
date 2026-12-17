"""Replay recorded runs through the engines (no Home Assistant needed)."""

from __future__ import annotations

import itertools
import json
import math

import pytest

from custom_components.learned_eta.engine.common import ProgressSmoother
from custom_components.learned_eta.engine.kettle import KettleEngine
from custom_components.learned_eta.engine.ventilation import (
    REGIME_DOOR,
    REGIME_DRAFT,
    REGIME_SEPARATE,
    VentilationEngine,
)

from .replay import first_reach, load, replay_kettle, replay_ventilation

KETTLE = {r["name"]: r for r in load("kettle_runs.json")}
VENT = {r["name"]: r for r in load("ventilation_runs.json")}


def _monotonic(trace: list) -> bool:
    values = [p for _, p, _, _ in trace]
    return all(b >= a for a, b in zip(values, values[1:]))


def test_smoother_is_linear_when_estimate_is_right() -> None:
    sm = ProgressSmoother()
    for t in range(1, 51):
        sm.step(1.0, 100 - t + 1)
    assert sm.value == pytest.approx(0.5, abs=0.01)


@pytest.mark.parametrize(
    ("name", "max_error"),
    [
        ("small_from_47", 6),
        ("small_from_23", 6),
        ("small_from_24", 6),
        ("small_from_21", 6),
        ("warm_to_55", 20),
    ],
)
def test_kettle_progress_follows_time(name: str, max_error: float) -> None:
    run = KETTLE[name]
    trace, summary = replay_kettle(KettleEngine(), run)
    end = run["end_s"]
    error = max(abs(p - t / end * 100) for t, p, _, _ in trace)
    assert error <= max_error
    assert _monotonic(trace)
    assert summary["learned"] is True


@pytest.mark.parametrize("name", sorted(KETTLE))
def test_kettle_countdown_is_steady(name: str) -> None:
    """The kettle reports degrees at irregular moments; the countdown must not jump."""
    trace, _ = replay_kettle(KettleEngine(), KETTLE[name])
    remaining = [r for _, _, r, _ in trace]
    changes = [b - (a - 1.0) for a, b in itertools.pairwise(remaining)]
    assert max(changes) <= 4.0
    assert min(changes) >= -8.0


def test_kettle_learns_towards_measured_values() -> None:
    engine = KettleEngine({"lag_s": 30.0, "rate": 0.4, "tail_s": 30.0})
    run = KETTLE["small_from_23"]
    for _ in range(8):
        _, summary = replay_kettle(engine, run)
    assert engine.params["rate"] == pytest.approx(summary["rate"], rel=0.1)
    assert engine.params["lag_s"] == pytest.approx(summary["lag_s"], abs=2)
    assert engine.params["tail_s"] == pytest.approx(summary["tail_s"], abs=2)


def test_kettle_abort_does_not_learn() -> None:
    engine = KettleEngine()
    engine.start(0, 20, True)
    engine.on_temperature(12, 21)
    engine.tick(13)
    summary = engine.finish(13, completed=False)
    assert summary["learned"] is False
    assert engine.params["rate"] == 1.0


@pytest.mark.parametrize("name", ["wide_open_windy", "wide_open_calm"])
def test_ventilation_reaches_target_close_to_estimate(name: str) -> None:
    run = VENT[name]
    engine = VentilationEngine({"baseline": 395.0})
    trace, summary = replay_ventilation(engine, run)
    reach = first_reach(trace, 445, run)
    assert summary["reached_target"]
    assert _monotonic(trace)
    # after 3 minutes the bar is within 15 points of the true time share
    for t, p, _, _phase in trace:
        if 180 <= t < reach - 30:
            assert abs(p - t / reach * 100) <= 15, (t, p)
    assert "air_change" in summary["learned"]


def test_ventilation_tilted_window_is_reported_unreachable() -> None:
    run = VENT["open_then_tilted"]
    trace, summary = replay_ventilation(VentilationEngine({"baseline": 395.0}), run)
    phases = {t: phase for t, _, _, phase in trace}
    assert phases[900] == "unreachable"
    assert summary["window_changes"] == 1
    assert not summary["reached_target"]


def test_ventilation_learns_baseline_from_low_levels() -> None:
    engine = VentilationEngine({"baseline": 450.0})
    replay_ventilation(engine, VENT["wide_open_windy"])
    assert engine.baseline < 440


def test_presence_raises_expected_equilibrium() -> None:
    run = VENT["open_then_tilted"]
    empty = VentilationEngine({"baseline": 395.0})
    busy = VentilationEngine({"baseline": 395.0, "occupied_rate": 40.0})
    t_empty = t_busy = None
    for engine, occupied in ((empty, False), (busy, True)):
        engine.start(0, run["start_co2"], run["indoor"], run["outdoor"], 3.6, occupied)
        engine.window_changed(117)
        for t, v in run["co2"]:
            engine.on_co2(t, v)
            if engine.tick(t).phase == "unreachable":
                if occupied:
                    t_busy = t_busy or t
                else:
                    t_empty = t_empty or t
    assert t_busy is not None and t_empty is not None
    assert t_busy <= t_empty


def test_presence_does_not_report_unreachable_while_still_falling() -> None:
    """Living room with someone inside, window wide open: level falls steadily."""
    co2 = [
        (12.2, 874),
        (41.8, 866),
        (71.5, 836),
        (101.3, 795),
        (131.0, 768),
        (160.6, 748),
        (190.4, 722),
        (220.1, 701),
        (249.9, 686),
        (279.6, 674),
    ]
    engine = VentilationEngine({"baseline": 395.0})
    engine.start(0, 873, 22.7, 7.7, 13.7 / 3.6, occupied=True)
    pending = list(co2)
    for t in range(1, 281):
        while pending and pending[0][0] <= t:
            engine.on_co2(*pending.pop(0))
        estimate = engine.tick(t)
        assert estimate.phase != "unreachable", t
    assert estimate.remaining is not None


def _plateau_above_target() -> list[tuple[float, float]]:
    """Fast decay to a noisy level just above the target, then a late fall below it."""
    noise = [12, -8, 20, -15, 5, 25, -10, 0]
    points = [
        (float(t), 470 + 1400 * math.exp(-t / 180) + noise[(t // 30) % 8])
        for t in range(0, 2400, 30)
    ]
    return points + [(2400.0 + 30 * k, 470.0 - 12 * k) for k in range(1, 8)]


def test_unreachable_does_not_flip_back_on_noise() -> None:
    engine = VentilationEngine({"baseline": 395.0})
    points = _plateau_above_target()
    engine.start(0, 1900, 21, 5, 2.0)
    pending, phases = list(points), []
    for t in range(1, int(points[-1][0]) + 5, 5):
        while pending and pending[0][0] <= t:
            engine.on_co2(*pending.pop(0))
        phases.append((t, engine.tick(t).phase))
    first = next(t for t, phase in phases if phase == "unreachable")
    # stays "not reachable" while the level only wobbles around the plateau ...
    assert all(phase == "unreachable" for t, phase in phases if first <= t < 2400)
    # ... and comes back once it really falls below the target
    assert phases[-1][1] == "done"


def test_unreachable_resumes_when_the_level_falls_clearly() -> None:
    engine = VentilationEngine({"baseline": 395.0})
    points = [p for p in _plateau_above_target() if p[0] < 1500]
    # someone leaves the room: the level falls on towards the baseline
    points += [(1500.0 + 30 * k, 480 - 4 * k) for k in range(1, 20)]
    engine.start(0, 1900, 21, 5, 2.0)
    pending, phases = list(points), []
    for t in range(1, int(points[-1][0]) + 5, 5):
        while pending and pending[0][0] <= t:
            engine.on_co2(*pending.pop(0))
        phases.append(engine.tick(t).phase)
    first = phases.index("unreachable")
    assert "running" in phases[first:]


def test_ventilation_run_survives_a_snapshot() -> None:
    run = VENT["wide_open_windy"]
    engine = VentilationEngine({"baseline": 395.0})
    engine.start(0, run["start_co2"], run["indoor"], run["outdoor"], 3.0)
    for t, v in run["co2"][:8]:
        engine.on_co2(t, v)
        engine.tick(t)
    stamp = run["co2"][7][0]
    saved = json.loads(json.dumps(engine.snapshot()))
    copy = VentilationEngine({"baseline": 395.0})
    copy.restore(saved)
    a, b = engine.tick(stamp + 5), copy.tick(stamp + 5)
    assert a == b
    for t, v in run["co2"][8:]:
        engine.on_co2(t, v)
        copy.on_co2(t, v)
    end = run["co2"][-1][0] + 5
    assert engine.tick(end) == copy.tick(end)
    assert copy.finish(end)["reached_target"]


def _feed(engine: VentilationEngine, run: dict, regime: str) -> dict:
    engine.start(
        0.0, run["start_co2"], run["indoor"], run["outdoor"], run["wind_kmh"] / 3.6, regime=regime
    )
    for t, v in run["co2"]:
        engine.on_co2(t, v)
        engine.tick(t)
    return engine.finish(run["end_s"])


def test_open_door_changes_the_prior_air_change_rate() -> None:
    engine = VentilationEngine({"baseline": 395.0})
    rates = {}
    for regime in (REGIME_SEPARATE, REGIME_DOOR, REGIME_DRAFT):
        engine.start(0.0, 800, 21.0, 5.0, 2.0, regime=regime)
        rates[regime] = engine.details["prior_lambda_per_min"]
        engine.finish(1.0)
    assert rates[REGIME_DOOR] < rates[REGIME_SEPARATE] < rates[REGIME_DRAFT]


def test_regime_change_starts_a_new_segment_and_rescales_the_rate() -> None:
    run = VENT["wide_open_windy"]
    engine = VentilationEngine({"baseline": 395.0})
    engine.start(0.0, run["start_co2"], run["indoor"], run["outdoor"], 3.0, regime=REGIME_DOOR)
    for t, v in run["co2"][:10]:
        engine.on_co2(t, v)
    fit = engine.run.segments[-1].fit
    assert fit is not None
    stamp = run["co2"][9][0]
    assert not engine.regime_changed(stamp, REGIME_DOOR)  # nothing new
    assert engine.regime_changed(stamp, REGIME_DRAFT)
    assert len(engine.run.segments) == 2
    engine.tick(stamp + 1)
    # until the new segment has its own fit, the measured rate is carried over, scaled
    expected = fit.lam * engine.factor(REGIME_DRAFT) / engine.factor(REGIME_DOOR)
    assert engine.details["prior_lambda_per_min"] == pytest.approx(
        min(max(engine.run.prior_lam * engine.factor(REGIME_DRAFT), 0.02), 2.0), rel=0.01
    )
    summary = engine.finish(stamp + 2)
    assert summary["regimes"] == [REGIME_DOOR, REGIME_DRAFT]
    assert expected > fit.lam


def test_air_change_is_learned_per_regime() -> None:
    run = VENT["wide_open_windy"]
    engine = VentilationEngine({"baseline": 395.0})
    k_before = engine.params["k"]
    summary = _feed(engine, run, REGIME_DRAFT)
    assert summary["regime"] == REGIME_DRAFT
    assert "air_change" in summary["learned"]
    # a run with the door open must not move the closed-door model ...
    assert engine.params["k"] == k_before
    # ... but the factor of that regime moves towards what was measured
    assert engine.params["regime_factor"][REGIME_DRAFT] != 1.8
    assert engine.params["regime_factor"][REGIME_DOOR] == 0.7
    assert engine.params["runs"][-1]["regime"] == REGIME_DRAFT


def test_closed_door_runs_still_learn_the_model() -> None:
    engine = VentilationEngine({"baseline": 395.0})
    summary = _feed(engine, VENT["wide_open_windy"], REGIME_SEPARATE)
    assert "air_change" in summary["learned"]
    assert engine.params["k"] != 0.04
    assert engine.params["regime_factor"] == {REGIME_DOOR: 0.7, REGIME_DRAFT: 1.8}


def test_regime_survives_a_snapshot() -> None:
    run = VENT["wide_open_windy"]
    engine = VentilationEngine({"baseline": 395.0})
    engine.start(0.0, run["start_co2"], run["indoor"], run["outdoor"], 3.0, regime=REGIME_DOOR)
    engine.on_co2(30, run["co2"][0][1])
    engine.regime_changed(40.0, REGIME_DRAFT)
    saved = json.loads(json.dumps(engine.snapshot()))
    copy = VentilationEngine({"baseline": 395.0})
    copy.restore(saved)
    assert [seg.regime for seg in copy.run.segments] == [REGIME_DOOR, REGIME_DRAFT]


def test_old_snapshot_without_regimes_still_loads() -> None:
    engine = VentilationEngine({"baseline": 395.0})
    engine.start(0.0, 800, 21.0, 5.0, 2.0)
    saved = json.loads(json.dumps(engine.snapshot()))
    saved["run"].pop("regime")
    for seg in saved["run"]["segments"]:
        seg.pop("regime")
    copy = VentilationEngine({"baseline": 395.0})
    copy.restore(saved)
    assert copy.run.segments[0].regime == REGIME_SEPARATE


def test_old_runs_without_regime_drop_out_once_enough_marked_runs_exist() -> None:
    legacy = [{"lam": 0.5, "dT": 15.0, "wind": 2.0} for _ in range(10)]
    engine = VentilationEngine({"baseline": 395.0, "runs": list(legacy)})
    run = VENT["wide_open_windy"]
    for _ in range(7):
        engine.params["runs"].append(
            {"lam": 0.16, "dT": 15.0, "wind": 2.0, "regime": REGIME_SEPARATE}
        )
    _feed(engine, run, REGIME_SEPARATE)  # the eighth marked run
    assert all("regime" in r for r in engine.params["runs"])
    assert engine.params["k"] < 0.1  # the legacy rate of 0.5 no longer pulls it up


def _synthetic_run(k: float, c: float, factor: float, wind_of, regime: str, seed: int = 0) -> dict:
    """A decay with a wind that changes while it runs, sampled like the real sensor."""
    import random

    rng = random.Random(seed)
    level, eq, indoor, outdoor = 900.0, 395.0, 21.0, 5.0
    co2, t = [], 0.0
    while t <= 900:
        co2.append([round(t), round(level + rng.uniform(-2, 2))])
        lam = k * factor * math.sqrt(abs(indoor - outdoor) + c * wind_of(t) ** 2)
        level = eq + (level - eq) * math.exp(-lam * 30 / 60)
        t += 30
    inputs = [[0, indoor, outdoor, wind_of(0)]]
    for t in range(60, 900, 60):
        inputs.append([t, indoor, outdoor, round(wind_of(t), 2)])
    return {"regime": regime, "eq": 395.0, "occ": False, "co2": co2, "inputs": inputs}


def test_model_is_fitted_to_curves_with_a_changing_wind() -> None:
    from custom_components.learned_eta.engine.curves import fit_model

    curves = [
        _synthetic_run(
            0.05,
            1.0,
            1.0,
            lambda t, s=s: 1.0 + 4.0 * (t / 900) * (s % 3 + 1) / 3,
            REGIME_SEPARATE,
            seed=s,
        )
        for s in range(8)
    ]
    k, c, n = fit_model(curves, 395.0, 1.0)
    assert n == 8
    assert k == pytest.approx(0.05, rel=0.15)
    assert c == pytest.approx(1.0, abs=1.1)


def test_coupling_factor_is_fitted_to_curves() -> None:
    from custom_components.learned_eta.engine.curves import fit_factor

    curves = [
        _synthetic_run(0.05, 1.0, 1.8, lambda t: 2.0 + (t % 300) / 300, REGIME_DRAFT, seed=s)
        for s in range(3)
    ]
    factor, n = fit_factor(curves, 395.0, 0.05, 1.0)
    assert n == 3
    assert factor == pytest.approx(1.8, rel=0.1)


def test_engine_learns_from_curves_once_there_are_enough() -> None:
    engine = VentilationEngine({"baseline": 395.0})
    run = VENT["wide_open_windy"]
    for _ in range(6):
        engine.start(0.0, run["start_co2"], run["indoor"], run["outdoor"], 3.0)
        engine.set_inputs(30.0, run["indoor"], run["outdoor"], 5.0)  # the wind picks up
        for t, v in run["co2"]:
            engine.on_co2(t, v)
            engine.tick(t)
        summary = engine.finish(run["end_s"])
    assert len(engine.params["curves"]) == 6
    assert summary["wind_max"] == 5.0 and 3.0 < summary["wind_mean"] < 5.0
    assert [row[3] for row in summary["inputs"]] == [3.0, 5.0]
    curve = engine.params["curves"][-1]
    assert [row[3] for row in curve["inputs"]][-1] == 5.0
    assert engine.params["k"] != 0.04  # fitted, not the default


def test_inputs_are_only_logged_when_they_change() -> None:
    engine = VentilationEngine({"baseline": 395.0})
    engine.start(0.0, 800, 21.0, 5.0, 2.0)
    engine.set_inputs(10.0, 21.02, 5.0, 2.03)  # below the step
    engine.set_inputs(20.0, 21.0, 5.0, None)  # unknown keeps the last wind
    engine.set_inputs(30.0, 21.0, 5.0, 3.0)
    assert [row[3] for row in engine.run.inputs] == [2.0, 3.0]
