"""Sensors of the house energy integration (shadow mode: observation only)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EntityCategory, UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import HouseEnergyConfigEntry
from .const import EMDATA_LIVE_POWER, SIGNAL_UPDATE, device_info
from .engine import Engine
from .logic.devices import describe
from .logic.emdata import CHANNELS
from .registry import NAMES
from .takeover import BatteryCostSensor, OverloadSensor, OverloadStatusSensor, PriceSensor, free

PRICE_UNIT = "EUR/kWh"


async def async_setup_entry(hass: HomeAssistant, entry: HouseEnergyConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    engine = entry.runtime_data
    device = device_info(entry.entry_id)
    entities: list[SensorEntity] = [
        BalanceSensor(engine, entry.entry_id, device, current=True),
        BalanceSensor(engine, entry.entry_id, device, current=False),
        SupplyStackSensor(engine, entry.entry_id, device),
        AllocatorSensor(engine, entry.entry_id, device),
        ShadowAgreementSensor(engine, entry.entry_id, device),
        DevicesSensor(engine, entry.entry_id, device),
        LoadRegistrySensor(engine, entry.entry_id, device),
        ControllerSensor(engine, entry.entry_id, device, engine.comfort, "comfort_controller", "Comfort controller"),
        ControllerSensor(engine, entry.entry_id, device, engine.pool, "pool_controller", "Pool controller"),
        ControllerSensor(engine, entry.entry_id, device, engine.solar, "solar_controller", "Solar controller", unit="%"),
        ControllerSensor(engine, entry.entry_id, device, engine.nowcast, "pv_nowcast", "PV nowcast",
                         unit=UnitOfEnergy.WATT_HOUR),
    ]
    entities += [LoadStateSensor(engine, device, key) for key in engine.registry.keys if key in engine.registry.owned]
    if engine.house.own_prices:
        for which in ("grid_now", "grid_next_interval", "battery_delivered"):
            if free(hass, f"sensor.energy_price_{which}"):
                entities.append(PriceSensor(engine, entry.entry_id, device, which))
        if free(hass, "sensor.battery_stored_energy_cost"):
            entities.append(BatteryCostSensor(engine, entry.entry_id, device))
    if engine.overload.mode != "off":
        entities.append(OverloadStatusSensor(engine, entry.entry_id, device))
    if engine.overload.mode == "live":
        entities += [OverloadSensor(engine, entry.entry_id, device, w) for w in
                     ("grid_import_current", "level1_threshold", "shed_plan") if free(hass, f"sensor.overload_{w}")]
    if engine.emdata is not None:
        entities.append(MeterConnectionSensor(engine, entry.entry_id, device))
        for component, name in CHANNELS.items():
            entities += [IntervalNetSensor(engine, entry.entry_id, device, component, name, current=True),
                         IntervalNetSensor(engine, entry.entry_id, device, component, name, current=False)]
    async_add_entities(entities)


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
        ctrls = (self.engine.comfort, self.engine.pool, self.engine.solar, self.engine.nowcast)
        return {"interval_start": sh.current.get("interval_start"), "differences": sh.current.get("differences"),
                "intervals_compared": sh.intervals, "intervals_agreeing": sh.agreeing,
                "recent_differences": sh.recent_differences, "balance_difference_wh": sh.balance,
                "controllers": {x.name: {"status": x.shadow.status, "checks": x.shadow.checks, "agreeing": x.shadow.agreeing}
                                for x in ctrls}}


class DevicesSensor(_Base):
    """The managed devices: their number, and the dependency graph by name (what needs what, start and stop order)."""

    key = "devices"
    _attr_name = "Devices"
    _attr_icon = "mdi:graph-outline"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, engine: Engine, entry_id: str, device: DeviceInfo) -> None:
        super().__init__(engine, entry_id, device)
        self.entity_id = "sensor.house_energy_devices"

    @property
    def native_value(self) -> int:
        return len(self.engine.devices)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        e = self.engine
        name = {i: d.name for i, d in e.devices.items()}
        return {"consistent": not e.device_errors,
                "errors": [f"{name.get(i, i)}: {err}" for i, err in e.device_errors],
                "dependencies": describe(e.devices, e.device_errors)}


class LoadRegistrySensor(_Base):
    """The load registry: its mode (mirror / owner) and, mirrored, how its copy agrees with the YAML sensors."""

    key = "load_registry"
    _attr_name = "Load registry"
    _attr_icon = "mdi:clipboard-list-outline"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> str:
        return self.engine.registry.mode

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        r = self.engine.registry
        return {"owned": sorted(r.owned), "foreign": r.foreign, "writes": r.applied, "checks": r.checks,
                "mismatches": r.mismatches, "last_mismatch": r.last_mismatch,
                "actions": "integration" if self.engine.own_actions else "YAML scripts",
                "recent_actions": list(self.engine.actions.recent)}


class LoadStateSensor(SensorEntity):
    """A load's record (formerly the template sensor of packages/load_state.yaml, same entity id and attributes)."""

    _attr_should_poll = False
    _attr_has_entity_name = False
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:account-lock"

    def __init__(self, engine: Engine, device: DeviceInfo, key: str) -> None:
        self.engine = engine
        self.load_key = key
        self._attr_unique_id = f"load_state_{key}"
        self._attr_name = f"Load state {NAMES.get(key, key)}"
        self._attr_device_info = device
        self.entity_id = f"sensor.load_state_{key}"

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self.engine.registry.listen(self.load_key, self.async_write_ha_state))

    @property
    def native_value(self) -> datetime | None:
        return dt_util.parse_datetime(self.engine.registry.record(self.load_key).get("updated") or "")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        rec = self.engine.registry.record(self.load_key)
        return {"key": self.load_key, "last_nonce": rec.get("last_nonce") or "", "data": rec.get("data") or {}}


class ControllerSensor(_Base):
    """A controller in shadow: its decision (state), the details and the comparison with the pyscript version (attributes:
    shadow_status / shadow_checks / shadow_agreeing recorded, shadow with the differences not)."""

    _unrecorded_attributes = frozenset({"shadow", "rooms", "plan", "candidates", "forecast_kwh", "projected_08h", "cooling_k",
                                        "pump_request", "heat_request"})

    def __init__(self, engine: Engine, entry_id: str, device: DeviceInfo, ctrl: Any, key: str, name: str,
                 unit: str | None = None) -> None:
        self.ctrl = ctrl
        self.key = key
        self._attr_name = name
        self._attr_native_unit_of_measurement = unit
        super().__init__(engine, entry_id, device)

    @property
    def native_value(self) -> Any:
        return self.ctrl.state

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        sh = self.ctrl.shadow
        return {**self.ctrl.attributes, "shadow_status": sh.status, "shadow_checks": sh.checks,
                "shadow_agreeing": sh.agreeing, "shadow": sh.summary()}


class MeterConnectionSensor(_Base):
    """connected / disconnected: the WebSocket session with the Shelly Pro 3EM; ingest counters in the attributes."""

    key = "meter_connection"
    _attr_translation_key = "meter_connection"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["connected", "disconnected"]
    _attr_icon = "mdi:lan-connect"

    @property
    def native_value(self) -> str:
        assert self.engine.emdata is not None
        return "connected" if self.engine.emdata.connected else "disconnected"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        assert self.engine.emdata is not None
        e = self.engine.emdata
        return {**{k: v for k, v in e.status.items() if k != "connected"}, "host": e.host,
                "database_logging": e.db is not None}


class IntervalNetSensor(_Base):
    """Net Wh (+ import, - export) of a meter channel in the current / last finished quarter-hour, from the EMData minute
    records. Keeps the entity ids and attributes of the pyscript version (battery cost automation, energy balance)."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.WATT_HOUR
    _unrecorded_attributes = frozenset({"history"})

    def __init__(self, engine: Engine, entry_id: str, device: DeviceInfo, component: str, name: str,
                 current: bool) -> None:
        self.component, self.channel, self.current = component, name, current
        self.key = f"{name}_interval_net" if current else f"{name}_interval_last_net"
        self._attr_name = f"{name.capitalize()} interval net" + ("" if current else " (last)")
        super().__init__(engine, entry_id, device)
        self.entity_id = f"sensor.{name}_interval_net_wh" if current else f"sensor.{name}_interval_last_net_wh"

    def _value(self) -> tuple[float, dict] | None:
        assert self.engine.emdata is not None
        acc = self.engine.emdata.accounting
        if not self.current:
            return acc.last(self.component)
        if not acc.rec[self.component] and acc.last_seen is None:
            return None
        live = EMDATA_LIVE_POWER.get(self.channel)
        return acc.current(self.component, self.engine.now(), self.engine.num(live) if live else None)

    @property
    def native_value(self) -> float | None:
        v = self._value()
        return None if v is None else v[0]

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        v = self._value()
        return None if v is None else v[1]
