"""Per-device numbers on the integration's device: a load's priority and a comfort load's setpoint offset.

They show and change the device's config sub-entry (the same fields as its reconfigure form), replacing the YAML helpers
input_number.load_priority_<key> and input_number.comfort_offset_<key>.
"""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .const import SIGNAL_DEVICES, device_info
from .logic.devices import Device


@dataclass(frozen=True)
class Field:
    name: str  # the sub-entry field
    label: str
    min: float
    max: float
    step: float
    unit: str | None
    icon: str
    applies: str  # "load" (every load) or "comfort" (comfort loads)


FIELDS = (
    Field("priority", "priority", 1, 10, 1, None, "mdi:sort-numeric-descending", "load"),
    Field("setpoint_offset", "setpoint offset", -2, 8, 0.5, "°C", "mdi:thermometer-plus", "comfort"),
)


def _applies(f: Field, d: Device) -> bool:
    return d.role == "load" and (f.applies == "load" or d.controller == f.applies)


class DeviceNumber(NumberEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX

    def __init__(self, entry: ConfigEntry, device: Device, f: Field) -> None:
        self.entry = entry
        self.subentry_id = device.id
        self.field = f
        self._attr_unique_id = f"{entry.entry_id}_device_{device.key}_{f.name}"
        self._attr_name = f"{device.name}: {f.label}"
        self._attr_icon = f.icon
        self._attr_native_min_value = f.min
        self._attr_native_max_value = f.max
        self._attr_native_step = f.step
        self._attr_native_unit_of_measurement = f.unit
        self._attr_device_info = device_info(entry.entry_id)
        self.entity_id = f"number.house_energy_{device.key}_{f.name}"

    @property
    def available(self) -> bool:
        return self.subentry_id in self.entry.subentries

    @property
    def native_value(self) -> float | None:
        sub = self.entry.subentries.get(self.subentry_id)
        if sub is None:
            return None
        v = Device.from_data(self.subentry_id, sub.data)
        return float(getattr(v, self.field.name))

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_DEVICES, self._updated))

    @callback
    def _updated(self) -> None:
        self.async_write_ha_state()

    async def async_set_native_value(self, value: float) -> None:
        sub = self.entry.subentries.get(self.subentry_id)
        if sub is None:
            return
        v = int(value) if self.field.name == "priority" else float(value)
        self.hass.config_entries.async_update_subentry(self.entry, sub, data={**sub.data, self.field.name: v})
        self.async_write_ha_state()


def entities(entry: ConfigEntry, devices: dict[str, Device]) -> list[DeviceNumber]:
    return [DeviceNumber(entry, d, f) for d in sorted(devices.values(), key=lambda d: d.key) for f in FIELDS
            if _applies(f, d)]
