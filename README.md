# Learned ETA

A Home Assistant integration that shows **how far along** something is and **how long it will still take**, and gets better with every run.

It ships with two kinds of trackers:

| Tracker | Follows | Shows | Learns |
|---|---|---|---|
| **Kettle** | status + water temperature sensor | smooth, time-based progress (0–100 %) and remaining seconds | warm-up time, heating rate, how long it boils on |
| **Room airing** | CO2 sensor + window contacts | progress and remaining time until the CO2 level is close to fresh air | the sensor's outdoor baseline, how fast the room airs out depending on wind and indoor/outdoor temperature difference |

The new sensors appear **on the existing device** (the kettle, the air quality monitor), so no helper entities pile up in your rooms.

## Why time-based?

A progress bar that follows the temperature sits at 0 % while the heating element warms up and then races. Learned ETA estimates the *time* each phase takes (including warm-up and boil-on), so the bar moves at an even pace from the first second. When a new measurement changes the estimate, the bar only speeds up or slows down; it never jumps or runs backwards.

## How the estimates work

**Kettle.** A run has a warm-up (temperature does not move yet), an almost linear rise, and, when boiling, a short boil-on until the kettle switches off. Until the first degree of rise it uses learned values (assuming a somewhat slower rate, so a full kettle does not overshoot); afterwards it fits a line through the degree steps of the last 25 seconds. Kettles report whole degrees at irregular moments, so the shown remaining time is smoothed as well and counts down steadily instead of jumping. After each complete run the learned values move 30 % towards what was measured.

**Room airing.** With the window open the CO2 level falls exponentially towards an equilibrium: `C(t) = E + A·e^(−λt)`. Before the level starts to fall, λ is estimated from wind speed and the indoor/outdoor temperature difference (`λ = k·√(ΔT + c·v²)`); `k` and `c` are fitted from your past airings. Once the level falls, λ and E are fitted to the measurements. With a wide open window E is the outdoor baseline; with a tilted window or people in the room it can stay above the target, then the state becomes **Target not reachable** instead of showing a made-up time. A presence sensor helps to tell this earlier. Once not reachable, the state stays so for at least 5 minutes and only goes back to running when the (averaged) level clearly falls again, so a level wobbling just above the target does not flip it back and forth.

**Door to the next room (optional).** With a door contact (and, if you like, the neighbour's window contacts and CO2 sensor) the engine knows how the room is coupled to the one next door:

| Coupling (`coupling` attribute) | Situation | Effect |
|---|---|---|
| `separate` | door closed (or no door configured) | as before |
| `door_open` | door open, neighbour's window closed | the air of both rooms mixes: slower |
| `door_slows` | like `door_open`, this window is open and the neighbour's CO2 is above the target | the neighbour's air keeps pulling the level up |
| `through_draft` | door open, windows open in both rooms | draught: much faster |
| `aired_via_door` | this window is closed, the door is open and a window next door is open | the room is aired indirectly (no run of its own, attribute only) |

A change of the coupling during an airing (door opened, neighbour closed its window …) starts a new segment of the run, just like moving the window, and the rate measured so far is carried over, scaled to the new situation. A door that swings back within 10 seconds is ignored. The air change rate is learned **per coupling**: the closed-door model (wind, temperature difference) is only fed by runs with the door closed; runs with the door open or a draught move a factor per coupling (`regime_factor` in the learned values, defaults 0.7 and 1.8). The last run and `learned_eta_target_reached` carry the coupling, so a notification can say "door closed would be faster".

**Learning from curves.** During every airing the indoor and outdoor temperature and the wind speed are logged whenever one of them changes (the last run shows the series as `inputs`, plus `wind_mean`, `wind_max`, `outdoor_mean`, `indoor_mean`). The exponential part of each finished airing is kept as a *curve*: the CO2 samples together with the inputs that went with them (the latest 30 per coupling, `curves` in the learned values and in the export). Once there are five curves with the door closed, `k` and `c` are no longer computed from one wind value per run: the model is simulated along the recorded inputs, so a wind that picks up or drops during the airing counts as it happened, and `k`, `c` and the factors per coupling are chosen so that the simulated CO2 follows the measured curve best. Until then the earlier per-run estimate is used. More curves make the fit more specific, in particular whether the wind matters at all. Wind comes from the weather entity or a wind sensor; a sensor at the window would be more exact than the weather service.

Closing and reopening a window within 10 seconds (for example turning it from open to tilted) counts as a changed window position, not as the end of the airing.

If a source sensor is unavailable, the trackers pause (entities become unavailable) instead of guessing.

An airing survives a restart of Home Assistant (or a reload of the entry): the run is saved while it goes on and continues after the restart if a window is still open and Home Assistant was down for less than an hour. Sensors that come back late are waited for. A kettle run is too short for that and starts fresh.

## Entities

Per tracker:

- **Progress** (`%`)
- **Remaining time** (seconds; unknown while the target is not reachable)
- **State**: idle, starting, running, finishing, target not reachable, done. Attributes show what was learned and the last run.
- **Forget learned values** (button, disabled by default)

## Events

- `learned_eta_finished`: a run ended (`reason`, duration, what was learned …)
- `learned_eta_target_reached`: airing reached its target, e.g. to send a "close the window" notification

## Progress bar on a WLED strip

Every entry can show its progress on a WLED strip (option "WLED strip for a progress bar").
The integration sends the frames itself over WLED's realtime protocol (UDP, "Receive UDP
realtime" must be on in WLED's sync settings, which is the default). Nothing on the WLED
is changed: about two seconds after the last frame the strip shows again whatever it
showed before, so no scene or snapshot is needed.

- The bar grows evenly towards the estimated end: each new LED fades in within 1.5 seconds,
  then the bar waits until the estimate reaches the next one.
- A brighter pulse runs from the start to the front of the bar and fades out there. It comes
  every 7 seconds when the bar moves fast and up to every 20 seconds when it moves slowly.
- Colours: your colour while running, orange when the target is not reachable, green when done
  (green stays for up to 1 minute for a kettle and 10 minutes for a room).
- Several entries on the same strip: each has its own bar, all starting at the first LED. The
  shorter bar is drawn over the longer one, so two rooms airing at the same time can overtake
  each other. The pulse runs to the front of the longest bar.
- A bar colour that would not stand out from the strip's own light (or from another bar) is
  swapped for a contrasting one (violet, blue, turquoise, pink, white, in this order). White or
  dark light does not count.
- The bar is shown on a switched-off strip as well (a strip that is simply not on yet). For a
  strip that is off on purpose (curtains closed, nobody home …) name an entity under "Hide the
  bar while this entity is on", e.g. a template binary sensor. While it is on, the run goes on
  without a bar; when it turns off, the bar fades in where the run is now.
- If the strip is on, the bar is laid over its light: the integration reads the strip's
  colour and brightness every few seconds and draws it underneath, so the rest of the strip
  keeps glowing and only a little of it shines through the bar. The bar is brightened to make
  up for a dimmed strip. Effects are drawn as their primary colour.
- At the end the bar fades back into the strip's own light (or into darkness, if the strip is
  off) within 2.5 seconds, so nothing jumps when WLED takes over again.

## Back up and copy learned values

What a tracker has learned is stored per entry and is part of every Home Assistant backup. To keep it separately or copy it to another entry of the same kind, use two actions:

- `learned_eta.export_learned` (`config_entry_id`) returns the learned values and the run history as a response. In *Developer tools → Actions* you can copy it from there.
- `learned_eta.import_learned` (`config_entry_id`, `data`, optional `include_runs`) replaces what the entry has learned with exported data. Paste the exported response as `data` (object or JSON text). Unknown keys and invalid numbers are ignored. Not possible while a run is going on.

Removing an entry deletes what it learned, so export first if you want to keep it.

## Installation (HACS)

1. HACS → ⋮ → *Custom repositories* → add `https://github.com/louishollmann/ha-learned-eta` as *Integration*.
2. Install **Learned ETA**, restart Home Assistant.
3. *Settings → Devices & services → Add integration → Learned ETA*, then choose *Kettle* or *Room airing*.

### Kettle settings

- **Status values**: which states of the status sensor mean *boiling*, *heating to a set temperature*, and *done*. Starts coming from a keep-warm state are ignored.
- **Set temperature template** (optional): for kettles that can heat to a preset, a template that returns the target, e.g. `{{ states('number.my_kettle_preset_' ~ states('select.my_kettle_active_preset') ~ '_temperature') }}`.

Tested with a Xiaomi Mi Smart Kettle Pro (`yunmi.kettle.v12`) via the `mi_kettle_pro` integration.

### Room airing settings

- CO2 sensor and one or more window contacts (`on` = open)
- optional: indoor temperature, weather entity (or separate outdoor temperature / wind sensors), presence sensor
- target: baseline + 50 ppm by default; the baseline starts at 420 ppm and is learned per room

Tested with IKEA ALPSTUGA (Matter) air quality monitors.

## Development

```bash
pip install -r requirements_test.txt
pytest
```

The tests replay recorded kettle runs and airings second by second (`tests/fixtures`, relative times only).

## License

MIT
