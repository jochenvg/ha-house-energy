"""The settings as entities on the integration's devices: switch, number and select platforms."""

from __future__ import annotations

from typing import Any

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.components.select import SelectEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from .const import SIGNAL_SETTINGS
from .entities import load_device, main_device
from .settings import PRICE, Setting, SettingsStore


class _SettingEntity(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, store: SettingsStore, entry_id: str, setting: Setting, device_name: str | None) -> None:
        self.store, self.setting = store, setting
        self.device_key = setting.scope or None
        self._attr_unique_id = f"{entry_id}_setting_{setting.key}"
        self._attr_name = setting.name if device_name is None else setting.name.removeprefix(f"{device_name}: ")
        self._attr_icon = setting.icon
        self._attr_device_info = main_device(entry_id) if device_name is None else load_device(entry_id, setting.scope,
                                                                                                device_name)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_SETTINGS, self._updated))

    @callback
    def _updated(self) -> None:
        self.async_write_ha_state()

    def _set(self, value: Any) -> None:
        self.store.set(self.setting.key, value)
        self.async_write_ha_state()


class SettingSwitch(_SettingEntity, SwitchEntity):
    @property
    def is_on(self) -> bool:
        return bool(self.store.get(self.setting.key))

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._set(False)


class SettingNumber(_SettingEntity, NumberEntity):
    _attr_mode = NumberMode.BOX

    def __init__(self, *a: Any) -> None:
        super().__init__(*a)
        s = self.setting
        self._attr_native_min_value, self._attr_native_max_value, self._attr_native_step = s.lo, s.hi, s.step

    @property
    def native_unit_of_measurement(self) -> str | None:
        if self.setting.unit == PRICE:  # a price: the currency of the installation per kWh
            return f"{self.hass.config.currency}/kWh"
        return self.setting.unit

    @property
    def native_value(self) -> float:
        return float(self.store.get(self.setting.key))

    async def async_set_native_value(self, value: float) -> None:
        self._set(value)


class SettingSelect(_SettingEntity, SelectEntity):
    def __init__(self, *a: Any) -> None:
        super().__init__(*a)
        self._attr_options = list(self.setting.options)

    @property
    def current_option(self) -> str:
        return str(self.store.get(self.setting.key))

    async def async_select_option(self, option: str) -> None:
        self._set(option)


def entities(engine: Any, entry_id: str, kind: str) -> list[_SettingEntity]:
    cls = {"switch": SettingSwitch, "number": SettingNumber, "select": SettingSelect}[kind]
    out = []
    for s in engine.settings.defs.values():
        if s.kind == kind:
            name = None if not s.scope else engine.devices[s.scope].name
            out.append(cls(engine.settings, entry_id, s, name))
    return out
