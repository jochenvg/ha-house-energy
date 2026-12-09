"""Entities taken over from the YAML packages, with their old entity ids (energy prices, the battery cost model, house
occupancy, the links health check, overload protection). Each one is created only when its entity id is free, i.e. not
still registered to the template integration: remove the YAML block and its entity registry entry first."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import UnitOfElectricCurrent
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DOMAIN, SIGNAL_UPDATE

if TYPE_CHECKING:
    from .engine import Engine

import logging

_LOGGER = logging.getLogger(__name__)
PRICE_UNIT = "EUR/kWh"


def free(hass: HomeAssistant, entity_id: str) -> bool:
    """The entity id is not held by another integration (the YAML template it replaces)."""
    ent = er.async_get(hass).async_get(entity_id)
    if ent is None or ent.platform == DOMAIN:
        return True
    _LOGGER.warning("%s is still registered to %s: not taken over (remove the YAML and its registry entry)", entity_id,
                    ent.platform)
    return False


class _Taken:
    """Common: fixed entity id, unique id, the integration's device, updates on a signal or a listener list."""

    _attr_should_poll = False
    _attr_has_entity_name = False
    listeners: list[Callable[[], None]] | None = None

    def _setup(self, engine: Engine, entry_id: str, device: DeviceInfo, entity_id: str, name: str,
               listeners: list[Callable[[], None]] | None = None) -> None:
        self.engine = engine
        self.entity_id = entity_id
        self._attr_unique_id = f"{entry_id}_{entity_id.split('.', 1)[1]}"
        self._attr_name = name
        self._attr_device_info = device
        self.listeners = listeners

    async def async_added_to_hass(self) -> None:  # type: ignore[misc]
        if self.listeners is not None:
            self.listeners.append(self._updated)
            self.async_on_remove(lambda: self.listeners.remove(self._updated))  # type: ignore[union-attr]
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_UPDATE, self._updated))  # type: ignore[attr-defined]

    @callback
    def _updated(self) -> None:
        self.async_write_ha_state()  # type: ignore[attr-defined]


# ---- prices
class PriceSensor(_Taken, SensorEntity):
    _attr_native_unit_of_measurement = PRICE_UNIT

    def __init__(self, engine: Engine, entry_id: str, device: DeviceInfo, which: str) -> None:
        self.which = which
        names = {"grid_now": "Energy price grid now", "grid_next_interval": "Energy price grid next interval",
                 "battery_delivered": "Energy price battery delivered"}
        self._setup(engine, entry_id, device, f"sensor.energy_price_{which}", names[which], engine.house.listeners)

    @property
    def native_value(self) -> float | None:
        h = self.engine.house
        if self.which == "grid_now":
            return h.grid_now()[0]
        if self.which == "grid_next_interval":
            return h.grid_next()[0]
        return h.delivered()

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        h = self.engine.house
        if self.which == "grid_now":
            return {"period": h.grid_now()[1]}
        if self.which == "grid_next_interval":
            _, period, start = h.grid_next()
            return {"interval_start": start, "period": period}
        return None


class BatteryCostSensor(_Taken, SensorEntity, RestoreEntity):
    _attr_native_unit_of_measurement = PRICE_UNIT

    def __init__(self, engine: Engine, entry_id: str, device: DeviceInfo) -> None:
        self._setup(engine, entry_id, device, "sensor.battery_stored_energy_cost", "Battery stored energy cost",
                    engine.house.listeners)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None:
            self.engine.house.seed_cost(dict(last.attributes))

    @property
    def native_value(self) -> float | None:
        v = self.engine.house.cost.get("avg_cost")
        try:
            return None if v is None else float(v)
        except (TypeError, ValueError):
            return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return dict(self.engine.house.cost)


# ---- occupancy and links
class OccupancySensor(_Taken, BinarySensorEntity, RestoreEntity):
    _attr_device_class = BinarySensorDeviceClass.OCCUPANCY

    def __init__(self, engine: Engine, entry_id: str, device: DeviceInfo) -> None:
        self._setup(engine, entry_id, device, "binary_sensor.house_occupancy", "House occupancy", engine.house.listeners)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        h = self.engine.house
        last = await self.async_get_last_state()
        if last is not None and last.attributes.get("last_activity"):
            stored = h.activity.get("last_activity") or ""
            if str(last.attributes["last_activity"]) > str(stored):  # the later of the restored and the stored
                h.activity = {"last_activity": last.attributes["last_activity"],
                              "last_activity_entity": last.attributes.get("last_activity_entity") or ""}

    @property
    def is_on(self) -> bool:
        return self.engine.house.occupied()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        h = self.engine.house
        return {**h.activity, "manual": h.manual(), "sources": len(h.sources)}


class LinksBrokenSensor(_Taken, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, engine: Engine, entry_id: str, device: DeviceInfo) -> None:
        self._setup(engine, entry_id, device, "binary_sensor.load_state_links_broken", "Load state links broken")

    @property
    def is_on(self) -> bool:
        return bool(self.engine.house.broken_links())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"broken": self.engine.house.broken_links()}


# ---- overload protection (live)
class OverloadSensor(_Taken, SensorEntity):
    def __init__(self, engine: Engine, entry_id: str, device: DeviceInfo, which: str) -> None:
        self.which = which
        names = {"grid_import_current": "Overload grid import current", "level1_threshold": "Overload level 1 threshold",
                 "shed_plan": "Overload shed plan"}
        self._setup(engine, entry_id, device, f"sensor.overload_{which}", names[which], engine.overload.listeners)
        if which != "shed_plan":
            self._attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
            self._attr_device_class = SensorDeviceClass.CURRENT
        if which == "grid_import_current":
            self._attr_state_class = SensorStateClass.MEASUREMENT
        if which == "shed_plan":
            self._attr_icon = "mdi:format-list-numbered"

    async def async_added_to_hass(self) -> None:  # the overload listeners only (once a second), not every engine tick
        self.engine.overload.listeners.append(self._updated)
        self.async_on_remove(lambda: self.engine.overload.listeners.remove(self._updated))

    @property
    def available(self) -> bool:
        return self.which != "grid_import_current" or self.engine.overload.current is not None

    @property
    def native_value(self) -> Any:
        o = self.engine.overload
        if self.which == "grid_import_current":
            return o.current
        if self.which == "level1_threshold":
            return o.thr.get("state")
        return o.running

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        o = self.engine.overload
        if self.which == "level1_threshold":
            return {k: v for k, v in o.thr.items() if k != "state"}
        if self.which == "shed_plan":
            return {"plan": o.plan}
        return None


class OverloadBinary(_Taken, BinarySensorEntity):
    def __init__(self, engine: Engine, entry_id: str, device: DeviceInfo, which: str) -> None:
        self.which = which
        names = {"battery_soc_ok": "Overload battery SOC ok", "level1": "Overload level 1",
                 "level2": "Overload level 2", "blind": "Overload blind"}
        self._setup(engine, entry_id, device, f"binary_sensor.overload_{which}", names[which], engine.overload.listeners)
        if which != "battery_soc_ok":
            self._attr_device_class = BinarySensorDeviceClass.PROBLEM

    async def async_added_to_hass(self) -> None:
        self.engine.overload.listeners.append(self._updated)
        self.async_on_remove(lambda: self.engine.overload.listeners.remove(self._updated))

    @property
    def is_on(self) -> bool:
        o = self.engine.overload
        return {"battery_soc_ok": o.soc_ok, "level1": o.level1, "level2": o.level2, "blind": o.blind}[self.which]


class OverloadStatusSensor(SensorEntity):
    """sensor.house_energy_overload: the mode, the computed values, recent actions and (shadow) the comparison."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_name = "Overload protection"
    _attr_icon = "mdi:transmission-tower-off"
    _unrecorded_attributes = frozenset({"threshold", "plan", "recent_actions", "shadow"})

    def __init__(self, engine: Engine, entry_id: str, device: DeviceInfo) -> None:
        self.engine = engine
        self._attr_unique_id = f"{entry_id}_overload"
        self._attr_device_info = device
        self.entity_id = "sensor.house_energy_overload"
        self._last = 0.0
        self._last_state: str | None = None

    async def async_added_to_hass(self) -> None:
        self.engine.overload.listeners.append(self._updated)
        self.async_on_remove(lambda: self.engine.overload.listeners.remove(self._updated))

    @callback
    def _updated(self) -> None:
        """Once a second from the protection: write on a change of state, otherwise every 30 s (the recorder)."""
        now = self.engine.now()
        state = self.native_value
        if state != self._last_state or now - self._last >= 30 or self.engine.overload.recent_changed:
            self._last, self._last_state = now, state
            self.engine.overload.recent_changed = False
            self.async_write_ha_state()

    @property
    def native_value(self) -> str:
        o = self.engine.overload
        if o.mode == "shadow":
            return "shadow: differs" if o.compare.get("differences") else "shadow: agrees"
        return o.mode

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        s = self.engine.overload.summary()
        s.pop("mode", None)
        return s
