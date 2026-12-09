"""Controllers and the allocator: requests, grants and the commands they lead to."""

from datetime import UTC, datetime, timedelta

from homeassistant.util import dt as dt_util

from tests.component.harness import setup_house

HP_OK = {"switch.t_pump": "off", "climate.t_hp": ("off", {"hvac_modes": ["off", "heat"], "min_temp": 15, "max_temp": 35,
                                                         "target_temp_step": 0.5})}


def feed_supply(e, pv_wh=2000.0, consumption_wh=100.0):
    """Give the allocator a supply: expected PV for the next interval and the persisted consumption."""
    e.nowcast.state = pv_wh
    e.balance.last = {"consumption": consumption_wh, "partial": False, "interval_start": "x"}


async def test_comfort_wants_heat_below_target_and_sets_the_setpoint_with_the_offset(hass):
    _, e, _ = await setup_house(hass, settings={"house_occupied": True, "room1.setpoint_offset": 1.5},
                                states={"sensor.t_room1_temp": "19", "sensor.t_room2_temp": "21"})
    e.comfort.step(e.now())
    rooms = e.comfort.attributes["rooms"]
    assert rooms["room1"]["want"] and rooms["room1"]["mode"] == "heat" and rooms["room1"]["setpoint"] == 22.5
    assert not rooms["room2"]["want"] and rooms["room2"]["reason"] == "room 21.0 within targets"
    assert e.comfort.attributes["occupied"] is True and e.comfort.state == 1
    req = dict(e.comfort.requests)["room1"]
    assert req["controller"] == "comfort" and req["sources"] == ["pv", "battery", "grid"] and req["ceiling"] == 1


async def test_vacant_rooms_follow_the_vacant_policy(hass):
    _, e, _ = await setup_house(hass, states={"sensor.t_room1_temp": "10"}, settings={
        "comfort_vacant_heating": True, "comfort_vacant_heat_target": 14})
    e.house.activity = {"last_activity": (dt_util.now() - timedelta(days=3)).isoformat()}
    e.comfort.step(e.now())
    assert e.comfort.attributes["occupied"] is False and e.comfort.attributes["policy"] == "vacant"
    req = dict(e.comfort.requests)["room1"]
    assert req["want"] and req["sources"] == ["pv"] and req["ceiling"] == 0.1


async def test_request_grant_and_command_end_to_end(hass):
    _, e, calls = await setup_house(hass, act=True, settings={"house_occupied": True},
                                    states={"sensor.t_room1_temp": "19", "sensor.t_room2_temp": "21"})
    feed_supply(e)
    e.comfort.step(e.now())
    e.comfort.act(e.now())  # writes the requests; nothing granted yet, so no command
    assert e.loads.get("room1").request.want is True and calls == []
    e._allocator_tick()
    g = e.loads.get("room1").grant
    assert g is not None and g.state == "granted" and g.controller == "comfort" and g.until
    e.comfort.step(e.now())
    e.comfort.act(e.now())
    await hass.async_block_till_done()
    assert e.comfort.attributes["commanded"] == ["start room1"]
    for _ in range(20):
        await hass.async_block_till_done()
    assert hass.states.get("climate.t_room1").state == "heat"
    assert e.loads.get("room1").start.by == "comfort"


async def test_nothing_is_commanded_while_the_master_switch_is_off(hass):
    _, e, calls = await setup_house(hass, act=False, settings={"house_occupied": True},
                                    states={"sensor.t_room1_temp": "19"})
    feed_supply(e)
    e.comfort.step(e.now())
    e.comfort.act(e.now())
    e._allocator_tick()
    e.comfort.step(e.now())
    e.comfort.act(e.now())
    await hass.async_block_till_done()
    assert e.loads.get("room1").grant.state == "granted"  # decided and shown ...
    assert e.comfort.attributes["commanded"] == [] and calls == []  # ... but not commanded
    assert e.comfort.attributes["act"] is False


async def test_a_denied_grant_stops_what_the_controller_started(hass):
    _, e, _ = await setup_house(hass, act=True, settings={"house_occupied": True},
                                states={"sensor.t_room1_temp": "19", "climate.t_room1": ("heat", {
                                    "hvac_modes": ["off", "heat"], "min_temp": 16, "max_temp": 30, "temperature": 21})})
    e.loads.patch("room1", "start", by="comfort", settings={"temperature": 21})
    e.comfort.step(e.now())
    e.comfort.act(e.now())  # no grant: waits for the grace time
    assert e.comfort.attributes["rooms"]["room1"]["action"] is None
    e.comfort.ungranted_since["room1"] = e.now() - 600
    e.comfort.step(e.now())
    assert e.comfort.attributes["rooms"]["room1"]["action"] == "stop"
    assert e.comfort.planned[0][:2] == ("room1", "stop")


async def test_a_thermal_load_waits_for_its_requirement_and_is_stopped_unsafe(hass, recorder):
    _, e, _ = await setup_house(hass, act=True, settings={"hp.allowed": True, "hp.target": 28}, states=HP_OK)
    e.schedule.step(e.now())
    hp = e.schedule.attributes["devices"]["hp"]
    assert hp["request"]["want"] and hp["request"]["policy"] == "heating" and hp["request"]["setpoint"] == 28
    assert e.schedule.planned == []  # not granted
    # the heat pump runs while the pump does not: stop at once, even if it was started by hand
    hass.states.async_set("climate.t_hp", "heat", HP_OK["climate.t_hp"][1])
    hass.states.async_set("switch.t_hp_mains", "on")
    e.loads.patch("hp", "start", by="manual")
    e.schedule.step(e.now())
    assert e.schedule.planned[0][0] == "hp" and e.schedule.planned[0][1] == "stop" and e.schedule.planned[0][3] is True
    assert e.schedule.planned[0][2]["force"] is True


async def test_a_timed_load_must_run_and_runs_for_a_dependent_only_with_its_grant(hass, recorder):
    _, e, _ = await setup_house(hass, settings={"hp.allowed": True, "pump.minimum_run_h": 4}, states=HP_OK)
    e.schedule.run_h["pump"] = 0.0
    e.schedule.step(e.now())
    pump = e.schedule.attributes["devices"]["pump"]
    assert pump["request"]["want"] and pump["request"]["policy"] == "minimum"
    e.schedule.run_h["pump"] = 4.0
    e.schedule.step(e.now())
    pump = e.schedule.attributes["devices"]["pump"]
    assert pump["request"]["want"] is False  # minimum met; the dependent has no grant
    e.loads.set_grant("hp", {"state": "granted", "until": (dt_util.utcnow() + timedelta(minutes=10)).isoformat()})
    e.schedule.step(e.now())
    pump = e.schedule.attributes["devices"]["pump"]
    assert pump["request"]["want"] and pump["request"]["policy"] == "heating"


async def test_the_planner_sizes_the_grid_charge_and_sets_the_battery(hass, recorder):
    roles = {"house_load_power": "sensor.t_load", "battery_grid_charge_cutoff": "number.t_cutoff",
             "battery_grid_charge_power": "number.t_chargew", "forecast_today": "sensor.t_fc_today",
             "forecast_tomorrow": "sensor.t_fc_tomorrow"}
    _, e, calls = await setup_house(hass, roles=roles, act=True, states={
        "sensor.t_load": "500", "number.t_cutoff": "3", "number.t_chargew": "1000", "sensor.t_fc_today": "2",
        "sensor.t_fc_tomorrow": "2", "sensor.t_soc": "20"}, params={"battery_capacity_kwh": 6.9})
    now = datetime(2026, 12, 8, 23, 0, tzinfo=UTC).timestamp()  # the evening before the battery day
    await e.solar.refresh_profiles(now)
    assert e.solar.base is not None and e.solar.mean is not None
    e.solar.step(now)
    assert e.solar.state is not None and 20 <= e.solar.state <= 100
    assert e.solar.attributes["charge_power_planned_w"] >= 200
    e.solar.last_set = e.solar.last_power_set = 0.0  # the startup tick may already have commanded
    e.solar.act(now)
    await hass.async_block_till_done()
    sets = {c["entity_id"]: c for d, s, c in calls if (d, s) == ("number", "set_value")}
    assert sets["number.t_cutoff"]["value"] == e.solar.state


async def test_the_nowcast_follows_the_pv_power(hass):
    _, e, _ = await setup_house(hass, states={"sensor.t_pv_power": "1500"})
    for i in range(3):
        e.nowcast.step(e.now() + i)
    assert e.nowcast.state is not None and "clearness" in e.nowcast.attributes


async def test_minimum_run_and_off_times_default_to_15_minutes_and_are_settings(hass):
    _, e, _ = await setup_house(hass)
    for k in ("room1", "room2", "pump", "hp"):
        assert e.settings.num(f"{k}.min_run_min") == 15 and e.settings.num(f"{k}.min_off_min") == 15
    assert "pump_mains.min_run_min" not in e.settings.defs  # only loads


async def test_a_denied_load_keeps_running_until_its_minimum_run_time_has_passed(hass):
    _, e, _ = await setup_house(hass, act=True, settings={"house_occupied": True},
                                states={"sensor.t_room1_temp": "22", "climate.t_room1": ("heat", {
                                    "hvac_modes": ["off", "heat"], "min_temp": 16, "max_temp": 30, "temperature": 21})})
    now = e.now()
    started = dt_util.utcnow() - timedelta(minutes=5)
    e.loads.patch("room1", "start", by="comfort", on_at=started.isoformat(), settings={"temperature": 21})
    e.comfort.ungranted_since["room1"] = now - 600  # no grant for long: it would stop
    e.comfort.step(now)
    assert e.comfort.planned == []
    assert e.comfort.attributes["rooms"]["room1"]["action"] == "stop waits: minimum run time, 10 min left"
    e.loads.patch("room1", "start", on_at=(dt_util.utcnow() - timedelta(minutes=16)).isoformat())
    e.comfort.step(now)
    assert e.comfort.planned[0][:2] == ("room1", "stop")  # past the minimum: it stops
    e.settings.set("room1.min_run_min", 0)  # adaptable: 0 switches it off
    e.loads.patch("room1", "start", on_at=dt_util.utcnow().isoformat())
    e.comfort.step(e.now() + 1)
    assert e.comfort.planned[0][:2] == ("room1", "stop")


async def test_a_load_that_just_stopped_waits_its_minimum_off_time_before_it_starts(hass):
    _, e, calls = await setup_house(hass, act=True, settings={"house_occupied": True},
                                    states={"sensor.t_room1_temp": "19", "sensor.t_room2_temp": "21"})
    feed_supply(e)
    e.loads.patch("room1", "start", off_at=(dt_util.utcnow() - timedelta(minutes=4)).isoformat())
    e.comfort.step(e.now())
    e.comfort.act(e.now())
    e._allocator_tick()
    e.comfort.step(e.now())
    assert e.comfort.planned == [] and e.comfort.attributes["rooms"]["room1"]["action"] \
        == "start waits: minimum off time, 11 min left"
    e.loads.patch("room1", "start", off_at=(dt_util.utcnow() - timedelta(minutes=16)).isoformat())
    e.comfort.step(e.now())
    assert e.comfort.planned[0][:2] == ("room1", "start")


async def test_a_safety_stop_never_waits(hass, recorder):
    _, e, _ = await setup_house(hass, act=True, settings={"hp.allowed": True}, states=HP_OK)
    hass.states.async_set("climate.t_hp", "heat", HP_OK["climate.t_hp"][1])
    hass.states.async_set("switch.t_hp_mains", "on")
    e.loads.patch("hp", "start", by="schedule", on_at=dt_util.utcnow().isoformat())  # started just now
    e.schedule.step(e.now())
    assert e.schedule.planned and e.schedule.planned[0][1] == "stop" and e.schedule.planned[0][3] is True


async def test_banking_may_use_the_battery_when_the_setting_is_on(hass, recorder):
    _, e, _ = await setup_house(hass, settings={"comfort_banking": True, "comfort_banking_min_battery_soc": 50,
                                                "hp.banking": True, "hp.banking_min_battery_soc": 50},
                                states={**HP_OK, "sensor.t_room1_temp": "20", "sensor.t_soc": "90"})
    e.house.activity = {"last_activity": (dt_util.now() - timedelta(days=3)).isoformat()}  # vacant
    e.comfort.step(e.now())
    assert dict(e.comfort.requests)["room1"]["policy"] == "banking" and dict(e.comfort.requests)["room1"]["sources"] == ["pv"]
    e.schedule.step(e.now())
    assert dict(e.schedule.requests)["hp"]["policy"] == "banking" and dict(e.schedule.requests)["hp"]["sources"] == ["pv"]
    e.settings.set("comfort_banking_use_battery", True)
    e.settings.set("hp.banking_use_battery", True)
    e.comfort.step(e.now())
    e.schedule.step(e.now())
    assert dict(e.comfort.requests)["room1"]["sources"] == ["pv", "battery"]
    assert dict(e.schedule.requests)["hp"]["sources"] == ["pv", "battery"]
