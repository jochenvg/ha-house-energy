"""Device actions in the integration (option "actions"): the ports of the YAML device scripts."""

import pytest
from homeassistant.core import HomeAssistant, ServiceCall, callback
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events, async_mock_service

from custom_components.house_energy import actions as act
from custom_components.house_energy.const import DOMAIN

AC = "climate.bedroom_1_ac"
CALLS: list[tuple[str, str, dict]] = []


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(act, "POLL_S", 0.01)
    monkeypatch.setattr(act, "TRY_S", 0.05)
    CALLS.clear()


def devices(hass: HomeAssistant, respond: bool = True) -> None:
    """Fake devices: climate, switch, select, number services that change the states (or not)."""
    s = hass.states

    @callback
    def climate(call: ServiceCall) -> None:
        CALLS.append(("climate", call.service, dict(call.data)))
        if not respond:
            return
        eid = call.data["entity_id"]
        eid = eid[0] if isinstance(eid, list) else eid
        st = s.get(eid)
        attrs = dict(st.attributes)
        state = st.state
        if call.service == "set_hvac_mode":
            state = call.data["hvac_mode"]
        elif call.service == "turn_off":
            state = "off"
        elif call.service == "set_temperature":
            attrs["temperature"] = call.data["temperature"]
        s.async_set(eid, state, attrs)

    @callback
    def switch(call: ServiceCall) -> None:
        CALLS.append(("switch", call.service, dict(call.data)))
        eid = call.data["entity_id"]
        eid = eid[0] if isinstance(eid, list) else eid
        s.async_set(eid, "on" if call.service == "turn_on" else "off")

    @callback
    def other(call: ServiceCall) -> None:
        CALLS.append((call.domain, call.service, dict(call.data)))

    for svc in ("set_hvac_mode", "set_temperature", "set_fan_mode", "turn_off"):
        hass.services.async_register("climate", svc, climate)
    for svc in ("turn_on", "turn_off"):
        hass.services.async_register("switch", svc, switch)
    hass.services.async_register("select", "select_option", other)
    hass.services.async_register("logbook", "log", other)
    hass.services.async_register("persistent_notification", "create", other)


def seed(hass: HomeAssistant, ac_state: str = "off", data: dict | None = None) -> None:
    s = hass.states.async_set
    s(AC, ac_state, {"hvac_modes": ["off", "heat", "cool"], "min_temp": 16, "max_temp": 30, "target_temp_step": 1,
                     "temperature": 18})
    s("sensor.overload_level1_threshold", "20", {"volts": 230, "power_factor": 0.95})
    s("sensor.overload_grid_import_current", "5")
    s("sensor.load_state_bedroom_1_ac", "t", {"key": "bedroom_1_ac", "data": data or {
        "links": {"control": AC}, "profile": {"peak_w": 1200}, "bars": {"overload": None}}})


async def start(hass: HomeAssistant):
    await hass.config.async_set_time_zone("Europe/Lisbon")
    entry = MockConfigEntry(domain=DOMAIN, title="House energy", options={"actions": True})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry.runtime_data


async def test_ac_start_registers_commands_in_order_and_records(hass: HomeAssistant) -> None:
    seed(hass)
    devices(hass)
    e = await start(hass)
    writes = async_capture_events(hass, "load_state_set")
    e.call("script", "load_start_climate", {"key": "bedroom_1_ac", "by": "comfort", "hvac_mode": "heat",
                                            "temperature": 21.4, "reason": "occupied: cold"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [(d, sv) for d, sv, _ in CALLS if d == "climate"] == [("climate", "set_hvac_mode"), ("climate", "set_temperature")]
    assert CALLS[1][2]["temperature"] == 21  # rounded to the step
    patches = [w.data["patch"] for w in writes]
    assert patches[0]["start"]["by"] == "comfort" and patches[0]["start"]["reason"] == "occupied: cold"
    assert patches[1]["start"]["settings"] == {"hvac_mode": "heat", "temperature": 21, "fan_mode": None}
    assert patches[1]["start"]["settings_ok"] is True
    r = e.actions.recent[0]
    assert r["ok"] is True and r["action"] == "load_start_climate" and r["key"] == "bedroom_1_ac"
    assert hass.states.get(AC).state == "heat"


async def test_ac_start_refused_without_budget_or_with_a_bar(hass: HomeAssistant) -> None:
    seed(hass)
    devices(hass)
    hass.states.async_set("sensor.overload_grid_import_current", "16")  # 16 + 5.5 A > 20 A
    e = await start(hass)
    r = await e.actions.load_start_climate("bedroom_1_ac", "comfort", "heat", temperature=21)
    assert r["ok"] is False and r["reason"].startswith("no room: 16.0 A import")
    hass.states.async_set("sensor.overload_grid_import_current", "5")
    hass.states.async_set("sensor.load_state_bedroom_1_ac", "t2", {"key": "bedroom_1_ac", "data": {
        "links": {"control": AC}, "bars": {"overload": {"at": "x"}}}})
    await hass.async_block_till_done()
    r = await e.actions.load_start_climate("bedroom_1_ac", "comfort", "heat", temperature=21)
    assert r == {"ok": False, "reason": "barred: overload"}
    r = await e.actions.load_start_climate("bedroom_1_ac", "comfort", "dry")
    assert r["reason"] == "hvac_mode dry not supported"
    assert not [c for c in CALLS if c[0] == "climate"]


async def test_ac_that_does_not_respond_fails_loudly(hass: HomeAssistant) -> None:
    seed(hass)
    devices(hass, respond=False)
    e = await start(hass)
    r = await e.actions.load_start_climate("bedroom_1_ac", "comfort", "heat", temperature=21)
    assert r["ok"] is False and r["reason"] == "device did not accept all settings"
    assert len([c for c in CALLS if c[1] == "set_hvac_mode"]) == 3  # three tries
    assert any(c[:2] == ("persistent_notification", "create") for c in CALLS)


async def test_ac_stop_leaves_a_manual_run_alone(hass: HomeAssistant) -> None:
    seed(hass, "heat", {"links": {"control": AC}, "start": {"by": "manual"}})
    devices(hass)
    e = await start(hass)
    r = await e.actions.load_stop_climate("bedroom_1_ac", "comfort")
    assert r["ok"] is False and "manual" in r["reason"]
    r = await e.actions.load_stop_climate("bedroom_1_ac", "comfort", force=True)
    assert r["ok"] is True and hass.states.get(AC).state == "off"


async def test_pool_pump_stop_stops_the_heat_pump_first_and_dedupes(hass: HomeAssistant) -> None:
    s = hass.states.async_set
    s("switch.back_garden_pool_pump_power", "on")
    s("switch.pool_ph_orp", "on")
    s("climate.pool_heat_pump", "heat", {"hvac_modes": ["off", "heat"]})
    s("sensor.pool_heat_pump_mains_power", "300")  # the compressor unloads: the sequence waits
    s("input_boolean.pool_heating", "on")
    e = await start(hass)
    devices(hass)  # after the integration: its switch platform loads the real switch services
    assert e.actions.run("pool_pump_stop", {"reason": "not wanted"}) is True
    await hass.async_block_till_done()
    assert e.actions.run("pool_pump_stop", {"reason": "again"}) is False  # still running: not queued twice
    assert [c[1] for c in CALLS if c[0] == "switch"] == []  # the pump waits for the heat pump
    s("sensor.pool_heat_pump_mains_power", "0.4")
    await hass.async_block_till_done(wait_background_tasks=True)
    order = [(d, sv, c.get("entity_id")) for d, sv, c in CALLS if d in ("climate", "switch")]
    assert order == [("climate", "turn_off", "climate.pool_heat_pump"), ("switch", "turn_off", "switch.pool_ph_orp"),
                     ("switch", "turn_off", "switch.back_garden_pool_pump_power")]  # heat pump mains kept: heating on
    assert e.actions.recent[0]["ok"] is True


async def test_pool_heat_start_needs_the_pump(hass: HomeAssistant) -> None:
    hass.states.async_set("switch.back_garden_pool_pump_power", "off")
    devices(hass)
    e = await start(hass)
    r = await e.actions.pool_heat_start(28, "heat")
    assert r == {"ok": False, "reason": "pool pump is not running (interlock)"}


async def test_without_the_option_the_scripts_are_called(hass: HomeAssistant) -> None:
    calls = async_mock_service(hass, "script", "load_stop_climate")
    await hass.config.async_set_time_zone("Europe/Lisbon")
    entry = MockConfigEntry(domain=DOMAIN, title="House energy")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    entry.runtime_data.call("script", "load_stop_climate", {"key": "bedroom_1_ac", "by": "comfort"})
    await hass.async_block_till_done()
    assert len(calls) == 1


async def test_pool_heating_setting_drives_the_heat_pump_mains(hass: HomeAssistant) -> None:
    s = hass.states.async_set
    s("input_boolean.pool_heating", "on")
    s("climate.pool_heat_pump", "heat", {"hvac_modes": ["off", "heat"]})
    s("sensor.pool_heat_pump_mains_power", "0.2")
    s("switch.pool_heat_pump_mains", "on")
    await hass.config.async_set_time_zone("Europe/Lisbon")
    entry = MockConfigEntry(domain=DOMAIN, title="House energy", options={"actions": True, "own_settings": True})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    e = entry.runtime_data
    devices(hass)

    @callback
    def boolean(call: ServiceCall) -> None:
        s(call.data["entity_id"], "on" if call.service == "turn_on" else "off")
    for svc in ("turn_on", "turn_off"):
        hass.services.async_register("input_boolean", svc, boolean)

    e.settings.set("pool_heating", False)  # the integration's switch: the helper follows, the heat pump stops
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("input_boolean.pool_heating").state == "off"
    assert hass.states.get("climate.pool_heat_pump").state == "off"
    assert hass.states.get("switch.pool_heat_pump_mains").state == "off"

    s("input_boolean.pool_heating", "on")  # on the helper (dashboard): the mains comes back
    await hass.async_block_till_done(wait_background_tasks=True)
    assert e.settings.get("pool_heating") is True
    assert hass.states.get("switch.pool_heat_pump_mains").state == "on"
    assert [r["action"] for r in e.actions.recent][:2] == ["pool_heating_switch", "pool_heating_switch"]
