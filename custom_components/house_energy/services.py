"""Services: start / stop a device through the safety gate, clear a bar, seed the learned state, export / import the
configuration."""

from __future__ import annotations

from typing import TYPE_CHECKING

import voluptuous as vol
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import ulid as ulid_util

from . import const as c
from .logic.devices import Device, validate

if TYPE_CHECKING:
    from .engine import Engine

KEY = vol.Required("key")


def _entry(hass: HomeAssistant):
    for entry in hass.config_entries.async_loaded_entries(c.DOMAIN):
        return entry
    raise HomeAssistantError("House energy is not loaded")


def _load(engine: Engine, key: str) -> None:
    d = engine.devices.get(key)
    if d is None or d.role != "load":
        raise ServiceValidationError(f"Unknown load: {key}")


def export_config(entry) -> dict:
    devices = []
    for s in entry.subentries.values():
        if s.subentry_type == c.SUBENTRY_TYPE:
            devices.append(dict(s.data))
    return {"roles": dict(entry.options.get(c.OPT_ROLES) or {}), "params": dict(entry.options.get(c.OPT_PARAMS) or {}),
            "devices": devices}


def async_import_config(hass: HomeAssistant, entry, config: dict) -> list[str]:
    """Replace roles, parameters and devices. Returns the problems found (nothing is changed when there are any)."""
    roles = {k: v for k, v in (config.get("roles") or {}).items() if v}
    problems = [f"unknown role {k}" for k in roles if k not in c.ROLE_BY_KEY]
    params = dict(config.get("params") or {})
    problems += [f"unknown parameter {k}" for k in params if k not in c.PARAM_BY_KEY]
    devices = [dict(d) for d in (config.get("devices") or [])]
    built: dict[str, Device] = {}
    for d in devices:
        if not d.get("key") or not d.get("name") or not d.get("entity"):
            problems.append(f"a device needs key, name and entity: {d}")
            continue
        built[d["key"]] = Device.from_data(d["key"], d)
    problems += [f"{i}: {e}" for i, e in validate(built)]
    if problems:
        return problems
    for sid in [s.subentry_id for s in entry.subentries.values() if s.subentry_type == c.SUBENTRY_TYPE]:
        hass.config_entries.async_remove_subentry(entry, sid)
    for d in devices:
        hass.config_entries.async_add_subentry(entry, ConfigSubentry(
            data=d, subentry_type=c.SUBENTRY_TYPE, title=d["name"], unique_id=d["key"], subentry_id=ulid_util.ulid_now()))
    hass.config_entries.async_update_entry(entry, options={**entry.options, c.OPT_ROLES: roles, c.OPT_PARAMS: params})
    return []


def async_setup_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(c.DOMAIN, "start_load"):
        return

    async def start_load(call: ServiceCall) -> ServiceResponse:
        e = _entry(hass).runtime_data
        _load(e, call.data["key"])
        data = dict(call.data)
        key = data.pop("key")
        if "hvac_mode" in data:
            data["mode"] = data.pop("hvac_mode")
        async with e.executor._start_lock:  # noqa: SLF001 - the same serialisation as the controllers
            return await e.executor.start(key, **data)

    async def stop_load(call: ServiceCall) -> ServiceResponse:
        e = _entry(hass).runtime_data
        _load(e, call.data["key"])
        async with e.executor._stop_lock:  # noqa: SLF001
            return await e.executor.stop(call.data["key"], call.data["by"], call.data.get("reason", ""),
                                         call.data.get("force", False))

    async def adopt_load(call: ServiceCall) -> ServiceResponse:
        e = _entry(hass).runtime_data
        _load(e, call.data["key"])
        return e.executor.adopt(call.data["key"], call.data["by"], call.data.get("reason", "adopted"))

    async def clear_bar(call: ServiceCall) -> None:
        e = _entry(hass).runtime_data
        _load(e, call.data["key"])
        e.loads.set_bar(call.data["key"], call.data["bar"], None)

    async def house_seed(call: ServiceCall) -> None:
        e = _entry(hass).runtime_data
        e.house.seed(cost=call.data.get("cost"),
                     activity={"last_activity": call.data.get("last_activity"),
                               "last_activity_entity": call.data.get("last_activity_entity")})

    async def backfill_billing(call: ServiceCall) -> ServiceResponse:
        from .backfill import async_backfill  # noqa: PLC0415

        return await async_backfill(hass, _entry(hass).runtime_data, call.data.get("since"), call.data["dry_run"],
                                    call.data.get("offpeak_hours"), call.data.get("prices"),
                                    call.data.get("reference"))

    async def backfill_production(call: ServiceCall) -> ServiceResponse:
        from .backfill import async_backfill_production  # noqa: PLC0415

        return await async_backfill_production(hass, _entry(hass).runtime_data, call.data.get("since"), call.data["dry_run"])

    async def export(call: ServiceCall) -> ServiceResponse:
        return export_config(_entry(hass))

    async def import_(call: ServiceCall) -> ServiceResponse:
        problems = async_import_config(hass, _entry(hass), dict(call.data["config"]))
        return {"ok": not problems, "problems": problems}

    reg = hass.services.async_register
    reg(c.DOMAIN, "start_load", start_load, supports_response=SupportsResponse.OPTIONAL, schema=vol.Schema({
        KEY: cv.string, vol.Required("by"): cv.string, vol.Optional("reason"): cv.string,
        vol.Optional("hvac_mode"): cv.string, vol.Optional("temperature"): vol.Coerce(float),
        vol.Optional("fan_mode"): cv.string, vol.Optional("check_budget"): cv.boolean}))
    reg(c.DOMAIN, "stop_load", stop_load, supports_response=SupportsResponse.OPTIONAL, schema=vol.Schema({
        KEY: cv.string, vol.Required("by"): cv.string, vol.Optional("reason"): cv.string, vol.Optional("force"): cv.boolean}))
    reg(c.DOMAIN, "adopt_load", adopt_load, supports_response=SupportsResponse.OPTIONAL, schema=vol.Schema({
        KEY: cv.string, vol.Required("by"): cv.string, vol.Optional("reason"): cv.string}))
    reg(c.DOMAIN, "clear_bar", clear_bar, schema=vol.Schema({KEY: cv.string, vol.Required("bar"): cv.string}))
    reg(c.DOMAIN, "house_seed", house_seed, schema=vol.Schema({
        vol.Optional("cost"): dict, vol.Optional("last_activity"): cv.string, vol.Optional("last_activity_entity"): cv.string}))
    reg(c.DOMAIN, "backfill_billing", backfill_billing, supports_response=SupportsResponse.ONLY, schema=vol.Schema({
        vol.Optional("since"): cv.datetime, vol.Optional("dry_run", default=True): cv.boolean,
        vol.Optional("offpeak_hours"): dict, vol.Optional("prices"): dict,
        vol.Optional("reference"): vol.Any(bool, dict)}))
    reg(c.DOMAIN, "backfill_production", backfill_production, supports_response=SupportsResponse.ONLY, schema=vol.Schema({
        vol.Optional("since"): cv.datetime, vol.Optional("dry_run", default=True): cv.boolean}))
    reg(c.DOMAIN, "export_config", export, supports_response=SupportsResponse.ONLY, schema=vol.Schema({}))
    reg(c.DOMAIN, "import_config", import_, supports_response=SupportsResponse.OPTIONAL,
        schema=vol.Schema({vol.Required("config"): dict}))
