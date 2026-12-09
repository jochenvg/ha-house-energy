"""Settings: the day-to-day choices, stored by the integration and shown as switch / number / select entities.

A setting is global (`act`, `comfort_occupied_heat_target`) or belongs to a device (`<device key>.priority`). The
definitions are tables; per-device ones depend on the device's kind. Values live in `.storage/house_energy.settings`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .logic import SOURCES
from .logic.devices import Device

_LOGGER = logging.getLogger(__name__)

SOURCE_OPTIONS = list(SOURCES)  # "Solar only", "Solar + battery", "Solar + battery + grid"
PRICE = "/kWh"


@dataclass(frozen=True)
class Setting:
    key: str  # "act" or "<device>.<name>"
    scope: str  # "" = the house, else the device key
    name: str
    kind: str  # switch | number | select
    default: Any
    lo: float = 0.0
    hi: float = 1.0
    step: float = 1.0
    unit: str | None = None
    options: tuple[str, ...] = ()
    icon: str | None = None

    @property
    def local(self) -> str:
        return self.key.split(".", 1)[-1]


def _sw(key: str, name: str, default: bool, icon: str | None = None, scope: str = "") -> Setting:
    return Setting(f"{scope}.{key}" if scope else key, scope, name, "switch", default, icon=icon)


def _num(key: str, name: str, default: float, lo: float, hi: float, step: float, unit: str | None = None,
         icon: str | None = None, scope: str = "") -> Setting:
    return Setting(f"{scope}.{key}" if scope else key, scope, name, "number", default, lo, hi, step, unit, icon=icon)


def _sel(key: str, name: str, default: str, scope: str = "") -> Setting:
    return Setting(f"{scope}.{key}" if scope else key, scope, name, "select", default,
                   options=tuple(SOURCE_OPTIONS), icon="mdi:transmission-tower")


GLOBAL: tuple[Setting, ...] = (
    _sw("act", "Command devices (off = decide and show only)", True, "mdi:play-circle"),
    _sw("comfort_enabled", "Comfort control", True, "mdi:home-thermometer"),
    _sw("schedule_enabled", "Scheduled loads control", True, "mdi:timer-cog"),
    _sw("solar_enabled", "Battery planner control", True, "mdi:solar-power"),
    _sw("house_occupied", "House occupied (manual)", False, "mdi:home-account"),
    # comfort policies
    _sw("comfort_occupied_heating", "Comfort occupied: heating", True, "mdi:fire"),
    _sw("comfort_occupied_cooling", "Comfort occupied: cooling", True, "mdi:snowflake"),
    _sw("comfort_vacant_heating", "Comfort vacant: heating", False, "mdi:fire"),
    _sw("comfort_vacant_cooling", "Comfort vacant: cooling", False, "mdi:snowflake"),
    _sw("comfort_banking", "Comfort vacant: solar banking", False, "mdi:piggy-bank"),
    _sel("comfort_occupied_sources", "Comfort occupied: energy sources", "Solar + battery + grid"),
    _sel("comfort_vacant_sources", "Comfort vacant: energy sources", "Solar only"),
    _num("comfort_occupied_heat_target", "Comfort occupied: heat to", 21, 5, 35, 0.5, "°C"),
    _num("comfort_occupied_cool_target", "Comfort occupied: cool to", 25, 10, 40, 0.5, "°C"),
    _num("comfort_vacant_heat_target", "Comfort vacant: heat to", 16, 5, 35, 0.5, "°C"),
    _num("comfort_vacant_cool_target", "Comfort vacant: cool to", 30, 10, 45, 0.5, "°C"),
    _num("comfort_occupied_price_ceiling", "Comfort occupied: price ceiling", 1, 0, 10, 0.0001, PRICE),
    _num("comfort_vacant_price_ceiling", "Comfort vacant: price ceiling", 0.1, 0, 10, 0.0001, PRICE),
    _num("comfort_banking_target", "Comfort solar banking: heat to", 22, 5, 35, 0.5, "°C"),
    _num("comfort_banking_min_battery_soc", "Comfort solar banking: minimum battery", 90, 0, 100, 1, "%"),
    _sw("comfort_banking_use_battery", "Comfort solar banking: may use the battery above the minimum", False,
        "mdi:battery-arrow-down"),
    # battery planner
    _num("solar_pv_confidence", "Planner: forecast confidence", 0.8, 0.3, 1, 0.05),
    _num("solar_forecast_correction", "Planner: forecast correction (learned)", 1.0, 0.5, 3, 0.001),
    _num("solar_min_target_soc", "Planner: minimum grid-charge target", 20, 0, 100, 5, "%"),
    _num("solar_max_target_soc", "Planner: maximum grid-charge target", 100, 0, 100, 5, "%"),
    _num("solar_max_charge_power", "Planner: maximum grid-charge power", 1000, 100, 20000, 100, "W"),
    # prices and the battery
    _num("price_surplus", "Price: surplus solar sold", 0.05, 0, 10, 0.0001, PRICE),
    _num("price_offpeak", "Price: grid, off-peak", 0.10, 0, 10, 0.0001, PRICE),
    _num("price_peak", "Price: grid, peak", 0.20, 0, 10, 0.0001, PRICE),
    _num("battery_round_trip_efficiency", "Battery round-trip efficiency", 0.9, 0.5, 1, 0.01),
)


def device_settings(d: Device) -> list[Setting]:
    """The settings of a device, by its kind."""
    s: list[Setting] = []
    n = d.name
    if d.role == "load":
        s.append(_num("priority", f"{n}: priority", 5, 1, 10, 1, icon="mdi:sort-numeric-descending", scope=d.key))
        s += [_num("min_run_min", f"{n}: minimum run time", 15, 0, 240, 1, "min", "mdi:timer-play", scope=d.key),
              _num("min_off_min", f"{n}: minimum off time", 15, 0, 240, 1, "min", "mdi:timer-pause", scope=d.key)]
    if d.kind == "climate":
        s.append(_num("setpoint_offset", f"{n}: setpoint offset", 0.0, -5, 8, 0.5, "°C", scope=d.key))
    elif d.kind == "timed":
        s += [_num("minimum_run_h", f"{n}: minimum daily run time", 4, 0, 24, 0.5, "h", "mdi:timer", scope=d.key),
              _sw("extra_on_solar", f"{n}: extra run on solar", False, "mdi:solar-power", scope=d.key),
              _sel("sources", f"{n}: energy sources", "Solar + battery + grid", scope=d.key),
              _num("price_ceiling", f"{n}: price ceiling", 0.12, 0, 10, 0.0001, PRICE, scope=d.key)]
    elif d.kind == "thermal":
        s += [_sw("allowed", f"{n}: heating allowed", False, "mdi:fire", scope=d.key),
              _num("target", f"{n}: heat to", 24, 5, 45, 0.5, "°C", scope=d.key),
              _sw("banking", f"{n}: solar banking", False, "mdi:piggy-bank", scope=d.key),
              _num("banking_target", f"{n}: solar banking heat to", 28, 5, 45, 0.5, "°C", scope=d.key),
              _num("banking_min_battery_soc", f"{n}: solar banking minimum battery", 90, 0, 100, 1, "%", scope=d.key),
              _sw("banking_use_battery", f"{n}: solar banking may use the battery above the minimum", False,
                  "mdi:battery-arrow-down", scope=d.key),
              _sel("sources", f"{n}: energy sources", "Solar only", scope=d.key),
              _num("price_ceiling", f"{n}: price ceiling", 0.12, 0, 10, 0.0001, PRICE, scope=d.key)]
    return s


def parse(setting: Setting, raw: Any) -> Any:
    """A raw value as this setting's value, or None when it cannot be used."""
    if raw is None or raw in ("unknown", "unavailable", ""):
        return None
    if setting.kind == "switch":
        if isinstance(raw, bool):
            return raw
        return raw == "on" if raw in ("on", "off") else None
    if setting.kind == "select":
        return raw if raw in setting.options else None
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    return min(max(v, setting.lo), setting.hi)


class SettingsStore:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.defs: dict[str, Setting] = {s.key: s for s in GLOBAL}
        self.values: dict[str, Any] = {}
        self.on_change: list[Callable[[str, Any], None]] = []
        self._store: Store = Store(hass, 1, f"{DOMAIN}.settings")

    async def async_load(self) -> None:
        self.values = dict((await self._store.async_load() or {}).get("values") or {})

    async def async_flush(self) -> None:
        await self._store.async_save({"values": self.values})

    def set_definitions(self, devices: Iterable[Device]) -> None:
        self.defs = {s.key: s for s in GLOBAL}
        for d in devices:
            for s in device_settings(d):
                self.defs[s.key] = s

    def get(self, key: str) -> Any:
        s = self.defs[key]
        v = parse(s, self.values.get(key))
        return s.default if v is None else v

    def set(self, key: str, value: Any) -> None:
        s = self.defs[key]
        v = parse(s, value)
        if v is None:
            _LOGGER.warning("Setting %s: %r is not usable", key, value)
            return
        changed = self.values.get(key) != v
        self.values[key] = v
        self._store.async_delay_save(lambda: {"values": self.values}, 1)
        if changed:
            for cb in list(self.on_change):
                try:
                    cb(key, v)
                except Exception:
                    _LOGGER.exception("Setting change %s not handled", key)

    def on(self, key: str) -> bool:
        return bool(self.get(key))

    def num(self, key: str) -> float:
        return float(self.get(key))

    def sources(self, key: str) -> list[str]:
        return list(SOURCES.get(self.get(key), ["pv"]))
