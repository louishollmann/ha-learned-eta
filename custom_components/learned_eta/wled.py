"""Show progress as a bar on a WLED strip.

Uses WLED's realtime UDP protocol (DRGB): the strip shows our frames while
they keep coming and falls back to whatever it showed before about two
seconds after the last one. Nothing on the WLED itself is changed, so
nothing has to be put back afterwards.

The bar grows smoothly towards the estimated end: the LED at the front
fades in, and every few seconds a brighter pulse runs from the start to
the front of the bar and fades out there.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import math
import time

from aiohttp import ClientError, ClientTimeout

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    DOMAIN,
    PHASE_DONE,
    PHASE_FINISHING,
    PHASE_RUNNING,
    PHASE_UNREACHABLE,
    PHASE_WAITING,
)
from .engine.common import Estimate

_LOGGER = logging.getLogger(__name__)

DATA_DISPLAYS = f"{DOMAIN}_wled_displays"

DRGB = 2
FRAME_TIMEOUT_S = 2  # WLED goes back to its own state this long after the last frame
FRAME_INTERVAL_S = 0.05
DEFAULT_UDP_PORT = 21324

BAR_LEVEL = 0.65  # perceived brightness of the bar
PULSE_LEVEL = 0.88  # perceived brightness at the peak of the pulse
GAMMA = 2.2  # WLED does not gamma-correct realtime data by default
LED_FADE_S = 1.5  # a new LED at the front fades in this fast, then waits for the next
PULSE_EVERY_MIN_S = 7.0  # pulse interval: twice the time per LED, within these limits
PULSE_EVERY_MAX_S = 20.0
PULSE_SPEED = 15.0  # LEDs per second
PULSE_WIDTH = 1.6  # LEDs
PULSE_FADE_LEDS = 4.0  # the pulse fades out over this many LEDs before the front
MAX_LEAD = 3.0  # percent the bar may run ahead of the last estimate
CATCH_UP_PER_S = 4.0  # percent per second the bar glides after a jump in the estimate

COLOR_UNREACHABLE = (255, 110, 0)
COLOR_DONE = (0, 220, 60)
ACTIVE_PHASES = {PHASE_WAITING, PHASE_RUNNING, PHASE_FINISHING, PHASE_UNREACHABLE, PHASE_DONE}
PULSE_PHASES = {PHASE_WAITING, PHASE_RUNNING, PHASE_FINISHING}


@dataclass
class Source:
    """What one tracker wants to show."""

    color: tuple[int, int, int]
    brightness: float
    estimate: Estimate
    updated: float
    done_until: float | None = None


def target_percent(source: Source, now: float) -> float:
    """Progress expected right now: linear towards the estimated end."""
    est = source.estimate
    if est.phase == PHASE_DONE:
        return 100.0
    progress = est.progress
    if est.phase == PHASE_UNREACHABLE or not est.remaining or est.remaining <= 0:
        return progress
    elapsed = max(now - source.updated, 0.0)
    ahead = (100.0 - progress) * min(elapsed / est.remaining, 1.0)
    return min(progress + min(ahead, MAX_LEAD), 99.9)


def pulse_interval(estimate: Estimate, count: int) -> float:
    """Pulse more often when the bar moves fast, less often when it is slow."""
    left = (100.0 - estimate.progress) / 100.0 * count
    if not estimate.remaining or left <= 0:
        return PULSE_EVERY_MIN_S
    per_led = estimate.remaining / max(left, 0.5)
    return min(max(2.0 * per_led, PULSE_EVERY_MIN_S), PULSE_EVERY_MAX_S)


def render(
    count: int,
    percent: float,
    color: tuple[int, int, int],
    brightness: float,
    pulse_pos: float | None,
) -> bytes:
    """RGB bytes for one frame."""
    lit = max(min(percent, 100.0), 0.0) / 100.0 * count
    full = int(lit)
    frac = lit - full
    out = bytearray()
    for i in range(count):
        if i < full:
            level = BAR_LEVEL
        elif i == full:
            level = BAR_LEVEL * frac
        else:
            level = 0.0
        if pulse_pos is not None and level > 0:
            fade = min(max((lit - pulse_pos) / PULSE_FADE_LEDS, 0.0), 1.0)
            amp = math.exp(-(((i - pulse_pos) / PULSE_WIDTH) ** 2)) * fade
            level += (PULSE_LEVEL - BAR_LEVEL) * amp * min(level / BAR_LEVEL, 1.0)
        value = (level**GAMMA) * brightness
        out += bytes(min(round(c * value), 255) for c in color)
    return bytes(out)


class WledDisplay:
    """One WLED strip, shared by every entry that shows progress on it."""

    def __init__(self, hass: HomeAssistant, host: str) -> None:
        self.hass = hass
        self.host = host
        self.sources: dict[str, Source] = {}
        self._task: asyncio.Task | None = None
        self._transport: asyncio.DatagramTransport | None = None
        self._count: int | None = None
        self._port = DEFAULT_UDP_PORT
        self._shown = 0.0
        self._shown_at = 0.0
        self._pulse_start: float | None = None
        self._next_pulse = 0.0
        self._full = 0  # LEDs fully on
        self._fade_start: float | None = None  # the next LED is fading in since

    @callback
    def update(
        self,
        entry_id: str,
        estimate: Estimate,
        color: tuple[int, int, int] | list[int],
        brightness: float,
        done_hold: float,
    ) -> None:
        now = time.monotonic()
        if estimate.phase not in ACTIVE_PHASES:
            self.sources.pop(entry_id, None)
            return
        old = self.sources.get(entry_id)
        done_until = None
        if estimate.phase == PHASE_DONE:
            done_until = old.done_until if old and old.done_until else now + done_hold
        self.sources[entry_id] = Source(tuple(color), brightness, estimate, now, done_until)
        if self._task is None:
            self._task = self.hass.async_create_background_task(
                self._run(), f"{DOMAIN} wled {self.host}"
            )

    @callback
    def remove(self, entry_id: str) -> None:
        self.sources.pop(entry_id, None)

    def _visible(self, now: float) -> list[Source]:
        return [s for s in self.sources.values() if s.done_until is None or now < s.done_until]

    async def _setup(self) -> bool:
        if self._count is None:
            try:
                async with async_get_clientsession(self.hass).get(
                    f"http://{self.host}/json/info", timeout=ClientTimeout(total=5)
                ) as resp:
                    info = await resp.json()
                self._count = int(info["leds"]["count"])
                self._port = int(info.get("udpport") or DEFAULT_UDP_PORT)
            except (ClientError, TimeoutError, KeyError, ValueError, TypeError) as err:
                _LOGGER.warning("WLED %s did not answer (%s), no progress bar", self.host, err)
                return False
        if self._transport is None:
            try:
                self._transport, _ = await self.hass.loop.create_datagram_endpoint(
                    asyncio.DatagramProtocol, remote_addr=(self.host, self._port)
                )
            except OSError as err:
                _LOGGER.warning("WLED %s not reachable (%s), no progress bar", self.host, err)
                return False
        return True

    async def _run(self) -> None:
        try:
            if not await self._setup():
                return
            self._shown = 0.0
            self._shown_at = time.monotonic()
            self._full = 0
            self._fade_start = None
            self._next_pulse = self._shown_at + 2.0
            while True:
                now = time.monotonic()
                visible = self._visible(now)
                if not visible:
                    break
                self._send(self._frame(visible, now))
                await asyncio.sleep(FRAME_INTERVAL_S)
        finally:
            self._task = None

    def _frame(self, visible: list[Source], now: float) -> bytes:
        # the slowest room (or kettle) decides; any unreachable one turns it orange
        source = min(visible, key=lambda s: target_percent(s, now))
        phases = {s.estimate.phase for s in visible}
        target = target_percent(source, now)
        if PHASE_UNREACHABLE in phases:
            color = COLOR_UNREACHABLE
        elif phases == {PHASE_DONE}:
            color = COLOR_DONE
        else:
            color = source.color

        dt = now - self._shown_at
        self._shown_at = now
        if target < self._shown - 10:
            self._shown = target  # a new run, or another source took over
        elif target - self._shown > MAX_LEAD:
            self._shown += max(CATCH_UP_PER_S * dt, 0.0)  # glide after a jump
        elif target > self._shown:
            self._shown = target

        count = self._count or 0
        lit = self._front_led(count, now)
        pulse_pos = None
        if source.estimate.phase in PULSE_PHASES and lit >= 3:
            if self._pulse_start is None and now >= self._next_pulse:
                self._pulse_start = now
            if self._pulse_start is not None:
                pos = (now - self._pulse_start) * PULSE_SPEED - 2 * PULSE_WIDTH
                if pos > lit + PULSE_WIDTH:
                    self._pulse_start = None
                    self._next_pulse = now + pulse_interval(source.estimate, count)
                else:
                    pulse_pos = pos
        else:
            self._pulse_start = None
        return render(
            count, 100.0 * lit / count if count else 0.0, color, source.brightness, pulse_pos
        )

    def _front_led(self, count: int, now: float) -> float:
        """LEDs lit: whole LEDs plus the one fading in at the front.

        The bar does not creep: each new LED fades in within LED_FADE_S, then
        it waits until the estimate has reached the next one.
        """
        wanted = min(int(self._shown / 100.0 * count + 1e-6), count)
        if wanted < self._full - 1:
            self._full, self._fade_start = wanted, None  # a new run starts lower
        if self._full >= wanted or self._full >= count:
            self._fade_start = None
            return float(self._full)
        if self._fade_start is None:
            self._fade_start = now
        behind = wanted - self._full
        fade_s = LED_FADE_S if behind <= 1 else max(LED_FADE_S / behind, 0.2)
        step = (now - self._fade_start) / fade_s
        if step >= 1.0:
            self._full += 1
            self._fade_start = None
            return float(self._full)
        return self._full + step * step * (3 - 2 * step)  # smoothstep

    def _send(self, rgb: bytes) -> None:
        if self._transport is not None:
            self._transport.sendto(bytes([DRGB, FRAME_TIMEOUT_S]) + rgb)

    def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if self._transport is not None:
            self._transport.close()
            self._transport = None


@callback
def async_get_display(hass: HomeAssistant, light_entity_id: str) -> WledDisplay | None:
    """The shared display for a WLED light entity, or None if it is not WLED."""
    entry = er.async_get(hass).async_get(light_entity_id)
    if entry is None or entry.platform != "wled" or entry.config_entry_id is None:
        _LOGGER.warning("%s is not a WLED light, no progress bar", light_entity_id)
        return None
    config_entry = hass.config_entries.async_get_entry(entry.config_entry_id)
    host = config_entry.data.get("host") if config_entry else None
    if not host:
        return None
    displays: dict[str, WledDisplay] = hass.data.setdefault(DATA_DISPLAYS, {})
    if host not in displays:
        displays[host] = WledDisplay(hass, host)
    return displays[host]
