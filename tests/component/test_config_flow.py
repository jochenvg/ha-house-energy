"""The config flow: the entry, the generated options (roles and parameters) and the device sub-entries."""

from homeassistant.config_entries import SOURCE_USER
from homeassistant.data_entry_flow import FlowResultType

from custom_components.house_energy import const as c
from tests.component.harness import setup_house


async def test_the_entry_is_created_empty(hass):
    r = await hass.config_entries.flow.async_init(c.DOMAIN, context={"source": SOURCE_USER})
    assert r["type"] is FlowResultType.FORM
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert r["options"] == {"roles": {}, "params": {}}
    r2 = await hass.config_entries.flow.async_init(c.DOMAIN, context={"source": SOURCE_USER})
    assert r2["type"] is FlowResultType.ABORT  # a single entry


async def test_the_options_menu_has_a_step_per_group(hass):
    entry, _, _ = await setup_house(hass)
    r = await hass.config_entries.options.async_init(entry.entry_id)
    assert r["type"] is FlowResultType.MENU
    assert set(r["menu_options"]) == {f"roles_{g}" for g in c.ROLE_GROUPS} | {f"params_{g}" for g in c.PARAM_GROUPS}


async def test_roles_are_saved_per_group_and_an_empty_role_is_removed(hass):
    entry, _, _ = await setup_house(hass, roles={"grid_current": "sensor.t_grid_current"})
    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"next_step_id": "roles_grid"})
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "roles_grid"
    assert {"grid_power", "grid_current", "grid_voltage"} <= set(r["data_schema"].schema and
                                                                 {str(k) for k in r["data_schema"].schema})
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"grid_power": "sensor.my_meter"})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    roles = entry.options["roles"]
    assert roles["grid_power"] == "sensor.my_meter" and "grid_current" not in roles  # cleared
    assert roles["battery_soc"] == "sensor.t_soc"  # other groups untouched


async def test_parameters_are_saved_with_their_types(hass):
    entry, _, _ = await setup_house(hass)
    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"next_step_id": "params_site"})
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"contracted_power_w": 6900.0, "day_start_hour": 7.0,
                                                                          "default_power_factor": 0.97})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    p = entry.options["params"]
    assert p["contracted_power_w"] == 6900 and isinstance(p["contracted_power_w"], int)
    assert p["day_start_hour"] == 7 and p["default_power_factor"] == 0.97
    await hass.async_block_till_done()
    assert entry.runtime_data.p.contracted_power_w == 6900  # the entry reloaded with them


async def test_a_device_is_added_through_the_sub_entry_flow(hass):
    entry, e, _ = await setup_house(hass, devices=[])
    flow = hass.config_entries.subentries
    r = await flow.async_init((entry.entry_id, "device"), context={"source": SOURCE_USER})
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "device"
    r = await flow.async_configure(r["flow_id"], {"name": "Garden pump", "role": "load", "entity": "switch.t_pump"})
    assert r["step_id"] == "load"
    r = await flow.async_configure(r["flow_id"], {"kind": "timed", "power_w": 500, "shed_step": 4})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    d = entry.runtime_data.devices["garden_pump"]
    assert d.entity == "switch.t_pump" and d.kind == "timed" and d.power_w == 500 and d.shed_step == 4


async def test_the_device_flow_checks_the_whole_set(hass):
    entry, _, _ = await setup_house(hass)
    flow = hass.config_entries.subentries
    r = await flow.async_init((entry.entry_id, "device"), context={"source": SOURCE_USER})
    r = await flow.async_configure(r["flow_id"], {"name": "Twin", "role": "load", "entity": "switch.t_pump"})
    assert r["type"] is FlowResultType.FORM and r["errors"] == {"entity": "duplicate_entity"}
    r = await flow.async_configure(r["flow_id"], {"name": "Pump", "role": "load", "entity": "switch.new"})
    assert r["errors"] == {"name": "duplicate_key"}
    r = await flow.async_configure(r["flow_id"], {"name": "Heater", "role": "load", "entity": "switch.new"})
    r = await flow.async_configure(r["flow_id"], {"kind": "thermal", "power_w": 900, "requires": ["pump"]})
    assert r["type"] is FlowResultType.CREATE_ENTRY  # a valid set is accepted
    await hass.async_block_till_done()
    assert entry.runtime_data.devices["heater"].requires == ("pump",)
