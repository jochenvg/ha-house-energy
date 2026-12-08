"""Sensors of the house energy integration (shadow mode: observation only)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import HouseEnergyConfigEntry
from .const import DOMAIN, SIGNAL_UPDATE
from .engine import Engine

PRICE_UNIT = "EUR/kWh"


async def async_setup_entry(hass: HomeAssistant, entry: HouseEnergyConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    engine = entry.runtime_data
    device = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name="House energy", manufacturer="ha-house-energy",
                        model="Allocator (shadow)", entry_type=DeviceEntryType.SERVICE)
    async_add_entities([
        BalanceSensor(engine, entry.entry_id, device, current=True),
        BalanceSensor(engine, entry.entry_id, device, current=False),
        SupplyStackSensor(engine, entry.entry_id, device),
        AllocatorSensor(engine, entry.entry_id, device),
        ShadowAgreementSensor(engine, entry.entry_id, device),
    ])


class _Base(SensorEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False
    key = ""

    def __init__(self, engine: Engine, entry_id: str, device: DeviceInfo) -> None:
        self.engine = engine
        self._attr_unique_id = f"{entry_id}_{self.key}"
        self._attr_device_info = device

    async def async_added_to_hass(self) -> None:
        unsub: Callable[[], None] = async_dispatcher_connect(self.hass, SIGNAL_UPDATE, self._updated)
        self.async_on_remove(unsub)

    @callback
    def _updated(self) -> None:
        self.async_write_ha_state()


class BalanceSensor(_Base):
    """Energy balance of the current / last finished quarter-hour; state = solar surplus Wh."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.WATT_HOUR
    _unrecorded_attributes = frozenset({"history", "now_w"})

    def __init__(self, engine: Engine, entry_id: str, device: DeviceInfo, current: bool) -> None:
        self.current = current
        self.key = "balance_interval" if current else "balance_last_interval"
        self._attr_name = "Balance interval" if current else "Balance last interval"
        super().__init__(engine, entry_id, device)

    def _data(self) -> dict | None:
        b = self.engine.balance
        if self.current:
            return b.current() if b.istart is not None else None
        return b.last

    @property
    def native_value(self) -> float | None:
        d = self._data()
        return None if d is None else d["solar_surplus"]

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        d = self._data()
        if d is None:
            return None
        return d if self.current else {**d, "history": self.engine.balance.history}


class SupplyStackSensor(_Base):
    """Price of the first available Wh in the next quarter-hour; tranches in the attributes."""

    key = "supply_stack"
    _attr_name = "Supply stack"
    _attr_native_unit_of_measurement = PRICE_UNIT
    _attr_suggested_display_precision = 4
    _unrecorded_attributes = frozenset({"tranches"})

    @property
    def native_value(self) -> float | None:
        return self.engine.stack[0]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self.engine.stack[1]


class AllocatorSensor(_Base):
    """Number of granted loads for the decided quarter-hour; grants in the attributes."""

    key = "allocator"
    _attr_name = "Allocator"
    _attr_icon = "mdi:scale-balance"
    _unrecorded_attributes = frozenset({"stack", "tranches_left"})

    @property
    def native_value(self) -> int | None:
        a = self.engine.allocation
        return None if a is None else a["granted"]

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        a = self.engine.allocation
        if a is None:
            return None
        keep = ("state", "marginal_price", "fit_price", "need_wh", "priority", "ceiling", "reason")
        return {**{k: v for k, v in a.items() if k != "grants"},
                "grants": {k: {x: g.get(x) for x in keep} for k, g in a["grants"].items()}}


class ShadowAgreementSensor(_Base):
    """agree / differ / waiting: this integration's grants against the running pyscript allocator."""

    key = "shadow_agreement"
    _attr_name = "Shadow agreement"
    _attr_icon = "mdi:compare-horizontal"

    @property
    def native_value(self) -> str | None:
        s = self.engine.shadow.current.get("status")
        return None if s is None else ("waiting" if s.startswith("waiting") else s)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        sh = self.engine.shadow
        return {"interval_start": sh.current.get("interval_start"), "differences": sh.current.get("differences"),
                "intervals_compared": sh.intervals, "intervals_agreeing": sh.agreeing,
                "recent_differences": sh.recent_differences, "balance_difference_wh": sh.balance}
