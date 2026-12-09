"""Constants: the house's entity ids, as used by the pyscript version (ha/pyscript)."""

from __future__ import annotations

DOMAIN = "house_energy"
SIGNAL_UPDATE = f"{DOMAIN}_update"
SIGNAL_SETTINGS = f"{DOMAIN}_settings"
SIGNAL_DEVICES = f"{DOMAIN}_devices"


def device_info(entry_id: str):  # noqa: ANN201 - DeviceInfo, imported lazily to keep this module light
    from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo

    return DeviceInfo(identifiers={(DOMAIN, entry_id)}, name="House energy", manufacturer="ha-house-energy",
                      model="Allocator (shadow)", entry_type=DeviceEntryType.SERVICE)

# energy balance sources (logic.balance KEYS)
BALANCE_SOURCES = {
    "grid": "sensor.grid_shelly_energy_meter_power",
    "inv_ac": "sensor.inverters_active_power",
    "pv": "sensor.inverters_input_power",
    "bat": "sensor.batteries_charge_discharge_power",
}
GRID_LAST_NET = "sensor.grid_interval_last_net_wh"  # the meter's own net per quarter-hour (comparison only)

# supply stack inputs
PV_NEXT_INTERVAL = "sensor.pv_expected_next_interval_wh"  # still published by pyscript (apps/pv_nowcast.py)
TOU_PERIODS = "sensor.batteries_tou_charging_and_discharging_periods"
SOC = "sensor.batteries_state_of_capacity"
EOD_SOC = "number.batteries_end_of_discharge_soc"
CAPACITY = "sensor.batteries_rated_capacity"
MAX_DISCHARGE = "number.batteries_maximum_discharging_power"
ROUND_TRIP = "input_number.battery_round_trip_efficiency"
GRID_THRESHOLD = "sensor.overload_level1_threshold"
VOLTAGE = "sensor.grid_shelly_energy_meter_voltage"
PRICE_SURPLUS = "input_number.price_surplus_eur_kwh"
PRICE_BATTERY = "sensor.energy_price_battery_delivered"
PRICE_GRID_NEXT = "sensor.energy_price_grid_next_interval"

# allocator: managed loads -> default controller
LOADS = {
    "bedroom_1_ac": "comfort", "bedroom_2_ac": "comfort", "bedroom_3_ac": "comfort", "bedroom_4_ac": "comfort",
    "lounge_1_ac": "comfort", "pool_pump": "pool", "pool_heat_pump": "pool", "battery_grid_charge": "solar",
}
LOAD_STATE = "sensor.load_state_{}"
PRIORITY = "input_number.load_priority_{}"
CEILING = "input_number.{}_price_ceiling"
CONTROLLER_ENABLED = "input_boolean.{}_controller_enabled"
ENFORCE = "input_boolean.energy_allocator_enforce"
DEFAULT_PRIORITY = 5
GRID_CHARGE_ON_W = 50  # battery_grid_charge counts as running only while grid_to_battery exceeds this

# live: what the controllers act through (the YAML device scripts and the per-load records), and their act switches
LOAD_STATE_EVENT = "load_state_set"
ACT = "input_boolean.{}_controller_act"

# the running pyscript allocator, compared against in shadow mode
PYSCRIPT_ALLOCATOR = "sensor.energy_allocator"
PYSCRIPT_BALANCE_LAST = "sensor.energy_balance_last_interval"

# Shelly Pro 3EM EMData (options; the database DSN is stored in the config entry options, never in this repository)
OPT_EMDATA = "emdata_enabled"
OPT_HOST = "shelly_host"
OPT_DEVICE_ID = "shelly_device_id"
OPT_LOGGING = "database_logging"
OPT_DSN = "database_dsn"
DEFAULT_HOST = "192.168.2.7"
DEFAULT_DEVICE_ID = "shellypro3em-0cb815fd71a4"
# live power per channel name, to bridge the minutes not yet reported
EMDATA_LIVE_POWER = {"grid": "sensor.grid_shelly_energy_meter_power", "ac": "sensor.air_conditioner_shelly_energy_meter_power",
                     "inverters": None}

# house inputs (options, "House" step)
OPT_REGISTRY = "registry"  # the integration owns the load registry (sensor.load_state_*); off = mirrors the YAML
OPT_ACTIONS = "actions"  # the device sequences run in the integration (actions.py), not the YAML scripts
OPT_SETTINGS = "own_settings"  # the controllers read the integration's setting entities, not the YAML helpers
OPT_PRICES = "own_prices"  # energy prices + battery cost model here, not packages/energy_prices.yaml
OPT_OWN_OCCUPANCY = "own_occupancy"  # binary_sensor.house_occupancy here, not packages/occupancy.yaml
OPT_OVERLOAD = "overload"  # grid overload protection: off (YAML) / shadow (compare with the YAML) / live (YAML gone)
OVERLOAD_MODES = ["off", "shadow", "live"]
OPT_LIVE = "live"  # the integration acts (writes requests and grants, runs the device scripts); off = shadow next to pyscript
OPT_OCCUPANCY = "occupancy_sensor"  # any binary_sensor: its logic stays outside the integration
OPT_OUTDOOR = "outdoor_temperature_sensor"
OPT_WEATHER = "weather_entity"
DEFAULT_OCCUPANCY = "binary_sensor.house_occupancy"
DEFAULT_OUTDOOR = "sensor.lounge_lounge_1_ac_outdoor_temperature"
DEFAULT_WEATHER = "weather.home"

NOWCAST_TICK_S = 15
CONTROLLER_TICK_S = 30
SOLAR_TICK_S = 900
BALANCE_TICK_S = 15
ALLOCATOR_TICK_S = 5
DECISION_LEAD_S = 10
