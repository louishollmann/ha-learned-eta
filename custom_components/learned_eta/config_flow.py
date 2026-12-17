"""Config and options flow."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_WLED_BRIGHTNESS,
    CONF_WLED_COLOR,
    CONF_WLED_ENTITY,
    CONF_WLED_HIDE_ENTITY,
    DEFAULT_WLED_BRIGHTNESS,
    DEFAULT_WLED_COLOR,
    CONF_BOIL_STATES,
    CONF_BOIL_TARGET,
    CONF_CO2_ENTITY,
    CONF_DONE_STATES,
    CONF_DOOR_ENTITIES,
    CONF_IGNORE_FROM_STATES,
    CONF_INDOOR_TEMPERATURE_ENTITY,
    CONF_INITIAL_BASELINE,
    CONF_KIND,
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
    KIND_KETTLE,
    KIND_VENTILATION,
)

STATES = selector.SelectSelector(
    selector.SelectSelectorConfig(options=[], multiple=True, custom_value=True)
)


def _opt(key: str, defaults: dict[str, Any], fallback: Any = None) -> Any:
    value = defaults.get(key, fallback)
    if value is None:
        return vol.Optional(key)
    return vol.Optional(key, description={"suggested_value": value})


def kettle_schema(d: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(
                CONF_STATUS_ENTITY, default=d.get(CONF_STATUS_ENTITY, vol.UNDEFINED)
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor")),
            vol.Required(
                CONF_TEMPERATURE_ENTITY,
                default=d.get(CONF_TEMPERATURE_ENTITY, vol.UNDEFINED),
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", device_class="temperature")
            ),
            vol.Required(
                CONF_BOIL_STATES, default=d.get(CONF_BOIL_STATES, DEFAULT_BOIL_STATES)
            ): STATES,
            vol.Optional(
                CONF_WARM_STATES, default=d.get(CONF_WARM_STATES, DEFAULT_WARM_STATES)
            ): STATES,
            vol.Required(
                CONF_DONE_STATES, default=d.get(CONF_DONE_STATES, DEFAULT_DONE_STATES)
            ): STATES,
            vol.Optional(
                CONF_IGNORE_FROM_STATES,
                default=d.get(CONF_IGNORE_FROM_STATES, DEFAULT_IGNORE_FROM_STATES),
            ): STATES,
            vol.Required(
                CONF_BOIL_TARGET, default=d.get(CONF_BOIL_TARGET, DEFAULT_BOIL_TARGET)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=50,
                    max=110,
                    step=1,
                    unit_of_measurement="°C",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            _opt(CONF_WARM_TARGET_TEMPLATE, d): selector.TemplateSelector(),
            **wled_fields(KIND_KETTLE, d),
        }
    )


def ventilation_schema(d: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(
                CONF_CO2_ENTITY, default=d.get(CONF_CO2_ENTITY, vol.UNDEFINED)
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", device_class="carbon_dioxide")
            ),
            vol.Required(
                CONF_WINDOW_ENTITIES, default=d.get(CONF_WINDOW_ENTITIES, vol.UNDEFINED)
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="binary_sensor", multiple=True)
            ),
            _opt(CONF_DOOR_ENTITIES, d): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="binary_sensor", multiple=True)
            ),
            _opt(CONF_NEIGHBOUR_WINDOW_ENTITIES, d): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="binary_sensor", multiple=True)
            ),
            _opt(CONF_NEIGHBOUR_CO2_ENTITY, d): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", device_class="carbon_dioxide")
            ),
            _opt(CONF_INDOOR_TEMPERATURE_ENTITY, d): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", device_class="temperature")
            ),
            _opt(CONF_WEATHER_ENTITY, d): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="weather")
            ),
            _opt(CONF_OUTDOOR_TEMPERATURE_ENTITY, d): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", device_class="temperature")
            ),
            _opt(CONF_WIND_SPEED_ENTITY, d): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", device_class="wind_speed")
            ),
            _opt(CONF_PRESENCE_ENTITY, d): selector.EntitySelector(
                selector.EntitySelectorConfig(domain=["binary_sensor", "input_boolean"])
            ),
            vol.Required(
                CONF_TARGET_OFFSET,
                default=d.get(CONF_TARGET_OFFSET, DEFAULT_TARGET_OFFSET),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=10,
                    max=400,
                    step=5,
                    unit_of_measurement="ppm",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_INITIAL_BASELINE,
                default=d.get(CONF_INITIAL_BASELINE, DEFAULT_INITIAL_BASELINE),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=300,
                    max=600,
                    step=5,
                    unit_of_measurement="ppm",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            **wled_fields(KIND_VENTILATION, d),
        }
    )


def wled_fields(kind: str, d: dict[str, Any]) -> dict[Any, Any]:
    """Optional progress bar on a WLED strip."""
    return {
        _opt(CONF_WLED_ENTITY, d): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="light", integration="wled")
        ),
        vol.Optional(
            CONF_WLED_COLOR, default=d.get(CONF_WLED_COLOR, DEFAULT_WLED_COLOR[kind])
        ): selector.ColorRGBSelector(),
        vol.Optional(
            CONF_WLED_BRIGHTNESS,
            default=d.get(CONF_WLED_BRIGHTNESS, DEFAULT_WLED_BRIGHTNESS),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=5,
                max=100,
                step=5,
                unit_of_measurement="%",
                mode=selector.NumberSelectorMode.SLIDER,
            )
        ),
        _opt(CONF_WLED_HIDE_ENTITY, d): selector.EntitySelector(
            selector.EntitySelectorConfig(domain=["binary_sensor", "input_boolean", "switch"])
        ),
    }


def _clean(data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if v not in (None, "", [])}


class LearnedEtaConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add a kettle or a room."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=[KIND_KETTLE, KIND_VENTILATION])

    async def async_step_kettle(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._step(KIND_KETTLE, kettle_schema, CONF_STATUS_ENTITY, user_input)

    async def async_step_ventilation(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._step(KIND_VENTILATION, ventilation_schema, CONF_CO2_ENTITY, user_input)

    async def _step(self, kind, schema_fn, source_key, user_input) -> ConfigFlowResult:
        if user_input is not None:
            name = user_input.pop(CONF_NAME)
            await self.async_set_unique_id(f"{kind}_{user_input[source_key]}")
            self._abort_if_unique_id_configured()
            return self.async_create_entry(
                title=name, data={CONF_KIND: kind}, options=_clean(user_input)
            )
        schema = schema_fn({}).extend({vol.Required(CONF_NAME): selector.TextSelector()})
        return self.async_show_form(step_id=kind, data_schema=schema)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> LearnedEtaOptionsFlow:
        return LearnedEtaOptionsFlow()


class LearnedEtaOptionsFlow(OptionsFlowWithReload):
    """Change sensors and settings."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        kind = self.config_entry.data[CONF_KIND]
        if user_input is not None:
            return self.async_create_entry(data=_clean(user_input))
        schema_fn = kettle_schema if kind == KIND_KETTLE else ventilation_schema
        return self.async_show_form(
            step_id="init", data_schema=schema_fn(dict(self.config_entry.options))
        )
