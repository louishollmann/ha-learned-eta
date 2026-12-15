"""Progress bar on a WLED strip."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.learned_eta.const import DOMAIN
from custom_components.learned_eta.engine.common import Estimate
from custom_components.learned_eta.wled import (
    BAR_LEVEL,
    GAMMA,
    Source,
    LED_FADE_S,
    PULSE_EVERY_MAX_S,
    PULSE_EVERY_MIN_S,
    WledDisplay,
    background_from_state,
    pulse_interval,
    render,
    target_percent,
    to_bytes,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

COLOR = (0, 190, 255)


def levels(frame: list) -> list[float]:
    """Brightness of each LED, from its blue channel."""
    raw = to_bytes(frame)
    return [raw[i + 2] / 255 for i in range(0, len(raw), 3)]


ORANGE_STATE = {
    "on": True,
    "bri": 90,
    "seg": [{"start": 0, "stop": 10, "on": True, "bri": 255, "col": [[255, 110, 25, 0]], "fx": 0}],
}


def test_background_follows_the_strip_state() -> None:
    pixels, bri = background_from_state(ORANGE_STATE, 10, 2.8)
    assert bri == 90
    assert pixels[0] == (255.0, 255.0 * (110 / 255) ** 2.8, 255.0 * (25 / 255) ** 2.8)
    assert len(set(pixels)) == 1
    off, bri = background_from_state({**ORANGE_STATE, "on": False}, 10, 2.8)
    assert off == [(0.0, 0.0, 0.0)] * 10 and bri == 90  # WLED reports the last brightness


def test_bar_lies_over_the_strip_light() -> None:
    background, _ = background_from_state(ORANGE_STATE, 10, 2.8)
    frame = render(10, 45.0, COLOR, 1.0, None, background, 2.0)
    assert frame[9] == background[9]  # beyond the bar: the strip's own light
    assert frame[0][0] < background[0][0] * 0.5  # under the bar it only shines through
    assert frame[0][2] > 0.6 * 255 * BAR_LEVEL**GAMMA  # the bar is brightened for a dim strip


def test_bar_has_a_fading_front_led() -> None:
    lv = levels(render(10, 45.0, COLOR, 1.0, None))
    bar = BAR_LEVEL**GAMMA
    assert all(abs(v - bar) < 0.01 for v in lv[:4])
    assert 0 < lv[4] < bar  # half lit
    assert lv[5:] == [0.0] * 5


def test_pulse_is_brighter_and_fades_out_at_the_front() -> None:
    plain = levels(render(20, 100.0 * 12 / 20, COLOR, 1.0, None))
    middle = levels(render(20, 100.0 * 12 / 20, COLOR, 1.0, 5.0))
    front = levels(render(20, 100.0 * 12 / 20, COLOR, 1.0, 11.5))
    assert middle[5] > plain[5] + 0.3
    assert middle[15] == 0.0  # never beyond the bar
    assert abs(front[11] - plain[11]) < 0.1  # nearly faded out at the front


def test_bar_moves_towards_the_estimated_end() -> None:
    src = Source(COLOR, 1.0, Estimate(40.0, 600.0, "running"), updated=0.0)
    assert target_percent(src, 0.0) == 40.0
    assert abs(target_percent(src, 30.0) - 43.0) < 0.01  # 60 % in 600 s -> 3 % in 30 s
    assert target_percent(src, 300.0) == 43.0  # never more than 3 % ahead
    src.estimate = Estimate(40.0, None, "unreachable")
    assert target_percent(src, 30.0) == 40.0
    src.estimate = Estimate(97.0, 0.0, "done")
    assert target_percent(src, 0.0) == 100.0


def test_pulse_interval_follows_the_speed() -> None:
    fast = Estimate(50.0, 40.0, "running")  # 47 LEDs in 40 s
    slow = Estimate(50.0, 900.0, "running")  # 47 LEDs in 15 min
    medium = Estimate(50.0, 230.0, "running")  # about 4.9 s per LED
    assert pulse_interval(fast, 94) == PULSE_EVERY_MIN_S
    assert pulse_interval(slow, 94) == PULSE_EVERY_MAX_S
    assert PULSE_EVERY_MIN_S < pulse_interval(medium, 94) < PULSE_EVERY_MAX_S


def test_front_led_fades_in_quickly_then_waits(hass: HomeAssistant) -> None:
    display = WledDisplay(hass, "10.0.0.5")
    display._shown = 10.5  # 10.5 % of 20 LEDs = 2.1 LEDs
    assert display._front_led(20, 0.0) == 0.0
    # catching up from 0 to 2 LEDs goes faster than one fade per LED
    t, values = 0.0, []
    while t < 3 * LED_FADE_S:
        t += 0.05
        values.append(display._front_led(20, t))
    assert values[-1] == 2.0
    assert all(b >= a for a, b in zip(values, values[1:]))
    # the next LED waits until the estimate gets there, then fades in within LED_FADE_S
    display._shown = 15.0  # 3 LEDs
    assert display._front_led(20, 10.0) == 2.0
    mid = display._front_led(20, 10.0 + LED_FADE_S / 2)
    assert 2.4 < mid < 2.6
    assert display._front_led(20, 10.0 + LED_FADE_S + 0.01) == 3.0


async def test_entry_drives_the_strip(hass: HomeAssistant) -> None:
    wled_entry = MockConfigEntry(domain="wled", data={"host": "10.0.0.5"})
    wled_entry.add_to_hass(hass)
    er.async_get(hass).async_get_or_create(
        "light", "wled", "strip", config_entry=wled_entry, suggested_object_id="strip"
    )
    hass.states.async_set("sensor.kettle_status", "idle")
    hass.states.async_set("sensor.kettle_temperature", "23")
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Kettle",
        data={"kind": "kettle"},
        options={
            "status_entity": "sensor.kettle_status",
            "temperature_entity": "sensor.kettle_temperature",
            "wled_entity": "light.strip",
        },
    )
    entry.add_to_hass(hass)

    frames: list[bytes] = []

    async def fake_setup(self: WledDisplay) -> bool:
        self._count = 10
        return True

    async def fake_json(self: WledDisplay, path: str) -> dict:
        return ORANGE_STATE

    background = to_bytes(background_from_state(ORANGE_STATE, 10, 2.8)[0])
    with (
        patch.object(WledDisplay, "_setup", fake_setup),
        patch.object(WledDisplay, "_get_json", fake_json),
        patch.object(WledDisplay, "_send", lambda self, px: frames.append(to_bytes(px))),
        patch("custom_components.learned_eta.wled.FADE_OUT_S", 0.2),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        display = entry.runtime_data.display
        assert display is not None and display.host == "10.0.0.5"
        assert frames == []

        hass.states.async_set("sensor.kettle_status", "heating")
        await hass.async_block_till_done()
        await asyncio.sleep(0.2)
        assert frames and len(frames[-1]) == 30
        assert frames[0] == background  # starts from the strip's own light, no jump

        hass.states.async_set("sensor.kettle_status", "unavailable")
        hass.states.async_set("sensor.kettle_status", "idle")
        await hass.async_block_till_done()
        await asyncio.sleep(0.5)
        count = len(frames)
        assert frames[-1] == background  # faded back into the strip's own light
        await asyncio.sleep(0.2)
        assert len(frames) == count  # stopped sending, WLED falls back by itself
        await hass.config_entries.async_unload(entry.entry_id)
