"""Diagnostics: the devices with their dependency order, consistency errors and the settings (no secrets)."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.core import HomeAssistant

from . import HouseEnergyConfigEntry
from .const import OPT_DSN
from .logic.devices import start_order, stop_order


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: HouseEnergyConfigEntry) -> dict[str, Any]:
    engine = entry.runtime_data
    devs = engine.devices
    name = {i: d.name for i, d in devs.items()}
    ok = not engine.device_errors
    return {
        "options": dict(entry.options),
        "data": {k: ("**redacted**" if k == OPT_DSN else v) for k, v in entry.data.items()},
        "devices": {d.name: {**asdict(d),
                             "start_order": [name.get(i, i) for i in start_order(devs, i)] if ok else None,
                             "stop_order": [name.get(i, i) for i in stop_order(devs, i)] if ok else None}
                    for i, d in devs.items()},
        "device_errors": [(name.get(i, i), e) for i, e in engine.device_errors],
        "settings": engine.settings.values,
        "settings_imported_from": engine.settings.imported,
    }
