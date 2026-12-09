"""Binary sensors: occupancy, overload levels, configuration problems."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import HouseEnergyConfigEntry
from .entities import EngineEntity, add_entities, main_device


class EngineBinary(EngineEntity, BinarySensorEntity):
    def __init__(self, *a: Any, device_class: BinarySensorDeviceClass | None = None,
                 category: EntityCategory | None = None, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self._attr_device_class = device_class
        self._attr_entity_category = category

    @property
    def is_on(self) -> bool:
        return bool(self._value(self.engine))


async def async_setup_entry(hass: HomeAssistant, entry: HouseEnergyConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    e = entry.runtime_data
    eid, dev = entry.entry_id, main_device(entry.entry_id)
    B = EngineBinary  # noqa: N806
    ents = [
        B(e, eid, "occupancy", "House occupancy", dev, lambda e: e.house.occupied(),
          lambda e: {**e.house.activity, "manual": e.house.manual(), "sources": len(e.house.sources)},
          device_class=BinarySensorDeviceClass.OCCUPANCY),
        B(e, eid, "config_problem", "Configuration problem", dev, lambda e: bool(e.config_problems()),
          lambda e: {"problems": e.config_problems()}, device_class=BinarySensorDeviceClass.PROBLEM,
          category=EntityCategory.DIAGNOSTIC),
    ]
    if e.overload.measures:
        ents += [
            B(e, eid, "overload_battery_ok", "Overload: battery available", dev, lambda e: e.overload.soc_ok),
            B(e, eid, "overload_level1", "Overload: level 1", dev, lambda e: e.overload.level1,
              device_class=BinarySensorDeviceClass.PROBLEM),
            B(e, eid, "overload_level2", "Overload: level 2", dev, lambda e: e.overload.level2,
              device_class=BinarySensorDeviceClass.PROBLEM),
            B(e, eid, "overload_blind", "Overload: meter blind", dev, lambda e: e.overload.blind,
              device_class=BinarySensorDeviceClass.PROBLEM),
        ]
    add_entities(entry, async_add_entities, ents)
