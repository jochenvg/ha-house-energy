"""The settings (settings.SETTINGS) as entities on the integration's device: switch, number and select platforms."""

from __future__ import annotations

from typing import Any

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.components.select import SelectEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from .const import SIGNAL_SETTINGS, device_info
from .settings import NAMES, SETTINGS, Setting, SettingsStore


class _SettingEntity(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG
    platform_domain = ""

    def __init__(self, store: SettingsStore, entry_id: str, setting: Setting) -> None:
        self.store = store
        self.setting = setting
        self._attr_unique_id = f"{entry_id}_setting_{setting.key}"
        self._attr_name = NAMES[setting.key]
        self._attr_icon = setting.icon
        self._attr_device_info = device_info(entry_id)
        self.entity_id = f"{self.platform_domain}.house_energy_{setting.key}"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"imported_from": self.store.imported.get(self.setting.key)}

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_SETTINGS, self._updated))

    @callback
    def _updated(self) -> None:
        self.async_write_ha_state()

    def _set(self, value: Any) -> None:
        self.store.set(self.setting.key, value)
        self.async_write_ha_state()


class SettingSwitch(_SettingEntity, SwitchEntity):
    platform_domain = "switch"

    @property
    def is_on(self) -> bool:
        return bool(self.store.get(self.setting.key))

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._set(False)


class SettingNumber(_SettingEntity, NumberEntity):
    platform_domain = "number"
    _attr_mode = NumberMode.BOX

    def __init__(self, store: SettingsStore, entry_id: str, setting: Setting) -> None:
        super().__init__(store, entry_id, setting)
        self._attr_native_min_value = setting.min
        self._attr_native_max_value = setting.max
        self._attr_native_step = setting.step
        self._attr_native_unit_of_measurement = setting.unit

    @property
    def native_value(self) -> float:
        return float(self.store.get(self.setting.key))

    async def async_set_native_value(self, value: float) -> None:
        self._set(value)


class SettingSelect(_SettingEntity, SelectEntity):
    platform_domain = "select"

    def __init__(self, store: SettingsStore, entry_id: str, setting: Setting) -> None:
        super().__init__(store, entry_id, setting)
        self._attr_options = list(setting.options)

    @property
    def current_option(self) -> str:
        return str(self.store.get(self.setting.key))

    async def async_select_option(self, option: str) -> None:
        self._set(option)


CLASSES = {"switch": SettingSwitch, "number": SettingNumber, "select": SettingSelect}


def entities(store: SettingsStore, entry_id: str, kind: str) -> list[_SettingEntity]:
    return [CLASSES[kind](store, entry_id, s) for s in SETTINGS if s.kind == kind]
