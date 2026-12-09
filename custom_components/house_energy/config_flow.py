"""Config flow: one entry, an options menu (house inputs, grid meter EMData) and one sub-entry per device.

The database connection string holds a password: it lives in the entry data (not the options, which tools and the UI read
back), is set through Reconfigure as a password field and is never shown back.

Devices (sub-entries of type "device"): a managed load, a follower or a mains switch, with its requirements on other
devices (logic.devices). Every save checks the whole set: no dependency loops, a follower has exactly one leader, a
requirement must exist.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    ObjectSelector,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import const as c
from .logic.devices import CONTROLLERS, MAINS_POLICIES, ROLES, Device, validate
from .seed import SUBENTRY_TYPE, devices_of


class HouseEnergyConfigFlow(ConfigFlow, domain=c.DOMAIN):
    VERSION = 1
    MINOR_VERSION = 2  # 1.2: the database connection string moved from the options to the entry data

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="House energy", data={})
        return self.async_show_form(step_id="user")

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The database connection string: a secret, kept in the entry data (like an integration's password), never
        shown back. An empty answer keeps the stored one."""
        entry = self._get_reconfigure_entry()
        if user_input is not None:
            dsn = (user_input.get(c.OPT_DSN) or "").strip()
            if not dsn:
                return self.async_abort(reason="reconfigure_unchanged")
            return self.async_update_and_abort(entry, data_updates={c.OPT_DSN: dsn})  # the update listener reloads
        schema = vol.Schema({vol.Optional(c.OPT_DSN): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))})
        return self.async_show_form(step_id="reconfigure", data_schema=schema,
                                    description_placeholders={"dsn_set": "yes" if entry.data.get(c.OPT_DSN) else "no"})

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return HouseEnergyOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(cls, config_entry: ConfigEntry) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_TYPE: DeviceSubentryFlow}


# ------------------------------------------------------------------------------------------------------------------ options
class HouseEnergyOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="init", menu_options=["house", "meter"])

    async def async_step_house(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        current = dict(self.config_entry.options)
        if user_input is not None:
            return self.async_create_entry(data={**current, **user_input})
        schema = vol.Schema({
            vol.Required(c.OPT_OCCUPANCY, default=current.get(c.OPT_OCCUPANCY, c.DEFAULT_OCCUPANCY)):
                EntitySelector(EntitySelectorConfig(domain="binary_sensor")),
            vol.Required(c.OPT_OUTDOOR, default=current.get(c.OPT_OUTDOOR, c.DEFAULT_OUTDOOR)):
                EntitySelector(EntitySelectorConfig(domain="sensor", device_class="temperature")),
            vol.Required(c.OPT_WEATHER, default=current.get(c.OPT_WEATHER, c.DEFAULT_WEATHER)):
                EntitySelector(EntitySelectorConfig(domain="weather")),
            vol.Required(c.OPT_LIVE, default=current.get(c.OPT_LIVE, False)): bool,
            vol.Required(c.OPT_REGISTRY, default=current.get(c.OPT_REGISTRY, False)): bool,
            vol.Required(c.OPT_ACTIONS, default=current.get(c.OPT_ACTIONS, False)): bool,
            vol.Required(c.OPT_SETTINGS, default=current.get(c.OPT_SETTINGS, False)): bool,
            vol.Required(c.OPT_PRICES, default=current.get(c.OPT_PRICES, False)): bool,
            vol.Required(c.OPT_OWN_OCCUPANCY, default=current.get(c.OPT_OWN_OCCUPANCY, False)): bool,
            vol.Required(c.OPT_OVERLOAD, default=current.get(c.OPT_OVERLOAD, "off")): _select(c.OVERLOAD_MODES),
        })
        return self.async_show_form(step_id="house", data_schema=schema)

    async def async_step_meter(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        current = dict(self.config_entry.options)
        errors: dict[str, str] = {}
        has_dsn = bool(self.config_entry.data.get(c.OPT_DSN))
        if user_input is not None:
            data = {**current, **user_input}
            if data.get(c.OPT_LOGGING) and not has_dsn:
                errors[c.OPT_LOGGING] = "dsn_required"
            else:
                return self.async_create_entry(data=data)
        schema = vol.Schema({
            vol.Required(c.OPT_EMDATA, default=current.get(c.OPT_EMDATA, False)): bool,
            vol.Required(c.OPT_HOST, default=current.get(c.OPT_HOST, c.DEFAULT_HOST)): str,
            vol.Required(c.OPT_DEVICE_ID, default=current.get(c.OPT_DEVICE_ID, c.DEFAULT_DEVICE_ID)): str,
            vol.Required(c.OPT_LOGGING, default=current.get(c.OPT_LOGGING, False)): bool,
        })
        return self.async_show_form(step_id="meter", data_schema=schema, errors=errors,
                                    description_placeholders={"dsn_set": "yes" if has_dsn else "no"})


# ------------------------------------------------------------------------------------------------------------------ devices
def _select(options: list[str] | list[SelectOptionDict], *, multiple: bool = False, key: str | None = None) -> SelectSelector:
    cfg = SelectSelectorConfig(options=options, multiple=multiple, mode=SelectSelectorMode.DROPDOWN)
    if key:
        cfg["translation_key"] = key
    return SelectSelector(cfg)


def _number(lo: float, hi: float, step: float, unit: str | None = None) -> NumberSelector:
    cfg = NumberSelectorConfig(min=lo, max=hi, step=step, mode=NumberSelectorMode.BOX)
    if unit:
        cfg["unit_of_measurement"] = unit
    return NumberSelector(cfg)


def _sensor(multiple: bool = False) -> EntitySelector:
    return EntitySelector(EntitySelectorConfig(domain="sensor", multiple=multiple))


def _opt(key: str, current: dict[str, Any]) -> vol.Optional:
    """An optional field without a default: it shows the current value as a suggestion, so it can be cleared."""
    return vol.Optional(key)


class DeviceSubentryFlow(ConfigSubentryFlow):
    """Add or edit a device: first its name, role and entity, then the fields of that role."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    def _subentry_id(self) -> str | None:
        return self._reconfigure_subentry_id if self.source == "reconfigure" else None

    def _others(self) -> dict[str, Device]:
        own = self._subentry_id()
        return {k: d for k, d in devices_of(self._get_entry()).items() if k != own}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return await self.async_step_device(user_input)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        self.data = dict(self._get_reconfigure_subentry().data)
        return await self.async_step_device(user_input)

    async def async_step_device(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            entity = user_input["entity"]
            key = self.data.get("key") or entity.split(".", 1)[1]
            if any(d.entity == entity for d in self._others().values()):
                errors["entity"] = "duplicate_entity"
            elif self._subentry_id() is None and any(d.key == key for d in self._others().values()):
                errors["entity"] = "duplicate_key"
            else:
                self.data.update(user_input, key=key)
                return await getattr(self, f"async_step_{user_input['role']}")()
        d = self.data
        schema = vol.Schema({
            vol.Required("name", default=d.get("name", "")): str,
            vol.Required("role", default=d.get("role", "load")): _select(list(ROLES), key="role"),
            vol.Required("entity", default=d.get("entity")) if d.get("entity") else vol.Required("entity"):
                EntitySelector(EntitySelectorConfig(domain=["climate", "switch", "water_heater", "fan"])),
        })
        return self.async_show_form(step_id="device", data_schema=schema, errors=errors)

    def _device_options(self, roles: tuple[str, ...] = ROLES) -> list[SelectOptionDict]:
        return [SelectOptionDict(value=k, label=d.name) for k, d in sorted(self._others().items(), key=lambda x: x[1].name)
                if d.role in roles]

    def _requires_field(self) -> dict:
        return {vol.Optional("requires", default=list(self.data.get("requires") or [])):
                _select(self._device_options(), multiple=True)}

    async def _finish(self, step_id: str, schema: vol.Schema, user_input: dict[str, Any] | None) -> SubentryFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            # the first step's fields and this role's fields only: an optional field left empty, or a field of another
            # role (the role was changed), is dropped
            data = {k: self.data[k] for k in ("key", "name", "role", "entity")} | user_input
            for k in ("priority", "ready_after_s", "start_timeout_s", "stop_timeout_s"):
                if k in data:
                    data[k] = int(data[k])
            own = self._subentry_id() or "__new__"
            devices = {**self._others(), own: Device.from_data(own, data)}
            found = [e for i, e in validate(devices) if i == own or e == "cycle"]
            if found:
                errors["base"] = found[0]
            elif self.source == "reconfigure":
                return self.async_update_and_abort(self._get_entry(), self._get_reconfigure_subentry(), title=data["name"],
                                                   data=data)
            else:
                return self.async_create_entry(title=data["name"], data=data, unique_id=data["key"])
        shown = self.add_suggested_values_to_schema(schema, {**self.data, **(user_input or {})})
        return self.async_show_form(step_id=step_id, data_schema=shown,
                                    errors=errors)

    async def async_step_load(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        d = self.data
        schema = vol.Schema({
            vol.Required("controller", default=d.get("controller") or "comfort"): _select(list(CONTROLLERS), key="controller"),
            vol.Required("priority", default=d.get("priority", c.DEFAULT_PRIORITY)): _number(1, 10, 1),
            vol.Required("power_w", default=d.get("power_w", 1000)): _number(0, 10000, 10, "W"),
            _opt("power_sensor", d): _sensor(),
            _opt("shared_power_sensor", d): _sensor(),
            _opt("temperature_sensors", d): _sensor(multiple=True),
            vol.Optional("setpoint_offset", default=d.get("setpoint_offset", 0.0)): _number(-2, 8, 0.5, "°C"),
            **self._requires_field(),
            vol.Optional("ready_after_s", default=d.get("ready_after_s", 0)): _number(0, 3600, 1, "s"),
            vol.Optional("start_timeout_s", default=d.get("start_timeout_s", 60)): _number(0, 3600, 1, "s"),
            _opt("presets", d): ObjectSelector(),
            _opt("stop_sensor", d): _sensor(),
            vol.Optional("stop_below_w", default=d.get("stop_below_w", 1.0)): _number(0, 1000, 0.5, "W"),
            vol.Optional("stop_timeout_s", default=d.get("stop_timeout_s", 30)): _number(0, 3600, 1, "s"),
        })
        return await self._finish("load", schema, user_input)

    async def async_step_follower(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        d = self.data
        leaders = self._device_options(("load", "follower"))
        leader = vol.Required("follows", default=d.get("follows")) if d.get("follows") else vol.Required("follows")
        schema = vol.Schema({
            leader: _select(leaders),
            **self._requires_field(),
            vol.Optional("start_timeout_s", default=d.get("start_timeout_s", 60)): _number(0, 3600, 1, "s"),
            vol.Optional("stop_timeout_s", default=d.get("stop_timeout_s", 30)): _number(0, 3600, 1, "s"),
        })
        return await self._finish("follower", schema, user_input)

    async def async_step_mains(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        d = self.data
        schema = vol.Schema({
            vol.Required("mains_policy", default=d.get("mains_policy") or "with_dependents"):
                _select(list(MAINS_POLICIES), key="mains_policy"),
            vol.Optional("force_off_after_restore", default=d.get("force_off_after_restore", False)): BooleanSelector(),
            **self._requires_field(),
            vol.Optional("ready_after_s", default=d.get("ready_after_s", 0)): _number(0, 3600, 1, "s"),
            vol.Optional("start_timeout_s", default=d.get("start_timeout_s", 60)): _number(0, 3600, 1, "s"),
        })
        return await self._finish("mains", schema, user_input)
