"""Day-to-day settings: entities on the integration's device, stored by the integration (no YAML helpers).

Each setting was a helper in the YAML packages; its value is imported from that helper once, the first time the settings
store is created. Until the cutover the controllers still read the helpers (the shadow comparison needs the same inputs as
pyscript).

Option "own_settings" (the cutover): the values are imported from the helpers once more, then these entities are the source
the controllers read (Engine.state/num answer for a helper's entity id from here). While the helpers still exist they are
kept in step both ways (a change on either side is copied to the other), so the dashboards and the YAML that still read
them keep working until they are retired.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store

from .const import DOMAIN, SIGNAL_SETTINGS

_LOGGER = logging.getLogger(__name__)

SOURCE_OPTIONS = ["Solar only", "Solar + battery", "Solar + battery + grid"]
EUR = "EUR/kWh"


@dataclass(frozen=True)
class Setting:
    key: str
    kind: str  # switch | number | select
    helper: str | None  # the YAML helper it replaces, imported once
    default: Any
    min: float = 0.0
    max: float = 1.0
    step: float = 1.0
    unit: str | None = None
    options: tuple[str, ...] = ()
    icon: str | None = None


def _sw(key: str, helper: str | None, default: bool = False, icon: str | None = None) -> Setting:
    return Setting(key, "switch", helper, default, icon=icon)


def _num(key: str, helper: str | None, default: float, lo: float, hi: float, step: float, unit: str | None = None,
         icon: str | None = None) -> Setting:
    return Setting(key, "number", helper, default, lo, hi, step, unit, icon=icon)


def _sel(key: str, helper: str | None, default: str) -> Setting:
    return Setting(key, "select", helper, default, options=tuple(SOURCE_OPTIONS), icon="mdi:transmission-tower")


SETTINGS: tuple[Setting, ...] = (
    # controllers
    _sw("comfort_enabled", "input_boolean.comfort_controller_enabled", True, "mdi:home-thermometer"),
    _sw("pool_enabled", "input_boolean.pool_controller_enabled", True, "mdi:pool"),
    _sw("solar_enabled", "input_boolean.solar_controller_enabled", True, "mdi:solar-power"),
    _sw("comfort_act", "input_boolean.comfort_controller_act", True, "mdi:thermostat-auto"),
    _sw("pool_act", "input_boolean.pool_controller_act", True, "mdi:pool"),
    _sw("solar_act", "input_boolean.solar_controller_act", True, "mdi:battery-charging-high"),
    _sw("allocator_enforce", "input_boolean.energy_allocator_enforce", True, "mdi:scale-balance"),
    # comfort
    _sw("comfort_occupied_heating", "input_boolean.comfort_occupied_heating", True, "mdi:fire"),
    _sw("comfort_occupied_cooling", "input_boolean.comfort_occupied_cooling", True, "mdi:snowflake"),
    _sw("comfort_vacant_heating", "input_boolean.comfort_vacant_heating", False, "mdi:fire"),
    _sw("comfort_vacant_cooling", "input_boolean.comfort_vacant_cooling", False, "mdi:snowflake"),
    _sw("comfort_banking", "input_boolean.comfort_banking", False, "mdi:piggy-bank"),
    _sel("comfort_occupied_sources", "input_select.comfort_occupied_sources", "Solar + battery + grid"),
    _sel("comfort_vacant_sources", "input_select.comfort_vacant_sources", "Solar only"),
    _num("comfort_occupied_heat_target", "input_number.comfort_occupied_heat_target", 21, 10, 28, 0.5, "°C"),
    _num("comfort_occupied_cool_target", "input_number.comfort_occupied_cool_target", 25, 18, 32, 0.5, "°C"),
    _num("comfort_vacant_heat_target", "input_number.comfort_vacant_heat_target", 16, 10, 28, 0.5, "°C"),
    _num("comfort_vacant_cool_target", "input_number.comfort_vacant_cool_target", 30, 18, 35, 0.5, "°C"),
    _num("comfort_occupied_price_ceiling", "input_number.comfort_occupied_price_ceiling", 1, 0, 1, 0.0001, EUR),
    _num("comfort_vacant_price_ceiling", "input_number.comfort_vacant_price_ceiling", 0.1, 0, 1, 0.0001, EUR),
    _num("comfort_banking_target", "input_number.comfort_banking_target", 22, 15, 26, 0.5, "°C"),
    _num("comfort_banking_min_battery_soc", "input_number.comfort_banking_min_battery_soc", 90, 50, 100, 1, "%"),
    # pool
    _sw("pool_heating", "input_boolean.pool_heating", False, "mdi:fire"),
    _sw("pool_banking", "input_boolean.pool_banking", False, "mdi:piggy-bank"),
    _sw("pool_pump_solar", "input_boolean.pool_pump_solar", False, "mdi:pump"),
    _sel("pool_circulation_sources", "input_select.pool_circulation_sources", "Solar + battery + grid"),
    _sel("pool_heat_sources", "input_select.pool_heat_sources", "Solar only"),
    _num("pool_minimum_daily_run_time", "input_number.pool_pump_minimum_daily_run_time", 6, 0, 24, 0.5, "h", "mdi:pump"),
    _num("pool_heat_target", "input_number.pool_heat_target", 28, 15, 35, 0.5, "°C"),
    _num("pool_banking_target", "input_number.pool_banking_target", 30, 15, 35, 0.5, "°C"),
    _num("pool_banking_min_battery_soc", "input_number.pool_banking_min_battery_soc", 90, 50, 100, 1, "%"),
    _num("comfort_price_ceiling", "input_number.comfort_price_ceiling", 0.19, 0, 1, 0.0001, EUR),
    _num("pool_price_ceiling", "input_number.pool_price_ceiling", 0.12, 0, 1, 0.0001, EUR),
    # solar (battery grid charge)
    _num("solar_price_ceiling", "input_number.solar_price_ceiling", 0.12, 0, 1, 0.0001, EUR),
    _num("solar_pv_confidence", "input_number.solar_pv_confidence", 0.8, 0.3, 1, 0.05),
    _num("solar_forecast_correction", "input_number.solar_forecast_correction", 1.0, 0.5, 3, 0.001),
    _num("solar_min_target_soc", "input_number.solar_min_target_soc", 20, 20, 100, 5, "%"),
    _num("solar_max_target_soc", "input_number.solar_max_target_soc", 100, 20, 100, 5, "%"),
    _num("solar_max_charge_power", "input_number.solar_max_charge_power", 1000, 200, 3000, 100, "W"),
    # prices and the battery
    _num("price_surplus", "input_number.price_surplus_eur_kwh", 0.06, 0, 1, 0.0001, EUR),
    _num("price_vazio", "input_number.price_vazio_eur_kwh", 0.1099, 0, 1, 0.0001, EUR),
    _num("price_fora_vazio", "input_number.price_fora_vazio_eur_kwh", 0.1899, 0, 1, 0.0001, EUR),
    _num("battery_round_trip_efficiency", "input_number.battery_round_trip_efficiency", 0.95, 0.5, 1, 0.01),
    # house
    _sw("house_occupied", "input_boolean.house_occupied", False, "mdi:home-account"),
    # grid overload protection
    _num("overload_level1_cap_a", "input_number.overload_level1_cap_a", 30, 0, 40, 0.5, "A", "mdi:current-ac"),
    _num("overload_level2_a", "input_number.overload_level2_a", 32, 0, 40, 0.5, "A", "mdi:alert-octagon"),
)
BY_KEY = {s.key: s for s in SETTINGS}
BY_HELPER = {s.helper: s for s in SETTINGS if s.helper}
NAMES = {
    "comfort_enabled": "Comfort control", "pool_enabled": "Pool control", "solar_enabled": "Solar control",
    "comfort_act": "Comfort: command the ACs (off = shadow)", "pool_act": "Pool: command the pump and heat pump (off = shadow)",
    "solar_act": "Solar: set the battery grid-charge target (off = shadow)",
    "allocator_enforce": "Energy allocator: enforce (off = shadow)",
    "comfort_occupied_heating": "Comfort occupied: heating", "comfort_occupied_cooling": "Comfort occupied: cooling",
    "comfort_vacant_heating": "Comfort vacant: heating", "comfort_vacant_cooling": "Comfort vacant: cooling",
    "comfort_banking": "Comfort vacant: solar banking",
    "comfort_occupied_sources": "Comfort occupied: energy sources", "comfort_vacant_sources": "Comfort vacant: energy sources",
    "comfort_occupied_heat_target": "Comfort occupied: heat to", "comfort_occupied_cool_target": "Comfort occupied: cool to",
    "comfort_vacant_heat_target": "Comfort vacant: heat to", "comfort_vacant_cool_target": "Comfort vacant: cool to",
    "comfort_occupied_price_ceiling": "Comfort occupied: price ceiling",
    "comfort_vacant_price_ceiling": "Comfort vacant: price ceiling",
    "comfort_banking_target": "Comfort solar banking: heat to",
    "comfort_banking_min_battery_soc": "Comfort solar banking: minimum battery",
    "pool_heating": "Pool heating", "pool_banking": "Pool solar banking", "pool_pump_solar": "Pool: extra circulation on solar",
    "pool_circulation_sources": "Pool circulation: energy sources", "pool_heat_sources": "Pool heating: energy sources",
    "pool_minimum_daily_run_time": "Pool: minimum daily run time", "pool_heat_target": "Pool: heat to",
    "pool_banking_target": "Pool solar banking: heat to", "pool_banking_min_battery_soc": "Pool solar banking: minimum battery",
    "comfort_price_ceiling": "Comfort: price ceiling (allocator default)",
    "pool_price_ceiling": "Pool: price ceiling",
    "solar_price_ceiling": "Solar: price ceiling", "solar_pv_confidence": "Solar: forecast confidence",
    "solar_forecast_correction": "Solar: forecast correction (learned)",
    "solar_min_target_soc": "Solar: minimum grid-charge target", "solar_max_target_soc": "Solar: maximum grid-charge target",
    "solar_max_charge_power": "Solar: maximum grid-charge power",
    "price_surplus": "Price: surplus solar sold", "price_vazio": "Price: grid, vazio (off-peak)",
    "price_fora_vazio": "Price: grid, fora vazio (peak)", "battery_round_trip_efficiency": "Battery round-trip efficiency",
    "house_occupied": "House occupied (manual)",
    "overload_level1_cap_a": "Overload: level 1 cap", "overload_level2_a": "Overload: level 2 threshold",
}
assert set(NAMES) == set(BY_KEY)


def parse(setting: Setting, raw: str | None) -> Any:
    """A helper's state as this setting's value, or None when it cannot be used."""
    if raw is None or raw in ("unknown", "unavailable", ""):
        return None
    if setting.kind == "switch":
        return raw == "on" if raw in ("on", "off") else None
    if setting.kind == "select":
        return raw if raw in setting.options else None
    try:
        v = float(raw)
    except ValueError:
        return None
    return min(max(v, setting.min), setting.max)


class SettingsStore:
    """The values, persisted in .storage/house_energy.settings; imported from the helpers the first time."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.settings")
        self.values: dict[str, Any] = {}
        self.imported: dict[str, str] = {}  # key -> helper it was imported from (diagnostics)
        self.needs_import = False
        self.missing: list[str] = []
        self.own = False  # the cutover: the source of the controllers (stored, so a restart does not re-import)
        self._unsub: list[Callable[[], None]] = []
        self.on_change: list[Callable[[str, Any], None]] = []  # owned: (key, value) after a change on either side

    async def async_load(self) -> None:
        data = await self._store.async_load()
        self.needs_import = data is None  # imported once Home Assistant has started and the helpers have their states
        data = data or {}
        stored = data.get("values") or {}
        self.missing = [s.key for s in SETTINGS if s.key not in stored]  # settings added since: imported on their own
        self.values = {s.key: stored.get(s.key, s.default) for s in SETTINGS}
        self.imported = dict(data.get("imported") or {})
        self.own = bool(data.get("own"))

    async def async_import(self) -> None:
        """Take each helper's current value (defaults where a helper is missing) and store them. Once only."""
        for s in SETTINGS:
            st = self.hass.states.get(s.helper) if s.helper else None
            v = parse(s, None if st is None else st.state)
            if v is not None:
                self.values[s.key] = v
                self.imported[s.key] = s.helper  # type: ignore[assignment]
        self.needs_import = False
        await self._store.async_save(self._payload())

    async def async_take_over(self) -> None:
        """The cutover, once: a fresh import from the helpers, then these values are the source."""
        if self.own:
            await self._import_missing()
            return
        await self.async_import()
        self.own = True
        await self._store.async_save(self._payload())
        _LOGGER.info("Settings: taken over from the helpers (%d imported)", len(self.imported))

    async def _import_missing(self) -> None:
        """Owned, and a release added settings: those (only) are imported from their helpers."""
        done = []
        for key in self.missing:
            s = BY_KEY[key]
            st = self.hass.states.get(s.helper) if s.helper else None
            v = parse(s, None if st is None else st.state)
            if v is not None:
                self.values[key] = v
                self.imported[key] = s.helper  # type: ignore[assignment]
                done.append(key)
        self.missing = []
        if done:
            await self._store.async_save(self._payload())
            _LOGGER.info("Settings: new settings imported from their helpers: %s", ", ".join(done))

    def get(self, key: str) -> Any:
        return self.values.get(key, BY_KEY[key].default)

    def helper_state(self, entity_id: str) -> str | None:
        """Owned: a helper's entity id answered from here, as its state string; None when it is not a setting."""
        s = BY_HELPER.get(entity_id)
        if s is None:
            return None
        v = self.get(s.key)
        if s.kind == "switch":
            return "on" if v else "off"
        return str(v)

    def _payload(self) -> dict[str, Any]:
        return {"values": self.values, "imported": self.imported, "own": self.own}

    def set(self, key: str, value: Any) -> None:
        self.values[key] = value
        self._store.async_delay_save(self._payload, 1)
        if self.own:
            self._push(BY_KEY[key], value)
            self._changed(key, value)

    def _changed(self, key: str, value: Any) -> None:
        for cb in self.on_change:
            try:
                cb(key, value)
            except Exception:
                _LOGGER.exception("Settings: change of %s not handled", key)

    # ---- owned: keep the helpers (while they exist) in step both ways
    @callback
    def start_sync(self) -> None:
        if not self.own:
            return
        helpers = [h for h in BY_HELPER if self.hass.states.get(h) is not None]
        for h in helpers:  # this side is the source: a helper that differs now is corrected
            s = BY_HELPER[h]
            if parse(s, self.hass.states.get(h).state) != self.get(s.key):
                self._push(s, self.get(s.key))
        if helpers:
            self._unsub.append(async_track_state_change_event(self.hass, helpers, self._helper_changed))

    @callback
    def stop_sync(self) -> None:
        while self._unsub:
            self._unsub.pop()()

    @callback
    def _helper_changed(self, event: Event[EventStateChangedData]) -> None:
        new = event.data["new_state"]
        s = BY_HELPER[event.data["entity_id"]]
        v = parse(s, None if new is None else new.state)
        if v is None or v == self.get(s.key):
            return
        self.values[s.key] = v
        self._store.async_delay_save(self._payload, 1)
        _LOGGER.info("Settings: %s = %s (changed on %s)", s.key, v, s.helper)
        async_dispatcher_send(self.hass, SIGNAL_SETTINGS)
        self._changed(s.key, v)

    def _push(self, s: Setting, value: Any) -> None:
        st = self.hass.states.get(s.helper) if s.helper else None
        if st is None or parse(s, st.state) == value:
            return
        domain = s.helper.split(".")[0]
        if s.kind == "switch":
            service, data = ("turn_on" if value else "turn_off"), {}
        elif s.kind == "select":
            service, data = "select_option", {"option": value}
        else:
            service, data = "set_value", {"value": value}
        self.hass.async_create_task(self.hass.services.async_call(domain, service, {"entity_id": s.helper, **data}))

    async def async_flush(self) -> None:
        """Write now (unload): a reload creates a new store that would not see a pending delayed write."""
        self.stop_sync()
        if not self.needs_import:
            await self._store.async_save(self._payload())
