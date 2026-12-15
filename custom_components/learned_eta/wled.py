"""Show progress as a bar on a WLED strip.

Uses WLED's realtime UDP protocol (DRGB): the strip shows our frames while
they keep coming and falls back to whatever it showed before about two
seconds after the last one. Nothing on the WLED itself is changed, so
nothing has to be put back afterwards.

The bar grows smoothly towards the estimated end: the LED at the front
fades in, and every few seconds a brighter pulse runs from the start to
the front of the bar and fades out there.

If the strip is on, the bar is laid over its light: the integration reads
the strip's state (colour, brightness) and draws it underneath, so the rest
of the strip keeps glowing. At the end the bar fades back into that light
(or into darkness), and when WLED takes over again nothing jumps.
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
STATE_POLL_S = 3.0  # how often the strip's own state is read for the background
FADE_OUT_S = 2.5  # the bar fades back into the strip's own light this fast
BACKGROUND_TAU_S = 0.7  # changes of the strip's own light blend in this fast
OVERLAY_HIDE = 0.8  # share of the strip's own light the bar covers
REFERENCE_BRI = 180  # WLED brightness the bar levels were tuned at
DEFAULT_COLOR_GAMMA = 2.8  # WLED's default colour gamma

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


Pixels = list[tuple[float, float, float]]


def background_from_state(state: dict, count: int, gamma: float) -> tuple[Pixels, int]:
    """What the strip shows by itself, in realtime units, and its brightness.

    Realtime data skips WLED's colour gamma but is scaled by the master
    brightness (the last one, if the strip is off), so a segment colour c
    looks the same as realtime value 255 * (c / 255) ** gamma.
    Effects are drawn as their primary colour.
    """
    bri = max(int(state.get("bri") or 255), 1)
    pixels: Pixels = [(0.0, 0.0, 0.0)] * count
    if not state.get("on"):
        return pixels, bri
    for seg in state.get("seg") or []:
        if not isinstance(seg, dict) or seg.get("on") is False:
            continue
        cols = seg.get("col") or []
        if not cols or not isinstance(cols[0], list) or len(cols[0]) < 3:
            continue
        r, g, b = (float(v) for v in cols[0][:3])
        white = float(cols[0][3]) if len(cols[0]) > 3 else 0.0
        opacity = float(seg.get("bri", 255)) / 255.0
        pixel = tuple(255.0 * (min(c + white, 255.0) * opacity / 255.0) ** gamma for c in (r, g, b))
        start = max(int(seg.get("start", 0)), 0)
        stop = min(int(seg.get("stop", count)), count)
        for i in range(start, stop):
            pixels[i] = pixel
    return pixels, bri


def render(
    count: int,
    percent: float,
    color: tuple[int, int, int],
    brightness: float,
    pulse_pos: float | None,
    background: Pixels | None = None,
    gain: float = 1.0,
) -> Pixels:
    """One frame in realtime units (0..255 per channel, not yet clipped).

    `gain` makes up for the strip's master brightness, which WLED applies to
    realtime data too; `background` is the strip's own light under the bar.
    """
    lit = max(min(percent, 100.0), 0.0) / 100.0 * count
    full = int(lit)
    frac = lit - full
    out: Pixels = []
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
        value = (level**GAMMA) * brightness * gain
        cover = 1.0 - OVERLAY_HIDE * min(level / BAR_LEVEL, 1.0)
        under = background[i] if background else (0.0, 0.0, 0.0)
        out.append(tuple(u * cover + c * value for u, c in zip(under, color)))
    return out


def blend(a: Pixels, b: Pixels, share: float) -> Pixels:
    """`share` of b over a."""
    return [tuple(x + (y - x) * share for x, y in zip(p, q)) for p, q in zip(a, b)]


def to_bytes(pixels: Pixels) -> bytes:
    return bytes(min(max(round(c), 0), 255) for p in pixels for c in p)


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
        self._gamma = DEFAULT_COLOR_GAMMA
        self._bri: int | None = None  # the strip's master brightness
        self._bg_target: Pixels | None = None  # the strip's own light
        self._bg: Pixels | None = None  # ... as drawn, blending into changes
        self._poll_task: asyncio.Task | None = None
        self._polled_at = 0.0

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
            cfg = await self._get_json("cfg")
            try:
                gc = cfg["light"]["gc"] if cfg else {}
                self._gamma = float(gc["val"]) if float(gc["col"]) > 1.0 else 1.0
            except (KeyError, ValueError, TypeError):
                self._gamma = DEFAULT_COLOR_GAMMA
        if self._transport is None:
            try:
                self._transport, _ = await self.hass.loop.create_datagram_endpoint(
                    asyncio.DatagramProtocol, remote_addr=(self.host, self._port)
                )
            except OSError as err:
                _LOGGER.warning("WLED %s not reachable (%s), no progress bar", self.host, err)
                return False
        return True

    async def _get_json(self, path: str) -> dict | None:
        try:
            async with async_get_clientsession(self.hass).get(
                f"http://{self.host}/json/{path}", timeout=ClientTimeout(total=3)
            ) as resp:
                data = await resp.json()
        except (ClientError, TimeoutError, ValueError) as err:
            _LOGGER.debug("WLED %s: reading %s failed (%s)", self.host, path, err)
            return None
        return data if isinstance(data, dict) else None

    async def _poll(self) -> None:
        """Read what the strip shows by itself (it may change during a run)."""
        try:
            state = await self._get_json("state")
            if state is not None and self._count:
                self._bg_target, self._bri = background_from_state(state, self._count, self._gamma)
        finally:
            self._poll_task = None

    def _background(self, now: float, dt: float) -> Pixels:
        if now - self._polled_at >= STATE_POLL_S and self._poll_task is None:
            self._polled_at = now
            self._poll_task = self.hass.async_create_background_task(
                self._poll(), f"{DOMAIN} wled state {self.host}"
            )
        count = self._count or 0
        target = self._bg_target or [(0.0, 0.0, 0.0)] * count
        if self._bg is None or len(self._bg) != count:
            self._bg = target
        else:
            self._bg = blend(self._bg, target, min(dt / BACKGROUND_TAU_S, 1.0))
        return self._bg

    async def _run(self) -> None:
        try:
            if not await self._setup():
                return
            start = time.monotonic()
            self._shown = 0.0
            self._shown_at = start
            self._full = 0
            self._fade_start = None
            self._next_pulse = start + 2.0
            # draw the strip's own light from the first frame on
            self._polled_at = start
            await self._poll()
            self._bg = None
            last_at = time.monotonic()
            bar: Pixels | None = None
            fading_since: float | None = None
            while True:
                now = time.monotonic()
                background = self._background(now, now - last_at)
                last_at = now
                visible = self._visible(now)
                if visible:
                    fading_since = None
                    bar = self._frame(visible, now, background)
                    self._send(bar)
                elif bar is None:
                    break
                else:
                    # fade back into the strip's own light, then let WLED take over
                    fading_since = fading_since or now
                    share = min((now - fading_since) / FADE_OUT_S, 1.0)
                    self._send(blend(bar, background, share * share * (3 - 2 * share)))
                    if share >= 1.0:
                        break
                await asyncio.sleep(FRAME_INTERVAL_S)
        finally:
            self._task = None

    def _frame(self, visible: list[Source], now: float, background: Pixels) -> Pixels:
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
        gain = REFERENCE_BRI / self._bri if self._bri else 1.0
        return render(
            count,
            100.0 * lit / count if count else 0.0,
            color,
            source.brightness,
            pulse_pos,
            background,
            gain,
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

    def _send(self, pixels: Pixels) -> None:
        if self._transport is not None:
            self._transport.sendto(bytes([DRGB, FRAME_TIMEOUT_S]) + to_bytes(pixels))

    def close(self) -> None:
        if self._poll_task is not None:
            self._poll_task.cancel()
            self._poll_task = None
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
