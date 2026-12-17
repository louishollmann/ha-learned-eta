"""Remaining airing time from the CO2 decay of a room.

With the window open the CO2 level falls exponentially towards an
equilibrium: C(t) = E + A * exp(-lambda * t). With a wide open window and
nobody adding CO2, E is the outdoor baseline of the sensor. A tilted window
or people in the room keep E higher, sometimes above the target; then the
target cannot be reached and the engine says so instead of guessing.

Before the level starts to fall, the air change rate is estimated from the
indoor/outdoor temperature difference (stack effect) and the wind speed:
lambda = k * sqrt(dT + c * v^2). k and c are learned from finished runs, the
baseline is learned per room from the lowest levels seen while airing.

A door to a neighbouring room changes the physics. With the door open the air
of both rooms mixes (bigger volume, the neighbour's CO2 leaks in) and with a
window open in the neighbouring room as well, a draught goes through. The air
change rate is therefore learned per "regime" (door closed / door open /
draught) as a factor on the model above, and a change of regime starts a new
segment of the run, just like moving the window.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import math
from typing import Any

from .common import Estimate, ProgressSmoother, ema
from .curves import fit_factor, fit_model

PHASE_WAITING = "waiting"
PHASE_RUNNING = "running"
PHASE_UNREACHABLE = "unreachable"
PHASE_DONE = "done"

REGIME_SEPARATE = "separate"  # no door, or the door is closed
REGIME_DOOR = "door_open"  # door open, neighbouring window closed
REGIME_DRAFT = "through_draft"  # door open and a window open in the neighbouring room
REGIMES = (REGIME_SEPARATE, REGIME_DOOR, REGIME_DRAFT)

DEFAULT_PARAMS: dict[str, Any] = {
    "baseline": 420.0,  # ppm the sensor shows for outdoor air
    "lag_s": 60.0,  # window open -> level starts to fall
    "k": 0.04,  # 1/min per sqrt(K)
    "c_wind": 1.0,  # K per (m/s)^2
    "occupied_rate": 3.0,  # ppm/min people add while airing (equilibrium = B + rate/lambda)
    "runs": [],  # [{"lam": 1/min, "dT": K, "wind": m/s, "regime": ...}]
    # air change rate with the door open relative to the closed-door model
    "regime_factor": {REGIME_DOOR: 0.7, REGIME_DRAFT: 1.8},
    # decay curves of the latest runs (CO2 + the inputs that went with it), the
    # model is fitted to these once there are enough of them
    "curves": [],
}
CURVES_MIN = 5  # closed-door curves before the model is fitted to curves instead of run values
INPUT_STEP = {
    "indoor": 0.1,
    "outdoor": 0.1,
    "wind": 0.1,
}  # changes smaller than this are not logged

DECAY_START_DROP = 15.0  # ppm below the segment start = decay has started
CAUTION = 0.9  # assume slightly slower air change until measured
FULL_TRUST_SAMPLES = 5  # decay samples until the fit counts fully
MIN_SAMPLES_UNREACHABLE = 8
FLAT_WINDOW_S = 150.0  # the level counts as flat if it fell less than ...
FLAT_SHARE = 0.12  # ... this share of the distance to the target in that time
UNREACHABLE_MARGIN = 15.0  # ppm the equilibrium must sit above the target
# once "not reachable", it stays so for a while, and then the (averaged) level
# has to fall clearly within FLAT_WINDOW_S before it counts as running again (sensor noise of +-20 ppm
# around a plateau would otherwise flip it every few minutes)
RESUME_DROP_PPM = 15.0
RESUME_DROP_SHARE = 0.25  # ... or this share of what is left to the target
RESUME_MEAN_SAMPLES = 4  # the level is the mean of the last samples
UNREACHABLE_HOLD_S = 300.0  # shown at least this long once "not reachable"
MAX_REASONABLE_REST_S = 2 * 3600
EQUILIBRIUM_PRIOR_WEIGHT = 0.3  # pseudo-observations pulling E to the baseline
LAMBDA_GRID = [0.003 * (2.0 / 0.003) ** (i / 119) for i in range(120)]  # 1/min
MAX_STORED_RUNS = 30
# Runs from before the door coupling carry no "regime": nobody knows whether the
# door was open. They feed the model until this many marked closed-door runs exist.
LEGACY_RUNS_UNTIL = 8


@dataclass
class Fit:
    """Exponential fit of one decay."""

    lam: float  # 1/min
    equilibrium: float
    amplitude: float  # at tau = 0
    rmse: float
    n: int


def fit_decay(
    points: list[tuple[float, float]],
    baseline: float,
    prior_weight: float,
    occupied_rate: float = 0.0,
) -> Fit | None:
    """Least-squares fit of C = E + A * exp(-lam * tau) (tau in minutes).

    E is pulled towards its expected value with `prior_weight`
    pseudo-observations, so short or noisy decays do not invent an
    equilibrium. Expected is the baseline, plus occupied_rate / lam when
    someone is in the room (people keep adding CO2 while airing).
    """
    n = len(points)
    if n < 3:
        return None
    best: tuple[float, Fit] | None = None
    sc = sum(c for _, c in points)
    lower = baseline - 20.0
    for lam in LAMBDA_GRID:
        xs = [math.exp(-lam * tau) for tau, _ in points]
        sx = sum(xs)
        sxx = sum(x * x for x in xs)
        scx = sum(c * x for (_, c), x in zip(points, xs))
        expected = baseline + occupied_rate / lam
        a11, a12, a22 = n + prior_weight, sx, sxx
        b1, b2 = sc + prior_weight * expected, scx
        det = a11 * a22 - a12 * a12
        if abs(det) < 1e-12:
            continue
        e = (b1 * a22 - a12 * b2) / det
        if e < lower:
            e = lower
        a = (scx - e * sx) / sxx if sxx > 0 else 0.0
        if a <= 0:
            continue
        sse = sum((c - e - a * x) ** 2 for (_, c), x in zip(points, xs))
        cost = sse + prior_weight * (e - expected) ** 2
        if best is None or cost < best[0]:
            best = (cost, Fit(lam, e, a, math.sqrt(sse / n), n))
    return best[1] if best else None


@dataclass
class Segment:
    """Part of a run with one window position (wide open / tilted)."""

    started: float
    samples: list[tuple[float, float]] = field(default_factory=list)
    decay_index: int | None = None  # index of the last high sample
    fit: Fit | None = None
    occupied: bool = False  # someone was present at any time in the segment
    regime: str = REGIME_SEPARATE

    def decay_points(self) -> list[tuple[float, float]]:
        """Samples of the exponential part of the decay.

        Right after opening, fresh air first has to mix into the room, so the
        level falls slowly and then faster (not exponential). The fit starts
        at the steepest drop seen so far; until the drop stops getting
        steeper there are too few points and the prior is used.
        """
        part = self.decay_samples()
        if not part:
            return []
        t0 = part[0][0]
        return [((t - t0) / 60.0, c) for t, c in part]

    def decay_samples(self) -> list[tuple[float, float]]:
        """The same samples with absolute times."""
        if self.decay_index is None:
            return []
        part = self.samples[self.decay_index :]
        steepest, start = 0.0, 0
        for i in range(1, len(part)):
            (t1, c1), (t2, c2) = part[i - 1], part[i]
            if t2 - t1 <= 0:
                continue
            slope = (c1 - c2) / (t2 - t1)
            if slope > steepest:
                steepest, start = slope, i - 1
        return part[start:]


@dataclass
class VentilationRun:
    """One airing."""

    started: float
    start_co2: float
    indoor: float | None
    outdoor: float | None
    wind: float | None
    prior_lam: float  # 1/min, closed-door model (times the regime factor)
    last_tick: float
    occupied: bool = False
    segments: list[Segment] = field(default_factory=list)
    min_seen: float = math.inf
    decay_started_at: float | None = None
    reached_at: float | None = None
    estimate_at_start: float | None = None
    unreachable_since: float | None = None  # when it became "not reachable"
    regime: str = REGIME_SEPARATE  # at the start of the run
    # [time, indoor, outdoor, wind] whenever one of them changed (None = unknown)
    inputs: list[list[float | None]] = field(default_factory=list)


def run_to_dict(run: VentilationRun) -> dict[str, Any]:
    """A running airing as JSON-safe data (to survive a restart)."""
    data = asdict(run)
    if not math.isfinite(run.min_seen):
        data["min_seen"] = None
    return data


def run_from_dict(data: dict[str, Any]) -> VentilationRun:
    segments = []
    for seg in data.get("segments") or []:
        fit = seg.get("fit")
        segments.append(
            Segment(
                started=float(seg["started"]),
                samples=[(float(t), float(c)) for t, c in seg.get("samples") or []],
                decay_index=seg.get("decay_index"),
                fit=Fit(**fit) if fit else None,
                occupied=bool(seg.get("occupied")),
                regime=seg.get("regime") or REGIME_SEPARATE,
            )
        )
    if not segments:
        raise ValueError("run without segments")
    fields = {k: v for k, v in data.items() if k != "segments"}
    if fields.get("min_seen") is None:
        fields["min_seen"] = math.inf
    return VentilationRun(**fields, segments=segments)


class VentilationEngine:
    """Estimate how long a room still has to be aired."""

    def __init__(self, params: dict[str, Any] | None = None, target_offset: float = 50.0) -> None:
        self.params: dict[str, Any] = {
            **DEFAULT_PARAMS,
            "runs": [],
            "curves": [],
            **(params or {}),
        }
        self.params["regime_factor"] = {
            **DEFAULT_PARAMS["regime_factor"],
            **((params or {}).get("regime_factor") or {}),
        }
        self.target_offset = target_offset
        self.run: VentilationRun | None = None
        self.smoother = ProgressSmoother()
        self.last_estimate = Estimate(0.0, 0.0, "idle")
        self.details: dict[str, Any] = {}

    # ---- public helpers ---------------------------------------------
    @property
    def baseline(self) -> float:
        return float(self.params["baseline"])

    @property
    def target(self) -> float:
        return self.baseline + self.target_offset

    def model_lambda(
        self, indoor: float | None, outdoor: float | None, wind: float | None
    ) -> float:
        """Air change rate with the door closed (1/min)."""
        dt = abs(indoor - outdoor) if indoor is not None and outdoor is not None else 15.0
        v = wind or 0.0
        lam = self.params["k"] * math.sqrt(dt + self.params["c_wind"] * v * v)
        return min(max(lam, 0.02), 1.0)

    def factor(self, regime: str) -> float:
        if regime == REGIME_SEPARATE:
            return 1.0
        return float(self.params["regime_factor"].get(regime, 1.0))

    def prior_lambda(
        self,
        indoor: float | None,
        outdoor: float | None,
        wind: float | None,
        regime: str = REGIME_SEPARATE,
    ) -> float:
        lam = self.model_lambda(indoor, outdoor, wind) * self.factor(regime)
        return min(max(lam, 0.02), 2.0)

    # ---- run control -------------------------------------------------
    def start(
        self,
        now: float,
        co2: float,
        indoor: float | None = None,
        outdoor: float | None = None,
        wind: float | None = None,
        occupied: bool = False,
        regime: str = REGIME_SEPARATE,
    ) -> None:
        self.run = VentilationRun(
            started=now,
            start_co2=co2,
            indoor=indoor,
            outdoor=outdoor,
            wind=wind,
            prior_lam=self.model_lambda(indoor, outdoor, wind),
            last_tick=now,
            occupied=occupied,
            regime=regime,
        )
        self.run.segments.append(
            Segment(started=now, samples=[(now, co2)], occupied=occupied, regime=regime)
        )
        self.run.min_seen = co2
        self.run.inputs = [[now, indoor, outdoor, wind]]
        self.smoother = ProgressSmoother()
        estimate = self.tick(now)
        self.run.estimate_at_start = estimate.remaining

    def snapshot(self) -> dict[str, Any] | None:
        """The running airing, to continue it after a restart."""
        if self.run is None:
            return None
        return {"run": run_to_dict(self.run), "progress": self.smoother.value}

    def restore(self, data: dict[str, Any]) -> None:
        """Continue an airing from snapshot(); raises on broken data."""
        self.run = run_from_dict(data["run"])
        self.smoother = ProgressSmoother()
        self.smoother.value = min(max(float(data.get("progress") or 0.0), 0.0), 0.99)

    def window_changed(self, now: float, regime: str | None = None) -> None:
        """Window position changed without closing (e.g. open -> tilted)."""
        run = self.run
        if run is None:
            return
        run.unreachable_since = None  # judge the new position afresh
        last = run.segments[-1].samples[-1]
        run.segments.append(
            Segment(
                started=now,
                samples=[(now, last[1])],
                occupied=run.occupied,
                regime=regime or run.segments[-1].regime,
            )
        )

    def regime_changed(self, now: float, regime: str) -> bool:
        """Door or neighbouring window changed the coupling to the other room."""
        run = self.run
        if run is None or run.segments[-1].regime == regime:
            return False
        self.window_changed(now, regime)
        return True

    def set_inputs(
        self, now: float, indoor: float | None, outdoor: float | None, wind: float | None
    ) -> None:
        """Log indoor/outdoor temperature and wind whenever one of them changes."""
        run = self.run
        if run is None:
            return
        last = run.inputs[-1] if run.inputs else [None, None, None, None]
        new = [indoor, outdoor, wind]
        # an unknown value keeps the last known one instead of erasing it
        new = [n if n is not None else old for n, old in zip(new, last[1:])]
        changed = any(
            (n is None) != (old is None)
            or (n is not None and old is not None and abs(n - old) >= step)
            for n, old, step in zip(new, last[1:], INPUT_STEP.values())
        )
        if changed or not run.inputs:
            run.inputs.append([now, *[None if v is None else round(v, 2) for v in new]])

    def set_occupied(self, occupied: bool) -> None:
        """Presence in the room changed."""
        run = self.run
        if run is None:
            return
        run.occupied = occupied
        if occupied:
            run.segments[-1].occupied = True

    def on_co2(self, when: float, value: float) -> None:
        run = self.run
        if run is None:
            return
        seg = run.segments[-1]
        seg.samples.append((when, value))
        run.min_seen = min(run.min_seen, value)
        if seg.decay_index is None:
            top = max(c for _, c in seg.samples)
            if value <= top - DECAY_START_DROP:
                seg.decay_index = max(i for i, (_, c) in enumerate(seg.samples) if c == top)
                if run.decay_started_at is None:
                    run.decay_started_at = seg.samples[seg.decay_index][0]
        if seg.decay_index is not None:
            seg.fit = fit_decay(
                seg.decay_points(),
                self.baseline,
                EQUILIBRIUM_PRIOR_WEIGHT,
                self.params["occupied_rate"] if seg.occupied else 0.0,
            )
        if run.reached_at is None and value <= self.target:
            run.reached_at = when

    def tick(self, now: float) -> Estimate:
        run = self.run
        if run is None:
            return self.last_estimate
        dt = max(now - run.last_tick, 0.0)
        run.last_tick = now
        rest, phase = self._remaining(now)
        if phase == PHASE_DONE:
            self.smoother.value = 1.0
            self.last_estimate = Estimate(100.0, 0.0, PHASE_DONE)
            return self.last_estimate
        value = self.smoother.value if phase == PHASE_UNREACHABLE else self.smoother.step(dt, rest)
        self.last_estimate = Estimate(
            round(value * 100, 1),
            None if rest is None else round(rest),
            phase,
        )
        return self.last_estimate

    def finish(self, now: float) -> dict[str, Any] | None:
        """Window closed: learn from the run and return a summary."""
        run = self.run
        self.run = None
        self.last_estimate = Estimate(0.0, 0.0, "idle")
        if run is None:
            return None
        first = run.segments[0]
        summary: dict[str, Any] = {
            "duration_s": round(now - run.started),
            "start_co2": run.start_co2,
            "min_co2": run.min_seen,
            "reached_target": run.reached_at is not None,
            "time_to_target_s": None
            if run.reached_at is None
            else round(run.reached_at - run.started),
            "estimate_at_start_s": run.estimate_at_start,
            "window_changes": len(run.segments) - 1,
            "regime": first.regime,
            "regimes": list(dict.fromkeys(seg.regime for seg in run.segments)),
            "occupied": any(seg.occupied for seg in run.segments),
            "prior_lambda_per_min": round(run.prior_lam, 4),
            "indoor": run.indoor,
            "outdoor": run.outdoor,
            "wind": run.wind,
        }
        if first.fit:
            summary["lambda_per_min"] = round(first.fit.lam, 4)
            summary["equilibrium"] = round(first.fit.equilibrium)
        last = run.segments[-1]
        if last is not first and last.fit:
            summary["last_lambda_per_min"] = round(last.fit.lam, 4)
            summary["last_equilibrium"] = round(last.fit.equilibrium)

        summary.update(self._input_summary(run, now))
        self._learn(run, summary)
        return summary

    @staticmethod
    def _input_summary(run: VentilationRun, now: float) -> dict[str, Any]:
        """Time-weighted means and the maximum of what was logged, and the series."""
        rows = run.inputs
        if not rows:
            return {}
        out: dict[str, Any] = {
            "inputs": [[round(r[0] - run.started), *r[1:]] for r in rows[-120:]],
        }
        for index, name in ((1, "indoor"), (2, "outdoor"), (3, "wind")):
            total = weight = 0.0
            values = []
            for row, nxt in zip(rows, [*rows[1:], [now]]):
                if row[index] is None:
                    continue
                span = max(nxt[0] - row[0], 0.0)
                total += row[index] * span
                weight += span
                values.append(row[index])
            if values:
                out[f"{name}_mean"] = round(total / weight if weight else values[0], 2)
                if name == "wind":
                    out["wind_max"] = round(max(values), 2)
        return out

    def _curve_of(self, run: VentilationRun) -> dict[str, Any] | None:
        """The exponential part of the first segment with the inputs that went with it."""
        seg = run.segments[0]
        fit = seg.fit
        part = seg.decay_samples()
        if fit is None or len(part) < 3 or not run.inputs:
            return None
        t0, t_end = part[0][0], part[-1][0]
        before = [r for r in run.inputs if r[0] <= t0]
        inside = [r for r in run.inputs if t0 < r[0] <= t_end]
        first = before[-1] if before else run.inputs[0]
        inputs = [[0, *first[1:]]] + [[round(r[0] - t0), *r[1:]] for r in inside]
        return {
            "regime": seg.regime,
            "eq": round(fit.equilibrium, 1),
            "occ": seg.occupied,
            "co2": [[round(t - t0), c] for t, c in part],
            "inputs": inputs,
        }

    # ---- internals ---------------------------------------------------
    def _learn(self, run: VentilationRun, summary: dict[str, Any]) -> None:
        learned: list[str] = []
        # lag until the level starts to fall
        if run.decay_started_at is not None:
            lag = run.decay_started_at - run.started
            if 0 <= lag < 300:
                self.params["lag_s"] = round(ema(self.params["lag_s"], lag), 1)
                learned.append("lag")
        # baseline: lowest level seen, or a plateau close to the baseline
        if run.min_seen < self.baseline - 3:
            self.params["baseline"] = round(ema(self.baseline, run.min_seen, 0.5), 1)
            learned.append("baseline")
        else:
            seg = run.segments[-1]
            tail = [c for _, c in seg.samples[-5:]]
            if (
                seg.fit
                and len(tail) >= 5
                and max(tail) - min(tail) <= 15
                and abs(seg.fit.equilibrium - self.baseline) <= 40
                and tail[-1] - self.baseline <= 40
            ):
                self.params["baseline"] = round(ema(self.baseline, min(tail), 0.3), 1)
                learned.append("baseline")
        # how much CO2 people add: equilibrium excess * air change rate
        for seg in run.segments:
            if (
                seg.occupied
                and seg.regime == REGIME_SEPARATE
                and seg.fit
                and seg.fit.n >= MIN_SAMPLES_UNREACHABLE
            ):
                tail = [c for _, c in seg.samples[-4:]]
                if max(tail) - min(tail) <= 25:  # close to its equilibrium
                    observed = max(seg.fit.equilibrium - self.baseline, 0.0) * seg.fit.lam
                    self.params["occupied_rate"] = round(
                        min(max(ema(self.params["occupied_rate"], observed), 0.0), 60.0), 2
                    )
                    learned.append("occupied_rate")
                    break
        # air change rate model from the first (usually wide open) segment
        fit = run.segments[0].fit
        if (
            fit
            and fit.n >= FULL_TRUST_SAMPLES
            and fit.lam >= 0.03
            and fit.equilibrium <= self.target
        ):
            runs = list(self.params.get("runs", []))
            runs.append(
                {
                    "lam": round(fit.lam, 4),
                    "dT": None
                    if run.indoor is None or run.outdoor is None
                    else round(abs(run.indoor - run.outdoor), 1),
                    "wind": None if run.wind is None else round(run.wind, 2),
                    "regime": run.segments[0].regime,
                }
            )
            curve = self._curve_of(run)
            if curve is not None:
                curves = [*self.params.get("curves", []), curve]
                self.params["curves"] = [
                    cv
                    for regime in REGIMES
                    for cv in [x for x in curves if x.get("regime") == regime][-MAX_STORED_RUNS:]
                ]
            runs = self._without_legacy(runs)
            # keep the latest runs of every regime
            kept: list[dict[str, Any]] = []
            for regime in REGIMES:
                kept += [r for r in runs if r.get("regime", REGIME_SEPARATE) == regime][
                    -MAX_STORED_RUNS:
                ]
            self.params["runs"] = kept
            self._refit_prior()
            learned.append("air_change")
        summary["learned"] = learned

    def _refit_prior(self) -> None:
        usable = [
            r
            for r in self._without_legacy(self.params["runs"])
            if r.get("lam") and r.get("dT") is not None and r.get("wind") is not None
        ]
        runs = [r for r in usable if r.get("regime", REGIME_SEPARATE) == REGIME_SEPARATE]
        curves = self.params.get("curves", [])
        closed = [cv for cv in curves if cv.get("regime") == REGIME_SEPARATE]
        if len(closed) >= CURVES_MIN and self._refit_from_curves(curves, closed):
            return
        if runs:
            self._refit_model(runs)
        self._refit_factors(usable)

    def _refit_from_curves(
        self, curves: list[dict[str, Any]], closed: list[dict[str, Any]]
    ) -> bool:
        """Fit k, c and the coupling factors to the recorded curves."""
        fitted = fit_model(closed, self.baseline, self.params["c_wind"])
        if fitted is None:
            return False
        k, c, n = fitted
        # shrink towards the defaults while there are only a few curves
        weight = n / (n + 2.0)
        k = math.exp(weight * math.log(k) + (1 - weight) * math.log(DEFAULT_PARAMS["k"]))
        self.params["k"] = round(k, 5)
        self.params["c_wind"] = c
        factors = dict(self.params["regime_factor"])
        for regime in (REGIME_DOOR, REGIME_DRAFT):
            found = fit_factor(
                [cv for cv in curves if cv.get("regime") == regime], self.baseline, k, c
            )
            if found is None:
                continue
            value, count = found
            w = count / (count + 2.0)
            default = DEFAULT_PARAMS["regime_factor"][regime]
            mixed = math.exp(w * math.log(value) + (1 - w) * math.log(default))
            factors[regime] = round(min(max(mixed, 0.2), 5.0), 3)
        self.params["regime_factor"] = factors
        return True

    @staticmethod
    def _without_legacy(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Drop runs without a marked regime once enough marked closed-door runs exist."""
        marked = [r for r in runs if r.get("regime") == REGIME_SEPARATE]
        if len(marked) < LEGACY_RUNS_UNTIL:
            return runs
        return [r for r in runs if "regime" in r]

    def _refit_model(self, runs: list[dict[str, Any]]) -> None:
        candidates = [self.params["c_wind"]]
        if len(runs) >= 5 and max(r["wind"] for r in runs) - min(r["wind"] for r in runs) > 2:
            candidates = [0.0, 0.25, 0.5, 1.0, 2.0, 4.0, 8.0]
        best: tuple[float, float, float] | None = None
        for c in candidates:
            logs = [
                math.log(r["lam"] / math.sqrt(max(r["dT"], 0.5) + c * r["wind"] ** 2)) for r in runs
            ]
            mean = sum(logs) / len(logs)
            var = sum((x - mean) ** 2 for x in logs) / len(logs)
            if best is None or var < best[0]:
                best = (var, c, math.exp(mean))
        assert best is not None
        _, c, k = best
        # shrink towards the defaults while there are only a few runs
        weight = len(runs) / (len(runs) + 2.0)
        self.params["k"] = round(
            math.exp(weight * math.log(k) + (1 - weight) * math.log(DEFAULT_PARAMS["k"])), 5
        )
        self.params["c_wind"] = c

    def _refit_factors(self, usable: list[dict[str, Any]]) -> None:
        """Air change rate with the door open relative to the closed-door model."""
        factors = dict(self.params["regime_factor"])
        for regime in (REGIME_DOOR, REGIME_DRAFT):
            runs = [r for r in usable if r.get("regime") == regime]
            if not runs:
                continue
            logs = [
                math.log(
                    r["lam"]
                    / (
                        self.params["k"]
                        * math.sqrt(max(r["dT"], 0.5) + self.params["c_wind"] * r["wind"] ** 2)
                    )
                )
                for r in runs
            ]
            mean = sum(logs) / len(logs)
            weight = len(runs) / (len(runs) + 2.0)
            default = DEFAULT_PARAMS["regime_factor"][regime]
            value = math.exp(weight * mean + (1 - weight) * math.log(default))
            factors[regime] = round(min(max(value, 0.2), 5.0), 3)
        self.params["regime_factor"] = factors

    def _remaining(self, now: float) -> tuple[float | None, str]:
        """Estimate with a hysteresis for "not reachable"."""
        run = self.run
        assert run is not None
        rest, phase = self._estimate(now)
        if phase == PHASE_DONE:
            return rest, phase
        if run.unreachable_since is None:
            if phase == PHASE_UNREACHABLE:
                run.unreachable_since = now
            return rest, phase
        if (
            phase != PHASE_UNREACHABLE
            and now - run.unreachable_since >= UNREACHABLE_HOLD_S
            and self._falling_clearly(run.segments[-1])
        ):
            run.unreachable_since = None
            return rest, phase
        return None, PHASE_UNREACHABLE

    def _falling_clearly(self, seg: Segment) -> bool:
        """The averaged level fell clearly over the last FLAT_WINDOW_S."""
        samples = seg.samples
        last_t = samples[-1][0]
        older = [i for i, (t, _) in enumerate(samples) if t <= last_t - FLAT_WINDOW_S]
        if not older or older[-1] + 1 < RESUME_MEAN_SAMPLES:
            return False

        def mean(upto: int) -> float:
            part = samples[upto + 1 - RESUME_MEAN_SAMPLES : upto + 1]
            return sum(c for _, c in part) / len(part)

        now_level, then_level = mean(len(samples) - 1), mean(older[-1])
        drop = max(RESUME_DROP_PPM, RESUME_DROP_SHARE * max(now_level - self.target, 0.0))
        return now_level <= then_level - drop

    def _estimate(self, now: float) -> tuple[float | None, str]:
        run = self.run
        assert run is not None
        target = self.target
        seg = run.segments[-1]
        current = seg.samples[-1][1]
        if run.reached_at is not None or current <= target:
            return 0.0, PHASE_DONE
        prior = min(max(run.prior_lam * self.factor(seg.regime), 0.02), 2.0) * CAUTION
        earlier = [(s.fit, s.regime) for s in run.segments[:-1] if s.fit]
        if earlier and seg.decay_index is None:
            # carry the measured rate over, corrected for a different coupling
            last_fit, last_regime = earlier[-1]
            prior = last_fit.lam * self.factor(seg.regime) / self.factor(last_regime)
        baseline = self.baseline
        fit = seg.fit
        occupied_rate = self.params["occupied_rate"] if seg.occupied else 0.0
        self.details = {
            "prior_lambda_per_min": round(run.prior_lam * self.factor(seg.regime), 4),
            "regime": seg.regime,
        }
        if fit is None:
            expected = min(baseline + occupied_rate / prior, target - 20.0)
            lag = 0.0
            if len(run.segments) == 1:
                lag = max(self.params["lag_s"] - (now - run.started), 15.0)
            rest = lag + 60.0 * math.log((current - expected) / max(target - expected, 5.0)) / prior
            return max(rest, 1.0), PHASE_WAITING if seg.decay_index is None else PHASE_RUNNING

        weight = min((fit.n - 1) / (FULL_TRUST_SAMPLES - 1), 1.0)
        lam = weight * fit.lam + (1 - weight) * prior
        equilibrium = weight * fit.equilibrium + (1 - weight) * (baseline + occupied_rate / lam)
        self.details.update(
            lambda_per_min=round(fit.lam, 4),
            equilibrium=round(fit.equilibrium),
            fit_rmse=round(fit.rmse, 1),
        )
        # "not reachable" needs both: the fit levels off above the target and
        # the measured level has really stopped falling
        flat = fit.n >= MIN_SAMPLES_UNREACHABLE and self._flat(seg, current - target)
        if flat and fit.equilibrium >= target + UNREACHABLE_MARGIN:
            return None, PHASE_UNREACHABLE
        if equilibrium >= target - 5.0:
            if flat:
                return None, PHASE_UNREACHABLE
            equilibrium = target - 20.0
        last_t, last_c = seg.samples[-1]
        model_now = equilibrium + (last_c - equilibrium) * math.exp(-lam * (now - last_t) / 60.0)
        if model_now <= target:
            return 1.0, PHASE_RUNNING
        rest = 60.0 * math.log((model_now - equilibrium) / (target - equilibrium)) / lam
        if rest > MAX_REASONABLE_REST_S and flat:
            return None, PHASE_UNREACHABLE
        return rest, PHASE_RUNNING

    @staticmethod
    def _flat(seg: Segment, distance: float) -> bool:
        """The level fell by less than a small share of what is left."""
        last_t, last_c = seg.samples[-1]
        older = [c for t, c in seg.samples if t <= last_t - FLAT_WINDOW_S]
        if not older:
            return False
        return older[-1] - last_c < max(FLAT_SHARE * distance, 10.0)
