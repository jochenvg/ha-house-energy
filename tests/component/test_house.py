"""Prices, the battery cost model, occupancy, the links check and the services that replaced the YAML scripts."""

from datetime import timedelta

from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, mock_restore_cache

from custom_components.house_energy.const import DOMAIN

COST = "sensor.battery_stored_energy_cost"


async def start(hass: HomeAssistant, **options):
    await hass.config.async_set_time_zone("Europe/Lisbon")
    entry = MockConfigEntry(domain=DOMAIN, title="House energy", options=options)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry.runtime_data


def prices(hass: HomeAssistant, vazio: str = "on") -> None:
    s = hass.states.async_set
    s("input_number.price_vazio_eur_kwh", "0.1099")
    s("input_number.price_fora_vazio_eur_kwh", "0.1899")
    s("input_number.price_surplus_eur_kwh", "0.06")
    s("input_number.battery_round_trip_efficiency", "0.81")
    s("schedule.tariff_vazio", vazio, {"next_event": (dt_util.now() + timedelta(hours=3)).isoformat()})
    s("sensor.batteries_total_charge", "100")
    s("sensor.batteries_total_discharge", "80")
    s("sensor.batteries_energy", "5000")


async def test_prices_published_and_the_cost_model_runs(hass: HomeAssistant) -> None:
    prices(hass)
    prev = {"avg_cost": 0.1, "stored_kwh": 5.0, "cost_eur": 0.5, "total_charge": 99.0, "total_discharge": 80.0,
            "price_at_boundary": 0.1099, "updated_at": (dt_util.now() - timedelta(minutes=15)).isoformat()}
    mock_restore_cache(hass, [State(COST, "0.1", prev)])
    e = await start(hass, own_prices=True)
    assert hass.states.get("sensor.energy_price_grid_now").state == "0.1099"
    assert hass.states.get("sensor.energy_price_grid_now").attributes["period"] == "vazio"
    assert hass.states.get("sensor.energy_price_grid_next_interval").attributes["period"] == "vazio"
    assert float(hass.states.get(COST).state) == 0.1  # taken from the restored YAML sensor
    assert hass.states.get("sensor.energy_price_battery_delivered").state == str(round(0.1 / 0.9, 4))
    hass.states.async_set("sensor.batteries_energy", "5900")
    hass.states.async_set("sensor.grid_interval_last_net_wh", "300", {"interval_start": "t1", "import_wh": 1000})
    await hass.async_block_till_done()
    c = e.house.cost
    assert c["last_interval"] == "t1" and c["last_charge_kwh"] == 1.0 and c["last_grid_part_kwh"] == 1.0
    assert c["avg_cost"] == round((0.5 + 0.1099) / (5 + 0.9), 4)
    assert float(hass.states.get(COST).state) == c["avg_cost"]
    hass.states.async_set("sensor.grid_interval_last_net_wh", "310", {"interval_start": "t1", "import_wh": 1000})
    await hass.async_block_till_done()
    assert e.house.cost == c  # the same interval: no second update


async def test_prices_off_copies_the_yaml_cost_model(hass: HomeAssistant) -> None:
    prices(hass)
    e = await start(hass)
    assert hass.states.get("sensor.energy_price_grid_now") is None
    hass.states.async_set(COST, "0.12", {"avg_cost": 0.12, "stored_kwh": 4, "updated_at": "2026-12-09T00:00:00+00:00"})
    await hass.async_block_till_done()
    assert e.house.cost["avg_cost"] == 0.12


async def test_price_entity_still_held_by_the_yaml_is_not_taken(hass: HomeAssistant) -> None:
    prices(hass)
    er.async_get(hass).async_get_or_create("sensor", "template", "energy_price_grid_now",
                                          suggested_object_id="energy_price_grid_now")
    await start(hass, own_prices=True)
    assert hass.states.get("sensor.energy_price_grid_next_interval") is not None
    ent = er.async_get(hass).async_get("sensor.energy_price_grid_now")
    assert ent.platform == "template"


async def test_occupancy_from_labelled_sources(hass: HomeAssistant) -> None:
    reg = er.async_get(hass)
    label = lr.async_get(hass).async_create("occupancy_source")
    door = reg.async_get_or_create("binary_sensor", "test", "door", suggested_object_id="front_door")
    reg.async_update_entity(door.entity_id, labels={label.label_id})
    hass.states.async_set(door.entity_id, "off")
    old = (dt_util.now() - timedelta(hours=30)).isoformat()
    mock_restore_cache(hass, [State("binary_sensor.house_occupancy", "on", {"last_activity": old})])
    e = await start(hass, own_occupancy=True)
    assert e.house.sources == [door.entity_id]
    assert hass.states.get("binary_sensor.house_occupancy").state == "off"  # 30 h ago
    hass.states.async_set(door.entity_id, "unavailable")
    hass.states.async_set(door.entity_id, "on")  # from unavailable: does not count
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.house_occupancy").state == "off"
    hass.states.async_set(door.entity_id, "off")
    await hass.async_block_till_done()
    st = hass.states.get("binary_sensor.house_occupancy")
    assert st.state == "on" and st.attributes["last_activity_entity"] == door.entity_id


async def test_links_check_and_services(hass: HomeAssistant, hass_storage) -> None:
    hass_storage["house_energy.loads"] = {"version": 1, "key": "house_energy.loads", "data": {"records": {
        "bedroom_1_ac": {"data": {"links": {"control": "climate.gone"}, "bars": {}}, "last_nonce": "", "updated": "x"},
        "pool_pump": {"data": {"links": {"control": "switch.pump"}, "bars": {"overload": {"since": "t"}}},
                      "last_nonce": "", "updated": "x"}}}}
    hass.states.async_set("switch.pump", "off")
    e = await start(hass, registry=True, actions=True)
    st = hass.states.get("binary_sensor.load_state_links_broken")
    assert st.state == "on" and st.attributes["broken"] == ["bedroom_1_ac.control = climate.gone"]
    r = await hass.services.async_call(DOMAIN, "load_start", {"key": "pool_pump", "by": "test"}, blocking=True,
                                       return_response=True)
    assert r == {"allowed": False, "bars": ["overload"]}
    await hass.services.async_call(DOMAIN, "load_state_set", {"key": "pool_pump", "patch": {"bars": {"overload": None}}},
                                   blocking=True)
    r = await hass.services.async_call(DOMAIN, "load_start", {"key": "pool_pump", "by": "test", "reason": "r"},
                                       blocking=True, return_response=True)
    assert r == {"allowed": True, "bars": []}
    assert e.registry.data("pool_pump")["start"]["by"] == "test"


async def test_house_seed_service(hass: HomeAssistant) -> None:
    prices(hass)
    e = await start(hass, own_prices=True, own_occupancy=True)
    old = (dt_util.now() - timedelta(hours=30)).isoformat()
    await hass.services.async_call(DOMAIN, "house_seed", {"cost": {"avg_cost": 0.1124, "stored_kwh": 3.98},
                                                          "last_activity": old}, blocking=True)
    await hass.async_block_till_done()
    assert e.house.cost["avg_cost"] == 0.1124
    assert float(hass.states.get(COST).state) == 0.1124
    assert hass.states.get("binary_sensor.house_occupancy").state == "off"
