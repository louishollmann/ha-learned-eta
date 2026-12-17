"""Progress, remaining time and phase sensors."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import LearnedEtaConfigEntry
from .const import PHASE_IDLE, PHASES
from .entity import LearnedEtaEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LearnedEtaConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    tracker = entry.runtime_data
    async_add_entities(
        [
            ProgressSensor(tracker, "progress"),
            RemainingSensor(tracker, "remaining"),
            PhaseSensor(tracker, "phase"),
        ]
    )


class _Base(LearnedEtaEntity, SensorEntity):
    @property
    def available(self) -> bool:
        return self.tracker.available


class ProgressSensor(_Base):
    """Smooth, time-based progress 0-100 %."""

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_suggested_display_precision = 0
    _attr_icon = "mdi:progress-clock"

    @property
    def native_value(self) -> float:
        return self.tracker.estimate.progress


class RemainingSensor(_Base):
    """Seconds until done; unknown when the target cannot be reached."""

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_suggested_display_precision = 0
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> float | None:
        remaining = self.tracker.estimate.remaining
        return None if remaining is None else round(remaining)


class PhaseSensor(_Base):
    """What is going on, plus what was learned (attributes)."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = PHASES
    _unrecorded_attributes = frozenset({"learned", "last_run"})

    @property
    def native_value(self) -> str:
        phase = self.tracker.estimate.phase
        return phase if phase in PHASES else PHASE_IDLE

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        params = {k: v for k, v in self.tracker.params.items() if k not in ("runs", "curves")}
        return {
            **self.tracker.details(),
            "learned": params,
            "runs": len(self.tracker.runs),
            "curves": len(self.tracker.params.get("curves", [])),
            "last_run": self.tracker.runs[-1] if self.tracker.runs else None,
        }
