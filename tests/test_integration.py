"""End-to-end tests inside Home Assistant."""

from __future__ import annotations

from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.learned_eta.const import DOMAIN

from .replay import load

KETTLE_OPTIONS = {
    "status_entity": "sensor.kettle_status",
    "temperature_entity": "sensor.kettle_temperature",
    "boil_states": ["heating"],
    "warm_states": ["boiling"],
    "done_states": ["cooling_down", "keeping_warm"],
    "ignore_from_states": ["keeping_warm"],
    "boil_target": 100,
    "warm_target_template": "{{ states('number.kettle_target') }}",
}


async def test_config_flow_kettle(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "kettle"}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "Kettle", **KETTLE_OPTIONS}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {"kind": "kettle"}
    assert result["options"]["status_entity"] == "sensor.kettle_status"


async def test_kettle_run_end_to_end(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    # a source device, so the new sensors show up on it
    source_entry = MockConfigEntry(domain="test")
    source_entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=source_entry.entry_id, identifiers={("test", "kettle")}, name="Kettle"
    )
    er.async_get(hass).async_get_or_create(
        "sensor", "test", "status", device_id=device.id, suggested_object_id="kettle_status"
    )
    hass.states.async_set("sensor.kettle_status", "idle")
    hass.states.async_set("sensor.kettle_temperature", "23")

    entry = MockConfigEntry(
        domain=DOMAIN, title="Kettle", data={"kind": "kettle"}, options=KETTLE_OPTIONS
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    ent_reg = er.async_get(hass)
    progress_id = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_progress")
    remaining_id = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_remaining")
    phase_id = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_phase")
    assert ent_reg.async_get(progress_id).device_id == device.id
    assert hass.states.get(phase_id).state == "idle"

    events = async_capture_events(hass, f"{DOMAIN}_finished")
    run = next(r for r in load("kettle_runs.json") if r["name"] == "small_from_23")
    hass.states.async_set("sensor.kettle_status", "heating")
    await hass.async_block_till_done()
    temps = list(run["temperature"])
    elapsed = 0.0
    seen = []
    while elapsed < run["end_s"] - 1:
        freezer.tick(timedelta(seconds=1))
        elapsed += 1
        while temps and temps[0][0] <= elapsed:
            hass.states.async_set("sensor.kettle_temperature", str(temps.pop(0)[1]))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        seen.append(float(hass.states.get(progress_id).state))
    assert hass.states.get(phase_id).state == "finishing"
    assert float(hass.states.get(remaining_id).state) < 20
    assert all(b >= a for a, b in zip(seen, seen[1:]))
    assert abs(seen[len(seen) // 2] - 50) < 10

    hass.states.async_set("sensor.kettle_status", "cooling_down")
    await hass.async_block_till_done()
    assert hass.states.get(progress_id).state == "100.0"
    assert hass.states.get(phase_id).state == "done"
    assert len(events) == 1
    assert events[0].data["learned"] is True
    assert hass.states.get(phase_id).attributes["runs"] == 1

    # learned values survive a reload
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(phase_id).attributes["runs"] == 1


async def test_ventilation_airing_end_to_end(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    run = next(r for r in load("ventilation_runs.json") if r["name"] == "wide_open_windy")
    hass.states.async_set("binary_sensor.window", "off")
    hass.states.async_set("binary_sensor.presence", "off")
    hass.states.async_set("sensor.co2", str(run["start_co2"]))
    hass.states.async_set("sensor.indoor", str(run["indoor"]))
    hass.states.async_set(
        "weather.home",
        "cloudy",
        {
            "temperature": run["outdoor"],
            "temperature_unit": "°C",
            "wind_speed": run["wind_kmh"],
            "wind_speed_unit": "km/h",
        },
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Bedroom",
        data={"kind": "ventilation"},
        options={
            "co2_entity": "sensor.co2",
            "window_entities": ["binary_sensor.window"],
            "indoor_temperature_entity": "sensor.indoor",
            "weather_entity": "weather.home",
            "presence_entity": "binary_sensor.presence",
            "target_offset": 50,
            "initial_baseline": 395,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    ent_reg = er.async_get(hass)
    progress_id = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_progress")
    phase_id = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_phase")
    reached = async_capture_events(hass, f"{DOMAIN}_target_reached")
    finished = async_capture_events(hass, f"{DOMAIN}_finished")

    hass.states.async_set("binary_sensor.window", "on")
    await hass.async_block_till_done()
    samples = list(run["co2"])
    elapsed = 0
    while elapsed < run["end_s"]:
        freezer.tick(timedelta(seconds=5))
        elapsed += 5
        while samples and samples[0][0] <= elapsed:
            hass.states.async_set("sensor.co2", str(samples.pop(0)[1]))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        if elapsed == 300:
            assert 30 <= float(hass.states.get(progress_id).state) <= 65
    assert hass.states.get(phase_id).state == "done"
    assert len(reached) == 1

    # short flip off/on (tilting) does not end the run
    hass.states.async_set("binary_sensor.window", "off")
    await hass.async_block_till_done()
    hass.states.async_set("binary_sensor.window", "on")
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=15))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert finished == []

    hass.states.async_set("binary_sensor.window", "off")
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=15))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len(finished) == 1
    assert finished[0].data["reached_target"] is True
    assert hass.states.get(phase_id).state == "idle"


async def test_ventilation_unavailable_window_pauses(hass: HomeAssistant) -> None:
    hass.states.async_set("binary_sensor.window", "unavailable")
    hass.states.async_set("sensor.co2", "800")
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Room",
        data={"kind": "ventilation"},
        options={
            "co2_entity": "sensor.co2",
            "window_entities": ["binary_sensor.window"],
            "target_offset": 50,
            "initial_baseline": 420,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    phase_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_phase")
    assert hass.states.get(phase_id).state == "unavailable"
    hass.states.async_set("binary_sensor.window", "off")
    await hass.async_block_till_done()
    assert hass.states.get(phase_id).state == "idle"
