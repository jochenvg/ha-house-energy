"""The house's devices as they are set up today (YAML packages, pyscript load registry): the first set of sub-entries.

Created once, when the integration first starts with no devices. Priorities and comfort offsets are taken from their
helpers at that moment (input_number.load_priority_<key>, input_number.comfort_offset_<key>). After that the devices are
edited in the integration's UI only.
"""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.util import ulid as ulid_util

from . import const as c
from .logic.devices import Device

SUBENTRY_TYPE = "device"
AC_SHARED = "sensor.air_conditioner_shelly_energy_meter_power"


def _ac(key: str, name: str, peak_w: float, temps: list[str], power: str | None = None, shared: str | None = None,
        requires: list[str] | None = None) -> dict[str, Any]:
    return {"key": key, "name": name, "role": "load", "entity": f"climate.{key}", "controller": "comfort", "power_w": peak_w,
            "power_sensor": power, "shared_power_sensor": shared, "temperature_sensors": temps, "requires": requires or [],
            "stop_timeout_s": 30}


HOUSE: list[dict[str, Any]] = [
    _ac("bedroom_1_ac", "Bedroom 1 AC", 1460, ["sensor.bedroom_1_temperature"], shared=AC_SHARED),
    _ac("bedroom_2_ac", "Bedroom 2 AC", 1400, ["sensor.bedroom_2_temperature"], shared=AC_SHARED),
    _ac("bedroom_3_ac", "Bedroom 3 AC", 1210, ["sensor.hallway_2_temperature"], power="sensor.bedroom_3_ac_power"),
    _ac("bedroom_4_ac", "Bedroom 4 AC", 1250, ["sensor.hallway_2_temperature"], power="sensor.bedroom_4_ac_mains_power",
        requires=["bedroom_4_ac_mains"]),
    _ac("lounge_1_ac", "Lounge AC", 2020, ["sensor.lounge_1_front_temperature", "sensor.lounge_1_back_temperature"],
        shared=AC_SHARED),
    {"key": "bedroom_4_ac_mains", "name": "Bedroom 4 AC mains", "role": "mains", "entity": "switch.bedroom_4_ac_mains",
     "mains_policy": "keep_on", "force_off_after_restore": True, "start_timeout_s": 300},
    {"key": "pool_pump_mains", "name": "Pool pump mains", "role": "mains", "entity": "switch.pool_pump_mains",
     "mains_policy": "keep_on"},
    {"key": "pool_pump", "name": "Pool pump", "role": "load", "entity": "switch.back_garden_pool_pump_power",
     "controller": "pool", "power_w": 790, "power_sensor": "sensor.pool_pump_power", "requires": ["pool_pump_mains"],
     "ready_after_s": 120, "start_timeout_s": 300,
     "presets": {"select.back_garden_pool_pump_mode": "manual_inverter", "number.back_garden_pool_pump_speed_setpoint": 50},
     "stop_timeout_s": 30},
    {"key": "pool_ph_orp", "name": "Pool pH/ORP", "role": "follower", "entity": "switch.pool_ph_orp", "follows": "pool_pump"},
    {"key": "pool_heat_pump_mains", "name": "Pool heat pump mains", "role": "mains", "entity": "switch.pool_heat_pump_mains",
     "mains_policy": "while_allowed"},
    {"key": "pool_heat_pump", "name": "Pool heat pump", "role": "load", "entity": "climate.pool_heat_pump",
     "controller": "pool", "power_w": 1800, "power_sensor": "sensor.pool_heat_pump_mains_power",
     "requires": ["pool_pump", "pool_heat_pump_mains"], "start_timeout_s": 300,
     "stop_sensor": "sensor.pool_heat_pump_mains_power", "stop_below_w": 1, "stop_timeout_s": 600},
    {"key": "battery_grid_charge", "name": "Battery grid charge", "role": "load", "entity": "switch.batteries_charge_from_grid",
     "controller": "solar", "power_w": 1000, "power_sensor": "sensor.batteries_charge_discharge_power"},
]


def devices_of(entry: ConfigEntry) -> dict[str, Device]:
    return {s.subentry_id: Device.from_data(s.subentry_id, s.data) for s in entry.subentries.values()
            if s.subentry_type == SUBENTRY_TYPE}


def _num(hass: HomeAssistant, entity_id: str) -> float | None:
    s = hass.states.get(entity_id)
    try:
        return float(s.state)  # type: ignore[union-attr]
    except (AttributeError, TypeError, ValueError):
        return None


def house_subentries(hass: HomeAssistant) -> list[ConfigSubentry]:
    """HOUSE as sub-entries: keys in requires/follows become sub-entry ids; priorities and offsets from the helpers."""
    ids = {d["key"]: ulid_util.ulid_now() for d in HOUSE}
    out = []
    for d in HOUSE:
        data = dict(d)
        data["requires"] = [ids[k] for k in d.get("requires", [])]
        if d.get("follows"):
            data["follows"] = ids[d["follows"]]
        if d["role"] == "load":
            p = _num(hass, c.PRIORITY.format(d["key"]))
            data["priority"] = int(p) if p is not None else c.DEFAULT_PRIORITY
        if d.get("controller") == "comfort":
            data["setpoint_offset"] = _num(hass, f"input_number.comfort_offset_{d['key']}") or 0.0
        out.append(ConfigSubentry(data=data, subentry_id=ids[d["key"]], subentry_type=SUBENTRY_TYPE, title=d["name"],
                                  unique_id=d["key"]))
    return out


def async_seed(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Add the house's devices when the entry has none and was never seeded. True when it added them."""
    if entry.data.get("seeded") or any(s.subentry_type == SUBENTRY_TYPE for s in entry.subentries.values()):
        return False
    for sub in house_subentries(hass):
        hass.config_entries.async_add_subentry(entry, sub)
    hass.config_entries.async_update_entry(entry, data={**entry.data, "seeded": True})
    return True
