"""Binary sensors: house occupancy, the load records' links health, overload protection (taken over from the YAML)."""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import HouseEnergyConfigEntry
from .const import device_info
from .takeover import LinksBrokenSensor, OccupancySensor, OverloadBinary, free


async def async_setup_entry(hass: HomeAssistant, entry: HouseEnergyConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    engine = entry.runtime_data
    device = device_info(entry.entry_id)
    entities: list[BinarySensorEntity] = []
    if engine.house.own_occupancy and free(hass, "binary_sensor.house_occupancy"):
        entities.append(OccupancySensor(engine, entry.entry_id, device))
    if engine.registry.owned and free(hass, "binary_sensor.load_state_links_broken"):
        entities.append(LinksBrokenSensor(engine, entry.entry_id, device))
    if engine.overload.mode == "live":
        entities += [OverloadBinary(engine, entry.entry_id, device, w) for w in
                     ("battery_soc_ok", "level1", "level2", "blind") if free(hass, f"binary_sensor.overload_{w}")]
    async_add_entities(entities)
