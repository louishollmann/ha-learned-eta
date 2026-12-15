"""Base entity attached to the device of the tracked source sensor."""

from __future__ import annotations

from homeassistant.core import callback
from homeassistant.helpers.device import async_entity_id_to_device
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import CONF_CO2_ENTITY, CONF_STATUS_ENTITY, DOMAIN, KIND_KETTLE
from .tracker import BaseTracker


class LearnedEtaEntity(Entity):
    """Shows up on the kettle / air monitor device instead of a new device."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, tracker: BaseTracker, key: str) -> None:
        self.tracker = tracker
        entry = tracker.entry
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_translation_key = f"{tracker.kind}_{key}"
        source = entry.options[
            CONF_STATUS_ENTITY if tracker.kind == KIND_KETTLE else CONF_CO2_ENTITY
        ]
        self.device_entry = async_entity_id_to_device(tracker.hass, source)
        if self.device_entry is None:
            # source sensor without a device: group under an own device
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, entry.entry_id)}, name=entry.title
            )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_dispatcher_connect(self.hass, self.tracker.signal, self._update))

    @callback
    def _update(self) -> None:
        self.async_write_ha_state()
