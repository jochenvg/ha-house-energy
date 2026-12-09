"""Devices as config sub-entries (seeded from the house, edited in the flow) and the settings entities."""

from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.house_energy.const import DOMAIN
from custom_components.house_energy.logic.devices import start_order, stop_order
from custom_components.house_energy.seed import HOUSE

PUMP = "switch.back_garden_pool_pump_power"


async def setup(hass: HomeAssistant, helpers: bool = True) -> MockConfigEntry:
    await hass.config.async_set_time_zone("Europe/Lisbon")
    if helpers:
        hass.states.async_set("input_number.load_priority_pool_pump", "7")
        hass.states.async_set("input_number.load_priority_pool_heat_pump", "1")
        hass.states.async_set("input_number.comfort_offset_bedroom_4_ac", "1.5")
        hass.states.async_set("input_number.pool_heat_target", "29.5")
        hass.states.async_set("input_boolean.pool_heating", "on")
        hass.states.async_set("input_select.pool_heat_sources", "Solar + battery")
        hass.states.async_set("input_number.overload_level2_a", "99")  # out of range: clamped
    entry = MockConfigEntry(domain=DOMAIN, title="House energy")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def by_key(entry: MockConfigEntry) -> dict:
    return {s.unique_id: s for s in entry.subentries.values()}


async def test_seeded_devices_and_order(hass: HomeAssistant, caplog) -> None:
    entry = await setup(hass)
    assert "inconsistent" not in caplog.text  # no warning about the partial set while seeding
    subs = by_key(entry)
    assert set(subs) == {d["key"] for d in HOUSE} and entry.data["seeded"]
    assert subs["pool_pump"].data["priority"] == 7 and subs["pool_heat_pump"].data["priority"] == 1
    assert subs["bedroom_1_ac"].data["priority"] == 5  # no helper: default
    assert subs["bedroom_4_ac"].data["setpoint_offset"] == 1.5
    engine = entry.runtime_data
    assert engine.device_errors == [] and len(engine.devices) == len(HOUSE)
    name = {i: d.name for i, d in engine.devices.items()}
    hp = subs["pool_heat_pump"].subentry_id
    assert [name[i] for i in start_order(engine.devices, hp)] == [
        "Pool pump mains", "Pool pump", "Pool heat pump mains", "Pool heat pump"]
    pump = subs["pool_pump"].subentry_id
    order = [name[i] for i in stop_order(engine.devices, pump)]
    assert set(order[:2]) == {"Pool heat pump", "Pool pH/ORP"} and order[2:] == ["Pool pump"]
    # the dependency graph by name, for people
    st = hass.states.get("sensor.house_energy_devices")
    assert st.state == str(len(HOUSE)) and st.attributes["consistent"] is True
    dep = st.attributes["dependencies"]
    assert dep["Pool heat pump"]["requires"] == ["Pool pump", "Pool heat pump mains"]
    assert dep["Pool pump"]["followers"] == ["Pool pH/ORP"] and dep["Bedroom 4 AC mains"]["required_by"] == ["Bedroom 4 AC"]
    # a restart does not seed again
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert len(entry.subentries) == len(HOUSE)


async def test_settings_imported_once_and_editable(hass: HomeAssistant) -> None:
    entry = await setup(hass)
    assert hass.states.get("number.house_energy_pool_heat_target").state == "29.5"
    assert hass.states.get("switch.house_energy_pool_heating").state == "on"
    assert hass.states.get("select.house_energy_pool_heat_sources").state == "Solar + battery"
    assert hass.states.get("number.house_energy_overload_level2_a").state == "40.0"
    assert hass.states.get("number.house_energy_comfort_vacant_heat_target").state == "16.0"  # no helper: default
    assert hass.states.get("number.house_energy_pool_heat_target").attributes["imported_from"] == "input_number.pool_heat_target"
    await hass.services.async_call("number", "set_value", {"entity_id": "number.house_energy_pool_heat_target", "value": 27},
                                   blocking=True)
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.house_energy_pool_heating"}, blocking=True)
    hass.states.async_set("input_number.pool_heat_target", "31")  # the helper changes: no second import
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("number.house_energy_pool_heat_target").state == "27.0"
    assert hass.states.get("switch.house_energy_pool_heating").state == "off"


async def test_house_options_feed_the_controllers(hass: HomeAssistant) -> None:
    entry = await setup(hass)
    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"next_step_id": "house"})
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "house"
    r = await hass.config_entries.options.async_configure(r["flow_id"], {
        "occupancy_sensor": "binary_sensor.someone_home", "outdoor_temperature_sensor": "sensor.outside",
        "weather_entity": "weather.home"})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.runtime_data.occupancy == "binary_sensor.someone_home"
    assert entry.runtime_data.outdoor == "sensor.outside"


async def flow(hass, entry, source=SOURCE_USER, subentry_id=None):
    ctx = {"source": source} | ({"subentry_id": subentry_id} if subentry_id else {})
    return await hass.config_entries.subentries.async_init((entry.entry_id, "device"), context=ctx)


async def test_add_a_device_with_requirements(hass: HomeAssistant) -> None:
    entry = await setup(hass)
    subs = by_key(entry)
    r = await flow(hass, entry)
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "device"
    r = await hass.config_entries.subentries.async_configure(r["flow_id"], {
        "name": "Pool light", "role": "load", "entity": "switch.pool_light"})
    assert r["step_id"] == "load"
    r = await hass.config_entries.subentries.async_configure(r["flow_id"], {
        "controller": "pool", "priority": 3, "power_w": 50, "requires": [subs["pool_pump"].subentry_id]})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    new = by_key(entry)["pool_light"]
    assert new.data["priority"] == 3 and isinstance(new.data["priority"], int)
    engine = entry.runtime_data
    assert new.subentry_id in engine.devices  # taken over without a reload
    assert "Pool light" in [engine.devices[i].name for i in stop_order(engine.devices, subs["pool_pump"].subentry_id)]


async def test_flow_refuses_loops_and_duplicates(hass: HomeAssistant) -> None:
    entry = await setup(hass)
    subs = by_key(entry)
    r = await flow(hass, entry)
    r = await hass.config_entries.subentries.async_configure(r["flow_id"], {"name": "x", "role": "load", "entity": PUMP})
    assert r["errors"] == {"entity": "duplicate_entity"}
    # the pump mains may not require the heat pump: heat pump -> pump -> pump mains -> heat pump
    r = await flow(hass, entry, SOURCE_RECONFIGURE, subs["pool_pump_mains"].subentry_id)
    r = await hass.config_entries.subentries.async_configure(r["flow_id"], {
        "name": "Pool pump mains", "role": "mains", "entity": "switch.pool_pump_mains"})
    assert r["step_id"] == "mains"
    r = await hass.config_entries.subentries.async_configure(r["flow_id"], {
        "mains_policy": "keep_on", "requires": [subs["pool_heat_pump"].subentry_id]})
    assert r["type"] is FlowResultType.FORM and r["errors"] == {"base": "cycle"}
    r = await hass.config_entries.subentries.async_configure(r["flow_id"], {"mains_policy": "with_dependents", "requires": []})
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "reconfigure_successful"
    assert by_key(entry)["pool_pump_mains"].data["mains_policy"] == "with_dependents"


async def test_removing_a_requirement_raises_a_repair(hass: HomeAssistant) -> None:
    entry = await setup(hass)
    hass.config_entries.async_remove_subentry(entry, by_key(entry)["pool_pump_mains"].subentry_id)
    await hass.async_block_till_done()
    assert ("Pool pump", "unknown_requirement") in [(entry.runtime_data.devices[i].name, e)
                                                     for i, e in entry.runtime_data.device_errors]
    assert ir.async_get(hass).async_get_issue(DOMAIN, "devices_invalid") is not None


async def test_device_numbers_edit_the_subentries_and_the_engine_reads_them(hass: HomeAssistant) -> None:
    entry = await setup(hass)
    engine = entry.runtime_data
    assert hass.states.get("number.house_energy_pool_pump_priority").state == "7.0"
    assert hass.states.get("number.house_energy_bedroom_4_ac_setpoint_offset").state == "1.5"
    assert hass.states.get("number.house_energy_pool_pump_setpoint_offset") is None  # comfort loads only
    assert engine.priority("pool_pump") == 7 and engine.setpoint_offset("bedroom_4_ac") == 1.5
    hass.states.async_set("input_number.load_priority_pool_pump", "2")  # the old helper no longer counts
    assert engine.priority("pool_pump") == 7
    await hass.services.async_call("number", "set_value", {"entity_id": "number.house_energy_pool_pump_priority",
                                                           "value": 9}, blocking=True)
    await hass.async_block_till_done()
    assert by_key(entry)["pool_pump"].data["priority"] == 9 and engine.priority("pool_pump") == 9
    await hass.services.async_call("number", "set_value", {"entity_id": "number.house_energy_bedroom_4_ac_setpoint_offset",
                                                           "value": 2.5}, blocking=True)
    await hass.async_block_till_done()
    assert engine.setpoint_offset("bedroom_4_ac") == 2.5
    assert hass.states.get("number.house_energy_bedroom_4_ac_setpoint_offset").state == "2.5"
