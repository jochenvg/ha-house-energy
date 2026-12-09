"""Services replacing the YAML scripts (packages/load_state.yaml, load_start.yaml, load_climate.yaml, pool.yaml):
house_energy.load_state_set, load_start, load_start_climate, load_stop_climate, pool_pump_start, pool_pump_stop,
pool_heat_start, pool_heat_stop; and house_seed (set the battery cost model / last activity).
Each waits for the sequence and returns its result."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN

if TYPE_CHECKING:
    from .engine import Engine

KEY = vol.Required("key")


def _engine(hass: HomeAssistant) -> Engine:
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        return entry.runtime_data
    raise HomeAssistantError("House energy is not loaded")


def _known(engine: Engine, key: str) -> None:
    if key not in engine.registry.keys:
        raise ServiceValidationError(f"Unknown load key: {key}")


async def _locked(engine: Engine, name: str, **data: Any) -> dict:
    a = engine.actions
    async with a._locks.setdefault(name, asyncio.Lock()):  # noqa: SLF001 - the same serialisation as run()
        return await getattr(a, name)(**data)


def async_setup_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, "load_start"):
        return

    async def load_state_set(call: ServiceCall) -> None:
        e = _engine(hass)
        key = call.data["key"]
        _known(e, key)
        nonce = f"service-{key}-{e.now()}"
        hass.bus.async_fire("load_state_set", {"key": key, "patch": dict(call.data["patch"]), "nonce": nonce})
        await asyncio.sleep(0)
        if e.registry.record(key).get("last_nonce") != nonce:
            raise HomeAssistantError("Write did not land")

    async def load_start(call: ServiceCall) -> ServiceResponse:
        e = _engine(hass)
        _known(e, call.data["key"])
        return e.actions.gate(call.data["key"], call.data["by"], call.data.get("reason", ""),
                              call.data.get("register", True))

    async def load_start_climate(call: ServiceCall) -> ServiceResponse:
        e = _engine(hass)
        _known(e, call.data["key"])
        return await _locked(e, "load_start_climate", **dict(call.data))

    async def load_stop_climate(call: ServiceCall) -> ServiceResponse:
        e = _engine(hass)
        _known(e, call.data["key"])
        return await _locked(e, "load_stop_climate", **dict(call.data))

    async def house_seed(call: ServiceCall) -> None:
        e = _engine(hass)
        activity = {"last_activity": call.data["last_activity"],
                    "last_activity_entity": call.data.get("last_activity_entity", "")} \
            if call.data.get("last_activity") else None
        e.house.seed(call.data.get("cost"), activity)

    def pool(name: str):  # noqa: ANN202
        async def handler(call: ServiceCall) -> ServiceResponse:
            return await _locked(_engine(hass), name, **dict(call.data))
        return handler

    opt = SupportsResponse.OPTIONAL
    hass.services.async_register(DOMAIN, "load_state_set", load_state_set,
                                 vol.Schema({KEY: cv.string, vol.Required("patch"): dict}))
    hass.services.async_register(DOMAIN, "load_start", load_start, vol.Schema({
        KEY: cv.string, vol.Required("by"): cv.string, vol.Optional("reason", default=""): cv.string,
        vol.Optional("register", default=True): cv.boolean}), supports_response=opt)
    hass.services.async_register(DOMAIN, "load_start_climate", load_start_climate, vol.Schema({
        KEY: cv.string, vol.Required("by"): cv.string, vol.Required("hvac_mode"): cv.string,
        vol.Optional("temperature"): vol.Coerce(float), vol.Optional("fan_mode"): cv.string,
        vol.Optional("reason", default=""): cv.string, vol.Optional("check_budget", default=True): cv.boolean}),
        supports_response=opt)
    hass.services.async_register(DOMAIN, "load_stop_climate", load_stop_climate, vol.Schema({
        KEY: cv.string, vol.Required("by"): cv.string, vol.Optional("reason", default=""): cv.string,
        vol.Optional("force", default=False): cv.boolean}), supports_response=opt)
    hass.services.async_register(DOMAIN, "house_seed", house_seed, vol.Schema({
        vol.Optional("cost"): dict, vol.Optional("last_activity"): cv.string,
        vol.Optional("last_activity_entity"): cv.string}))
    reason = {vol.Optional("reason"): cv.string}
    hass.services.async_register(DOMAIN, "pool_pump_start", pool("pool_pump_start"), vol.Schema(reason),
                                 supports_response=opt)
    hass.services.async_register(DOMAIN, "pool_pump_stop", pool("pool_pump_stop"), vol.Schema(reason),
                                 supports_response=opt)
    hass.services.async_register(DOMAIN, "pool_heat_stop", pool("pool_heat_stop"), vol.Schema(reason),
                                 supports_response=opt)
    hass.services.async_register(DOMAIN, "pool_heat_start", pool("pool_heat_start"), vol.Schema(
        {**reason, vol.Optional("target"): vol.Coerce(float)}), supports_response=opt)
