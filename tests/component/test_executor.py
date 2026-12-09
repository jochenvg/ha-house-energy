"""The device executor: start and stop sequences, interlocks, mains policies, the gate and the power budget."""

import asyncio

import pytest

from custom_components.house_energy.loads import Bar
from tests.component.harness import setup_house

AVAILABLE = {"switch.t_pump": "off", "climate.t_hp": ("off", {"hvac_modes": ["off", "heat"], "min_temp": 15, "max_temp": 35,
                                                              "target_temp_step": 1})}


def order(calls, *services):
    return [(d, s, c["entity_id"]) for d, s, c in calls if (d, s) in services]


async def test_start_runs_mains_presets_the_device_and_its_followers(hass):
    _, e, calls = await setup_house(hass, states=AVAILABLE)
    r = await e.executor.start("pump", by="test", reason="because")
    assert r["ok"] is True
    seq = [(d, s, c["entity_id"]) for d, s, c in calls]
    assert seq[0] == ("switch", "turn_on", "switch.t_pump_mains")  # the mains a device requires, on demand
    assert ("select", "select_option", "select.t_pump_mode") in seq and ("number", "set_value", "number.t_pump_speed") in seq
    assert seq.index(("select", "select_option", "select.t_pump_mode")) < seq.index(("switch", "turn_on", "switch.t_pump"))
    assert seq.index(("switch", "turn_on", "switch.t_pump")) < seq.index(("switch", "turn_on", "switch.t_dosing"))  # follower
    assert hass.states.get("select.t_pump_mode").state == "manual"
    ls = e.loads.get("pump")
    assert ls.start.by == "test" and ls.start.reason == "because" and ls.start.settings_ok is True


async def test_a_load_whose_requirement_is_not_running_is_refused(hass):
    _, e, calls = await setup_house(hass, states=AVAILABLE)
    r = await e.executor.start("hp", by="test", mode="heat", temperature=28)
    assert r == {"ok": False, "reason": "Pump is not running (required)"}
    assert calls == []


async def test_a_dependent_starts_once_its_requirements_run(hass):
    _, e, calls = await setup_house(hass, states=AVAILABLE)
    assert (await e.executor.start("pump", by="t"))["ok"]
    calls.clear()
    r = await e.executor.start("hp", by="t", mode="heat", temperature=27.6)
    assert r["ok"], r
    assert ("switch", "turn_on", "switch.t_hp_mains") in [(d, s, c["entity_id"]) for d, s, c in calls]
    hp = hass.states.get("climate.t_hp")
    assert hp.state == "heat" and hp.attributes["temperature"] == 28  # rounded to the device's step
    assert e.loads.get("hp").start.settings == {"hvac_mode": "heat", "temperature": 28, "fan_mode": None}


async def test_stop_takes_dependents_first_and_the_mains_policy_decides(hass):
    _, e, calls = await setup_house(hass, states=AVAILABLE)
    await e.executor.start("pump", by="t")
    await e.executor.start("hp", by="t", mode="heat", temperature=28)
    calls.clear()
    r = await e.executor.stop("pump", by="t", reason="done")
    assert r["ok"]
    off = order(calls, ("switch", "turn_off"), ("climate", "turn_off"))
    assert {off[0][2], off[1][2]} == {"climate.t_hp", "switch.t_dosing"}  # the dependents first ...
    assert off[2] == ("switch", "turn_off", "switch.t_pump")  # ... then the device ...
    assert off[3] == ("switch", "turn_off", "switch.t_hp_mains")  # ... then the mains the policy no longer wants
    assert hass.states.get("switch.t_pump_mains").state == "on"  # keep_on: never cut
    assert hass.states.get("switch.t_hp_mains").state == "off"  # while_allowed, heating not allowed: cut
    assert e.loads.get("hp").stop.by == "t" and e.loads.get("pump").stop.verified is True


async def test_while_allowed_mains_stays_on_when_heating_is_allowed(hass):
    _, e, _ = await setup_house(hass, states=AVAILABLE)
    e.settings.set("hp.allowed", True)
    await hass.async_block_till_done()
    await e.executor.start("pump", by="t")
    await e.executor.start("hp", by="t", mode="heat", temperature=28)
    await e.executor.stop("hp", by="t")
    assert hass.states.get("switch.t_hp_mains").state == "on"
    e.settings.set("hp.allowed", False)  # the setting's side effect: mains the policy no longer wants are cut
    await hass.async_block_till_done()
    assert hass.states.get("switch.t_hp_mains").state == "off"


async def test_a_bar_refuses_a_start_and_a_manual_run_refuses_a_stop(hass):
    _, e, calls = await setup_house(hass, states=AVAILABLE)
    e.loads.set_bar("pump", "overload", Bar(since="t", until=None, reason="test"))
    r = await e.executor.start("pump", by="t")
    assert r == {"ok": False, "reason": "barred: overload"} and calls == []
    e.loads.set_bar("pump", "overload", None)
    hass.states.async_set("switch.t_pump", "on")
    hass.states.async_set("switch.t_pump_mains", "on")
    e.loads.patch("pump", "start", by="manual")
    r = await e.executor.stop("pump", by="t")
    assert r["ok"] is False and "manual" in r["reason"]
    assert (await e.executor.stop("pump", by="t", force=True))["ok"]
    assert e.loads.get("pump").stop.forced_manual is True


async def test_climate_start_is_validated(hass):
    _, e, calls = await setup_house(hass, states={"climate.t_room1": (
        "off", {"hvac_modes": ["off", "heat"], "min_temp": 16, "max_temp": 30, "target_temp_step": 0.5, "fan_modes": ["auto"]})})
    assert (await e.executor.start("room1", by="t", mode="cool"))["reason"] == "hvac_mode cool not supported"
    assert (await e.executor.start("room1", by="t", mode="heat", temperature=40))["reason"] == "temperature 40.0 outside 16.0-30.0"
    assert (await e.executor.start("room1", by="t", mode="heat", fan_mode="turbo"))["reason"] == "fan_mode turbo not supported"
    assert (await e.executor.start("room1", by="t"))["reason"] == "hvac_mode None not supported"
    assert calls == []
    assert (await e.executor.start("room1", by="t", mode="heat", temperature=21.3, fan_mode="auto"))["ok"]
    assert hass.states.get("climate.t_room1").attributes["temperature"] == 21.5


async def test_the_power_budget_refuses_a_start_from_off(hass):
    _, e, calls = await setup_house(hass, roles={"grid_current": "sensor.t_grid_current"}, states={
        "sensor.t_grid_current": "27", "sensor.t_grid_power": "6200", "climate.t_room1": (
            "off", {"hvac_modes": ["off", "heat"], "min_temp": 16, "max_temp": 30, "target_temp_step": 0.5})},
        params={"contracted_power_w": 6900, "overload_level1_cap_a": 30})
    e.overload.evaluate()
    r = await e.executor.start("room1", by="t", mode="heat", temperature=21)
    assert r["ok"] is False and r["reason"].startswith("no room: 27.0 A import")
    assert calls == []
    assert (await e.executor.start("room1", by="t", mode="heat", temperature=21, check_budget=False))["ok"]


async def test_submit_queues_a_sequence_once(hass):
    _, e, calls = await setup_house(hass, states=AVAILABLE)
    async with e.executor._start_lock:  # a start is already running: the next one waits
        assert e.executor.submit("start", "pump", by="t") is True
        assert e.executor.submit("start", "pump", by="t") is False  # already pending
        assert e.executor.submit("start", "room1", by="t", mode="heat") is True  # another device queues
    for _ in range(50):
        await asyncio.sleep(0)
    assert hass.states.get("switch.t_pump").state == "on"
    assert e.executor.recent[0]["action"] == "start" and e.executor.recent[0]["ok"] is True


async def test_unknown_or_non_load_devices_are_refused(hass):
    _, e, _ = await setup_house(hass, states=AVAILABLE)
    assert (await e.executor.start("nobody", by="t"))["ok"] is False
    assert (await e.executor.start("pump_mains", by="t"))["ok"] is False
    assert (await e.executor.stop("dosing", by="t"))["ok"] is False
    with pytest.raises(Exception):  # noqa: B017 - the service refuses an unknown key
        await hass.services.async_call("house_energy", "start_load", {"key": "nobody", "by": "t"}, blocking=True)


async def test_a_switch_on_is_classified_and_a_switch_off_clears_the_owner(hass):
    _, e, _ = await setup_house(hass, states=AVAILABLE)
    hass.states.async_set("switch.t_pump_mains", "on")
    hass.states.async_set("switch.t_pump", "on")  # by hand: no registration, no automation context
    await hass.async_block_till_done()
    assert e.loads.get("pump").start.by == "manual"
    hass.states.async_set("switch.t_pump", "off")
    await hass.async_block_till_done()
    assert e.loads.get("pump").start.by is None and e.loads.get("pump").start.off_at
    assert (await e.executor.start("pump", by="schedule"))["ok"]  # registered by the executor: keeps its owner
    await hass.async_block_till_done()
    assert e.loads.get("pump").start.by == "schedule" and e.loads.get("pump").start.on_at


async def test_adopt_hands_a_running_load_to_a_controller(hass):
    _, e, _ = await setup_house(hass, states=AVAILABLE)
    r = await hass.services.async_call("house_energy", "adopt_load", {"key": "room1", "by": "comfort"}, blocking=True,
                                       return_response=True)
    assert r["ok"] is False and "not running" in r["reason"]
    hass.states.async_set("climate.t_room1", "heat", {"temperature": 22, "hvac_modes": ["off", "heat"]})
    await hass.async_block_till_done()
    r = await hass.services.async_call("house_energy", "adopt_load", {"key": "room1", "by": "comfort"}, blocking=True,
                                       return_response=True)
    assert r["ok"] is True
    ls = e.loads.get("room1")
    assert ls.start.by == "comfort" and ls.start.settings == {"hvac_mode": "heat", "temperature": 22.0, "fan_mode": None}


async def test_a_pump_behind_a_mains_cut_by_level_2_is_started_again_once_its_bar_expired(hass):
    """The pool pump: mains `leave_off`, the entity unavailable while unpowered. The owner leaves the mains off; the next
    start (by the scheduler, after the bar) switches the mains on and waits for the device to come back."""
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    _, e, calls = await setup_house(hass)  # default: the pump's mains is off and its entity unavailable
    assert hass.states.get("switch.t_pump_mains").state == "off" and hass.states.get("switch.t_pump").state == "unavailable"
    e.loads.set_bar("pump", "overload", Bar(since="x", until=(dt_util.now() + timedelta(hours=1)).isoformat(), reason="level 2"))
    assert (await e.executor.start("pump", by="schedule", reason="minimum run"))["ok"] is False  # barred for the hour
    assert calls == []
    e.loads.set_bar("pump", "overload", Bar(since="x", until=(dt_util.now() - timedelta(minutes=1)).isoformat(), reason="r"))
    e.overload.lift_bars()
    task = asyncio.create_task(e.executor.start("pump", by="schedule", reason="minimum run"))
    for _ in range(100):  # the device boots once it has power
        await asyncio.sleep(0.05)
        if hass.states.get("switch.t_pump_mains").state == "on":
            hass.states.async_set("switch.t_pump", "off")
            break
    r = await task
    assert r["ok"] is True and hass.states.get("switch.t_pump").state == "on"
    seq = [(d, s, c["entity_id"]) for d, s, c in calls]
    assert seq[0] == ("switch", "turn_on", "switch.t_pump_mains") and ("switch", "turn_on", "switch.t_pump") in seq
