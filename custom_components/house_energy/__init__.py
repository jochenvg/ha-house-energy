"""House energy: energy balance, supply stack and allocator for the Portugal house (shadow mode).

This first version runs NEXT TO the pyscript allocator: it reads the same inputs, decides the same way and publishes its
own sensors (sensor.house_energy_*), but never acts. See README.md for the migration plan.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, Platform
from homeassistant.core import CoreState, Event, HomeAssistant

from .engine import Engine

PLATFORMS = [Platform.SENSOR]

type HouseEnergyConfigEntry = ConfigEntry[Engine]


async def async_setup_entry(hass: HomeAssistant, entry: HouseEnergyConfigEntry) -> bool:
    engine = Engine(hass)
    entry.runtime_data = engine
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if hass.state is CoreState.running:
        engine.start()
    else:  # wait for the source integrations (Huawei, Shelly, pyscript) so the first decision is not made on missing inputs
        async def _started(_event: Event) -> None:
            engine.start()

        entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _started))
    entry.async_on_unload(engine.stop)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: HouseEnergyConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
