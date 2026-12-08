"""Settings shown as number entities (setting_entities.py)."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import HouseEnergyConfigEntry
from .setting_entities import entities


async def async_setup_entry(hass: HomeAssistant, entry: HouseEnergyConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities(entities(entry.runtime_data.settings, entry.entry_id, "number"))
