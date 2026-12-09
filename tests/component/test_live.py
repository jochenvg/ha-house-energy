"""Live mode: the integration acts in place of the pyscript apps (requests, grants, device scripts, battery settings)."""

from datetime import timedelta

from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Event, HomeAssistant, callback
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events, async_mock_service

from custom_components.house_energy.const import DOMAIN
from tests.component.test_controllers import EVENING, hourly, seed_comfort, seed_pool
from tests.component.test_integration import seed, tick

SCRIPTS = ("load_start_climate", "load_stop_climate", "pool_pump_start", "pool_pump_stop", "pool_heat_start", "pool_heat_stop")


async def setup_live(hass: HomeAssistant) -> MockConfigEntry:
    await hass.config.async_set_time_zone("Europe/Lisbon")
    entry = MockConfigEntry(domain=DOMAIN, title="House energy", options={"live": True})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def registry(hass: HomeAssistant) -> None:
    """The pyscript load registry (stays on): applies load_state_set patches to sensor.load_state_<key>."""

    @callback
    def apply(event: Event) -> None:
        eid = f"sensor.load_state_{event.data['key']}"
        st = hass.states.get(eid)
        data = dict((st.attributes.get("data") if st else None) or {})
        data.update(event.data["patch"])
        hass.states.async_set(eid, "x", {"key": event.data["key"], "data": data})

    hass.bus.async_listen("load_state_set", apply)


def mock_scripts(hass: HomeAssistant) -> dict[str, list]:
    return {s: async_mock_service(hass, "script", s) for s in SCRIPTS}


def acting(hass: HomeAssistant, *names: str) -> None:
    for n in names:
        hass.states.async_set(f"input_boolean.{n}_controller_enabled", "on")
        hass.states.async_set(f"input_boolean.{n}_controller_act", "on")


async def test_comfort_live_one_start_per_cycle_and_requests(hass: HomeAssistant, freezer, recorder) -> None:
    freezer.move_to(EVENING)
    seed(hass)
    until = (EVENING + timedelta(minutes=10)).isoformat()
    seed_comfort(hass, until)
    hass.states.async_set("sensor.bedroom_2_temperature", "17.0")  # both rooms cold and granted
    hass.states.async_set("sensor.load_state_bedroom_2_ac", "x", {"key": "bedroom_2_ac", "data": {
        "links": {"control": "climate.bedroom_2_ac"}, "grant": {"state": "granted", "until": until}}})
    acting(hass, "comfort")
    calls = mock_scripts(hass)
    writes = async_capture_events(hass, "load_state_set")
    registry(hass)
    await setup_live(hass)

    starts = calls["load_start_climate"]
    assert len(starts) == 1 and starts[0].data == {"key": "bedroom_1_ac", "by": "comfort", "hvac_mode": "heat",
                                                   "temperature": 22, "reason": starts[0].data["reason"]}
    assert starts[0].data["reason"].startswith("occupied: ")
    reqs = {e.data["key"]: e.data["patch"]["request"] for e in writes if "request" in e.data["patch"]}
    assert reqs["bedroom_1_ac"]["want"] is True and reqs["bedroom_2_ac"]["want"] is True
    assert reqs["bedroom_1_ac"]["policy"] == "occupied" and reqs["bedroom_1_ac"]["ceiling"] == 0.2
    assert next(e for e in writes if e.data["key"] == "bedroom_1_ac" and "request" in e.data["patch"]).data["nonce"].startswith(
        "comfort-")
    c = hass.states.get("sensor.house_energy_comfort_controller").attributes
    assert c["act"] is True and c["commanded"] == ["load_start_climate"]
    assert c["rooms"]["bedroom_2_ac"]["action"] == "load_start_climate (waiting: one start per cycle)"

    # next cycle: the second room starts; the first is not repeated (still off: 3 min retry); requests unchanged: not rewritten
    n = len(writes)
    await tick(hass, freezer, 30, step=30)
    assert [e.data["key"] for e in starts] == ["bedroom_1_ac", "bedroom_2_ac"]
    assert not [e for e in writes[n:] if "request" in e.data["patch"]]


async def test_act_switch_off_writes_requests_but_runs_nothing(hass: HomeAssistant, freezer, recorder) -> None:
    freezer.move_to(EVENING)
    seed(hass)
    seed_comfort(hass, (EVENING + timedelta(minutes=10)).isoformat())
    hass.states.async_set("input_boolean.comfort_controller_act", "off")
    calls = mock_scripts(hass)
    writes = async_capture_events(hass, "load_state_set")
    await setup_live(hass)
    assert calls["load_start_climate"] == []
    assert any(e.data["key"] == "bedroom_1_ac" and "request" in e.data["patch"] for e in writes)
    assert hass.states.get("sensor.house_energy_comfort_controller").attributes["act"] is False


async def test_pool_safety_stop_is_urgent(hass: HomeAssistant, freezer, recorder) -> None:
    freezer.move_to(EVENING)
    seed(hass)
    seed_pool(hass)
    hass.states.async_set("climate.pool_heat_pump", "heat")  # heat pump running, pump off
    acting(hass, "pool")
    calls = mock_scripts(hass)
    await setup_live(hass)
    await tick(hass, freezer, 30, step=30)
    stops = calls["pool_heat_stop"]
    assert len(stops) == 2 and stops[0].data == {"reason": "SAFETY: pool pump not running"}  # every cycle, no retry wait


async def test_solar_sets_the_battery_and_allocator_writes_grants(hass: HomeAssistant, freezer, recorder) -> None:
    freezer.move_to(EVENING)
    seed(hass)
    seed_pool(hass)
    seed_comfort(hass, EVENING.isoformat())
    recorder["stats"] = {"sensor.house_load": hourly(900.0)}
    s = hass.states.async_set
    s("sensor.energy_production_tomorrow", "5")
    s("sensor.batteries_state_of_capacity", "30")
    s("number.batteries_grid_charge_cutoff_soc", "5")
    s("number.batteries_grid_charge_maximum_power", "0")
    acting(hass, "solar")
    services = async_capture_events(hass, EVENT_CALL_SERVICE)  # number.set_value is the real service (the integration's numbers)
    writes = async_capture_events(hass, "load_state_set")
    await setup_live(hass)
    target = int(hass.states.get("sensor.house_energy_solar_controller").state)
    assert target > 6
    assert {"entity_id": "number.batteries_grid_charge_cutoff_soc", "value": target} in [
        e.data["service_data"] for e in services if (e.data["domain"], e.data["service"]) == ("number", "set_value")]
    a = hass.states.get("sensor.house_energy_solar_controller").attributes
    assert a["act"] is True and a["commanded"] == target

    # the allocator decides 10 s before the quarter-hour and writes the grants
    await tick(hass, freezer, 15 * 60, step=15)
    grants = [e for e in writes if e.data["nonce"].startswith("allocator-")]
    assert grants and all("grant" in e.data["patch"] for e in grants)
    g = next(e.data["patch"]["grant"] for e in grants if e.data["patch"]["grant"] is not None)
    assert g["shadow"] is True and "decided_at" in g  # enforce is off
    n = len(grants)
    await tick(hass, freezer, 60, step=15)  # no new decision: nothing rewritten
    assert len([e for e in writes if e.data["nonce"].startswith("allocator-")]) == n
