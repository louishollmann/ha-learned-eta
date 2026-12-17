"""End-to-end tests inside Home Assistant."""

from __future__ import annotations

from datetime import timedelta
import json

from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant import config_entries
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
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


async def _setup(hass: HomeAssistant, kind: str, options: dict) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, title=kind, data={"kind": kind}, options=options)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_export_and_import(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.kettle_status", "idle")
    hass.states.async_set("sensor.kettle_temperature", "20")
    hass.states.async_set("sensor.kettle2_status", "idle")
    hass.states.async_set("sensor.co2", "700")
    hass.states.async_set("binary_sensor.window", "off")
    first = await _setup(hass, "kettle", KETTLE_OPTIONS)
    second = await _setup(
        hass, "kettle", {**KETTLE_OPTIONS, "status_entity": "sensor.kettle2_status"}
    )
    room = await _setup(
        hass,
        "ventilation",
        {
            "co2_entity": "sensor.co2",
            "window_entities": ["binary_sensor.window"],
            "target_offset": 50,
            "initial_baseline": 420,
        },
    )
    first.runtime_data.engine.params.update(rate=0.5, lag_s=20.0)
    first.runtime_data.runs = [{"duration_s": 180}]

    exported = await hass.services.async_call(
        DOMAIN,
        "export_learned",
        {"config_entry_id": first.entry_id},
        blocking=True,
        return_response=True,
    )
    assert exported["kind"] == "kettle"
    assert exported["params"]["rate"] == 0.5

    await hass.services.async_call(
        DOMAIN,
        "import_learned",
        {"config_entry_id": second.entry_id, "data": json.dumps(exported)},
        blocking=True,
    )
    assert second.runtime_data.params["rate"] == 0.5
    assert second.runtime_data.params["lag_s"] == 20.0
    assert second.runtime_data.runs == [{"duration_s": 180}]
    stored = second.runtime_data.store
    assert (await stored.async_load())["params"]["rate"] == 0.5

    # junk values are dropped, known ones kept
    await hass.services.async_call(
        DOMAIN,
        "import_learned",
        {
            "config_entry_id": second.entry_id,
            "include_runs": False,
            "data": {"params": {"rate": -1, "tail_s": 12, "bogus": 3}},
        },
        blocking=True,
    )
    assert second.runtime_data.params["tail_s"] == 12
    assert second.runtime_data.params["rate"] == 1.0  # default, -1 rejected
    assert second.runtime_data.runs == [{"duration_s": 180}]

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            "import_learned",
            {"config_entry_id": room.entry_id, "data": exported},
            blocking=True,
        )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            "import_learned",
            {"config_entry_id": second.entry_id, "data": "not json"},
            blocking=True,
        )

    # not while a run is going on
    hass.states.async_set("sensor.kettle2_status", "heating")
    await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            "import_learned",
            {"config_entry_id": second.entry_id, "data": exported},
            blocking=True,
        )


async def test_kettle_starts_when_temperature_arrives_late(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Put back on the base: status says heating before the temperature is back."""
    hass.states.async_set("sensor.kettle_status", "unavailable")
    hass.states.async_set("sensor.kettle_temperature", "unavailable")
    entry = MockConfigEntry(
        domain=DOMAIN, title="Kettle", data={"kind": "kettle"}, options=KETTLE_OPTIONS
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    phase_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_phase")

    hass.states.async_set("sensor.kettle_status", "heating")
    await hass.async_block_till_done()
    hass.states.async_set("sensor.kettle_temperature", "24")
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=2))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get(phase_id).state in ("waiting", "running")


VENT_OPTIONS = {
    "co2_entity": "sensor.co2",
    "window_entities": ["binary_sensor.window"],
    "target_offset": 50,
    "initial_baseline": 395,
}


async def _airing_for_a_while(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> tuple[MockConfigEntry, str, list]:
    run = next(r for r in load("ventilation_runs.json") if r["name"] == "wide_open_windy")
    hass.states.async_set("binary_sensor.window", "off")
    hass.states.async_set("sensor.co2", str(run["start_co2"]))
    entry = await _setup(hass, "ventilation", VENT_OPTIONS)
    progress_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_progress"
    )
    hass.states.async_set("binary_sensor.window", "on")
    await hass.async_block_till_done()
    samples = list(run["co2"])
    for elapsed in range(5, 245, 5):
        freezer.tick(timedelta(seconds=5))
        while samples and samples[0][0] <= elapsed:
            hass.states.async_set("sensor.co2", str(samples.pop(0)[1]))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    return entry, progress_id, samples


async def test_airing_continues_after_a_restart(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry, progress_id, samples = await _airing_for_a_while(hass, freezer)
    before = float(hass.states.get(progress_id).state)
    assert before > 0
    finished = async_capture_events(hass, f"{DOMAIN}_finished")

    # HA goes down with the window open; the sensors come back after a while
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set("binary_sensor.window", "unavailable")
    freezer.tick(timedelta(seconds=60))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    phase_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_phase")
    assert hass.states.get(phase_id).state == "unavailable"
    hass.states.async_set("sensor.co2", str(samples.pop(0)[1]))
    hass.states.async_set("binary_sensor.window", "on")
    await hass.async_block_till_done()
    assert hass.states.get(phase_id).state in ("running", "waiting")
    assert float(hass.states.get(progress_id).state) >= before
    assert finished == []  # the run was not cut in two

    hass.states.async_set("binary_sensor.window", "off")
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=15))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len(finished) == 1
    assert finished[0].data["duration_s"] >= 300


async def test_airing_is_dropped_if_the_window_closed_meanwhile(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry, progress_id, _ = await _airing_for_a_while(hass, freezer)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set("binary_sensor.window", "off")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert float(hass.states.get(progress_id).state) == 0
    # opening the window later starts a new airing, not the old one
    hass.states.async_set("binary_sensor.window", "on")
    await hass.async_block_till_done()
    assert float(hass.states.get(progress_id).state) < 10


async def test_airing_is_dropped_after_a_long_downtime(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry, progress_id, _ = await _airing_for_a_while(hass, freezer)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    freezer.tick(timedelta(hours=2))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert float(hass.states.get(progress_id).state) < 10


async def test_running_airing_is_saved_on_shutdown(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, hass_storage: dict
) -> None:
    entry, _, _ = await _airing_for_a_while(hass, freezer)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=2))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    saved = hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]["active"]
    assert saved["run"]["segments"][0]["samples"]
    assert saved["saved_at"] > saved["run"]["started"]


async def test_ventilation_follows_door_and_neighbour(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    hass.states.async_set("binary_sensor.window", "off")
    hass.states.async_set("binary_sensor.door", "off")
    hass.states.async_set("binary_sensor.next_window", "off")
    hass.states.async_set("sensor.co2", "800")
    hass.states.async_set("sensor.next_co2", "900")
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Bedroom",
        data={"kind": "ventilation"},
        options={
            "co2_entity": "sensor.co2",
            "window_entities": ["binary_sensor.window"],
            "door_entities": ["binary_sensor.door"],
            "neighbour_window_entities": ["binary_sensor.next_window"],
            "neighbour_co2_entity": "sensor.next_co2",
            "target_offset": 50,
            "initial_baseline": 395,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    phase_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_phase")
    reached = async_capture_events(hass, f"{DOMAIN}_target_reached")
    tracker = entry.runtime_data

    def coupling() -> str:
        return hass.states.get(phase_id).attributes["coupling"]

    async def settle(seconds: float = 15) -> None:
        freezer.tick(timedelta(seconds=seconds))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()

    assert coupling() == "separate"
    hass.states.async_set("binary_sensor.door", "on")
    await hass.async_block_till_done()
    assert coupling() == "door_open"

    # the neighbour is aired, this room is not: no run of its own, only the attribute
    hass.states.async_set("binary_sensor.next_window", "on")
    await hass.async_block_till_done()
    assert coupling() == "aired_via_door"
    assert hass.states.get(phase_id).state == "idle"
    assert tracker.engine.run is None

    # own window opens as well: draught
    hass.states.async_set("binary_sensor.window", "on")
    await hass.async_block_till_done()
    assert coupling() == "through_draft"
    assert tracker.engine.run.segments[0].regime == "through_draft"

    # a door that swings shut and open again within seconds is nothing new
    hass.states.async_set("binary_sensor.door", "off")
    await hass.async_block_till_done()
    await settle(3)
    hass.states.async_set("binary_sensor.door", "on")
    await hass.async_block_till_done()
    await settle()
    assert len(tracker.engine.run.segments) == 1

    # the neighbour closes its window: the door only slows things down now
    hass.states.async_set("binary_sensor.next_window", "off")
    await hass.async_block_till_done()
    await settle()
    assert coupling() == "door_slows"
    assert [s.regime for s in tracker.engine.run.segments] == ["through_draft", "door_open"]
    assert hass.states.get(phase_id).attributes["regime"] == "door_open"

    hass.states.async_set("binary_sensor.door", "off")
    await hass.async_block_till_done()
    await settle()
    assert coupling() == "separate"
    assert tracker.engine.run.segments[-1].regime == "separate"
    assert reached == []


async def test_weather_is_logged_while_airing(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    hass.states.async_set("binary_sensor.window", "off")
    hass.states.async_set("sensor.co2", "800")
    hass.states.async_set("sensor.indoor", "21")
    wind = {
        "temperature": 5,
        "temperature_unit": "°C",
        "wind_speed": 7.2,
        "wind_speed_unit": "km/h",
    }
    hass.states.async_set("weather.home", "cloudy", wind)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Bedroom",
        data={"kind": "ventilation"},
        options={
            "co2_entity": "sensor.co2",
            "window_entities": ["binary_sensor.window"],
            "indoor_temperature_entity": "sensor.indoor",
            "weather_entity": "weather.home",
            "target_offset": 50,
            "initial_baseline": 395,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    finished = async_capture_events(hass, f"{DOMAIN}_finished")

    hass.states.async_set("binary_sensor.window", "on")
    await hass.async_block_till_done()
    for speed in (14.4, 21.6):  # km/h: 4 and 6 m/s
        freezer.tick(timedelta(seconds=60))
        hass.states.async_set("weather.home", "cloudy", {**wind, "wind_speed": speed})
        await hass.async_block_till_done()
    hass.states.async_set("binary_sensor.window", "off")
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=15))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert len(finished) == 1
    data = finished[0].data
    assert data["wind_max"] == 6.0
    assert [row[3] for row in data["inputs"]] == [2.0, 4.0, 6.0]
    assert 2.0 < data["wind_mean"] < 6.0
