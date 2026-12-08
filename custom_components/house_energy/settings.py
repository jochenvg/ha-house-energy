"""Day-to-day settings: entities on the integration's device, stored by the integration (no YAML helpers).

Each setting was a helper in the YAML packages; its value is imported from that helper once, the first time the settings
store is created. Until the cutover the controllers still read the helpers (the shadow comparison needs the same inputs as
pyscript); these entities become their source when pyscript is retired, after a fresh import.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN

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
    # grid overload protection
    _num("overload_level1_cap_a", "input_number.overload_level1_cap_a", 30, 0, 40, 0.5, "A", "mdi:current-ac"),
    _num("overload_level2_a", "input_number.overload_level2_a", 32, 0, 40, 0.5, "A", "mdi:alert-octagon"),
)
BY_KEY = {s.key: s for s in SETTINGS}
NAMES = {
    "comfort_enabled": "Comfort control", "pool_enabled": "Pool control", "solar_enabled": "Solar control",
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
    "pool_price_ceiling": "Pool: price ceiling",
    "solar_price_ceiling": "Solar: price ceiling", "solar_pv_confidence": "Solar: forecast confidence",
    "solar_forecast_correction": "Solar: forecast correction (learned)",
    "solar_min_target_soc": "Solar: minimum grid-charge target", "solar_max_target_soc": "Solar: maximum grid-charge target",
    "solar_max_charge_power": "Solar: maximum grid-charge power",
    "price_surplus": "Price: surplus solar sold", "price_vazio": "Price: grid, vazio (off-peak)",
    "price_fora_vazio": "Price: grid, fora vazio (peak)", "battery_round_trip_efficiency": "Battery round-trip efficiency",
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

    async def async_load(self) -> None:
        data = await self._store.async_load()
        self.needs_import = data is None  # imported once Home Assistant has started and the helpers have their states
        data = data or {}
        self.values = {s.key: (data.get("values") or {}).get(s.key, s.default) for s in SETTINGS}
        self.imported = dict(data.get("imported") or {})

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

    def get(self, key: str) -> Any:
        return self.values.get(key, BY_KEY[key].default)

    def _payload(self) -> dict[str, Any]:
        return {"values": self.values, "imported": self.imported}

    def set(self, key: str, value: Any) -> None:
        self.values[key] = value
        self._store.async_delay_save(self._payload, 1)

    async def async_flush(self) -> None:
        """Write now (unload): a reload creates a new store that would not see a pending delayed write."""
        if not self.needs_import:
            await self._store.async_save(self._payload())
