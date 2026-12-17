"""Connect the engines to Home Assistant states."""

from __future__ import annotations

from collections.abc import Callable
import copy
from datetime import timedelta
import logging
import math
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_TEMPERATURE,
    EVENT_HOMEASSISTANT_STOP,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfSpeed,
    UnitOfTemperature,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    EventStateReportedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import ServiceValidationError, TemplateError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_state_report_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.template import Template
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import SpeedConverter, TemperatureConverter

from .const import (
    CONF_WLED_BRIGHTNESS,
    CONF_WLED_COLOR,
    CONF_WLED_ENTITY,
    CONF_WLED_HIDE_ENTITY,
    RESUME_MAX_DOWNTIME_SECONDS,
    DEFAULT_WLED_BRIGHTNESS,
    DEFAULT_WLED_COLOR,
    WLED_DONE_SECONDS,
    CONF_BOIL_STATES,
    CONF_BOIL_TARGET,
    CONF_CO2_ENTITY,
    CONF_DONE_STATES,
    CONF_DOOR_ENTITIES,
    CONF_IGNORE_FROM_STATES,
    CONF_INDOOR_TEMPERATURE_ENTITY,
    CONF_INITIAL_BASELINE,
    CONF_NEIGHBOUR_CO2_ENTITY,
    CONF_NEIGHBOUR_WINDOW_ENTITIES,
    CONF_OUTDOOR_TEMPERATURE_ENTITY,
    CONF_PRESENCE_ENTITY,
    CONF_STATUS_ENTITY,
    CONF_TARGET_OFFSET,
    CONF_TEMPERATURE_ENTITY,
    CONF_WARM_STATES,
    CONF_WARM_TARGET_TEMPLATE,
    CONF_WEATHER_ENTITY,
    CONF_WIND_SPEED_ENTITY,
    CONF_WINDOW_ENTITIES,
    DEFAULT_BOIL_STATES,
    DEFAULT_BOIL_TARGET,
    DEFAULT_DONE_STATES,
    DEFAULT_IGNORE_FROM_STATES,
    DEFAULT_INITIAL_BASELINE,
    DEFAULT_TARGET_OFFSET,
    DEFAULT_WARM_STATES,
    DOMAIN,
    EVENT_FINISHED,
    EXPORT_FORMAT,
    KIND_KETTLE,
    MAX_STORED_RUNS,
    PHASE_DONE,
    PHASE_IDLE,
    SIGNAL_UPDATE,
    STORAGE_VERSION,
    TICK_SECONDS,
    UNAVAILABLE_GRACE_SECONDS,
    VENTILATION_TICK_SECONDS,
    WINDOW_CLOSE_DEBOUNCE_SECONDS,
)
from .engine.common import Estimate
from .engine.kettle import DEFAULT_PARAMS as KETTLE_DEFAULTS, KettleEngine
from .engine.ventilation import (
    DEFAULT_PARAMS as VENTILATION_DEFAULTS,
    REGIME_DOOR,
    REGIME_DRAFT,
    REGIME_SEPARATE,
    VentilationEngine,
)
from .wled import WledDisplay, async_get_display

_LOGGER = logging.getLogger(__name__)

BAD_STATES = (STATE_UNAVAILABLE, STATE_UNKNOWN, None)


def _float(state: State | None) -> float | None:
    if state is None or state.state in BAD_STATES:
        return None
    try:
        return float(state.state)
    except ValueError:
        return None


def _ts(state: State) -> float:
    return state.last_reported.timestamp()


class BaseTracker:
    """Common runtime: storage, ticking, entity updates."""

    kind: str
    tick_seconds: float = TICK_SECONDS

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.options: dict[str, Any] = dict(entry.options)
        self.display: WledDisplay | None = None
        self.store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}"
        )
        self.runs: list[dict[str, Any]] = []
        self.estimate = Estimate(0.0, 0.0, PHASE_IDLE)
        self.available = True
        self._unsubs: list[CALLBACK_TYPE] = []
        self._tick_unsub: CALLBACK_TYPE | None = None
        self.signal = SIGNAL_UPDATE.format(entry.entry_id)
        self._stored_active: dict[str, Any] | None = None  # run saved before a restart
        self._active_saved_at = 0.0

    # ---- lifecycle ---------------------------------------------------
    async def async_setup(self) -> None:
        data = await self.store.async_load() or {}
        self.runs = list(data.get("runs", []))
        self._load_params(data.get("params") or {})
        active = data.get("active")
        self._stored_active = active if isinstance(active, dict) else None
        if wled_entity := self.options.get(CONF_WLED_ENTITY):
            self.display = async_get_display(self.hass, wled_entity)
        self._subscribe()
        if hide := self.options.get(CONF_WLED_HIDE_ENTITY):
            self._track([hide], self._on_hide_changed)
        self._unsubs.append(self.hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, self._on_stop))
        self._initial_check()

    async def async_unload(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._stop_ticking()
        if self._active() is not None:
            await self._save()  # continue the run after a reload
        if self.display is not None:
            self.display.remove(self.entry.entry_id)

    async def async_reset(self) -> None:
        self._load_params({}, reset=True)
        self.runs = []
        await self._save()
        self._push()

    def export(self) -> dict[str, Any]:
        """Everything learned, in the format async_import accepts."""
        return {
            "format": EXPORT_FORMAT,
            "kind": self.kind,
            "params": copy.deepcopy(self.params),
            "runs": copy.deepcopy(self.runs),
        }

    async def async_import(self, data: dict[str, Any], include_runs: bool = True) -> None:
        """Replace what was learned with exported values."""
        if self.engine_running:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="import_while_running"
            )
        if data.get("kind", self.kind) != self.kind:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="import_wrong_kind",
                translation_placeholders={"expected": self.kind, "got": str(data.get("kind"))},
            )
        raw = data.get("params", data)
        if not isinstance(raw, dict):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="import_invalid"
            )
        params = self._validate_params(raw)
        if not params:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="import_invalid"
            )
        self._load_params(params)
        runs = data.get("runs")
        if include_runs and isinstance(runs, list):
            self.runs = [r for r in runs if isinstance(r, dict)][-MAX_STORED_RUNS:]
        await self._save()
        self._push()

    def _validate_params(self, raw: dict[str, Any]) -> dict[str, Any]:
        """Keep known keys with sane numbers."""
        out: dict[str, Any] = {}
        for key, default in self.default_params.items():
            if key not in raw:
                continue
            value = raw[key]
            if isinstance(default, list):
                if isinstance(value, list):
                    out[key] = [v for v in value if isinstance(v, dict)][-MAX_STORED_RUNS:]
                continue
            if isinstance(default, dict):
                if isinstance(value, dict):
                    out[key] = {
                        k: float(v)
                        for k, v in value.items()
                        if k in default
                        and isinstance(v, (int, float))
                        and math.isfinite(v)
                        and 0.2 <= v <= 5.0
                    }
                continue
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            may_be_zero = key in ("lag_s", "tail_s", "c_wind", "occupied_rate")
            if math.isfinite(number) and (number > 0 or (may_be_zero and number == 0)):
                out[key] = number
        return out

    @property
    def engine_running(self) -> bool:
        return self.engine.run is not None

    @property
    def default_params(self) -> dict[str, Any]:
        raise NotImplementedError

    def _load_params(self, params: dict[str, Any], reset: bool = False) -> None:
        raise NotImplementedError

    def _subscribe(self) -> None:
        raise NotImplementedError

    def _initial_check(self) -> None:
        """Pick up a run that is already going at startup (not tracked)."""

    @property
    def params(self) -> dict[str, Any]:
        raise NotImplementedError

    def details(self) -> dict[str, Any]:
        return {}

    # ---- helpers -----------------------------------------------------
    def _track(self, entity_ids: list[str], action: Callable[[Event], None]) -> None:
        if entity_ids:
            self._unsubs.append(async_track_state_change_event(self.hass, entity_ids, action))

    def _start_ticking(self) -> None:
        if self._tick_unsub is None:
            self._tick_unsub = async_track_time_interval(
                self.hass,
                self._async_tick,
                timedelta(seconds=self.tick_seconds),
                name=f"{DOMAIN} tick",
            )

    def _stop_ticking(self) -> None:
        if self._tick_unsub is not None:
            self._tick_unsub()
            self._tick_unsub = None

    @callback
    def _async_tick(self, _now: Any = None) -> None:
        self._tick(dt_util.utcnow().timestamp())

    def _tick(self, now: float) -> None:
        raise NotImplementedError

    def _push(self) -> None:
        async_dispatcher_send(self.hass, self.signal)
        if self.display is not None:
            self.display.update(
                self.entry.entry_id,
                self.estimate if self.available else Estimate(0.0, None, PHASE_IDLE),
                self.options.get(CONF_WLED_COLOR) or DEFAULT_WLED_COLOR[self.kind],
                float(self.options.get(CONF_WLED_BRIGHTNESS, DEFAULT_WLED_BRIGHTNESS)) / 100.0,
                WLED_DONE_SECONDS[self.kind],
                self._bar_hidden(),
            )

    def _active(self) -> dict[str, Any] | None:
        """The running run, to continue it after a restart (None: nothing to keep)."""
        return None

    def _store_data(self) -> dict[str, Any]:
        data: dict[str, Any] = {"params": self.params, "runs": self.runs}
        active = self._active()
        if active is not None:
            data["active"] = {**active, "saved_at": dt_util.utcnow().timestamp()}
        elif self._stored_active is not None:
            data["active"] = self._stored_active  # not picked up yet, keep it
        return data

    async def _save(self) -> None:
        await self.store.async_save(self._store_data())

    def _bar_hidden(self) -> bool:
        """The bar is switched off on purpose (option "hide the bar while ... is on")."""
        hide = self.options.get(CONF_WLED_HIDE_ENTITY)
        state = self.hass.states.get(hide) if hide else None
        return state is not None and state.state == STATE_ON

    @callback
    def _on_hide_changed(self, _event: Event[EventStateChangedData]) -> None:
        if self.display is not None:
            self._push()

    def _save_active_soon(self, now: float, every: float = 60.0) -> None:
        """Keep the running run on disk (at most once per `every` seconds)."""
        if now - self._active_saved_at >= every:
            self._active_saved_at = now
            self.store.async_delay_save(self._store_data, 1)

    @callback
    def _on_stop(self, _event: Event) -> None:
        if self._active() is not None:
            # written by the store's final write during shutdown
            self.store.async_delay_save(self._store_data, 0)

    def _finished(self, summary: dict[str, Any] | None, reason: str) -> None:
        if summary is None:
            return
        summary = {"ended": dt_util.utcnow().isoformat(), "reason": reason, **summary}
        self.runs = [*self.runs, summary][-MAX_STORED_RUNS:]
        self.hass.async_create_task(self._save(), eager_start=True)
        self.hass.bus.async_fire(
            EVENT_FINISHED,
            {
                "entry_id": self.entry.entry_id,
                "name": self.entry.title,
                "kind": self.kind,
                **summary,
            },
        )


class KettleTracker(BaseTracker):
    """Follow a kettle's status and temperature sensors."""

    kind = KIND_KETTLE

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry)
        self.engine = KettleEngine()
        o = self.options
        self.status_entity: str = o[CONF_STATUS_ENTITY]
        self.temperature_entity: str = o[CONF_TEMPERATURE_ENTITY]
        self.boil_states = set(o.get(CONF_BOIL_STATES) or DEFAULT_BOIL_STATES)
        self.warm_states = set(o.get(CONF_WARM_STATES) or DEFAULT_WARM_STATES)
        self.done_states = set(o.get(CONF_DONE_STATES) or DEFAULT_DONE_STATES)
        self.ignore_from = set(o.get(CONF_IGNORE_FROM_STATES) or DEFAULT_IGNORE_FROM_STATES)
        self.boil_target = float(o.get(CONF_BOIL_TARGET) or DEFAULT_BOIL_TARGET)
        template = o.get(CONF_WARM_TARGET_TEMPLATE)
        self.warm_template = Template(template, hass) if template else None
        self._unavailable_since: float | None = None
        self._last_summary: dict[str, Any] | None = None
        # heating began while the temperature was still unavailable (kettle
        # just put back on its base): start with the first reading
        self._pending_start: tuple[float, bool, float | None] | None = None

    @property
    def params(self) -> dict[str, Any]:
        return self.engine.params

    @property
    def default_params(self) -> dict[str, Any]:
        return KETTLE_DEFAULTS

    def _load_params(self, params: dict[str, Any], reset: bool = False) -> None:
        self.engine = KettleEngine(params)

    def _subscribe(self) -> None:
        self._track([self.status_entity], self._on_status)
        self._track([self.temperature_entity], self._on_temperature)

    def _initial_check(self) -> None:
        state = self.hass.states.get(self.status_entity)
        self.available = state is not None and state.state not in BAD_STATES

    def details(self) -> dict[str, Any]:
        run = self.engine.run
        out: dict[str, Any] = {}
        if run is not None:
            out["target_temperature"] = run.end_temp
            out["start_temperature"] = run.start_temp
        return out

    def _warm_target(self) -> float | None:
        if self.warm_template is None:
            return None
        try:
            value = self.warm_template.async_render(parse_result=False)
            return float(value)
        except (TemplateError, TypeError, ValueError):
            _LOGGER.warning("%s: warm target template gave no number", self.entry.title)
            return None

    @callback
    def _on_status(self, event: Event[EventStateChangedData]) -> None:
        new = event.data["new_state"]
        old = event.data["old_state"]
        now = dt_util.utcnow().timestamp()
        state = new.state if new else None
        old_state = old.state if old else None
        running = self.engine.run is not None

        if state not in self.boil_states and state not in self.warm_states:
            self._pending_start = None
        if state in BAD_STATES:
            # lifted from the base or radio gap: wait a little before giving up
            if running and self._unavailable_since is None:
                self._unavailable_since = now
            if not running and self.available:
                self.available = False
                self._push()
            return
        self._unavailable_since = None
        if not self.available:
            self.available = True
            self._push()

        if state in self.boil_states or state in self.warm_states:
            if running:
                return
            if old_state in self.ignore_from:
                return  # re-heating while keeping warm
            boiling = state in self.boil_states
            warm_target = None if boiling else self._warm_target()
            if not boiling and warm_target is None:
                return
            temp = _float(self.hass.states.get(self.temperature_entity))
            if temp is None:
                self._pending_start = (now, boiling, warm_target)
                return
            self._start(now, temp, boiling, warm_target)
            return

        if running:
            completed = state in self.done_states
            self._end(now, completed, "completed" if completed else f"status_{state}")

    @callback
    def _on_temperature(self, event: Event[EventStateChangedData]) -> None:
        new = event.data["new_state"]
        value = _float(new)
        if value is None or new is None:
            return
        if self.engine.run is None:
            if self._pending_start is not None:
                started, boiling, warm_target = self._pending_start
                self._start(started, value, boiling, warm_target)
            return
        self.engine.on_temperature(_ts(new), value)

    def _start(self, now: float, temp: float, boiling: bool, warm_target: float | None) -> None:
        self._pending_start = None
        self.engine.start(now, temp, boiling, self.boil_target, warm_target)
        self.estimate = self.engine.last_estimate
        self._start_ticking()
        self._push()

    def _tick(self, now: float) -> None:
        if self.engine.run is None:
            self._stop_ticking()
            return
        if (
            self._unavailable_since is not None
            and now - self._unavailable_since > UNAVAILABLE_GRACE_SECONDS
        ):
            self._end(now, False, "unavailable")
            return
        if now - self.engine.run.started > 1800:
            self._end(now, False, "timeout")
            return
        self.estimate = self.engine.tick(now)
        self._push()

    def _end(self, now: float, completed: bool, reason: str) -> None:
        self._stop_ticking()
        self._unavailable_since = None
        summary = self.engine.finish(now, completed)
        self.estimate = self.engine.last_estimate
        self._last_summary = summary
        self._finished(summary, reason)
        self._push()


class VentilationTracker(BaseTracker):
    """Follow window contacts and the CO2 level of one room."""

    kind = "ventilation"
    tick_seconds = VENTILATION_TICK_SECONDS

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry)
        o = self.options
        self.co2_entity: str = o[CONF_CO2_ENTITY]
        self.windows: list[str] = list(o.get(CONF_WINDOW_ENTITIES) or [])
        self.indoor_entity: str | None = o.get(CONF_INDOOR_TEMPERATURE_ENTITY)
        self.weather_entity: str | None = o.get(CONF_WEATHER_ENTITY)
        self.outdoor_entity: str | None = o.get(CONF_OUTDOOR_TEMPERATURE_ENTITY)
        self.wind_entity: str | None = o.get(CONF_WIND_SPEED_ENTITY)
        self.presence_entity: str | None = o.get(CONF_PRESENCE_ENTITY)
        # the room next door, connected by a door
        self.doors: list[str] = list(o.get(CONF_DOOR_ENTITIES) or [])
        self.neighbour_windows: list[str] = list(o.get(CONF_NEIGHBOUR_WINDOW_ENTITIES) or [])
        self.neighbour_co2_entity: str | None = o.get(CONF_NEIGHBOUR_CO2_ENTITY)
        self.target_offset = float(o.get(CONF_TARGET_OFFSET) or DEFAULT_TARGET_OFFSET)
        self.initial_baseline = float(o.get(CONF_INITIAL_BASELINE) or DEFAULT_INITIAL_BASELINE)
        self.engine = VentilationEngine({"baseline": self.initial_baseline}, self.target_offset)
        self._close_unsub: CALLBACK_TYPE | None = None
        self._coupling_unsub: CALLBACK_TYPE | None = None
        self._co2_bad_since: float | None = None
        self._reached_fired = False

    @property
    def params(self) -> dict[str, Any]:
        return self.engine.params

    @property
    def default_params(self) -> dict[str, Any]:
        return VENTILATION_DEFAULTS

    def _load_params(self, params: dict[str, Any], reset: bool = False) -> None:
        base = {"baseline": self.initial_baseline}
        self.engine = VentilationEngine({**base, **params}, self.target_offset)

    def _subscribe(self) -> None:
        self._track(self.windows, self._on_window)
        self._track([self.co2_entity], self._on_co2)
        self._unsubs.append(
            async_track_state_report_event(self.hass, [self.co2_entity], self._on_co2)
        )
        if self.presence_entity:
            self._track([self.presence_entity], self._on_presence)
        if self.doors:
            self._track([*self.doors, *self.neighbour_windows], self._on_coupling)
        # keep a log of what the weather did during an airing
        sources = [
            e
            for e in (
                self.indoor_entity,
                self.weather_entity,
                self.outdoor_entity,
                self.wind_entity,
            )
            if e
        ]
        self._track(sources, self._on_inputs)

    async def async_unload(self) -> None:
        await super().async_unload()
        self._cancel_close()
        self._cancel_coupling()

    def _initial_check(self) -> None:
        self._update_available()
        self._try_resume()

    def _active(self) -> dict[str, Any] | None:
        snapshot = self.engine.snapshot()
        if snapshot is None:
            return None
        return {**snapshot, "reached_fired": self._reached_fired}

    def _try_resume(self) -> bool:
        """Continue an airing that was running before a restart.

        Only if a window is still open, the sensors work again and HA was not
        down too long. Sensors that are not back yet keep the saved run
        waiting; a closed window or a too old run drops it.
        """
        active = self._stored_active
        if active is None or self.engine.run is not None:
            return False
        now = dt_util.utcnow().timestamp()
        states = self._window_states()
        saved_at = float(active.get("saved_at") or 0.0)
        if now - saved_at > RESUME_MAX_DOWNTIME_SECONDS:
            self._drop_stored_active()
            return False
        if any(s in BAD_STATES for s in states) or not self._update_available():
            return False  # not back yet
        if not self._any_open():
            self._drop_stored_active()
            return False
        try:
            self.engine.restore(active)
        except (KeyError, TypeError, ValueError) as err:
            _LOGGER.warning("%s: could not continue the airing (%s)", self.entry.title, err)
            self.engine.run = None
            self._drop_stored_active()
            return False
        self._stored_active = None
        self._reached_fired = bool(active.get("reached_fired"))
        state = self.hass.states.get(self.co2_entity)
        if (value := _float(state)) is not None and state is not None:
            self.engine.on_co2(max(_ts(state), self.engine.run.segments[-1].samples[-1][0]), value)
        self.engine.set_occupied(self._occupied() or self.engine.run.occupied)
        self.engine.regime_changed(now, self._regime())
        self._log_inputs(now)
        _LOGGER.info("%s: continuing the airing from before the restart", self.entry.title)
        self.estimate = self.engine.tick(now)
        self._start_ticking()
        self._push()
        return True

    def _drop_stored_active(self) -> None:
        self._stored_active = None
        self.store.async_delay_save(self._store_data, 1)

    def details(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "baseline": round(self.engine.baseline),
            "target": round(self.engine.target),
        }
        if self.engine.run is not None:
            out.update(self.engine.details)
            out["occupied"] = self.engine.run.occupied
        if self.doors:
            out["coupling"] = self._coupling()
        return out

    # ---- inputs ------------------------------------------------------
    def _window_states(self) -> list[str | None]:
        return [(s.state if (s := self.hass.states.get(e)) else None) for e in self.windows]

    def _any_open(self) -> bool:
        return any(state == STATE_ON for state in self._window_states())

    def _update_available(self) -> bool:
        states = self._window_states()
        co2 = _float(self.hass.states.get(self.co2_entity))
        self.available = (
            co2 is not None and bool(states) and all(s not in BAD_STATES for s in states)
        )
        return self.available

    def _occupied(self) -> bool:
        if not self.presence_entity:
            return False
        state = self.hass.states.get(self.presence_entity)
        return state is not None and state.state == STATE_ON

    def _door_open(self) -> bool:
        return any(
            (s := self.hass.states.get(e)) is not None and s.state == STATE_ON for e in self.doors
        )

    def _neighbour_window_open(self) -> bool:
        return any(
            (s := self.hass.states.get(e)) is not None and s.state == STATE_ON
            for e in self.neighbour_windows
        )

    def _neighbour_co2(self) -> float | None:
        if not self.neighbour_co2_entity:
            return None
        return _float(self.hass.states.get(self.neighbour_co2_entity))

    def _regime(self) -> str:
        """How the room is coupled to the one next door right now."""
        if not self._door_open():
            return REGIME_SEPARATE
        return REGIME_DRAFT if self._neighbour_window_open() else REGIME_DOOR

    def _coupling(self) -> str:
        """For humans: what the door does at the moment.

        separate: door closed; door_open: open, nothing special; through_draft:
        door and both windows open; door_slows: door open, the neighbour's air is
        worse than the target and its window is closed; aired_via_door: this
        window is closed but the neighbour is being aired through the open door.
        """
        regime = self._regime()
        if regime == REGIME_SEPARATE:
            return "separate"
        own_open = self._any_open()
        if regime == REGIME_DRAFT:
            return "through_draft" if own_open else "aired_via_door"
        neighbour = self._neighbour_co2()
        if own_open and neighbour is not None and neighbour > self.engine.target:
            return "door_slows"
        return "door_open"

    def _outdoor_and_wind(self) -> tuple[float | None, float | None]:
        outdoor = wind = None
        if self.outdoor_entity:
            st = self.hass.states.get(self.outdoor_entity)
            outdoor = self._temp_c(st, _float(st))
        if self.wind_entity:
            st = self.hass.states.get(self.wind_entity)
            value = _float(st)
            if st is not None and value is not None:
                unit = st.attributes.get("unit_of_measurement") or UnitOfSpeed.METERS_PER_SECOND
                wind = self._speed_ms(value, unit)
        if self.weather_entity and (st := self.hass.states.get(self.weather_entity)):
            attrs = st.attributes
            if outdoor is None and (t := attrs.get(ATTR_TEMPERATURE)) is not None:
                unit = attrs.get("temperature_unit") or UnitOfTemperature.CELSIUS
                outdoor = self._convert_temp(float(t), unit)
            if wind is None and (v := attrs.get("wind_speed")) is not None:
                unit = attrs.get("wind_speed_unit") or UnitOfSpeed.KILOMETERS_PER_HOUR
                wind = self._speed_ms(float(v), unit)
        return outdoor, wind

    @staticmethod
    def _speed_ms(value: float, unit: str) -> float | None:
        try:
            return SpeedConverter.convert(value, unit, UnitOfSpeed.METERS_PER_SECOND)
        except Exception:  # noqa: BLE001 - unknown unit
            return None

    @staticmethod
    def _convert_temp(value: float, unit: str) -> float | None:
        try:
            return TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS)
        except Exception:  # noqa: BLE001 - unknown unit
            return None

    def _temp_c(self, state: State | None, value: float | None) -> float | None:
        if state is None or value is None:
            return None
        unit = state.attributes.get("unit_of_measurement") or UnitOfTemperature.CELSIUS
        return self._convert_temp(value, unit)

    # ---- events ------------------------------------------------------
    @callback
    def _on_window(self, event: Event[EventStateChangedData]) -> None:
        now = dt_util.utcnow().timestamp()
        if self._stored_active is not None and self._try_resume():
            return
        self._update_available()
        is_open = self._any_open()
        running = self.engine.run is not None
        if is_open and not running:
            self._start(now)
        elif is_open and running and self._close_unsub is not None:
            # closed and opened again within seconds: window was moved
            # (e.g. from wide open to tilted)
            self._cancel_close()
            self.engine.window_changed(now, self._regime())
        elif is_open and running:
            new = event.data["new_state"]
            if new is not None and new.state == STATE_ON:
                self.engine.window_changed(now, self._regime())  # another window opened
        elif not is_open and running and self._close_unsub is None:
            self._close_unsub = async_call_later(
                self.hass, WINDOW_CLOSE_DEBOUNCE_SECONDS, self._closed
            )
        self._push()

    def _cancel_close(self) -> None:
        if self._close_unsub is not None:
            self._close_unsub()
            self._close_unsub = None

    @callback
    def _on_coupling(self, event: Event[EventStateChangedData]) -> None:
        """Door or a window next door changed."""
        self._push()
        if self.engine.run is None:
            return
        # a door that swings back within seconds is no new situation
        self._cancel_coupling()
        self._coupling_unsub = async_call_later(
            self.hass, WINDOW_CLOSE_DEBOUNCE_SECONDS, self._coupling_settled
        )

    @callback
    def _coupling_settled(self, _now: Any) -> None:
        self._coupling_unsub = None
        if self.engine.run is None:
            return
        if self.engine.regime_changed(dt_util.utcnow().timestamp(), self._regime()):
            self._push()

    def _cancel_coupling(self) -> None:
        if self._coupling_unsub is not None:
            self._coupling_unsub()
            self._coupling_unsub = None

    @callback
    def _closed(self, _now: Any) -> None:
        self._close_unsub = None
        if self._any_open() or self.engine.run is None:
            return
        self._end(dt_util.utcnow().timestamp(), "window_closed")

    def _start(self, now: float) -> None:
        co2 = _float(self.hass.states.get(self.co2_entity))
        if co2 is None or not self._update_available():
            return
        indoor = None
        if self.indoor_entity:
            st = self.hass.states.get(self.indoor_entity)
            indoor = self._temp_c(st, _float(st))
        outdoor, wind = self._outdoor_and_wind()
        self._reached_fired = False
        self.engine.start(now, co2, indoor, outdoor, wind, self._occupied(), self._regime())
        self.estimate = self.engine.last_estimate
        self._start_ticking()

    @callback
    def _on_co2(self, event: Event[EventStateChangedData] | Event[EventStateReportedData]) -> None:
        new = event.data["new_state"]
        value = _float(new)
        now = dt_util.utcnow().timestamp()
        was_available = self.available
        if self._stored_active is not None and self._try_resume():
            return
        if self._update_available() != was_available and self.engine.run is None:
            self._push()
        if value is None:
            if self._co2_bad_since is None:
                self._co2_bad_since = now
            return
        self._co2_bad_since = None
        if self.engine.run is not None and new is not None:
            self.engine.on_co2(_ts(new), value)

    @callback
    def _on_inputs(self, event: Event[EventStateChangedData]) -> None:
        if self.engine.run is not None:
            self._log_inputs(dt_util.utcnow().timestamp())

    def _inputs_now(self) -> tuple[float | None, float | None, float | None]:
        indoor = None
        if self.indoor_entity:
            st = self.hass.states.get(self.indoor_entity)
            indoor = self._temp_c(st, _float(st))
        outdoor, wind = self._outdoor_and_wind()
        return indoor, outdoor, wind

    def _log_inputs(self, now: float) -> None:
        self.engine.set_inputs(now, *self._inputs_now())

    @callback
    def _on_presence(self, event: Event[EventStateChangedData]) -> None:
        self.engine.set_occupied(self._occupied())

    def _tick(self, now: float) -> None:
        if self.engine.run is None:
            self._stop_ticking()
            return
        if (
            self._co2_bad_since is not None
            and now - self._co2_bad_since > UNAVAILABLE_GRACE_SECONDS
        ) or not self._update_available():
            self._end(now, "unavailable", learn=False)
            return
        if now - self.engine.run.started > 6 * 3600:
            self._end(now, "timeout", learn=False)
            return
        self.estimate = self.engine.tick(now)
        if self.estimate.phase == PHASE_DONE and not self._reached_fired:
            self._reached_fired = True
            run = self.engine.run
            self.hass.bus.async_fire(
                f"{DOMAIN}_target_reached",
                {
                    "entry_id": self.entry.entry_id,
                    "name": self.entry.title,
                    "kind": self.kind,
                    "duration_s": round(now - run.started) if run else None,
                    "coupling": self._coupling() if self.doors else None,
                },
            )
        self._save_active_soon(now)
        self._push()

    def _end(self, now: float, reason: str, learn: bool = True) -> None:
        self._stop_ticking()
        self._cancel_close()
        self._cancel_coupling()
        self._active_saved_at = 0.0
        if learn:
            summary = self.engine.finish(now)
        else:
            run = self.engine.run
            self.engine.run = None
            self.engine.last_estimate = Estimate(0.0, 0.0, PHASE_IDLE)
            summary = None
            if run is not None:
                summary = {"duration_s": round(now - run.started), "learned": []}
        self.estimate = self.engine.last_estimate
        self._finished(summary, reason)
        if summary is None:
            self.store.async_delay_save(self._store_data, 1)  # forget the saved run
        self._push()
