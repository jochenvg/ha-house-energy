"""Constants: the integration's tables of roles and parameters. No entity id of any installation appears here."""

from __future__ import annotations

from dataclasses import dataclass

DOMAIN = "house_energy"
SIGNAL_UPDATE = f"{DOMAIN}_update"
SIGNAL_SETTINGS = f"{DOMAIN}_settings"
SUBENTRY_TYPE = "device"

OPT_ROLES = "roles"
OPT_PARAMS = "params"
OPT_DSN = "database_dsn"  # in the entry data, never in the options
GRID_CHARGE_KEY = "grid_charge"  # the implicit load of the battery's grid-charge permission

NOT_AVAILABLE = ("unavailable", "unknown")
OFF_STATES = ("off", "unavailable", "unknown")


@dataclass(frozen=True)
class Role:
    key: str
    group: str
    domains: tuple[str, ...]
    description: str
    required: bool = False


SENSOR = ("sensor", "input_number", "number")
SWITCH = ("switch", "input_boolean")

ROLES: tuple[Role, ...] = (
    # grid
    Role("grid_power", "grid", SENSOR, "Grid power in W, positive while importing", True),
    Role("grid_current", "grid", SENSOR, "Grid current in A (needed for overload protection)"),
    Role("grid_voltage", "grid", SENSOR, "Grid voltage in V"),
    Role("grid_power_factor", "grid", SENSOR, "Grid power factor"),
    Role("grid_apparent_power", "grid", SENSOR, "Grid apparent power in VA"),
    # solar
    Role("inverter_power", "solar", SENSOR, "Inverter AC output power in W", True),
    Role("pv_power", "solar", SENSOR, "PV DC input power in W", True),
    Role("forecast_today", "solar", SENSOR, "Solar forecast for today in kWh"),
    Role("forecast_tomorrow", "solar", SENSOR, "Solar forecast for tomorrow in kWh"),
    Role("forecast_remaining", "solar", SENSOR, "Solar forecast for the rest of today in kWh"),
    # battery
    Role("battery_power", "battery", SENSOR, "Battery power in W, positive while charging", True),
    Role("battery_soc", "battery", SENSOR, "Battery state of charge in %", True),
    Role("battery_capacity", "battery", SENSOR, "Battery rated capacity in Wh"),
    Role("battery_energy", "battery", SENSOR, "Energy stored in the battery in Wh"),
    Role("battery_end_of_discharge", "battery", SENSOR, "End-of-discharge state of charge in %"),
    Role("battery_max_discharge_power", "battery", SENSOR, "Maximum discharge power in W"),
    Role("battery_total_charge", "battery", SENSOR, "Total energy charged in kWh (a counter)"),
    Role("battery_total_discharge", "battery", SENSOR, "Total energy discharged in kWh (a counter)"),
    Role("battery_tou_periods", "battery", ("sensor",), "Charge / discharge periods (attributes 'Period N')"),
    Role("battery_grid_charge_switch", "battery", SWITCH, "Switch that permits charging from the grid"),
    Role("battery_grid_charge_cutoff", "battery", ("number", "input_number"), "Grid-charge cutoff state of charge in %"),
    Role("battery_grid_charge_power", "battery", ("number", "input_number"), "Grid-charge maximum power in W"),
    Role("battery_forcible_state", "battery", ("sensor",), "State of a forced charge (to know whether one runs)"),
    Role("battery_stop_charge", "battery", ("button",), "Button that stops a forced charge"),
    # tariff
    Role("offpeak_schedule", "tariff", ("schedule", "binary_sensor", "input_boolean"),
         "On while the cheap (off-peak) tariff applies; a schedule helper's weekly blocks give the next interval's tariff"),
    # house
    Role("house_load_power", "house", SENSOR, "Total house consumption in W (statistics for the load profile)"),
    Role("weather", "house", ("weather",), "Weather entity with an hourly forecast"),
    Role("outdoor_temperature", "house", SENSOR, "Outdoor temperature in degrees C"),
)
ROLE_KEYS = tuple(r.key for r in ROLES)
ROLE_GROUPS = ("grid", "solar", "battery", "tariff", "house")
ROLE_BY_KEY = {r.key: r for r in ROLES}


@dataclass(frozen=True)
class Param:
    key: str
    group: str
    default: float | bool | str
    lo: float = 0.0
    hi: float = 1.0
    step: float = 1.0
    unit: str | None = None
    description: str = ""

    @property
    def kind(self) -> str:
        return "bool" if isinstance(self.default, bool) else "text" if isinstance(self.default, str) else "number"


PARAMS: tuple[Param, ...] = (
    # site
    Param("contracted_power_w", "site", 3450, 1000, 50000, 50, "W", "Contracted (rated) power of the grid connection"),
    Param("nominal_voltage", "site", 230, 100, 480, 1, "V", "Voltage used when the meter gives none"),
    Param("default_power_factor", "site", 0.95, 0.5, 1, 0.01, None, "Power factor used when the meter gives none"),
    Param("min_power_factor", "site", 0.9, 0.5, 1, 0.01, None, "Lowest power factor trusted from the meter"),
    Param("inverter_efficiency", "site", 0.97, 0.8, 1, 0.01, None, "DC to AC efficiency of the inverters"),
    Param("assumed_power_factor", "site", 0.9, 0.5, 1, 0.01, None, "Conservative power factor for the grid headroom"),
    Param("day_start_hour", "site", 8, 0, 23, 1, "h", "Start of the battery day and of the daily run time (local hour)"),
    Param("day_end_hour", "site", 22, 1, 24, 1, "h", "End of the battery discharge window (local hour)"),
    # battery (fallbacks when the matching role is not set)
    Param("battery_capacity_kwh", "battery", 5.0, 0.5, 100, 0.1, "kWh", "Rated capacity (used when no capacity role)"),
    Param("battery_end_of_discharge_pct", "battery", 5, 0, 50, 1, "%", "End-of-discharge level (used when no role)"),
    Param("battery_max_discharge_kw", "battery", 3.0, 0.1, 50, 0.1, "kW", "Maximum discharge power (used when no role)"),
    Param("battery_reserve_margin_pct", "battery", 5, 0, 30, 1, "%", "Reserve kept above the end-of-discharge level"),
    Param("grid_charge_min_w", "battery", 200, 0, 20000, 50, "W", "Lowest grid-charge power the planner sets"),
    # solar
    Param("pv_tilt", "solar", 30, 0, 90, 1, "deg", "Tilt of the PV array from horizontal"),
    Param("pv_azimuth", "solar", 0, -180, 180, 1, "deg", "Azimuth from south, positive towards west"),
    Param("pv_array_factor", "solar", 5.0, 0.1, 100, 0.01, None, "W of DC power per W/m2 of plane irradiance"),
    Param("pv_max_dc_w", "solar", 5000, 100, 200000, 100, "W", "DC input limit of the inverters"),
    Param("pv_clear_max", "solar", 1.2, 0.5, 2, 0.05, None, "Best output as a multiple of the clear-sky model"),
    # overload protection
    Param("overload_enabled", "overload", False, description="Act on grid overload (needs the grid current role)"),
    Param("overload_level1_cap_a", "overload", 25, 5, 100, 0.5, "A", "Level 1 threshold cap"),
    Param("overload_level2_a", "overload", 30, 5, 100, 0.5, "A", "Level 2 (emergency) threshold"),
    Param("overload_reserve_occupied_w", "overload", 1500, 0, 20000, 50, "W", "Battery reserve counted when occupied"),
    Param("overload_reserve_vacant_w", "overload", 500, 0, 20000, 50, "W", "Battery reserve counted when vacant"),
    Param("overload_level1_delay_s", "overload", 15, 1, 600, 1, "s", "Level 1 must hold this long"),
    Param("overload_level2_delay_s", "overload", 5, 1, 600, 1, "s", "Level 2 must hold this long"),
    Param("overload_blind_shed_s", "overload", 300, 10, 3600, 10, "s", "Blind this long: shed automation-started loads"),
    Param("overload_blind_clear_s", "overload", 300, 10, 3600, 10, "s", "Readings back this long: clear the blind bar"),
    Param("overload_bar_s", "overload", 3600, 60, 86400, 60, "s", "How long a shed load is barred from restarting"),
    Param("overload_soc_on_margin", "overload", 6, 0, 30, 1, "%", "Battery counts as available above floor + this"),
    Param("overload_soc_off_margin", "overload", 5, 0, 30, 1, "%", "Battery stops counting below floor + this"),
    Param("grid_charge_shed_step", "overload", 90, 1, 999, 1, None, "Shed step of the battery grid-charge permission"),
    # timing
    Param("grant_grace_s", "timing", 120, 0, 3600, 10, "s", "A missing or denied grant stops our load after this long"),
    Param("command_retry_s", "timing", 180, 10, 3600, 10, "s", "A command for the same device is not repeated within this"),
    Param("battery_setting_interval_s", "timing", 840, 60, 3600, 60, "s", "The battery settings change at most this often"),
    Param("hysteresis_c", "timing", 0.5, 0.1, 5, 0.1, "deg", "Degrees past a target before a run starts or stops"),
    Param("running_power_w", "timing", 50, 1, 5000, 1, "W",
          "A load whose own entity is unavailable counts as running above this power (set above its standby power)"),
    Param("must_run_margin_h", "timing", 0.5, 0, 6, 0.25, "h", "A timed load must run when needed >= left - this"),
    # comfort
    Param("cooling_rate_default", "comfort", 0.009, 0.001, 0.1, 0.001, "1/h", "Room cooling rate until one is learned"),
    Param("idle_power_w", "comfort", 60, 0, 1000, 5, "W", "Below this a device counts as idle when learning"),
    Param("night_start_hour", "comfort", 20, 0, 23, 1, "h", "Learning of the cooling rate uses hours from here ..."),
    Param("night_end_hour", "comfort", 7, 0, 23, 1, "h", "... until here (local hours)"),
    Param("comfort_avg_kw_per_room", "comfort", 0.5, 0, 10, 0.1, "kW", "Planning: mean draw of an occupied room all day"),
    Param("comfort_vacant_run_kw", "comfort", 1.0, 0, 10, 0.1, "kW", "Planning: draw of a vacant room that heats"),
    Param("comfort_vacant_run_hours", "comfort", 3, 0, 12, 1, "h", "Planning: solar hours a vacant room heats"),
    # thermal
    Param("temp_trust_s", "thermal", 300, 0, 3600, 10, "s", "A reading is trusted after the required loads ran this long"),
    Param("temp_average_s", "thermal", 900, 60, 7200, 60, "s", "Mean over this long"),
    Param("temp_keep_s", "thermal", 21600, 600, 86400, 600, "s", "Last trusted temperature kept this long"),
    # occupancy
    Param("occupancy_label", "occupancy", "occupancy_source", description="Label name of the entities that show presence"),
    Param("occupied_hold_h", "occupancy", 24, 1, 168, 1, "h", "Occupied this long after the last activity"),
    # meter (Shelly EMData ingest, optional)
    Param("emdata_enabled", "meter", False, description="Ingest a Shelly Pro 3EM's EMData"),
    Param("emdata_host", "meter", "", description="Host of the Shelly"),
    Param("emdata_device_id", "meter", "", description="Device id used in the database"),
    Param("emdata_channels", "meter", "", description="One 'component=name' per line, e.g. em1data:0=grid"),
    Param("emdata_live_power", "meter", "", description="One 'name=power sensor' per line (bridges the current minute)"),
    Param("database_logging", "meter", False, description="Write the minute records to the database (DSN in Reconfigure)"),
)
PARAM_GROUPS = ("site", "battery", "solar", "overload", "timing", "comfort", "thermal", "occupancy", "meter")
PARAM_BY_KEY = {p.key: p for p in PARAMS}


class Params:
    """The parameters of the entry (options) with the table's defaults."""

    def __init__(self, values: dict | None = None) -> None:
        values = values or {}
        self._v = {p.key: values.get(p.key, p.default) for p in PARAMS}

    def __getattr__(self, key: str):
        try:
            return self._v[key]
        except KeyError:
            raise AttributeError(key) from None

    def as_dict(self) -> dict:
        return dict(self._v)


# intervals of the engine's timers (implementation, not configuration)
BALANCE_TICK_S = 15
ALLOCATOR_TICK_S = 5
NOWCAST_TICK_S = 15
CONTROLLER_TICK_S = 30
SOLAR_TICK_S = 900
DECISION_LEAD_S = 10
GRID_CHARGE_ON_W = 50  # grid charging counts as running above this
