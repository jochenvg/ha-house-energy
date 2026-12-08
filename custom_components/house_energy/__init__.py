"""House energy: energy balance, supply stack and allocator for the Portugal house, and the grid meter's EMData.

The allocator runs NEXT TO the pyscript allocator (shadow): it reads the same inputs, decides the same way and publishes its
own sensors (sensor.house_energy_*), but never acts. The EMData ingest (options) replaces pyscript's shelly_ingest: it owns
the WebSocket connection to the Shelly Pro 3EM, the quarter-hour net sensors and the database logging. See README.md.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, Platform
from homeassistant.core import CoreState, Event, HomeAssistant

from .engine import Engine

PLATFORMS = [Platform.SENSOR]

type HouseEnergyConfigEntry = ConfigEntry[Engine]


async def async_setup_entry(hass: HomeAssistant, entry: HouseEnergyConfigEntry) -> bool:
    engine = Engine(hass, dict(entry.options))
    entry.runtime_data = engine
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if hass.state is CoreState.running:
        engine.start(entry)
    else:  # wait for the source integrations (Huawei, Shelly, pyscript) so the first decision is not made on missing inputs
        async def _started(_event: Event) -> None:
            engine.start(entry)

        entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _started))
    entry.async_on_unload(engine.stop)
    entry.async_on_unload(entry.add_update_listener(_options_updated))
    return True


async def _options_updated(hass: HomeAssistant, entry: HouseEnergyConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: HouseEnergyConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok and entry.runtime_data.emdata is not None:
        await entry.runtime_data.emdata.async_close()
    return ok
