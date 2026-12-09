"""The settings cutover (option own_settings): a fresh import, the controllers read the settings, helpers kept in step."""

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.house_energy.const import DOMAIN


async def test_own_settings_import_read_and_sync(hass: HomeAssistant, hass_storage) -> None:
    hass_storage["house_energy.settings"] = {"version": 1, "key": "house_energy.settings", "data": {
        "values": {"pool_heat_target": 20.0, "pool_heating": False}, "imported": {}}}  # stale: imported long ago
    hass.states.async_set("input_number.pool_heat_target", "28.5")
    hass.states.async_set("input_boolean.pool_heating", "on")
    hass.states.async_set("input_number.solar_forecast_correction", "1.0")
    sets = async_mock_service(hass, "input_number", "set_value")
    await hass.config.async_set_time_zone("Europe/Lisbon")
    entry = MockConfigEntry(domain=DOMAIN, title="House energy", options={"own_settings": True})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    e = entry.runtime_data
    assert e.settings.own and e.settings.get("pool_heat_target") == 28.5  # imported afresh
    assert e.num("input_number.pool_heat_target") == 28.5 and e.is_state("input_boolean.pool_heating", "on")

    hass.states.async_set("input_number.pool_heat_target", "27")  # changed on the helper (dashboard): taken
    await hass.async_block_till_done()
    assert e.settings.get("pool_heat_target") == 27.0

    e.call("input_number", "set_value", {"entity_id": "input_number.solar_forecast_correction", "value": 1.2})
    await hass.async_block_till_done()
    assert e.settings.get("solar_forecast_correction") == 1.2 and e.num("input_number.solar_forecast_correction") == 1.2
    assert sets[-1].data == {"entity_id": "input_number.solar_forecast_correction", "value": 1.2}  # the helper follows

    await hass.config_entries.async_unload(entry.entry_id)
    assert hass_storage["house_energy.settings"]["data"]["own"] is True


async def test_settings_added_after_the_cutover_are_imported_alone(hass: HomeAssistant, hass_storage) -> None:
    hass_storage["house_energy.settings"] = {"version": 1, "key": "house_energy.settings", "data": {
        "values": {"pool_heat_target": 20.0}, "imported": {}, "own": True}}
    hass.states.async_set("input_number.pool_heat_target", "28.5")  # owned: not imported again
    hass.states.async_set("input_boolean.comfort_controller_act", "off")  # new setting: imported
    hass.states.async_set("input_boolean.pool_controller_act", "on")
    pushed = async_mock_service(hass, "input_number", "set_value")
    await hass.config.async_set_time_zone("Europe/Lisbon")
    entry = MockConfigEntry(domain=DOMAIN, title="House energy", options={"own_settings": True})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    st = entry.runtime_data.settings
    assert st.get("pool_heat_target") == 20.0 and st.get("comfort_act") is False and st.get("pool_act") is True
    assert not entry.runtime_data.acting("comfort")
    assert pushed[0].data == {"entity_id": "input_number.pool_heat_target", "value": 20.0}  # the helper is corrected
