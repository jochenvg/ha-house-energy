"""The integration in a test Home Assistant: setup, energy balance, allocation, shadow comparison, no writes."""

from datetime import datetime, timedelta

import pytest
from homeassistant import config_entries
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events, async_fire_time_changed

from custom_components.house_energy.const import DOMAIN

START = datetime(2026, 12, 8, 13, 0, 5, tzinfo=dt_util.UTC)  # 13:00 Lisbon (UTC in winter): TOU discharge period
INTERVAL_START = "2026-12-08T13:00:00+00:00"
NEXT_START = "2026-12-08T13:15:00+00:00"


def seed(hass: HomeAssistant) -> None:
    s = hass.states.async_set
    # balance sources: 3 kW PV, 1.4 kW into the battery, 1 kW exported; house uses 500 W
    s("sensor.grid_shelly_energy_meter_power", "-1000")
    s("sensor.inverters_active_power", "1500")
    s("sensor.inverters_input_power", "3000")
    s("sensor.batteries_charge_discharge_power", "1400")
    # supply stack
    s("sensor.pv_expected_next_interval_wh", "750")
    s("sensor.batteries_tou_charging_and_discharging_periods", "2",
      {"Period 1": "00:00-08:00/1234567/+", "Period 2": "08:00-22:00/1234567/-", "Period 3": "22:00-00:00/1234567/+"})
    s("sensor.batteries_state_of_capacity", "80")
    s("number.batteries_end_of_discharge_soc", "5")
    s("sensor.batteries_rated_capacity", "6900")
    s("number.batteries_maximum_discharging_power", "3500")
    s("input_number.battery_round_trip_efficiency", "0.95")
    s("sensor.overload_level1_threshold", "20")
    s("sensor.grid_shelly_energy_meter_voltage", "230")
    s("input_number.price_surplus_eur_kwh", "0.06")
    s("sensor.energy_price_battery_delivered", "0.1186")
    s("sensor.energy_price_grid_next_interval", "0.1899")
    # allocator: the pool pump asks for solar, a bedroom AC asks for grid at a ceiling below the grid price
    s("input_boolean.pool_controller_enabled", "on")
    s("input_boolean.comfort_controller_enabled", "on")
    s("input_number.pool_price_ceiling", "0.12")
    s("input_number.load_priority_pool_pump", "7")
    s("input_number.load_priority_bedroom_1_ac", "4")
    s("switch.back_garden_pool_pump_power", "off")
    s("sensor.load_state_pool_pump", "x", {"key": "pool_pump", "data": {
        "links": {"control": "switch.back_garden_pool_pump_power", "power": "sensor.pool_pump_power"},
        "profile": {"peak_w": 145}, "request": {"controller": "pool", "want": True, "sources": ["pv"], "ceiling": 0.12}}})
    s("climate.bedroom_1_ac", "off")
    s("sensor.load_state_bedroom_1_ac", "x", {"key": "bedroom_1_ac", "data": {
        "links": {"control": "climate.bedroom_1_ac", "power_shared": "sensor.air_conditioner_shelly_energy_meter_power"},
        "profile": {"peak_w": 1200},
        "request": {"controller": "comfort", "want": True, "sources": ["grid"], "ceiling": 0.15}}})


async def setup(hass: HomeAssistant) -> MockConfigEntry:
    await hass.config.async_set_time_zone("Europe/Lisbon")  # as vv35; the harness defaults to US/Pacific
    entry = MockConfigEntry(domain=DOMAIN, title="House energy")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def tick(hass: HomeAssistant, freezer, seconds: int, step: int = 5) -> None:
    for _ in range(seconds // step):
        freezer.tick(timedelta(seconds=step))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()


async def test_config_flow_single_entry(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "single_instance_allowed"


async def test_shadow_run(hass: HomeAssistant, freezer) -> None:
    freezer.move_to(START)
    seed(hass)
    writes = async_capture_events(hass, "load_state_set")
    services = async_capture_events(hass, EVENT_CALL_SERVICE)
    entry = await setup(hass)

    alloc = hass.states.get("sensor.house_energy_allocator")
    assert alloc is not None and alloc.attributes["interval_start"] == INTERVAL_START
    grants = alloc.attributes["grants"]
    assert grants["pool_pump"]["state"] == "granted" and grants["pool_pump"]["fit_price"] == 0.06
    assert grants["bedroom_1_ac"]["state"] == "denied"  # grid at 0.1899 is above its 0.15 ceiling
    assert alloc.state == "1"

    stack = hass.states.get("sensor.house_energy_supply_stack")
    assert float(stack.state) == 0.06
    assert [t["source"] for t in stack.attributes["tranches"]] == ["pv", "battery", "grid"]

    # the pyscript allocator decided the same for this interval
    hass.states.async_set("sensor.energy_allocator", "1", {"interval_start": INTERVAL_START, "grants": {
        "pool_pump": {"state": "granted"}, "bedroom_1_ac": {"state": "denied"}}})
    await tick(hass, freezer, 5)
    agree = hass.states.get("sensor.house_energy_shadow_agreement")
    assert agree.state == "agree" and agree.attributes["intervals_agreeing"] == 1

    # cross the boundary: a new decision 10 s before 13:15, the balance closes 13:00-13:15
    await tick(hass, freezer, 900)
    alloc = hass.states.get("sensor.house_energy_allocator")
    assert alloc.attributes["interval_start"] == NEXT_START and alloc.attributes["why"] == "boundary"
    last = hass.states.get("sensor.house_energy_balance_last_interval")
    assert last.attributes["interval_start"] == INTERVAL_START
    assert last.attributes["partial"] is True  # started 5 s into the interval
    assert last.attributes["consumption"] == pytest.approx(500 * 895 / 3600, abs=1)
    assert float(last.state) == pytest.approx(2400 * 895 / 3600, abs=1)  # export 1000 + pv into battery 1400

    # pyscript disagrees for the new interval
    hass.states.async_set("sensor.energy_allocator", "0", {"interval_start": NEXT_START, "grants": {
        "pool_pump": {"state": "denied"}, "bedroom_1_ac": {"state": "denied"}}})
    await tick(hass, freezer, 5)
    agree = hass.states.get("sensor.house_energy_shadow_agreement")
    assert agree.state == "differ"
    assert agree.attributes["differences"] == {"pool_pump": {"ours": "granted", "pyscript": "denied"}}
    assert agree.attributes["intervals_compared"] == 2

    # a request change triggers a new decision for the current interval
    hass.states.async_set("sensor.load_state_bedroom_1_ac", "y", {"key": "bedroom_1_ac", "data": {"request": {"want": False}}})
    await tick(hass, freezer, 5)
    alloc = hass.states.get("sensor.house_energy_allocator")
    assert alloc.attributes["why"] == "request changed" and "bedroom_1_ac" not in alloc.attributes["grants"]

    # SHADOW: nothing was written, no service was called
    assert writes == []
    assert [e for e in services if e.data.get("domain") != "homeassistant"] == []

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_running_load_uses_measured_draw(hass: HomeAssistant, freezer) -> None:
    freezer.move_to(START)
    seed(hass)
    on_at = (START - timedelta(hours=1)).isoformat()
    hass.states.async_set("switch.back_garden_pool_pump_power", "on")
    hass.states.async_set("sensor.pool_pump_power", "120")
    hass.states.async_set("sensor.load_state_pool_pump", "x", {"key": "pool_pump", "data": {
        "links": {"control": "switch.back_garden_pool_pump_power", "power": "sensor.pool_pump_power"},
        "profile": {"peak_w": 145}, "start": {"by": "pool", "on_at": on_at},
        "request": {"controller": "pool", "want": True, "sources": ["pv"], "ceiling": 0.12}}})
    await setup(hass)
    await tick(hass, freezer, 900)
    g = hass.states.get("sensor.house_energy_allocator").attributes["grants"]["pool_pump"]
    assert g["need_wh"] == pytest.approx(120 / 4, abs=0.5)  # measured mean, not the 145 W peak
    a = hass.states.get("sensor.house_energy_allocator").attributes
    assert a["excluded_wh"] == pytest.approx(30, abs=0.5)
