"""The controllers in shadow (comfort, pool, solar, PV nowcast) in a test Home Assistant: decisions, comparison with the
pyscript sensors, and no writes."""

from datetime import datetime, timedelta

import pytest
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.house_energy.engine import Engine
from tests.component.test_integration import seed, setup, tick

EVENING = datetime(2026, 12, 8, 21, 0, 5, tzinfo=dt_util.UTC)  # 21:00 Lisbon
NOON = datetime(2026, 12, 8, 12, 30, 0, tzinfo=dt_util.UTC)
ROOMS = ["bedroom_1_ac", "bedroom_2_ac", "bedroom_3_ac", "bedroom_4_ac", "lounge_1_ac"]


@pytest.fixture
def recorder(monkeypatch):
    """Fake recorder: hourly statistics and the pool pump's state history."""
    data: dict = {"stats": {}, "changes": []}

    async def statistics(self, start, end, ids):
        return {i: data["stats"].get(i, []) for i in ids}

    async def state_changes(self, entity_id, start, end):
        return data["changes"]

    monkeypatch.setattr(Engine, "statistics", statistics)
    monkeypatch.setattr(Engine, "state_changes", state_changes)
    return data


def seed_comfort(hass: HomeAssistant, until: str) -> None:
    s = hass.states.async_set
    s("binary_sensor.house_occupancy", "on")
    s("input_boolean.comfort_controller_enabled", "on")
    s("input_boolean.comfort_occupied_heating", "on")
    s("input_boolean.comfort_occupied_cooling", "on")
    s("input_number.comfort_occupied_heat_target", "21")
    s("input_number.comfort_occupied_cool_target", "26")
    s("input_number.comfort_occupied_price_ceiling", "0.2")
    s("input_select.comfort_occupied_sources", "Solar + battery + grid")
    s("sensor.bedroom_1_temperature", "17.2")
    s("sensor.bedroom_2_temperature", "21.0")
    s("input_number.comfort_offset_bedroom_1_ac", "1")
    for key in ROOMS:
        s(f"climate.{key}", "off", {"target_temp_step": 1, "min_temp": 16, "max_temp": 30})
    s("sensor.load_state_bedroom_1_ac", "x", {"key": "bedroom_1_ac", "data": {
        "links": {"control": "climate.bedroom_1_ac"}, "grant": {"state": "granted", "until": until}}})
    s("sensor.load_state_bedroom_2_ac", "x", {"key": "bedroom_2_ac", "data": {"links": {"control": "climate.bedroom_2_ac"}}})


def pyscript_comfort(hass: HomeAssistant, bedroom_1: dict, total: float = 35.0) -> None:
    rooms = {k: {"want": False, "mode": None, "setpoint": None, "action": None} for k in ROOMS}
    rooms["bedroom_1_ac"] = bedroom_1
    hass.states.async_set("sensor.comfort_controller", "1", {"rooms": rooms, "forecast_total_kwh": total,
                                                             "updated": dt_util.utcnow().isoformat()})


async def test_comfort_decides_like_pyscript_and_reports_a_difference(hass: HomeAssistant, freezer, recorder) -> None:
    freezer.move_to(EVENING)
    seed(hass)
    seed_comfort(hass, (EVENING + timedelta(minutes=10)).isoformat())
    writes = async_capture_events(hass, "load_state_set")
    services = async_capture_events(hass, EVENT_CALL_SERVICE)
    await setup(hass)

    c = hass.states.get("sensor.house_energy_comfort_controller")
    assert c.state == "1"  # running on its own timer: pyscript is not publishing
    b1 = c.attributes["rooms"]["bedroom_1_ac"]
    assert (b1["want"], b1["mode"], b1["setpoint"], b1["action"]) == (True, "heat", 22, "load_start_climate")
    assert c.attributes["rooms"]["bedroom_2_ac"]["want"] is False  # 21.0 is within the targets
    assert c.attributes["forecast_total_kwh"] == 35.0  # occupied: 0.5 kW x 5 rooms x 14 h

    pyscript_comfort(hass, {"want": True, "mode": "heat", "setpoint": 22, "action": "load_start_climate (waiting: one start)"})
    await hass.async_block_till_done()
    c = hass.states.get("sensor.house_energy_comfort_controller")
    assert c.attributes["shadow_status"] == "agree" and c.attributes["shadow_checks"] == 1

    freezer.tick(timedelta(seconds=30))
    pyscript_comfort(hass, {"want": True, "mode": "heat", "setpoint": 21.5, "action": "load_start_climate"})
    await hass.async_block_till_done()
    c = hass.states.get("sensor.house_energy_comfort_controller")
    assert c.attributes["shadow_status"] == "differ"
    assert c.attributes["shadow"]["differences"] == {
        "bedroom_1_ac.setpoint": {"ours": 22, "pyscript": 21.5, "since": c.attributes["shadow"]["differences"][
            "bedroom_1_ac.setpoint"]["since"]}}
    agree = hass.states.get("sensor.house_energy_shadow_agreement")
    assert agree.attributes["controllers"]["comfort"] == {"status": "differ", "checks": 2, "agreeing": 1}

    assert writes == []
    assert [e for e in services if e.data.get("domain") not in ("homeassistant", "weather")] == []


def seed_pool(hass: HomeAssistant) -> None:
    s = hass.states.async_set
    s("input_boolean.pool_controller_enabled", "on")
    s("input_number.pool_pump_minimum_daily_run_time", "6")
    s("input_select.pool_circulation_sources", "Solar only")
    s("input_select.pool_heat_sources", "Solar only")
    s("input_number.pool_price_ceiling", "0.12")
    s("input_boolean.pool_heating", "off")
    s("climate.pool_heat_pump", "off")
    s("switch.back_garden_pool_pump_power", "off")


async def test_pool_counts_the_circulation_day_from_the_recorder(hass: HomeAssistant, freezer, recorder) -> None:
    freezer.move_to(EVENING)
    seed(hass)
    seed_pool(hass)
    day = datetime(2026, 12, 8, 8, 0, tzinfo=dt_util.UTC)
    recorder["changes"] = [(day - timedelta(hours=2), "off"), (day + timedelta(hours=2), "on"), (day + timedelta(hours=5), "off")]
    await setup(hass)
    p = hass.states.get("sensor.house_energy_pool_controller")
    assert p.state == "off"
    a = p.attributes
    assert a["run_today_h"] == 3.0 and a["must_run"] is False
    assert a["pump_request"]["want"] is True and a["pump_request"]["policy"] == "circulation"
    assert a["heat_request"]["want"] is False and a["actions"] == []
    assert a["forecast_total_kwh"] == pytest.approx(6 * 0.145, abs=0.01)

    their = {"pump_request": {"want": True, "policy": "circulation"}, "heat_request": {"want": False, "policy": None,
             "setpoint": None}, "actions": [], "must_run": False, "run_today_h": 3.01, "forecast_total_kwh": a["forecast_total_kwh"]}
    hass.states.async_set("sensor.pool_controller", "off", their)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.house_energy_pool_controller").attributes["shadow_status"] == "agree"


def hourly(value: float, days: int = 7) -> list[dict]:
    t0 = EVENING.timestamp() - days * 86400
    return [{"start": t0 + h * 3600, "mean": value} for h in range(days * 24)]


async def test_solar_plans_and_compares(hass: HomeAssistant, freezer, recorder) -> None:
    freezer.move_to(EVENING)
    seed(hass)
    seed_pool(hass)
    seed_comfort(hass, EVENING.isoformat())
    recorder["stats"] = {"sensor.house_load": hourly(900.0)}
    s = hass.states.async_set
    s("sensor.energy_production_tomorrow", "5")
    s("sensor.batteries_state_of_capacity", "30")
    await setup(hass)
    sol = hass.states.get("sensor.house_energy_solar_controller")
    a = sol.attributes
    assert sol.state is not None and a["battery_day"] == "2026-12-09"
    assert a["baseline_day_kwh"] == pytest.approx(0.9 * 14, abs=0.05)
    assert a["load_source"].startswith("baseline + comfort_controller")
    assert a["charge_power_planned_w"] is None or 200 <= a["charge_power_planned_w"] <= 1000

    keep = ("target_soc", "charge_power_planned_w", "baseline_day_kwh", "announced_day_kwh")
    hass.states.async_set("sensor.solar_controller", sol.state, {k: a[k] for k in keep})
    await hass.async_block_till_done()
    assert hass.states.get("sensor.house_energy_solar_controller").attributes["shadow_status"] == "agree"
    other = 20 if a["target_soc"] > 50 else 100
    hass.states.async_set("sensor.solar_controller", str(other), {**{k: a[k] for k in keep}, "target_soc": other})
    await hass.async_block_till_done()
    sh = hass.states.get("sensor.house_energy_solar_controller").attributes["shadow"]
    assert sh["status"] == "differ" and list(sh["differences"]) == ["target_soc"]


async def test_pv_nowcast_follows_the_measured_clearness(hass: HomeAssistant, freezer, recorder) -> None:
    freezer.move_to(NOON)
    seed(hass)
    hass.states.async_set("sensor.inverters_input_power", "3000")
    await setup(hass)
    await tick(hass, freezer, 60, step=15)
    n = hass.states.get("sensor.house_energy_pv_nowcast")
    assert n.attributes["valid_now"] is True and 0 < n.attributes["clearness"] <= 1.3
    assert float(n.state) > 0
    hass.states.async_set("sensor.pv_expected_next_interval_wh", n.state)
    hass.states.async_set("sensor.pv_clearness", str(n.attributes["clearness"]))
    await tick(hass, freezer, 15, step=15)
    assert hass.states.get("sensor.house_energy_pv_nowcast").attributes["shadow_status"] == "agree"
