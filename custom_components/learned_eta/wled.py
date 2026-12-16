"""Show progress as bars on a WLED strip.

Uses WLED's realtime UDP protocol (DRGB): the strip shows our frames while
they keep coming and falls back to whatever it showed before about two
seconds after the last one. Nothing on the WLED itself is changed, so
nothing has to be put back afterwards.

Every entry gets its own bar, all starting at the first LED. The shorter
bar is drawn over the longer one, so two rooms airing at the same time can
overtake each other. A bar grows smoothly towards its estimated end: the
LED at the front fades in, and every few seconds a brighter pulse runs from
the start to the front of the longest bar and fades out there.

The integration reads the strip's own state every few seconds:

* If the strip is on, the bars are laid over its light (colour and
  brightness are drawn underneath, so the rest of the strip keeps glowing).
* A bar colour too close to that light, or to another bar, is swapped for a
  contrasting one.
* While the strip is off, nothing is shown (unless an entry asks for the bar
  regardless); turned on again, the bars fade in where the runs are now.

At the end the bars fade back into the strip's own light (or into darkness),
and when WLED takes over again nothing jumps.
"""

from __future__ import annotations

import asyncio
import colorsys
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
HIDDEN_INTERVAL_S = 0.5  # loop interval while nothing is shown (strip off)
DEFAULT_UDP_PORT = 21324
STATE_POLL_S = 3.0  # how often the strip's own state is read for the background
FADE_IN_S = 1.2  # the bars appear this fast (start, strip turned on, restart)
FADE_OUT_S = 2.5  # the bars fade back into the strip's own light this fast
BACKGROUND_TAU_S = 0.7  # changes of the strip's own light blend in this fast
COLOR_TAU_S = 0.7  # a bar changing colour blends this fast
OVERLAY_HIDE = 0.8  # share of the strip's own light a bar covers
REFERENCE_BRI = 180  # WLED brightness the bar levels were tuned at
DEFAULT_COLOR_GAMMA = 2.8  # WLED's default colour gamma

BAR_LEVEL = 0.65  # perceived brightness of a bar
PULSE_LEVEL = 0.88  # perceived brightness at the peak of the pulse
GAMMA = 2.2  # WLED does not gamma-correct realtime data by default
LED_FADE_S = 1.5  # a new LED at the front fades in this fast, then waits for the next
PULSE_EVERY_MIN_S = 7.0  # pulse interval: twice the time per LED, within these limits
PULSE_EVERY_MAX_S = 20.0
PULSE_SPEED = 15.0  # LEDs per second
PULSE_WIDTH = 1.6  # LEDs
PULSE_FADE_LEDS = 4.0  # the pulse fades out over this many LEDs before the front
MAX_LEAD = 3.0  # percent a bar may run ahead of the last estimate
CATCH_UP_PER_S = 4.0  # percent per second a bar glides after a jump in the estimate

COLOR_UNREACHABLE = (255, 110, 0)
COLOR_DONE = (0, 220, 60)
# used instead of a bar colour that would not stand out, in this order
FALLBACK_COLORS = [(170, 0, 255), (0, 70, 255), (0, 220, 170), (255, 0, 120), (255, 255, 255)]
MIN_HUE_DISTANCE = 45.0  # degrees between two colours to tell them apart
MIN_SATURATION = 0.35  # less saturated light counts as white (any colour stands out)
MIN_LIGHT = 3.0  # realtime units; darker light does not hide anything

ACTIVE_PHASES = {PHASE_WAITING, PHASE_RUNNING, PHASE_FINISHING, PHASE_UNREACHABLE, PHASE_DONE}
PULSE_PHASES = {PHASE_WAITING, PHASE_RUNNING, PHASE_FINISHING}

Color = tuple[float, float, float]
Pixels = list[Color]


@dataclass
class Source:
    """What one tracker wants to show."""

    color: tuple[int, int, int]
    brightness: float
    estimate: Estimate
    updated: float
    done_until: float | None = None
    only_when_on: bool = True
    first_seen: float = 0.0


@dataclass
class Bar:
    """How one source's bar is drawn right now."""

    shown: float  # percent
    shown_at: float
    full: int  # LEDs fully on
    fade_start: float | None = None  # the next LED is fading in since
    color: Color | None = None  # as drawn, blending into a new colour
    lit: float = 0.0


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


def hue(color: Color) -> float | None:
    """Hue in degrees of a colour as the LEDs emit it, None for white or dark."""
    top = max(color)
    if top < MIN_LIGHT:
        return None
    h, s, _ = colorsys.rgb_to_hsv(*(c / top for c in color))
    return None if s < MIN_SATURATION else h * 360.0


def hue_distance(a: float, b: float) -> float:
    d = abs(a - b) % 360.0
    return min(d, 360.0 - d)


def light_color(pixels: Pixels) -> Color:
    """Average colour of the strip's own light (realtime units)."""
    if not pixels:
        return (0.0, 0.0, 0.0)
    n = len(pixels)
    r = sum(p[0] for p in pixels) / n
    g = sum(p[1] for p in pixels) / n
    b = sum(p[2] for p in pixels) / n
    return (r, g, b)


def pick_colors(wanted: list[Color], light: Color, keep_apart: list[bool]) -> list[Color]:
    """Swap colours that would not stand out from the light or from each other.

    Colours are compared as the LEDs emit them. `keep_apart[i]` False: the
    bar may share its colour with other bars (all green when done), it only
    has to stand out from the strip's own light.
    """
    taken: list[float] = []
    out: list[Color] = []
    light_hue = hue(light)
    for color, apart in zip(wanted, keep_apart, strict=True):
        choice = color
        for candidate in [color, *FALLBACK_COLORS]:
            h = hue(candidate)
            if h is None:
                choice = candidate  # white stands out from coloured light
                break
            if light_hue is not None and hue_distance(h, light_hue) < MIN_HUE_DISTANCE:
                continue
            if apart and any(hue_distance(h, t) < MIN_HUE_DISTANCE for t in taken):
                continue
            choice = candidate
            break
        if apart and (h := hue(choice)) is not None:
            taken.append(h)
        out.append(choice)
    return out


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

        def lin(c: float, white: float = white, opacity: float = opacity) -> float:
            return 255.0 * (min(c + white, 255.0) * opacity / 255.0) ** gamma

        pixel = (lin(r), lin(g), lin(b))
        start = max(int(seg.get("start", 0)), 0)
        stop = min(int(seg.get("stop", count)), count)
        for i in range(start, stop):
            pixels[i] = pixel
    return pixels, bri


def _mix(a: Color, b: Color, share: float) -> Color:
    return (
        a[0] + (b[0] - a[0]) * share,
        a[1] + (b[1] - a[1]) * share,
        a[2] + (b[2] - a[2]) * share,
    )


def render_bars(
    count: int,
    bars: list[tuple[float, Color]],
    pulse_pos: float | None = None,
    pulse_front: float = 0.0,
    background: Pixels | None = None,
    gain: float = 1.0,
) -> Pixels:
    """One frame in realtime units (0..255 per channel, not yet clipped).

    `bars` are (LEDs lit, colour times brightness); the shorter bar is drawn
    over the longer one. `gain` makes up for the strip's master brightness,
    which WLED applies to realtime data too; `background` is the strip's own
    light under the bars.
    """
    ordered = sorted(bars, key=lambda b: -b[0])
    black: Color = (0.0, 0.0, 0.0)
    out: Pixels = []
    for i in range(count):
        color = black
        cover = 0.0
        for lit, bar_color in ordered:
            cov = min(max(lit - i, 0.0), 1.0)
            if cov <= 0:
                continue
            if cover == 0.0:
                color, cover = bar_color, cov
            else:
                color = _mix(color, bar_color, cov)
        level = BAR_LEVEL * cover
        if pulse_pos is not None and level > 0:
            fade = min(max((pulse_front - pulse_pos) / PULSE_FADE_LEDS, 0.0), 1.0)
            amp = math.exp(-(((i - pulse_pos) / PULSE_WIDTH) ** 2)) * fade
            level += (PULSE_LEVEL - BAR_LEVEL) * amp * cover
        value = (level**GAMMA) * gain
        under = background[i] if background else black
        hide = 1.0 - OVERLAY_HIDE * cover
        out.append(
            (
                under[0] * hide + color[0] * value,
                under[1] * hide + color[1] * value,
                under[2] * hide + color[2] * value,
            )
        )
    return out


def render(
    count: int,
    percent: float,
    color: tuple[int, int, int],
    brightness: float,
    pulse_pos: float | None,
    background: Pixels | None = None,
    gain: float = 1.0,
) -> Pixels:
    """One bar (see render_bars)."""
    lit = max(min(percent, 100.0), 0.0) / 100.0 * count
    scaled = (color[0] * brightness, color[1] * brightness, color[2] * brightness)
    return render_bars(count, [(lit, scaled)], pulse_pos, lit, background, gain)


def blend(a: Pixels, b: Pixels, share: float) -> Pixels:
    """`share` of b over a."""
    return [_mix(p, q, share) for p, q in zip(a, b)]


def smooth(x: float) -> float:
    x = min(max(x, 0.0), 1.0)
    return x * x * (3 - 2 * x)


def to_bytes(pixels: Pixels) -> bytes:
    return bytes(min(max(round(c), 0), 255) for p in pixels for c in p)


def front_led(bar: Bar, count: int, now: float) -> float:
    """LEDs lit: whole LEDs plus the one fading in at the front.

    The bar does not creep: each new LED fades in within LED_FADE_S, then it
    waits until the estimate has reached the next one.
    """
    wanted = min(int(bar.shown / 100.0 * count + 1e-6), count)
    if wanted < bar.full - 1:
        bar.full, bar.fade_start = wanted, None  # a new run starts lower
    if bar.full >= wanted or bar.full >= count:
        bar.fade_start = None
        return float(bar.full)
    if bar.fade_start is None:
        bar.fade_start = now
    behind = wanted - bar.full
    fade_s = LED_FADE_S if behind <= 1 else max(LED_FADE_S / behind, 0.2)
    step = (now - bar.fade_start) / fade_s
    if step >= 1.0:
        bar.full += 1
        bar.fade_start = None
        return float(bar.full)
    return bar.full + smooth(step)


class WledDisplay:
    """One WLED strip, shared by every entry that shows progress on it."""

    def __init__(self, hass: HomeAssistant, host: str) -> None:
        self.hass = hass
        self.host = host
        self.sources: dict[str, Source] = {}
        self.bars: dict[str, Bar] = {}
        self._task: asyncio.Task | None = None
        self._transport: asyncio.DatagramTransport | None = None
        self._count: int | None = None
        self._port = DEFAULT_UDP_PORT
        self._pulse_start: float | None = None
        self._next_pulse = 0.0
        self._gamma = DEFAULT_COLOR_GAMMA
        self._bri: int | None = None  # the strip's master brightness
        self._strip_on: bool | None = None  # None = not known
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
        only_when_on: bool = True,
    ) -> None:
        now = time.monotonic()
        if estimate.phase not in ACTIVE_PHASES:
            self.sources.pop(entry_id, None)
            return
        old = self.sources.get(entry_id)
        done_until = None
        if estimate.phase == PHASE_DONE:
            done_until = old.done_until if old and old.done_until else now + done_hold
        first_seen = old.first_seen if old else now
        rgb = (int(color[0]), int(color[1]), int(color[2]))
        self.sources[entry_id] = Source(
            rgb, brightness, estimate, now, done_until, only_when_on, first_seen
        )
        if self._task is None:
            self._task = self.hass.async_create_background_task(
                self._run(), f"{DOMAIN} wled {self.host}"
            )

    @callback
    def remove(self, entry_id: str) -> None:
        self.sources.pop(entry_id, None)

    def _visible(self, now: float) -> dict[str, Source]:
        return {k: s for k, s in self.sources.items() if s.done_until is None or now < s.done_until}

    def _allowed(self, visible: dict[str, Source]) -> bool:
        """Show the bars? Not while the strip is off, unless an entry wants them anyway."""
        if self._strip_on is not False:
            return True
        return any(not s.only_when_on for s in visible.values())

    async def _setup(self) -> bool:
        if self._count is None:
            info = await self._get_json("info")
            try:
                assert info is not None
                self._count = int(info["leds"]["count"])
                self._port = int(info.get("udpport") or DEFAULT_UDP_PORT)
            except (AssertionError, KeyError, ValueError, TypeError) as err:
                _LOGGER.warning("WLED %s did not answer (%s), no progress bar", self.host, err)
                self._count = None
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
        state = await self._get_json("state")
        if state is not None and self._count:
            self._bg_target, self._bri = background_from_state(state, self._count, self._gamma)
            self._strip_on = bool(state.get("on"))

    def _background(self, now: float, dt: float) -> Pixels:
        polling = self._poll_task is not None and not self._poll_task.done()
        if now - self._polled_at >= STATE_POLL_S and not polling:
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
            self._next_pulse = start + 2.0
            self._pulse_start = None
            self.bars.clear()
            # know the strip's own light (and whether it is on) before the first frame
            self._polled_at = start
            await self._poll()
            self._bg = None
            last_at = time.monotonic()
            alpha = 0.0  # how much of the bars is shown, 0 = only the strip's own light
            frame: Pixels | None = None
            while True:
                now = time.monotonic()
                dt = now - last_at
                last_at = now
                background = self._background(now, dt)
                visible = self._visible(now)
                show = bool(visible) and self._allowed(visible)
                if show:
                    alpha = min(alpha + dt / FADE_IN_S, 1.0)
                    frame = self._frame(visible, now, dt, background)
                else:
                    alpha = max(alpha - dt / FADE_OUT_S, 0.0)
                    if visible and frame is not None:
                        # strip turned off: fade out the bars as they are now
                        frame = self._frame(visible, now, dt, background)
                if alpha > 0 and frame is not None:
                    self._send(blend(background, frame, smooth(alpha)))
                elif not show:
                    # nothing shown: WLED shows its own state; the bars come
                    # back where the runs are then once they may be shown again
                    frame = None
                    self.bars.clear()
                    if not visible:
                        break
                    await asyncio.sleep(HIDDEN_INTERVAL_S)
                    continue
                await asyncio.sleep(FRAME_INTERVAL_S)
        finally:
            self._task = None

    def _frame(
        self, visible: dict[str, Source], now: float, dt: float, background: Pixels
    ) -> Pixels:
        count = self._count or 0
        for key in [k for k in self.bars if k not in visible]:
            del self.bars[key]
        ordered = sorted(visible.items(), key=lambda kv: kv[1].first_seen)
        wanted: list[Color] = []
        apart: list[bool] = []
        for key, source in ordered:
            phase = source.estimate.phase
            if phase == PHASE_UNREACHABLE:
                c = COLOR_UNREACHABLE
            elif phase == PHASE_DONE:
                c = COLOR_DONE
            else:
                c = source.color
            wanted.append((float(c[0]), float(c[1]), float(c[2])))
            apart.append(phase != PHASE_DONE)
            target = target_percent(source, now)
            bar = self.bars.get(key)
            if bar is None:
                # new bar: appears where the run is now (new run, strip turned
                # on again, restart)
                full = min(int(target / 100.0 * count + 1e-6), count)
                bar = self.bars[key] = Bar(shown=target, shown_at=now, full=full)
            step = now - bar.shown_at
            bar.shown_at = now
            if target < bar.shown - 10:
                bar.shown = target  # a new run of this entry
            elif target - bar.shown > MAX_LEAD:
                bar.shown += max(CATCH_UP_PER_S * step, 0.0)  # glide after a jump
            elif target > bar.shown:
                bar.shown = target
            bar.lit = front_led(bar, count, now)
        light = light_color(self._bg_target if self._bg_target is not None else background)
        colors = pick_colors(wanted, light, apart)
        layers: list[tuple[float, Color]] = []
        for (key, source), color in zip(ordered, colors, strict=True):
            bar = self.bars[key]
            bar.color = (
                color if bar.color is None else _mix(bar.color, color, min(dt / COLOR_TAU_S, 1.0))
            )
            b = source.brightness
            layers.append((bar.lit, (bar.color[0] * b, bar.color[1] * b, bar.color[2] * b)))

        # one pulse along the longest running bar
        pulsing = [(self.bars[k].lit, s) for k, s in ordered if s.estimate.phase in PULSE_PHASES]
        pulse_pos = None
        front = max((lit for lit, _ in pulsing), default=0.0)
        if pulsing and front >= 3:
            if self._pulse_start is None and now >= self._next_pulse:
                self._pulse_start = now
            if self._pulse_start is not None:
                pos = (now - self._pulse_start) * PULSE_SPEED - 2 * PULSE_WIDTH
                if pos > front + PULSE_WIDTH:
                    self._pulse_start = None
                    self._next_pulse = now + min(
                        pulse_interval(s.estimate, count) for _, s in pulsing
                    )
                else:
                    pulse_pos = pos
        else:
            self._pulse_start = None
        gain = REFERENCE_BRI / self._bri if self._bri else 1.0
        return render_bars(count, layers, pulse_pos, front, background, gain)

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
