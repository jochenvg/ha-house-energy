"""Config flow: one entry, an options menu (roles by group, parameters by group) and one sub-entry per device.

The options menu is generated from the tables in const.py (ROLES, PARAMS), so adding a role or a parameter there adds it to
the UI. The database connection string holds a password: it lives in the entry data (not the options, which tools and the
UI read back), is set through Reconfigure as a password field and is never shown back.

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
from homeassistant.util import slugify

from . import const as c
from . import devices_of
from .logic.devices import AFTER_OVERLOAD, KINDS, MAINS_POLICIES, ROLES, Device, validate


def _select(options: list[str] | list[SelectOptionDict], *, multiple: bool = False, key: str | None = None) -> SelectSelector:
    cfg: dict[str, Any] = {"options": options, "multiple": multiple, "mode": SelectSelectorMode.DROPDOWN}
    if key:
        cfg["translation_key"] = key
    return SelectSelector(SelectSelectorConfig(**cfg))


def _number(lo: float, hi: float, step: float, unit: str | None = None) -> NumberSelector:
    cfg: dict[str, Any] = {"min": lo, "max": hi, "step": step, "mode": NumberSelectorMode.BOX}
    if unit:
        cfg["unit_of_measurement"] = unit
    return NumberSelector(NumberSelectorConfig(**cfg))


def _sensor(multiple: bool = False) -> EntitySelector:
    return EntitySelector(EntitySelectorConfig(domain=["sensor", "input_number", "number"], multiple=multiple))


def _opt(key: str, current: dict[str, Any]) -> vol.Optional:
    return vol.Optional(key, description={"suggested_value": current.get(key)})


class HouseEnergyConfigFlow(ConfigFlow, domain=c.DOMAIN):
    VERSION = 2

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="House energy", data={}, options={c.OPT_ROLES: {}, c.OPT_PARAMS: {}})
        return self.async_show_form(step_id="user")

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The database connection string: a secret, kept in the entry data, never shown back. An empty answer keeps the
        stored one."""
        entry = self._get_reconfigure_entry()
        if user_input is not None:
            dsn = (user_input.get(c.OPT_DSN) or "").strip()
            if not dsn:
                return self.async_abort(reason="reconfigure_unchanged")
            return self.async_update_and_abort(entry, data_updates={c.OPT_DSN: dsn})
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
        return {c.SUBENTRY_TYPE: DeviceSubentryFlow}


# ------------------------------------------------------------------------------------------------------------------ options
def _param_selector(p: c.Param):
    if p.kind == "bool":
        return BooleanSelector()
    if p.kind == "text":
        return TextSelector(TextSelectorConfig(multiline="channels" in p.key or "live_power" in p.key))
    return _number(p.lo, p.hi, p.step, p.unit)


def _cast(p: c.Param, v: Any) -> Any:
    if p.kind == "bool":
        return bool(v)
    if p.kind == "text":
        return str(v or "")
    return int(v) if isinstance(p.default, int) and float(v).is_integer() else float(v)


class HouseEnergyOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="init", menu_options=[f"roles_{g}" for g in c.ROLE_GROUPS]
                                    + [f"params_{g}" for g in c.PARAM_GROUPS])

    async def _roles(self, group: str, user_input: dict[str, Any] | None) -> ConfigFlowResult:
        opts = dict(self.config_entry.options)
        roles = dict(opts.get(c.OPT_ROLES) or {})
        mine = [r for r in c.ROLES if r.group == group]
        if user_input is not None:
            for r in mine:
                roles.pop(r.key, None)
            roles.update({k: v for k, v in user_input.items() if v})
            return self.async_create_entry(data={**opts, c.OPT_ROLES: roles})
        schema = vol.Schema({
            (vol.Required if r.required else vol.Optional)(r.key, description={"suggested_value": roles.get(r.key)}):
                EntitySelector(EntitySelectorConfig(domain=list(r.domains))) for r in mine})
        return self.async_show_form(step_id=f"roles_{group}", data_schema=schema)

    async def _params(self, group: str, user_input: dict[str, Any] | None) -> ConfigFlowResult:
        opts = dict(self.config_entry.options)
        values = dict(opts.get(c.OPT_PARAMS) or {})
        mine = [p for p in c.PARAMS if p.group == group]
        if user_input is not None:
            for p in mine:
                if p.key in user_input:
                    values[p.key] = _cast(p, user_input[p.key])
            return self.async_create_entry(data={**opts, c.OPT_PARAMS: values})
        schema = vol.Schema({vol.Optional(p.key, description={"suggested_value": values.get(p.key, p.default)}):
                             _param_selector(p) for p in mine})
        return self.async_show_form(step_id=f"params_{group}", data_schema=schema)


def _role_step(group: str):
    async def step(self: HouseEnergyOptionsFlow, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._roles(group, user_input)
    return step


def _param_step(group: str):
    async def step(self: HouseEnergyOptionsFlow, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._params(group, user_input)
    return step


for _g in c.ROLE_GROUPS:
    setattr(HouseEnergyOptionsFlow, f"async_step_roles_{_g}", _role_step(_g))
for _g in c.PARAM_GROUPS:
    setattr(HouseEnergyOptionsFlow, f"async_step_params_{_g}", _param_step(_g))


# ------------------------------------------------------------------------------------------------------------------ devices
class DeviceSubentryFlow(ConfigSubentryFlow):
    """Add or edit a device: first its name, role and entity, then the fields of that role."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    def _subentry_id(self) -> str | None:
        return self._reconfigure_subentry_id if self.source == "reconfigure" else None

    def _others(self) -> dict[str, Device]:
        own = self.data.get("key") if self._subentry_id() else None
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
            key = self.data.get("key") or slugify(user_input["name"])
            if not key or key == c.GRID_CHARGE_KEY:
                errors["name"] = "bad_name"
            elif any(d.entity == entity for d in self._others().values()):
                errors["entity"] = "duplicate_entity"
            elif self._subentry_id() is None and key in self._others():
                errors["name"] = "duplicate_key"
            else:
                self.data.update(user_input, key=key)
                return await getattr(self, f"async_step_{user_input['role']}")()
        d = self.data
        schema = vol.Schema({
            vol.Required("name", default=d.get("name", "")): str,
            vol.Required("role", default=d.get("role", "load")): _select(list(ROLES), key="role"),
            vol.Required("entity", default=d.get("entity")) if d.get("entity") else vol.Required("entity"):
                EntitySelector(EntitySelectorConfig(domain=["climate", "switch", "input_boolean", "fan", "water_heater"])),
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
            data = {k: self.data[k] for k in ("key", "name", "role", "entity")} | user_input
            for k in ("shed_step", "ready_after_s", "start_timeout_s", "stop_timeout_s"):
                if k in data:
                    data[k] = int(data[k])
            devices = {**self._others(), data["key"]: Device.from_data(data["key"], data)}
            found = [e for i, e in validate(devices) if i == data["key"] or e == "cycle"]
            if found:
                errors["base"] = found[0]
            elif self.source == "reconfigure":
                return self.async_update_and_abort(self._get_entry(), self._get_reconfigure_subentry(), title=data["name"],
                                                   data=data)
            else:
                return self.async_create_entry(title=data["name"], data=data, unique_id=data["key"])
        shown = self.add_suggested_values_to_schema(schema, {**self.data, **(user_input or {})})
        return self.async_show_form(step_id=step_id, data_schema=shown, errors=errors)

    async def async_step_load(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        d = self.data
        schema = vol.Schema({
            vol.Required("kind", default=d.get("kind") or "climate"): _select(list(KINDS), key="kind"),
            vol.Required("power_w", default=d.get("power_w", 1000)): _number(1, 50000, 10, "W"),
            vol.Optional("typical_w", default=d.get("typical_w", 0)): _number(0, 50000, 10, "W"),
            _opt("power_sensor", d): _sensor(),
            _opt("shared_power_sensor", d): _sensor(),
            _opt("temperature_sensors", d): _sensor(multiple=True),
            vol.Required("shed_step", default=d.get("shed_step", 5)): _number(1, 99, 1),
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
            vol.Required("after_overload", default=d.get("after_overload") or "leave_off"):
                _select(list(AFTER_OVERLOAD), key="after_overload"),
            **self._requires_field(),
            vol.Optional("ready_after_s", default=d.get("ready_after_s", 0)): _number(0, 3600, 1, "s"),
            vol.Optional("start_timeout_s", default=d.get("start_timeout_s", 60)): _number(0, 3600, 1, "s"),
        })
        return await self._finish("mains", schema, user_input)
