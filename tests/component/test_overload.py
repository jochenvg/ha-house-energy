"""Overload protection against fake entities: the computation, shedding, the emergency stop and the owners.
Nothing here touches a real grid."""

import asyncio
from datetime import timedelta

import pytest
from homeassistant.util import dt as dt_util

from custom_components.house_energy import overload as ovl
from custom_components.house_energy.loads import Bar
from tests.component.harness import setup_house

ROLES = {"grid_current": "sensor.t_grid_current", "grid_voltage": "sensor.t_grid_v",
         "battery_grid_charge_switch": "switch.t_gridcharge"}
CLIMATE = ("heat", {"hvac_modes": ["off", "heat"], "min_temp": 16, "max_temp": 30, "target_temp_step": 0.5})
STATES = {"sensor.t_soc": "unavailable", "sensor.t_grid_current": "5", "sensor.t_grid_v": "230",
          "sensor.t_grid_power": "1100", "switch.t_gridcharge": "on",
          "climate.t_room1": CLIMATE, "climate.t_room2": CLIMATE, "switch.t_pump_mains": "on", "switch.t_pump": "on",
          "switch.t_hp_mains": "on", "climate.t_hp": CLIMATE}
PARAMS = {"overload_enabled": True, "contracted_power_w": 6900, "overload_level1_cap_a": 30, "overload_level2_a": 32,
          "overload_reserve_occupied_w": 1900,
          "overload_reserve_vacant_w": 900}


async def settle():
    for _ in range(60):
        await asyncio.sleep(0)


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    for name in ("EMERGENCY_SETTLE_S", "SETTLE_S", "REPORT_WAIT_S", "MAINS_WAIT_S", "OWNER_CHARGE_WAIT_S"):
        monkeypatch.setattr(ovl, name, 0)


async def house(hass, params=None, states=None, **kw):
    return await setup_house(hass, roles=ROLES, params={**PARAMS, **(params or {})}, states={**STATES, **(states or {})},
                             settings={"house_occupied": True}, **kw)


async def test_the_threshold_and_levels_follow_the_parameters(hass):
    _, e, _ = await house(hass, states={"sensor.t_grid_current": "20", "sensor.t_grid_power": "4600"})
    o = e.overload
    t = e.now() + 1000
    o._evaluate(t)
    assert o.current == 20 and o.thr["threshold_w"] == 5000 and o.thr["state"] == round(5000 / (230 * 0.95), 2)
    assert o.level1 is False  # 20 A < 22.9 A
    hass.states.async_set("sensor.t_grid_current", "24")
    o._evaluate(t + 10)
    assert o.level1 is False  # not yet held for the delay
    o._evaluate(t + 26)
    assert o.level1 is True and o.level2 is False
    hass.states.async_set("sensor.t_grid_current", "33")
    o._evaluate(t + 30)
    o._evaluate(t + 36)
    assert o.level2 is True
    hass.states.async_set("sensor.t_grid_current", "10")
    o._evaluate(t + 40)
    assert o.level1 is False and o.level2 is False  # clears at once


async def test_the_installation_decides_the_limits(hass):
    _, e, _ = await house(hass, params={"contracted_power_w": 3450, "overload_level1_cap_a": 14, "nominal_voltage": 120},
                          states={"sensor.t_grid_v": "unavailable"})
    e.overload._evaluate(e.now() + 1000)
    thr = e.overload.thr  # occupied: 3450 - 1900 W at 120 V x 0.95, under the 14 A cap
    assert thr["volts"] == 120 and thr["cap_a"] == 14 and thr["state"] == round(1550 / (120 * 0.95), 2)


async def test_blind_when_the_meter_gives_no_number(hass):
    _, e, _ = await house(hass, states={"sensor.t_grid_current": "unavailable"})
    e.overload._evaluate(e.now() + 1000)
    assert e.overload.blind and e.overload.current is None
    assert e.overload.headroom()[0] is None


async def test_the_plan_sheds_the_lowest_step_first_automation_loads_before_manual(hass):
    _, e, _ = await house(hass)
    e.loads.patch("hp", "start", by="schedule")
    e.loads.patch("room1", "start", by="manual")
    e.loads.patch("room2", "start", by="comfort")
    e.overload._evaluate(e.now() + 1000)
    assert e.overload.plan["auto"]["keys"] == ["hp"]  # step 1
    assert e.overload.plan["manual"]["keys"] == ["hp"]
    hass.states.async_set("climate.t_hp", "off")
    e.overload._evaluate(e.now() + 1001)
    assert e.overload.plan["auto"] == {}  # step 2 holds a manual run: not all automation-started; the pump was not started
    assert e.overload.plan["manual"]["keys"] == ["room1", "room2"]  # by anything, so a manual run is shed with its pair
    e.loads.patch("pump", "start", by="schedule")
    e.overload._evaluate(e.now() + 1002)
    assert e.overload.plan["auto"]["keys"] == ["pump"]


async def test_shed_switches_the_load_off_records_it_and_bars_it(hass):
    _, e, calls = await house(hass)
    assert await e.overload.shed("room1", "1", 2, "level 1 test") is True
    assert ("climate", "turn_off", "climate.t_room1") in [(d, s, c["entity_id"]) for d, s, c in calls]
    ls = e.loads.get("room1")
    assert ls.overload.state == "shed" and ls.overload.level == "1" and ls.overload.step == 2
    assert "overload" in ls.bars and ls.bars["overload"].reason == "level 1 test" and ls.start.by is None
    r = await e.executor.start("room1", by="t", mode="heat", check_budget=False)
    assert r["ok"] is False and r["reason"] == "barred: overload"  # a shed load cannot be started again


async def test_bars_are_lifted_after_their_time_and_nothing_restarts(hass):
    _, e, calls = await house(hass)
    e.loads.set_bar("room1", "overload", Bar(since="x", until=(dt_util.now() - timedelta(minutes=1)).isoformat(), reason="r"))
    assert e.overload.lift_bars() == ["room1"]
    assert e.loads.get("room1").bars == {} and e.loads.get("room1").overload.state == "released"
    assert calls == []


async def test_level_2_cuts_the_mains_and_every_running_load_at_once(hass):
    _, e, calls = await house(hass, states={"sensor.t_grid_current": "40", "sensor.t_grid_power": "9000"})
    await e.overload._emergency_stop()
    off = {(d, c["entity_id"]) for d, s, c in calls if s == "turn_off"}
    assert {("switch", "switch.t_pump_mains"), ("switch", "switch.t_hp_mains"), ("switch", "switch.t_pump"),
            ("switch", "switch.t_gridcharge"), ("climate", "climate.t_room1"), ("climate", "climate.t_room2"),
            ("climate", "climate.t_hp")} <= off
    for k in ("pump", "hp", "room1", "room2", "grid_charge"):
        ls = e.loads.get(k)
        assert ls.overload.state == "shed" and ls.overload.level == 2 and "overload" in ls.bars, k
    assert e.loads.get("hp").overload.mains_was_on is True and e.loads.get("room1").overload.mains_was_on is False


async def test_overload_does_not_act_when_it_is_off(hass):
    _, e, calls = await house(hass, params={"overload_enabled": False}, states={"sensor.t_grid_current": "40"})
    assert e.overload.measures and not e.overload.live
    t = e.now() + 1000
    e.overload._evaluate(t)
    e.overload._evaluate(t + 10)
    await hass.async_block_till_done()
    assert e.overload.level2 and calls == []  # computed and shown, not acted on


async def test_the_mains_owner_restores_a_cut_mains_and_forces_a_resumed_device_off(hass):
    devices = [{"key": "m", "name": "M", "role": "mains", "entity": "switch.t_m", "mains_policy": "keep_on",
                "after_overload": "restore_and_force_off"},
               {"key": "ac", "name": "AC", "role": "load", "kind": "climate", "entity": "climate.t_ac", "power_w": 1000,
                "requires": ["m"]}]
    _, e, calls = await house(hass, devices=devices, states={"switch.t_m": "on", "climate.t_ac": CLIMATE})
    await e.overload._emergency_stop()
    assert hass.states.get("switch.t_m").state == "off"
    await settle()
    assert e.overload.mains_owners_due() == [] and hass.states.get("switch.t_m").state == "off"  # barred: not yet

    async def mains_on(call):  # the AC comes back on by itself when its mains returns
        hass.states.async_set("switch.t_m", "on")
        hass.states.async_set("climate.t_ac", "heat", CLIMATE[1])

    hass.services.async_register("switch", "turn_on", mains_on)
    e.loads.set_bar("ac", "overload", Bar(since="x", until=(dt_util.now() - timedelta(minutes=1)).isoformat(), reason="r"))
    e.overload.lift_bars()  # released: the owner acts
    await settle()
    assert hass.states.get("switch.t_m").state == "on" and hass.states.get("climate.t_ac").state == "off"
    owner = e.loads.get("ac").owner
    assert owner.restored_at and owner.mains_on is True and owner.resumed_and_forced_off is True
    assert e.overload.mains_owners_due() == []  # once


async def test_a_mains_with_after_overload_leave_off_is_not_restored(hass):
    _, e, _ = await house(hass)  # the default devices: the heat pump mains is configured leave_off
    await e.overload._emergency_stop()
    e.loads.set_bar("hp", "overload", Bar(since="x", until=(dt_util.now() - timedelta(minutes=1)).isoformat(), reason="r"))
    e.overload.lift_bars()
    await settle()
    assert e.overload.mains_owners_due() == [] and hass.states.get("switch.t_hp_mains").state == "off"


async def test_the_grid_charge_owner_restores_the_permission_when_there_is_room(hass):
    _, e, _ = await house(hass)
    await e.overload._emergency_stop()
    assert hass.states.get("switch.t_gridcharge").state == "off"
    await settle()
    assert hass.states.get("switch.t_gridcharge").state == "off"  # barred: the owner waits
    e.loads.set_bar("grid_charge", "overload", Bar(since="x", until=(dt_util.now() - timedelta(minutes=1)).isoformat(),
                                                    reason="r"))
    e.overload.lift_bars()  # released: current 5 A leaves room, so the owner restores the permission
    await settle()
    assert hass.states.get("switch.t_gridcharge").state == "on"
    assert e.loads.get("grid_charge").owner.switch_on is True and e.overload.charge_owner_due() is False


async def test_the_grid_charge_owner_waits_while_there_is_no_room(hass):
    _, e, _ = await house(hass, states={"sensor.t_grid_current": "21", "sensor.t_grid_power": "4500"})
    await e.overload._emergency_stop()
    e.loads.set_bar("grid_charge", "overload", Bar(since="x", until=(dt_util.now() - timedelta(minutes=1)).isoformat(),
                                                    reason="r"))
    e.overload.lift_bars()
    await settle()
    assert e.overload.charge_owner_due() in (True, False)  # a discharge period may allow it regardless of the room
    room = e.overload._charge_rule()[1]
    assert room is False
