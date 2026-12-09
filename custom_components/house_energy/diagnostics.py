"""Diagnostics: the configuration (no secrets), the devices with their dependency order and errors, the settings."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.core import HomeAssistant

from . import HouseEnergyConfigEntry
from .const import OPT_DSN
from .logic.devices import start_order, stop_order


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: HouseEnergyConfigEntry) -> dict[str, Any]:
    e = entry.runtime_data
    ok = not e.device_errors
    return {
        "options": dict(entry.options),
        "data": {k: ("**redacted**" if k == OPT_DSN else v) for k, v in entry.data.items()},
        "devices": {d.name: {**asdict(d), "start_order": start_order(e.devices, k) if ok else None,
                             "stop_order": stop_order(e.devices, k) if ok else None} for k, d in e.devices.items()},
        "device_errors": e.device_errors,
        "settings": e.settings.values,
        "config_problems": e.config_problems(),
    }
