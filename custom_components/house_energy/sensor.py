"""Sensors: the balance, supply stack, allocator, controllers, prices, battery cost, overload values, meter ingest and one
load-state sensor per managed device."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import EntityCategory, UnitOfElectricCurrent, UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import HouseEnergyConfigEntry
from .engine import Engine
from .entities import EngineEntity, add_entities, load_device, main_device
from .logic.devices import describe


class EngineSensor(EngineEntity, SensorEntity):
    def __init__(self, *a: Any, unit: str | None = None, device_class: SensorDeviceClass | None = None,
                 state_class: SensorStateClass | None = None, category: EntityCategory | None = None, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_state_class = state_class
        self._attr_entity_category = category

    @property
    def native_value(self) -> Any:
        return self._value(self.engine)


def _settlement_attrs(e: Engine) -> dict:
    s = e.house.settlement
    return {"last_interval": s.last_start, "last_source": s.last_source, "incomplete_intervals": s.incomplete,
            "settled": "net of each 15-minute interval"}


def _alloc_attrs(e: Engine) -> dict | None:
    a = e.allocation
    if a is None:
        return None
    return {**{k: v for k, v in a.items() if k != "stack"}}


def _interval_value(channel: str, last: bool):
    def value(e: Engine) -> float | None:
        acc = e.emdata.accounting
        comp = next((c for c, n in acc.channels.items() if n == channel), None)
        if comp is None:
            return None
        if last:
            r = acc.last(comp)
            return None if r is None else r[0]
        live = e.num(e.emdata.live_power.get(channel))
        return acc.current(comp, e.now(), live)[0]

    def attrs(e: Engine) -> dict | None:
        acc = e.emdata.accounting
        comp = next((c for c, n in acc.channels.items() if n == channel), None)
        if comp is None:
            return None
        if last:
            r = acc.last(comp)
            return None if r is None else r[1]
        return acc.current(comp, e.now(), e.num(e.emdata.live_power.get(channel)))[1]
    return value, attrs


async def async_setup_entry(hass: HomeAssistant, entry: HouseEnergyConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    e = entry.runtime_data
    eid, dev = entry.entry_id, main_device(entry.entry_id)
    price_unit = f"{hass.config.currency}/kWh"  # the Energy dashboard needs a currency per energy unit
    W = UnitOfEnergy.WATT_HOUR  # noqa: N806
    S = EngineSensor  # noqa: N806
    ents: list[SensorEntity] = []
    if e.ready:
        ents += [
            S(e, eid, "balance_now", "Energy balance (this interval)", dev, lambda e: e.balance.current().get("consumption"),
              lambda e: e.balance.current(), unit=W, device_class=SensorDeviceClass.ENERGY),
            S(e, eid, "balance_last", "Energy balance (last interval)", dev,
              lambda e: (e.balance.last or {}).get("consumption"), lambda e: e.balance.last, unit=W,
              device_class=SensorDeviceClass.ENERGY),
            S(e, eid, "supply_stack", "Supply stack: first price", dev, lambda e: e.stack[0], lambda e: e.stack[1]),
            S(e, eid, "allocator", "Allocator: granted loads", dev,
              lambda e: None if e.allocation is None else e.allocation["granted"], _alloc_attrs),
            S(e, eid, "billed_import", "Grid import, billed (15-min net)", dev, lambda e: round(e.house.settlement.import_kwh, 3),
              _settlement_attrs, unit=UnitOfEnergy.KILO_WATT_HOUR, device_class=SensorDeviceClass.ENERGY,
              state_class=SensorStateClass.TOTAL),
            S(e, eid, "credited_export", "Grid export, credited (15-min net)", dev,
              lambda e: round(e.house.settlement.export_kwh, 3), _settlement_attrs, unit=UnitOfEnergy.KILO_WATT_HOUR,
              device_class=SensorDeviceClass.ENERGY, state_class=SensorStateClass.TOTAL),
            S(e, eid, "billed_import_cost", "Grid import cost (15-min net)", dev, lambda e: round(e.house.settlement.cost, 2),
              _settlement_attrs, unit=hass.config.currency, device_class=SensorDeviceClass.MONETARY,
              state_class=SensorStateClass.TOTAL),
            S(e, eid, "credited_export_compensation", "Grid export compensation (15-min net)", dev,
              lambda e: round(e.house.settlement.compensation, 2), _settlement_attrs, unit=hass.config.currency,
              device_class=SensorDeviceClass.MONETARY, state_class=SensorStateClass.TOTAL),
            S(e, eid, "pv_production", "PV production (DC, before the battery)", dev,
              lambda e: round(e.house.production.total_kwh, 3),
              lambda e: {"last_interval": e.house.production.last_start, "counted_from": e.house.production.floor},
              unit=UnitOfEnergy.KILO_WATT_HOUR, device_class=SensorDeviceClass.ENERGY, state_class=SensorStateClass.TOTAL),
            S(e, eid, "pv_nowcast", "PV nowcast: next interval", dev, lambda e: e.nowcast.state,
              lambda e: e.nowcast.attributes, unit=W, device_class=SensorDeviceClass.ENERGY),
        ]
    ents += [
        S(e, eid, "devices", "Devices", dev, lambda e: len(e.devices),
          lambda e: {"graph": describe(e.devices, e.device_errors), "errors": e.device_errors,
                     "recent_actions": list(e.executor.recent)}, category=EntityCategory.DIAGNOSTIC),
        S(e, eid, "comfort", "Comfort controller", dev, lambda e: e.comfort.state, lambda e: e.comfort.attributes),
        S(e, eid, "schedule", "Scheduled loads controller", dev, lambda e: e.schedule.state, lambda e: e.schedule.attributes),
        S(e, eid, "planner", "Battery planner: target", dev, lambda e: e.solar.state, lambda e: e.solar.attributes, unit="%"),
    ]
    if e.house.has_prices:
        ents += [
            S(e, eid, "price_grid_now", "Price: grid now", dev, lambda e: e.house.grid_now()[0],
              lambda e: {"period": e.house.grid_now()[1]}, unit=price_unit),
            S(e, eid, "price_grid_next", "Price: grid next interval", dev, lambda e: e.house.grid_next()[0],
              lambda e: dict(zip(("period", "interval_start"), e.house.grid_next()[1:], strict=True)), unit=price_unit),
        ]
    if e.house.has_cost_model:
        ents += [
            S(e, eid, "price_battery_delivered", "Price: battery delivered", dev, lambda e: e.house.delivered(),
              unit=price_unit),
            S(e, eid, "battery_stored_energy_cost", "Battery: stored energy cost", dev,
              lambda e: e.house.cost.get("avg_cost"), lambda e: dict(e.house.cost)),
        ]
    if e.overload.measures:
        ents += [
            S(e, eid, "overload_import_current", "Overload: grid import current", dev, lambda e: e.overload.current,
              unit=UnitOfElectricCurrent.AMPERE, device_class=SensorDeviceClass.CURRENT,
              state_class=SensorStateClass.MEASUREMENT),
            S(e, eid, "overload_level1_threshold", "Overload: level 1 threshold", dev,
              lambda e: e.overload.thr.get("state"), lambda e: dict(e.overload.thr), unit=UnitOfElectricCurrent.AMPERE,
              device_class=SensorDeviceClass.CURRENT),
            S(e, eid, "overload_shed_plan", "Overload: running loads", dev, lambda e: e.overload.running,
              lambda e: {"plan": e.overload.plan}),
            S(e, eid, "overload_status", "Overload protection", dev,
              lambda e: "active" if e.overload.live else "measuring only", lambda e: e.overload.summary(),
              category=EntityCategory.DIAGNOSTIC),
        ]
    if e.emdata is not None:
        ents.append(S(e, eid, "meter_connection", "Meter ingest", dev,
                      lambda e: "connected" if e.emdata.connected else "disconnected", lambda e: dict(e.emdata.status),
                      category=EntityCategory.DIAGNOSTIC))
        for name in e.emdata.accounting.channels.values():
            for last in (False, True):
                v, a = _interval_value(name, last)
                ents.append(S(e, eid, f"meter_{name}_{'last' if last else 'now'}",
                              f"Meter {name}: net energy ({'last' if last else 'this'} interval)", dev, v, a, unit=W,
                              device_class=SensorDeviceClass.ENERGY))
    ents += [LoadStateSensor(e, eid, d.key, d.name) for d in e.devices.values() if d.role == "load"]
    add_entities(entry, async_add_entities, ents)


class LoadStateSensor(SensorEntity):
    """What is happening to a device: bars, start, stop, request, grant, overload, owner."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "Load state"

    def __init__(self, engine: Engine, entry_id: str, key: str, name: str) -> None:
        self.engine, self.key = engine, key
        self.device_key = key
        self._attr_unique_id = f"{entry_id}_load_state_{key}"
        self._attr_device_info = load_device(entry_id, key, name)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self.engine.loads.listen(self._changed))

    @callback
    def _changed(self, key: str) -> None:
        if key == self.key:
            self.async_write_ha_state()

    @property
    def native_value(self) -> datetime | None:
        return dt_util.parse_datetime(self.engine.loads.get(self.key).updated or "")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self.engine.loads.get(self.key).to_dict()
