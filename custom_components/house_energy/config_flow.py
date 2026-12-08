"""Config flow: one entry. Options: the Shelly Pro 3EM EMData ingest and its database logging.

The database DSN holds a password: it is a password field, never shown back, and an empty answer keeps the stored one.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

from . import const as c


class HouseEnergyConfigFlow(ConfigFlow, domain=c.DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="House energy", data={})
        return self.async_show_form(step_id="user")

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return HouseEnergyOptionsFlow()


class HouseEnergyOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        current = dict(self.config_entry.options)
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {**current, **user_input}
            dsn = (user_input.get(c.OPT_DSN) or "").strip()
            data[c.OPT_DSN] = dsn or current.get(c.OPT_DSN, "")
            if data.get(c.OPT_LOGGING) and not data[c.OPT_DSN]:
                errors[c.OPT_DSN] = "dsn_required"
            else:
                return self.async_create_entry(data=data)
        schema = vol.Schema({
            vol.Required(c.OPT_EMDATA, default=current.get(c.OPT_EMDATA, False)): bool,
            vol.Required(c.OPT_HOST, default=current.get(c.OPT_HOST, c.DEFAULT_HOST)): str,
            vol.Required(c.OPT_DEVICE_ID, default=current.get(c.OPT_DEVICE_ID, c.DEFAULT_DEVICE_ID)): str,
            vol.Required(c.OPT_LOGGING, default=current.get(c.OPT_LOGGING, False)): bool,
            vol.Optional(c.OPT_DSN): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
        })
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors,
                                    description_placeholders={"dsn_set": "yes" if current.get(c.OPT_DSN) else "no"})
