"""Learned ETA: progress and remaining time that learn from every run."""

from __future__ import annotations

import json

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .const import (
    ATTR_CONFIG_ENTRY_ID,
    ATTR_DATA,
    ATTR_INCLUDE_RUNS,
    CONF_KIND,
    DOMAIN,
    KIND_KETTLE,
    SERVICE_EXPORT,
    SERVICE_IMPORT,
    STORAGE_VERSION,
)
from .tracker import BaseTracker, KettleTracker, VentilationTracker

PLATFORMS = [Platform.SENSOR, Platform.BUTTON]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type LearnedEtaConfigEntry = ConfigEntry[BaseTracker]

EXPORT_SCHEMA = vol.Schema({vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string})
IMPORT_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_DATA): vol.Any(dict, cv.string),
        vol.Optional(ATTR_INCLUDE_RUNS, default=True): cv.boolean,
    }
)


def _tracker(hass: HomeAssistant, entry_id: str) -> BaseTracker:
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="entry_not_loaded")
    return entry.runtime_data


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the export and import actions."""

    async def export_learned(call: ServiceCall) -> ServiceResponse:
        return _tracker(hass, call.data[ATTR_CONFIG_ENTRY_ID]).export()

    async def import_learned(call: ServiceCall) -> None:
        data = call.data[ATTR_DATA]
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError as err:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="import_invalid"
                ) from err
        if not isinstance(data, dict):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="import_invalid"
            )
        await _tracker(hass, call.data[ATTR_CONFIG_ENTRY_ID]).async_import(
            data, call.data[ATTR_INCLUDE_RUNS]
        )

    hass.services.async_register(
        DOMAIN, SERVICE_EXPORT, export_learned, EXPORT_SCHEMA, SupportsResponse.ONLY
    )
    hass.services.async_register(DOMAIN, SERVICE_IMPORT, import_learned, IMPORT_SCHEMA)
    return True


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
