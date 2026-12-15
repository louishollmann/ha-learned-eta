"""Time-based progress for an electric kettle.

A heating run has three parts, and each one counts with its duration:

* lag: the element warms up, the water temperature does not move yet
* heating: at constant power the temperature rises almost linearly
* tail (boiling only): from `boil_target - 2` until the kettle switches off

Before the first degree of rise the engine estimates with learned values;
afterwards it fits a line through the degree steps of the last seconds. The
kettle reports whole degrees at irregular moments (0.5 to 3 s apart), so the
rate of a few steps alone jumps around; the fit and a smoothed remaining time
keep the countdown steady.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .common import Estimate, ProgressSmoother, RemainingSmoother, ema

PHASE_WAITING = "waiting"
PHASE_RUNNING = "running"
PHASE_FINISHING = "finishing"
PHASE_DONE = "done"

DEFAULT_PARAMS: dict[str, float] = {
    "lag_s": 10.0,  # seconds until the first degree of rise
    "rate": 1.0,  # degrees per second while heating
    "tail_s": 15.0,  # seconds from boil_target - 2 until switch-off
}

CAUTION = 0.85  # assume a slightly slower rate until the real one is measured
RATE_WINDOW_S = 25.0  # measured rate = line fit over the steps of the last N seconds
MIN_FIT_STEPS = 3
FULL_TRUST_AFTER = 10.0  # degrees of rise until the measurement counts fully
REMAINING_TAU_S = 5.0  # time constant of the shown remaining time
LEARN_MIN_RISE = 15.0  # degrees of rise needed to learn from a run
LEARN_WEIGHT = 0.3


@dataclass
class KettleRun:
    """One heating run."""

    started: float
    start_temp: float
    boiling: bool
    end_temp: float  # temperature at which heating counts as reached
    tail_s: float
    lag_s: float
    prior_rate: float
    steps: list[tuple[float, float]] = field(default_factory=list)  # (t, temp)
    max_temp: float = 0.0
    reached_end_at: float | None = None
    last_tick: float = 0.0
    estimate_at_start: float = 0.0
    trace: list[tuple[int, int]] = field(default_factory=list)  # (s, %)


class KettleEngine:
    """Estimate progress and remaining time of kettle runs and learn from them."""

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        self.params: dict[str, float] = {**DEFAULT_PARAMS, **(params or {})}
        self.run: KettleRun | None = None
        self.smoother = ProgressSmoother()
        self.countdown = RemainingSmoother(REMAINING_TAU_S)
        self.last_estimate = Estimate(0.0, 0.0, "idle")

    # ---- run control -------------------------------------------------
    def start(
        self,
        now: float,
        temp: float,
        boiling: bool,
        boil_target: float = 100.0,
        warm_target: float | None = None,
    ) -> None:
        if boiling or warm_target is None:
            end_temp = boil_target - 2.0
            tail = self.params["tail_s"] if boiling else 0.0
        else:
            end_temp = warm_target + 1.0
            tail = 0.0
        self.run = KettleRun(
            started=now,
            start_temp=temp,
            boiling=boiling,
            end_temp=end_temp,
            tail_s=tail,
            lag_s=self.params["lag_s"],
            prior_rate=self.params["rate"],
            max_temp=temp,
            last_tick=now,
        )
        self.smoother = ProgressSmoother()
        rest = self._remaining(now)
        self.countdown = RemainingSmoother(REMAINING_TAU_S, rest)
        self.run.estimate_at_start = rest
        self.last_estimate = Estimate(0.0, rest, PHASE_WAITING)

    def on_temperature(self, when: float, temp: float) -> None:
        run = self.run
        if run is None or temp <= run.max_temp:
            return
        run.max_temp = temp
        if temp >= run.start_temp + 1.0:
            run.steps.append((when, temp))
        if run.reached_end_at is None and temp >= run.end_temp:
            run.reached_end_at = when

    def tick(self, now: float) -> Estimate:
        run = self.run
        if run is None:
            return self.last_estimate
        dt = max(now - run.last_tick, 0.0)
        run.last_tick = now
        rest = self.countdown.step(dt, self._remaining(now))
        value = self.smoother.step(dt, rest)
        elapsed = now - run.started
        if not run.trace or elapsed - run.trace[-1][0] >= 5:
            run.trace.append((round(elapsed), round(value * 100)))
        self.last_estimate = Estimate(round(value * 100, 1), rest, self._phase())
        return self.last_estimate

    def finish(self, now: float, completed: bool) -> dict[str, Any] | None:
        """End the run; learn from it if it completed. Returns a summary."""
        run = self.run
        self.run = None
        if run is None:
            return None
        total = now - run.started
        summary: dict[str, Any] = {
            "completed": completed,
            "boiling": run.boiling,
            "start_temp": run.start_temp,
            "max_temp": run.max_temp,
            "duration_s": round(total, 1),
            "estimate_at_start_s": round(run.estimate_at_start, 1),
        }
        if completed:
            self.last_estimate = Estimate(100.0, 0.0, PHASE_DONE)
            summary["max_error_pct"] = (
                max((abs(p - e / total * 100) for e, p in run.trace), default=0) if total > 0 else 0
            )
        else:
            self.last_estimate = Estimate(0.0, 0.0, "idle")
        if not completed or not run.steps:
            summary["learned"] = False
            return summary

        first_t, first_temp = run.steps[0]
        if run.reached_end_at is not None:
            end_t = run.reached_end_at
            end_temp = next(t for w, t in run.steps if w >= run.reached_end_at)
        else:
            end_t, end_temp = run.steps[-1]
        lag = first_t - run.started
        rate = (end_temp - first_temp) / (end_t - first_t) if end_t > first_t else 0
        summary.update(lag_s=round(lag, 1), rate=round(rate, 3))
        tail = None
        if run.boiling and run.reached_end_at is not None:
            tail = now - run.reached_end_at
            summary["tail_s"] = round(tail, 1)

        learn = end_temp - first_temp >= LEARN_MIN_RISE and rate > 0
        summary["learned"] = learn
        if learn:
            self.params["rate"] = round(
                min(max(ema(self.params["rate"], rate, LEARN_WEIGHT), 0.05), 5.0), 4
            )
            if 0 <= lag < 60:
                self.params["lag_s"] = round(ema(self.params["lag_s"], lag), 2)
            if tail is not None and 0 <= tail < 90:
                self.params["tail_s"] = round(ema(self.params["tail_s"], tail), 2)
        return summary

    # ---- internals ---------------------------------------------------
    def _phase(self) -> str:
        run = self.run
        if run is None:
            return "idle"
        if run.reached_end_at is not None:
            return PHASE_FINISHING
        if not run.steps:
            return PHASE_WAITING
        return PHASE_RUNNING

    def _remaining(self, now: float) -> float:
        run = self.run
        assert run is not None
        elapsed = now - run.started
        if run.reached_end_at is not None:
            return max(run.tail_s - (now - run.reached_end_at), 1.0)
        prior = run.prior_rate * CAUTION
        if not run.steps:
            to_go = max(run.end_temp - run.start_temp - 1.0, 0.0)
            return max(run.lag_s - elapsed, 2.0) + to_go / prior + run.tail_s
        measured = self._fitted_rate(now)
        weight = min((run.max_temp - run.steps[0][1]) / FULL_TRUST_AFTER, 1.0)
        if measured is None:
            measured, weight = prior, 0.0
        rate = max(weight * measured + (1 - weight) * prior, 0.05)
        # the water keeps warming between two reported degrees
        last_t, last_temp = run.steps[-1]
        temp_now = last_temp + min((now - last_t) * rate, 0.9)
        to_go = max(run.end_temp - temp_now, 0.0) / rate
        return max(to_go, 0.5) + run.tail_s

    def _fitted_rate(self, now: float) -> float | None:
        """Least-squares slope through the recent degree steps (degrees/s)."""
        run = self.run
        assert run is not None
        recent = [(t, c) for t, c in run.steps if t >= now - RATE_WINDOW_S]
        if len(recent) < MIN_FIT_STEPS:
            recent = run.steps[-MIN_FIT_STEPS:]
        if len(recent) < 2:
            return None
        n = len(recent)
        mean_t = sum(t for t, _ in recent) / n
        mean_c = sum(c for _, c in recent) / n
        var = sum((t - mean_t) ** 2 for t, _ in recent)
        if var <= 0:
            return None
        slope = sum((t - mean_t) * (c - mean_c) for t, c in recent) / var
        return slope if slope > 0 else None
