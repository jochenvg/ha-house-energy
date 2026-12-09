"""House energy: energy balance, supply stack, allocator and controllers for the Portugal house, and the grid meter's EMData.

The allocator and controllers run NEXT TO pyscript (shadow): they read the same inputs, decide the same way and publish
their own sensors (sensor.house_energy_*), but never act. The EMData ingest (options) owns the WebSocket connection to the
Shelly Pro 3EM, the quarter-hour net sensors and the database logging. Devices are config sub-entries (with their
dependencies); day-to-day settings are switch/number/select entities stored by the integration. See README.md.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.start import async_at_started

from .const import OPT_DSN, SIGNAL_SETTINGS
from .engine import Engine
from .seed import async_seed, devices_of
from .services import async_setup_services

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.NUMBER, Platform.SWITCH, Platform.SELECT]

type HouseEnergyConfigEntry = ConfigEntry[Engine]


async def async_setup_entry(hass: HomeAssistant, entry: HouseEnergyConfigEntry) -> bool:
    engine = Engine(hass, dict(entry.options), entry.data.get(OPT_DSN))
    await engine.settings.async_load()
    await engine.registry.async_load()
    await engine.house.async_load()
    engine.set_devices(devices_of(entry))
    entry.runtime_data = engine
    async_setup_services(hass)
    entry.async_on_unload(entry.add_update_listener(_entry_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    async def _start() -> None:
        if engine.own_settings:  # the cutover (once: a fresh import from the helpers), then keep them in step
            await engine.settings.async_take_over()
            engine.settings.start_sync()
            async_dispatcher_send(hass, SIGNAL_SETTINGS)
        engine.start(entry)
        # once Home Assistant runs, the YAML helpers have their states: import them (first time only) and add the house's
        # devices when there are none yet
        if engine.settings.needs_import:
            await engine.settings.async_import()
            async_dispatcher_send(hass, SIGNAL_SETTINGS)
        engine.seeding = True  # the devices are added one by one: do not check (and warn about) a partial set
        try:
            async_seed(hass, entry)
        finally:
            engine.seeding = False
        engine.set_devices(devices_of(entry))

    if hass.state is CoreState.running:
        await _start()
    else:  # wait for the source integrations (Huawei, Shelly, pyscript) so the first decision is not made on missing inputs
        async def _started(_hass: HomeAssistant) -> None:
            await _start()

        entry.async_on_unload(async_at_started(hass, _started))  # its unsubscribe is safe after it fired
    entry.async_on_unload(engine.stop)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """1.1 -> 1.2: move the database connection string out of the options (read back by tools) into the entry data."""
    if entry.version > 1:
        return False
    if entry.minor_version < 2:
        options = dict(entry.options)
        dsn = options.pop(OPT_DSN, None)
        data = {**entry.data, **({OPT_DSN: dsn} if dsn else {})}
        hass.config_entries.async_update_entry(entry, data=data, options=options, minor_version=2)
    return True


async def _entry_updated(hass: HomeAssistant, entry: HouseEnergyConfigEntry) -> None:
    """Options changed: reload. Only the devices (sub-entries) or data changed: take the new devices, no reload."""
    engine = entry.runtime_data
    if dict(entry.options) != engine.options or entry.data.get(OPT_DSN) != engine.dsn:
        await hass.config_entries.async_reload(entry.entry_id)
    elif not engine.seeding:
        engine.set_devices(devices_of(entry))


async def async_unload_entry(hass: HomeAssistant, entry: HouseEnergyConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    await entry.runtime_data.settings.async_flush()
    await entry.runtime_data.registry.async_flush()
    await entry.runtime_data.house.async_flush()
    if ok and entry.runtime_data.emdata is not None:
        await entry.runtime_data.emdata.async_close()
    return ok
