"""Settings (setting_entities.py) and per-device fields (device_entities.py) shown as number entities."""

from __future__ import annotations

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import HouseEnergyConfigEntry
from .const import SIGNAL_DEVICES
from .device_entities import entities as device_entities
from .setting_entities import entities


async def async_setup_entry(hass: HomeAssistant, entry: HouseEnergyConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities(entities(entry.runtime_data.settings, entry.entry_id, "number"))
    added: set[str] = set()

    @callback
    def add_devices() -> None:  # the devices are seeded after the platforms, and can be added later in the flow
        new = [n for n in device_entities(entry, entry.runtime_data.devices) if n.unique_id not in added]
        added.update(n.unique_id for n in new)
        if new:
            async_add_entities(new)

    add_devices()
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_DEVICES, add_devices))
