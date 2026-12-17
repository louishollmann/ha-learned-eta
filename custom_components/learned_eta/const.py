"""Constants for Learned ETA."""

from __future__ import annotations

DOMAIN = "learned_eta"

CONF_KIND = "kind"
KIND_KETTLE = "kettle"
KIND_VENTILATION = "ventilation"

# Kettle options
CONF_TEMPERATURE_ENTITY = "temperature_entity"
CONF_STATUS_ENTITY = "status_entity"
CONF_BOIL_STATES = "boil_states"
CONF_WARM_STATES = "warm_states"
CONF_DONE_STATES = "done_states"
CONF_IGNORE_FROM_STATES = "ignore_from_states"
CONF_BOIL_TARGET = "boil_target"
CONF_WARM_TARGET_TEMPLATE = "warm_target_template"

DEFAULT_BOIL_STATES = ["heating"]
DEFAULT_WARM_STATES = ["boiling"]
DEFAULT_DONE_STATES = ["cooling_down", "keeping_warm"]
DEFAULT_IGNORE_FROM_STATES = ["keeping_warm"]
DEFAULT_BOIL_TARGET = 100.0

# Ventilation options
CONF_CO2_ENTITY = "co2_entity"
CONF_WINDOW_ENTITIES = "window_entities"
CONF_INDOOR_TEMPERATURE_ENTITY = "indoor_temperature_entity"
CONF_WEATHER_ENTITY = "weather_entity"
CONF_OUTDOOR_TEMPERATURE_ENTITY = "outdoor_temperature_entity"
CONF_WIND_SPEED_ENTITY = "wind_speed_entity"
CONF_PRESENCE_ENTITY = "presence_entity"
CONF_DOOR_ENTITIES = "door_entities"
CONF_NEIGHBOUR_WINDOW_ENTITIES = "neighbour_window_entities"
CONF_NEIGHBOUR_CO2_ENTITY = "neighbour_co2_entity"
CONF_TARGET_OFFSET = "target_offset"
CONF_INITIAL_BASELINE = "initial_baseline"

DEFAULT_TARGET_OFFSET = 50.0
DEFAULT_INITIAL_BASELINE = 420.0

# Progress bar on a WLED strip (both kinds)
CONF_WLED_ENTITY = "wled_entity"
CONF_WLED_COLOR = "wled_color"
CONF_WLED_BRIGHTNESS = "wled_brightness"
CONF_WLED_HIDE_ENTITY = "wled_hide_entity"
DEFAULT_WLED_COLOR = {"kettle": [255, 30, 0], "ventilation": [0, 190, 255]}
DEFAULT_WLED_BRIGHTNESS = 100
WLED_DONE_SECONDS = {"kettle": 60.0, "ventilation": 600.0}
# a running airing survives a restart if HA was down no longer than this
RESUME_MAX_DOWNTIME_SECONDS = 3600.0

# Runtime
TICK_SECONDS = 1.0
UNAVAILABLE_GRACE_SECONDS = 15.0
VENTILATION_TICK_SECONDS = 5.0
WINDOW_CLOSE_DEBOUNCE_SECONDS = 10.0
STORAGE_VERSION = 1
MAX_STORED_RUNS = 30
EXPORT_FORMAT = 1

SERVICE_EXPORT = "export_learned"
SERVICE_IMPORT = "import_learned"
ATTR_CONFIG_ENTRY_ID = "config_entry_id"
ATTR_DATA = "data"
ATTR_INCLUDE_RUNS = "include_runs"

EVENT_FINISHED = f"{DOMAIN}_finished"
SIGNAL_UPDATE = f"{DOMAIN}_update_{{}}"

PHASE_IDLE = "idle"
PHASE_WAITING = "waiting"
PHASE_RUNNING = "running"
PHASE_FINISHING = "finishing"
PHASE_UNREACHABLE = "unreachable"
PHASE_DONE = "done"
PHASES = [
    PHASE_IDLE,
    PHASE_WAITING,
    PHASE_RUNNING,
    PHASE_FINISHING,
    PHASE_UNREACHABLE,
    PHASE_DONE,
]
