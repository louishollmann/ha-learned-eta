"""Replay recorded runs through the engines (no Home Assistant needed)."""

from __future__ import annotations

import itertools

import pytest

from custom_components.learned_eta.engine.common import ProgressSmoother
from custom_components.learned_eta.engine.kettle import KettleEngine
from custom_components.learned_eta.engine.ventilation import VentilationEngine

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
