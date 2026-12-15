"""Replay recorded runs through the engines, second by second."""

from __future__ import annotations

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from custom_components.learned_eta.engine.kettle import KettleEngine  # noqa: E402
from custom_components.learned_eta.engine.ventilation import VentilationEngine  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str) -> list[dict]:
    return json.loads((FIXTURES / name).read_text())["runs"]


def replay_kettle(engine: KettleEngine, run: dict) -> tuple[list, dict]:
    boiling = run["status"] == "heating"
    engine.start(0.0, run["start_temp"], boiling, 100.0, run["warm_target"])
    temps = list(run["temperature"])
    trace = []
    t = 0.0
    end = run["end_s"]
    while t < end:
        t = min(t + 1.0, end)
        while temps and temps[0][0] <= t:
            engine.on_temperature(*temps.pop(0))
        est = engine.tick(t)
        trace.append((t, est.progress, est.remaining, est.phase))
    summary = engine.finish(end, True)
    return trace, summary


def replay_ventilation(
    engine: VentilationEngine, run: dict, until: float | None = None
) -> tuple[list, dict]:
    wind = run["wind_kmh"] / 3.6
    engine.start(0.0, run["start_co2"], run["indoor"], run["outdoor"], wind)
    co2 = list(run["co2"])
    window = [w for w in run["window"] if w[0] > 0]
    end = run["end_s"] if until is None else until
    trace = []
    t = 0.0
    while t < end:
        t = min(t + 1.0, end)
        while window and window[0][0] <= t:
            when, state = window.pop(0)
            # a short off -> on flip = window moved (e.g. tilted)
            if state == "on":
                engine.window_changed(when)
        while co2 and co2[0][0] <= t:
            engine.on_co2(*co2.pop(0))
        est = engine.tick(t)
        trace.append((t, est.progress, est.remaining, est.phase))
    return trace, engine.finish(end)


def first_reach(trace: list, target: float, run: dict) -> float | None:
    for t, v in run["co2"]:
        if v <= target:
            return t
    return None
