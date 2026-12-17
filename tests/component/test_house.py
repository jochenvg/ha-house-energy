"""Prices, the battery cost model, occupancy and the seed service."""

from datetime import timedelta

from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from homeassistant.util import dt as dt_util

from custom_components.house_energy.const import DOMAIN
from tests.component.harness import setup_house

PRICE_ROLES = {"offpeak_schedule": "binary_sensor.t_offpeak", "battery_total_charge": "sensor.t_tc",
               "battery_total_discharge": "sensor.t_td", "battery_energy": "sensor.t_be"}


def price_states(offpeak="on", flips_in=3):
    return {"binary_sensor.t_offpeak": (offpeak, {"next_event": (dt_util.now() + timedelta(hours=flips_in)).isoformat()}),
            "sensor.t_tc": "100", "sensor.t_td": "80", "sensor.t_be": "5900"}


async def test_prices_come_from_the_schedule_and_the_settings(hass):
    _, e, _ = await setup_house(hass, roles=PRICE_ROLES, states=price_states(),
                                settings={"price_offpeak": 0.11, "price_peak": 0.19})
    assert e.house.grid_now() == (0.11, "offpeak")
    price, period, _ = e.house.grid_next()
    assert (price, period) == (0.11, "offpeak")
    from custom_components.house_energy.logic.prices import next_interval_start

    flip = next_interval_start(dt_util.now()) - timedelta(seconds=1)
    hass.states.async_set("binary_sensor.t_offpeak", "on", {"next_event": flip.isoformat()})
    assert e.house.grid_next()[:2] == (0.19, "peak")  # the schedule flips before the next quarter-hour is over
    hass.states.async_set("binary_sensor.t_offpeak", "off")
    assert e.house.grid_now() == (0.19, "peak")


async def test_the_next_interval_before_midnight_stays_off_peak_with_a_two_block_schedule(hass, freezer):
    """22:00-24:00 and 00:00-08:00: the schedule's next_event is 00:00 at 23:50 although the state does not change."""
    from homeassistant.core import ServiceCall, SupportsResponse

    block = [{"from": "00:00:00", "to": "08:00:00"}, {"from": "22:00:00", "to": "23:59:59.999999"}]
    days = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

    async def get_schedule(call: ServiceCall) -> dict:
        return {call.data["entity_id"]: {d: block for d in days}}

    hass.services.async_register("schedule", "get_schedule", get_schedule, supports_response=SupportsResponse.ONLY)
    freezer.move_to("2026-12-16 23:50:00+00:00")
    states = price_states()
    states["schedule.t_vazio"] = ("on", {"next_event": "2026-12-17T00:00:00+00:00"})
    _, e, _ = await setup_house(hass, roles={**PRICE_ROLES, "offpeak_schedule": "schedule.t_vazio"}, states=states,
                                settings={"price_offpeak": 0.11, "price_peak": 0.19})
    assert e.house.week is not None
    assert e.house.grid_now() == (0.11, "offpeak")
    assert e.house.grid_next()[:2] == (0.11, "offpeak")  # 00:00 is off-peak
    freezer.move_to("2026-12-17 07:50:00+00:00")  # the real change at 08:00
    hass.states.async_set("schedule.t_vazio", "on", {"next_event": "2026-12-17T08:00:00+00:00"})
    assert e.house.grid_next()[:2] == (0.19, "peak")


async def test_the_battery_cost_model_runs_per_interval(hass):
    _, e, _ = await setup_house(hass, roles=PRICE_ROLES, states=price_states(), settings={
        "battery_round_trip_efficiency": 0.81, "price_offpeak": 0.1099})
    prev = {"avg_cost": 0.1, "stored_kwh": 5.0, "cost_eur": 0.5, "total_charge": 99.0, "total_discharge": 80.0,
            "price_at_boundary": 0.1099, "updated_at": (dt_util.now() - timedelta(minutes=15)).isoformat()}
    await hass.services.async_call(DOMAIN, "house_seed", {"cost": prev}, blocking=True)
    assert e.house.delivered() == round(0.1 / 0.9, 4)
    e.house.interval_done("t1", 1.0)  # 1 kWh charged, all of it from the grid
    c = e.house.cost
    assert c["last_interval"] == "t1" and c["last_charge_kwh"] == 1.0 and c["last_grid_part_kwh"] == 1.0
    assert c["avg_cost"] == round((0.5 + 0.1099) / (5 + 0.9), 4)
    hass.states.async_set("sensor.t_tc", "100")
    uid = next(x.unique_id for x in er.async_entries_for_config_entry(er.async_get(hass), e.entry.entry_id)
               if x.unique_id.endswith("battery_stored_energy_cost"))
    ent = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, uid)
    assert float(hass.states.get(ent).state) == c["avg_cost"]


async def test_without_the_counters_there_is_no_cost_model(hass):
    _, e, _ = await setup_house(hass, roles={"offpeak_schedule": "binary_sensor.t_offpeak"}, states=price_states())
    assert e.house.has_prices and not e.house.has_cost_model
    e.house.interval_done("t1", 1.0)
    assert e.house.cost == {}
    assert e.battery_price() == round(0.10 / (0.9 ** 0.5), 4)  # the stack still has a battery price


async def test_occupancy_from_labelled_sources_and_the_manual_setting(hass):
    label = lr.async_get(hass).async_create("occupancy_source")
    reg = er.async_get(hass)
    door = reg.async_get_or_create("binary_sensor", "test", "door", suggested_object_id="t_door")
    reg.async_update_entity(door.entity_id, labels={label.label_id})
    _, e, _ = await setup_house(hass, states={door.entity_id: "off"})
    assert e.house.sources == [door.entity_id]
    e.house.activity = {"last_activity": (dt_util.now() - timedelta(hours=30)).isoformat()}
    assert e.house.occupied() is False  # 30 h ago: past the default 24 h
    hass.states.async_set(door.entity_id, "unavailable")
    hass.states.async_set(door.entity_id, "on")  # from unavailable: does not count
    await hass.async_block_till_done()
    assert e.house.occupied() is False
    hass.states.async_set(door.entity_id, "off")
    await hass.async_block_till_done()
    assert e.house.occupied() is True and e.house.activity["last_activity_entity"] == door.entity_id
    e.house.activity = {"last_activity": (dt_util.now() - timedelta(hours=30)).isoformat()}
    assert e.house.occupied() is False
    e.settings.set("house_occupied", True)
    assert e.house.occupied() is True


async def test_the_hold_time_and_the_label_are_parameters(hass):
    label = lr.async_get(hass).async_create("presence")
    reg = er.async_get(hass)
    door = reg.async_get_or_create("binary_sensor", "test", "door2", suggested_object_id="t_door2")
    reg.async_update_entity(door.entity_id, labels={label.label_id})
    _, e, _ = await setup_house(hass, params={"occupancy_label": "Presence", "occupied_hold_h": 2},
                                states={door.entity_id: "off"})
    assert e.house.sources == [door.entity_id]
    e.house.activity = {"last_activity": (dt_util.now() - timedelta(hours=3)).isoformat()}
    assert e.house.occupied() is False
    e.house.activity = {"last_activity": (dt_util.now() - timedelta(hours=1)).isoformat()}
    assert e.house.occupied() is True


async def test_seed_sets_the_last_activity(hass):
    _, e, _ = await setup_house(hass)
    old = (dt_util.now() - timedelta(hours=30)).isoformat()
    await hass.services.async_call(DOMAIN, "house_seed", {"last_activity": old, "last_activity_entity": "x.y"},
                                   blocking=True)
    assert e.house.activity == {"last_activity": old, "last_activity_entity": "x.y"}
    assert e.house.occupied() is False


async def test_the_meter_channel_is_looked_up_by_its_configured_name(hass):
    from types import SimpleNamespace

    from custom_components.house_energy.logic.emdata import IntervalAccounting

    _, e, _ = await setup_house(hass)
    assert e.meter_last("grid") is None  # no ingest
    acc = IntervalAccounting(channels={"em1data:2": "grid", "em1data:1": "ac"})
    e.emdata = SimpleNamespace(accounting=acc)
    assert e.meter_last("grid") is None and e.meter_last("nothing") is None  # no finished interval yet
    acc.finalize("em1data:2", 1_796_774_400)
    net, attrs = e.meter_last("grid")
    assert attrs["interval_start"].startswith("20") and net == 0.0
    e._annotate({"interval_start": attrs["interval_start"]})  # must not raise
    e._interval_closed()
    e.emdata = None  # the stand-in has no connection to close


BILLED = "sensor.house_energy_grid_import_billed_15_min_net"
CREDITED = "sensor.house_energy_grid_export_credited_15_min_net"


async def test_the_billing_sensors_count_the_net_of_each_quarter_hour(hass):
    _, e, _ = await setup_house(hass)
    derived = [{"interval_start": "2026-12-10T10:00:00+00:00", "grid_net": 600.0, "partial": False},
               {"interval_start": "2026-12-10T10:15:00+00:00", "grid_net": -1500.0, "partial": False}]
    e.house.settle([], derived)
    await hass.async_block_till_done()
    assert float(hass.states.get(BILLED).state) == 0.6 and float(hass.states.get(CREDITED).state) == 1.5
    s = hass.states.get(BILLED)
    assert s.attributes["state_class"] == "total" and s.attributes["unit_of_measurement"] == "kWh"
    assert s.attributes["last_interval"] == "2026-12-10T10:15:00+00:00"
    # the meter later reports the first quarter-hour completely: its figure replaces the derived one
    e.house.settle([{"start": "2026-12-10T10:00:00+00:00", "net_wh": -200.0, "complete": True}], derived)
    await hass.async_block_till_done()
    assert float(hass.states.get(BILLED).state) == 0.0 and float(hass.states.get(CREDITED).state) == 1.7


async def test_the_billing_totals_survive_a_restart(hass):
    _, e, _ = await setup_house(hass)
    e.house.settle([{"start": "2026-12-10T10:00:00+00:00", "net_wh": 900.0, "complete": True}], [])
    await e.house.async_flush()
    from custom_components.house_energy.house import House

    again = House(e)
    await again.async_load()
    assert again.settlement.import_kwh == 0.9 and again.settlement.last_start == "2026-12-10T10:00:00+00:00"


async def test_the_meter_ingest_sensors_exist_when_the_meter_is_configured(hass):
    from unittest.mock import patch

    params = {"emdata_enabled": True, "emdata_host": "10.0.0.9", "emdata_device_id": "shelly1",
              "emdata_channels": "em1data:0=grid"}
    with patch("custom_components.house_energy.emdata.EmDataIngest.start"):
        _, e, _ = await setup_house(hass, params=params)
    assert e.emdata is not None
    for eid in ("sensor.house_energy_meter_ingest", "sensor.house_energy_meter_grid_net_energy_this_interval",
                "sensor.house_energy_meter_grid_net_energy_last_interval"):
        assert hass.states.get(eid) is not None, eid


async def test_prices_carry_the_installations_currency_per_kwh(hass):
    _, e, _ = await setup_house(hass, roles=PRICE_ROLES, states=price_states())
    await hass.async_block_till_done()
    cur = hass.config.currency
    assert hass.states.get("sensor.house_energy_price_grid_now").attributes["unit_of_measurement"] == f"{cur}/kWh"
    assert hass.states.get("sensor.house_energy_price_grid_next_interval").attributes["unit_of_measurement"] == f"{cur}/kWh"
    assert hass.states.get("number.house_energy_price_surplus_solar_sold").attributes["unit_of_measurement"] == f"{cur}/kWh"


COST = "sensor.house_energy_grid_import_cost_15_min_net"
COMPENSATION = "sensor.house_energy_grid_export_compensation_15_min_net"


async def test_the_cost_sensors_price_each_quarter_hour_at_the_prices_it_began_with(hass):
    _, e, _ = await setup_house(hass, settings={"price_peak": 0.2, "price_surplus": 0.05})
    e.house.price_log["2026-12-10T10:00:00+00:00"] = (0.2, 0.05)
    e.house.price_log["2026-12-10T10:15:00+00:00"] = (0.1, 0.05)
    derived = [{"interval_start": "2026-12-10T10:00:00+00:00", "grid_net": 1000.0, "partial": False},
               {"interval_start": "2026-12-10T10:15:00+00:00", "grid_net": -2000.0, "partial": False}]
    e.house.settle([], derived)
    await hass.async_block_till_done()
    assert float(hass.states.get(COST).state) == 0.2 and float(hass.states.get(COMPENSATION).state) == 0.1
    s = hass.states.get(COST)
    assert s.attributes["unit_of_measurement"] == hass.config.currency and s.attributes["device_class"] == "monetary"
    assert s.attributes["state_class"] == "total"


async def test_the_pv_production_sensor_adds_up_the_finished_quarter_hours(hass):
    _, e, _ = await setup_house(hass)
    e.house.settle_production([{"interval_start": "2026-12-10T12:00:00+00:00", "pv_dc": 1200.0},
                               {"interval_start": "2026-12-10T12:15:00+00:00", "pv_dc": 1300.0}])
    await hass.async_block_till_done()
    s = hass.states.get("sensor.house_energy_pv_production_dc_before_the_battery")
    assert float(s.state) == 2.5 and s.attributes["state_class"] == "total" and s.attributes["unit_of_measurement"] == "kWh"
    await e.house.async_flush()
    from custom_components.house_energy.house import House

    again = House(e)
    await again.async_load()
    assert again.production.total_kwh == 2.5
