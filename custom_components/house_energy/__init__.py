"""House energy: an energy manager for a house with solar, a battery and controllable loads.

Everything that describes an installation comes from the config entry: roles (which entity is the grid power, the battery
state of charge, ...), parameters (contracted power, PV array, delays, ...) and devices (config sub-entries: the loads,
followers and mains switches the integration may switch). See docs/DESIGN.md.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import CoreState, Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.start import async_at_started

from .const import DOMAIN, SUBENTRY_TYPE
from .engine import Engine
from .entities import link_devices
from .logic.devices import Device
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)
PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.NUMBER, Platform.SWITCH, Platform.SELECT]

type HouseEnergyConfigEntry = ConfigEntry[Engine]


def devices_of(entry: ConfigEntry) -> dict[str, Device]:
    """The user's devices (sub-entries) by key."""
    out = {}
    for s in entry.subentries.values():
        if s.subentry_type == SUBENTRY_TYPE:
            key = s.data.get("key") or s.unique_id or s.subentry_id
            out[key] = Device.from_data(key, s.data)
    return out


async def async_setup_entry(hass: HomeAssistant, entry: HouseEnergyConfigEntry) -> bool:
    engine = Engine(hass, entry)
    engine.set_devices(devices_of(entry))
    await engine.settings.async_load()
    await engine.loads.async_load(list(engine.devices))
    await engine.house.async_load()
    engine.build_meter()  # before the platforms: the meter's sensors exist only when it does
    entry.runtime_data = engine
    link_devices(hass, entry)
    async_setup_services(hass)
    entry.async_on_unload(entry.add_update_listener(_entry_updated))

    @callback
    def renamed(event: Event) -> None:
        _renamed(hass, entry, event)

    entry.async_on_unload(hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, renamed))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    async def _start(_hass: HomeAssistant | None = None) -> None:
        engine.start(entry)

    if hass.state is CoreState.running:
        await _start()
    else:  # wait for the source integrations so the first decision is not made on missing inputs
        entry.async_on_unload(async_at_started(hass, _start))
    entry.async_on_unload(engine.stop)
    return True


RELOAD_DELAY_S = 3


async def _entry_updated(hass: HomeAssistant, entry: HouseEnergyConfigEntry) -> None:
    """Options or devices changed: reload once (timers, entities and the devices are rebuilt). An import changes the
    entry many times in a row (one per device): the reload waits until the changes stop."""
    pending = hass.data.setdefault(DOMAIN, {})
    if (cancel := pending.pop(entry.entry_id, None)) is not None:
        cancel()

    async def reload(_now: Any) -> None:
        pending.pop(entry.entry_id, None)
        await hass.config_entries.async_reload(entry.entry_id)

    pending[entry.entry_id] = async_call_later(hass, RELOAD_DELAY_S, reload)


async def async_unload_entry(hass: HomeAssistant, entry: HouseEnergyConfigEntry) -> bool:
    if (cancel := hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)) is not None:
        cancel()
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        await entry.runtime_data.async_flush()
    return ok


def replace_entity(data: Any, old: str, new: str) -> Any:
    """`data` with the entity id `old` replaced by `new` wherever it stands (values and dictionary keys)."""
    if isinstance(data, str):
        return new if data == old else data
    if isinstance(data, list):
        return [replace_entity(x, old, new) for x in data]
    if isinstance(data, tuple):
        return tuple(replace_entity(x, old, new) for x in data)
    if isinstance(data, dict):
        return {replace_entity(k, old, new): replace_entity(v, old, new) for k, v in data.items()}
    return data


def _renamed(hass: HomeAssistant, entry: HouseEnergyConfigEntry, event: Event) -> None:
    """An entity was renamed: every role and device that pointed at it follows."""
    old, new = event.data.get("old_entity_id"), event.data.get("entity_id")
    if event.data.get("action") != "update" or not old or old == new:
        return
    options = replace_entity(dict(entry.options), old, new)
    subs = [(s, replace_entity(dict(s.data), old, new)) for s in entry.subentries.values()
            if replace_entity(dict(s.data), old, new) != dict(s.data)]
    if options == dict(entry.options) and not subs:
        return
    _LOGGER.info("Entity %s renamed %s: the configuration follows", old, new)
    for s, data in subs:
        hass.config_entries.async_update_subentry(entry, s, data=data)
    if options != dict(entry.options):
        hass.config_entries.async_update_entry(entry, options=options)
