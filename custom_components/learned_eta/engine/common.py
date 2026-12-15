"""Shared pieces of the estimation engines (no Home Assistant imports)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Estimate:
    """What an engine reports on every tick."""

    progress: float  # 0..100
    remaining: float | None  # seconds, None = cannot be reached
    phase: str


class ProgressSmoother:
    """Turn a (jumpy) remaining-time estimate into a smooth, monotonic bar.

    Every tick the bar covers the share dt / remaining of what is left. If the
    estimate is right, the bar is linear in time; if it changes, the bar only
    speeds up or slows down and never jumps or runs backwards.
    """

    def __init__(self, cap: float = 0.99) -> None:
        self.cap = cap
        self.value = 0.0  # 0..1

    def step(self, dt: float, remaining: float | None) -> float:
        if remaining is None or dt <= 0:
            return self.value
        self.value = min(self.value + (1.0 - self.value) * dt / max(remaining, dt), self.cap)
        return self.value

    def raise_to(self, value: float) -> None:
        self.value = max(self.value, min(value, self.cap))


class RemainingSmoother:
    """Steady countdown from a jumpy remaining-time estimate.

    Every tick the shown value counts down by dt and then moves a share
    dt / tau towards the newest estimate, so single outliers barely show and
    a real change of pace comes through within a few seconds.
    """

    def __init__(self, tau: float, start: float | None = None) -> None:
        self.tau = tau
        self.value = start

    def step(self, dt: float, estimate: float | None) -> float | None:
        if estimate is None:
            self.value = None
            return None
        if self.value is None:
            self.value = estimate
            return estimate
        shown = max(self.value - dt, 0.0)
        shown += (estimate - shown) * min(dt / self.tau, 1.0)
        self.value = max(shown, min(estimate, 0.5))
        return self.value


def ema(old: float, new: float, weight: float = 0.3) -> float:
    """Exponential moving average; `weight` is the share of the new value."""
    return (1.0 - weight) * old + weight * new
