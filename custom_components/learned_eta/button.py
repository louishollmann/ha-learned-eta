"""Button to forget what was learned (disabled by default)."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import LearnedEtaConfigEntry
from .entity import LearnedEtaEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LearnedEtaConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([ResetButton(entry.runtime_data, "reset")])


class ResetButton(LearnedEtaEntity, ButtonEntity):
    """Start learning from scratch."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False
    _attr_icon = "mdi:restore"

    async def async_press(self) -> None:
        await self.tracker.async_reset()
