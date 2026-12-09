"""Test harness: a generic installation (nothing here is the author's house), fake devices and a config entry."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers.storage import Store
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.house_energy.const import DOMAIN, SUBENTRY_TYPE

ROLES = {"grid_power": "sensor.t_grid_power", "inverter_power": "sensor.t_inv_power", "pv_power": "sensor.t_pv_power",
         "battery_power": "sensor.t_bat_power", "battery_soc": "sensor.t_soc"}

DEVICES = [
    {"key": "pump_mains", "name": "Pump mains", "role": "mains", "entity": "switch.t_pump_mains", "mains_policy": "keep_on"},
    {"key": "pump", "name": "Pump", "role": "load", "kind": "timed", "entity": "switch.t_pump", "power_w": 800,
     "typical_w": 150, "requires": ["pump_mains"], "power_sensor": "sensor.t_pump_power", "shed_step": 9,
     "presets": {"select.t_pump_mode": "manual", "number.t_pump_speed": 50}},
    {"key": "dosing", "name": "Dosing", "role": "follower", "entity": "switch.t_dosing", "follows": "pump"},
    {"key": "hp_mains", "name": "HP mains", "role": "mains", "entity": "switch.t_hp_mains", "mains_policy": "while_allowed",
     "after_overload": "leave_off"},
    {"key": "hp", "name": "Heat pump", "role": "load", "kind": "thermal", "entity": "climate.t_hp", "power_w": 1800,
     "requires": ["pump", "hp_mains"], "temperature_sensors": ["sensor.t_pool_temp"], "stop_sensor": "sensor.t_hp_power",
     "shed_step": 1},
    {"key": "room1", "name": "Room 1", "role": "load", "kind": "climate", "entity": "climate.t_room1", "power_w": 1200,
     "temperature_sensors": ["sensor.t_room1_temp"], "shared_power_sensor": "sensor.t_ac_meter", "shed_step": 2},
    {"key": "room2", "name": "Room 2", "role": "load", "kind": "climate", "entity": "climate.t_room2", "power_w": 1400,
     "temperature_sensors": ["sensor.t_room2_temp"], "shared_power_sensor": "sensor.t_ac_meter", "shed_step": 2},
]

STATES: dict[str, tuple[str, dict]] = {
    "sensor.t_grid_power": ("0", {}), "sensor.t_inv_power": ("0", {}), "sensor.t_pv_power": ("0", {}),
    "sensor.t_bat_power": ("0", {}), "sensor.t_soc": ("60", {}),
    "switch.t_pump_mains": ("off", {}), "switch.t_pump": ("unavailable", {}), "switch.t_dosing": ("off", {}),
    "switch.t_hp_mains": ("off", {}), "climate.t_hp": ("unavailable", {}),
    "select.t_pump_mode": ("auto", {}), "number.t_pump_speed": ("0", {}),
    "sensor.t_pump_power": ("0", {}), "sensor.t_hp_power": ("0", {}), "sensor.t_pool_temp": ("20", {}),
    "sensor.t_ac_meter": ("0", {}), "sensor.t_room1_temp": ("20", {}), "sensor.t_room2_temp": ("20", {}),
    "climate.t_room1": ("off", {"hvac_modes": ["off", "heat", "cool"], "min_temp": 16, "max_temp": 30,
                                "target_temp_step": 0.5}),
    "climate.t_room2": ("off", {"hvac_modes": ["off", "heat", "cool"], "min_temp": 16, "max_temp": 30,
                                "target_temp_step": 0.5}),
}


def set_states(hass: HomeAssistant, states: dict[str, tuple[str, dict] | str]) -> None:
    for eid, v in states.items():
        state, attrs = (v, {}) if isinstance(v, str) else v
        hass.states.async_set(eid, state, attrs)


def fake_services(hass: HomeAssistant) -> list[tuple[str, str, dict]]:
    """Register the services the executor uses; each updates the entity's state like a device would. Returns the calls."""
    calls: list[tuple[str, str, dict]] = []

    def reg(domain: str, service: str, fn) -> None:
        async def handler(call: ServiceCall) -> None:
            ids = call.data["entity_id"]
            for eid in ([ids] if isinstance(ids, str) else ids):
                calls.append((domain, service, dict(call.data, entity_id=eid)))
                fn(eid, call.data)
        hass.services.async_register(domain, service, handler)

    def put(eid: str, state: str | None = None, **attrs: Any) -> None:
        old = hass.states.get(eid)
        hass.states.async_set(eid, state if state is not None else old.state, {**(old.attributes if old else {}), **attrs})

    for dom in ("switch", "input_boolean", "fan"):
        reg(dom, "turn_on", lambda e, d: put(e, "on"))
        reg(dom, "turn_off", lambda e, d: put(e, "off"))
    reg("climate", "turn_off", lambda e, d: put(e, "off"))
    reg("climate", "set_hvac_mode", lambda e, d: put(e, d["hvac_mode"]))
    reg("climate", "set_temperature", lambda e, d: put(e, temperature=d["temperature"]))
    reg("climate", "set_fan_mode", lambda e, d: put(e, fan_mode=d["fan_mode"]))
    reg("select", "select_option", lambda e, d: put(e, d["option"]))
    for dom in ("number", "input_number"):
        reg(dom, "set_value", lambda e, d: put(e, str(d["value"])))
    return calls


async def setup_house(hass: HomeAssistant, roles: dict | None = None, params: dict | None = None,
                      devices: list[dict] | None = None, states: dict | None = None, data: dict | None = None,
                      settings: dict | None = None, act: bool = False):
    """Create and set up an entry. Returns (entry, engine, service calls)."""
    set_states(hass, {**STATES, **(states or {})})
    await hass.config.async_set_time_zone("UTC")
    await Store(hass, 1, f"{DOMAIN}.settings").async_save({"values": {"act": act, **(settings or {})}})
    entry = MockConfigEntry(
        domain=DOMAIN, title="House energy", data=data or {}, version=2,
        options={"roles": {**ROLES, **(roles or {})}, "params": params or {}},
        subentries_data=[ConfigSubentryData(data=d, subentry_type=SUBENTRY_TYPE, title=d["name"], unique_id=d["key"])
                         for d in (DEVICES if devices is None else devices)])
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    calls = fake_services(hass)  # after the setup: the real switch / climate services would replace earlier fakes
    return entry, entry.runtime_data, calls


async def reloaded(hass) -> None:
    """Let the debounced entry reload (RELOAD_DELAY_S after the last change) happen."""
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=10))
    await hass.async_block_till_done()
