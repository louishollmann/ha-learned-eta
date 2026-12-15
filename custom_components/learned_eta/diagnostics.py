"""Diagnostics: learned parameters and recent runs."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from . import LearnedEtaConfigEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: LearnedEtaConfigEntry
) -> dict[str, Any]:
    tracker = entry.runtime_data
    return {
        "kind": tracker.kind,
        "options": dict(entry.options),
        "params": tracker.params,
        "estimate": vars(tracker.estimate),
        "runs": tracker.runs,
    }
