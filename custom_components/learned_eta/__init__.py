"""Learned ETA: progress and remaining time that learn from every run."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import CONF_KIND, DOMAIN, KIND_KETTLE, STORAGE_VERSION
from .tracker import BaseTracker, KettleTracker, VentilationTracker

PLATFORMS = [Platform.SENSOR, Platform.BUTTON]

type LearnedEtaConfigEntry = ConfigEntry[BaseTracker]


async def async_setup_entry(hass: HomeAssistant, entry: LearnedEtaConfigEntry) -> bool:
    """Set up one tracked device (kettle or room)."""
    tracker_cls = KettleTracker if entry.data[CONF_KIND] == KIND_KETTLE else VentilationTracker
    tracker = tracker_cls(hass, entry)
    await tracker.async_setup()
    entry.runtime_data = tracker
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: LearnedEtaConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_unload()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: LearnedEtaConfigEntry) -> None:
    """Delete what was learned when the entry is removed."""
    await Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}").async_remove()
