"""Grid overload protection in the integration (option "overload"): live does what packages/overload.yaml and the two
owner automations did; shadow computes and compares, and never acts."""

import pytest
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events

from custom_components.house_energy import overload as ovm
from custom_components.house_energy.const import DOMAIN
from custom_components.house_energy.logic import overload as ov

CALLS: list[tuple[str, str, dict]] = []
B1, LOUNGE, CHARGE, MAINS4, AC4 = ("climate.bedroom_1_ac", "climate.lounge_1_ac", "switch.batteries_charge_from_grid",
                                   "switch.bedroom_4_ac_mains", "climate.bedroom_4_ac")


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    for name, v in (("POLL_S", 0.01), ("TRY_S", 0.05), ("STEP_WAIT_S", 0.1), ("BLIND_STEP_S", 0.05),
                    ("EMERGENCY_SETTLE_S", 0), ("OWNER_CHARGE_WAIT_S", 0.1), ("MAINS_WAIT_S", 0.1),
                    ("AC_REPORT_WAIT_S", 0.1), ("AC_SETTLE_S", 0)):
        monkeypatch.setattr(ovm, name, v)
    monkeypatch.setattr(ov, "LEVEL1_DELAY_S", 0)
    monkeypatch.setattr(ov, "LEVEL2_DELAY_S", 0)
    CALLS.clear()


async def devices(hass: HomeAssistant, respond: bool = True) -> None:
    """Fake device services (the switch component is set up first, so its own services do not replace these)."""
    assert await async_setup_component(hass, "switch", {})
    s = hass.states

    def ids(call: ServiceCall) -> list[str]:
        e = call.data["entity_id"]
        return e if isinstance(e, list) else [e]

    @callback
    def handler(call: ServiceCall) -> None:
        CALLS.append((call.domain, call.service, dict(call.data)))
        if not respond or call.domain not in ("climate", "switch"):
            return
        for eid in ids(call):
            st = s.get(eid)
            s.async_set(eid, "off" if call.service == "turn_off" else "on", st.attributes if st else {})

    for domain, svc in (("climate", "turn_off"), ("switch", "turn_off"), ("switch", "turn_on"), ("button", "press"),
                        ("logbook", "log"), ("persistent_notification", "create")):
        hass.services.async_register(domain, svc, handler)


def rec(hass: HomeAssistant, key: str, data: dict) -> None:
    hass.states.async_set(f"sensor.load_state_{key}", "t", {"key": key, "data": data})


def seed(hass: HomeAssistant, current: str = "10") -> None:
    s = hass.states.async_set
    s(ovm.CURRENT, current)
    s(ovm.POWER, "2300")
    s(ovm.VOLTAGE, "230")
    s(ovm.PF, "0.98")
    s(ovm.APPARENT, "2350")
    s(ovm.BATT_POWER, "0")
    s(ovm.MAX_DISCHARGE, "5000")
    s("sensor.batteries_state_of_capacity", "50")
    s(ovm.EOD, "10")
    s("sensor.batteries_tou_charging_and_discharging_periods", "ok", {"Period 1": "00:00-00:00/1234567/+"})
    s("binary_sensor.house_occupancy", "on")
    s(ovm.CHARGE_POWER, "1000")
    s(ovm.FORCIBLE, "Stopped")
    s(B1, "heat")
    s(LOUNGE, "heat")
    s(AC4, "off")
    s(MAINS4, "on")
    s(CHARGE, "on")
    s("sensor.bedroom_1_ac_power", "900")
    rec(hass, "bedroom_1_ac", {"links": {"control": B1, "power": "sensor.bedroom_1_ac_power"},
                               "start": {"by": "comfort"}, "bars": {}})
    rec(hass, "lounge_1_ac", {"links": {"control": LOUNGE}, "start": {"by": "manual"}, "bars": {}})
    rec(hass, "bedroom_4_ac", {"links": {"control": AC4, "mains": MAINS4}, "start": {}, "bars": {}})
    rec(hass, "battery_grid_charge", {"links": {"control": CHARGE}, "bars": {}})


async def start(hass: HomeAssistant, mode: str = "live"):
    await hass.config.async_set_time_zone("Europe/Lisbon")
    entry = MockConfigEntry(domain=DOMAIN, title="House energy", options={"actions": True, "overload": mode})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry.runtime_data


async def settle(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_entities_and_threshold(hass: HomeAssistant) -> None:
    seed(hass)
    await devices(hass)
    await start(hass)
    assert hass.states.get("sensor.overload_grid_import_current").state == "10.0"
    t = hass.states.get("sensor.overload_level1_threshold")
    assert float(t.state) == round(5000 / (230 * 0.98), 2)  # charge period: no battery spare
    assert t.attributes["reserve_w"] == 1900 and t.attributes["occupied"] is True
    assert hass.states.get("binary_sensor.overload_battery_soc_ok").state == "on"
    assert hass.states.get("binary_sensor.overload_level1").state == "off"
    assert hass.states.get("sensor.overload_shed_plan").attributes["plan"]["auto"]["keys"] == ["bedroom_1_ac"]
    assert hass.states.get("sensor.house_energy_overload").state == "live"


async def test_level1_sheds_automation_loads_first_then_manual(hass: HomeAssistant) -> None:
    seed(hass)
    await devices(hass)
    e = await start(hass)
    writes = async_capture_events(hass, "load_state_set")
    hass.states.async_set(ovm.CURRENT, "30")
    await settle(hass)
    offs = [c[2]["entity_id"] for c in CALLS if c[1] == "turn_off"]
    assert offs == [B1, LOUNGE]  # the automation-started step first, then the manual one
    shed = {w.data["key"]: w.data["patch"] for w in writes if "overload" in w.data["patch"]}
    assert shed["bedroom_1_ac"]["overload"]["state"] == "shed" and shed["bedroom_1_ac"]["overload"]["level"] == "1"
    assert shed["bedroom_1_ac"]["bars"]["overload"]["reason"].endswith("(automation-started)")
    assert shed["lounge_1_ac"]["bars"]["overload"]["reason"].endswith("(manual)")
    assert shed["lounge_1_ac"]["start"] == {"by": None, "off_at": shed["lounge_1_ac"]["overload"]["at"]}
    assert e.registry.data("bedroom_1_ac")["bars"]["overload"] is not None
    assert any(c[2].get("notification_id") == "overload_nothing_to_shed" for c in CALLS)


async def test_shed_that_fails_is_recorded_and_notified(hass: HomeAssistant) -> None:
    seed(hass)
    await devices(hass, respond=False)
    e = await start(hass)
    ok = await e.overload.shed("bedroom_1_ac", "1", 2, "test")
    assert ok is False
    assert len([c for c in CALLS if c[1] == "turn_off"]) == 3
    assert e.registry.data("bedroom_1_ac")["overload"]["state"] == "shed_failed"
    assert e.registry.data("bedroom_1_ac")["start"] == {"by": "comfort"}  # unchanged
    assert any(c[2].get("notification_id") == "overload_shed_failed_bedroom_1_ac" for c in CALLS)


async def test_level2_emergency_stop(hass: HomeAssistant) -> None:
    seed(hass)
    await devices(hass)
    hass.states.async_set(ovm.FORCIBLE, "Charging")
    e = await start(hass)
    hass.states.async_set(ovm.CURRENT, "33")
    await settle(hass)
    sw = next(c for c in CALLS if c[:2] == ("switch", "turn_off"))
    assert sw[2]["entity_id"] == [MAINS4, CHARGE]
    cl = next(c for c in CALLS if c[:2] == ("climate", "turn_off") and isinstance(c[2]["entity_id"], list))
    assert sorted(cl[2]["entity_id"]) == [B1, LOUNGE]
    assert ("button", "press") in [c[:2] for c in CALLS]
    d4 = e.registry.data("bedroom_4_ac")["overload"]
    assert d4["level"] == 2 and d4["method"] == "both" and d4["mains_was_on"] is True
    assert any(c[2].get("notification_id") == "overload_level2" for c in CALLS)


async def test_blind_bars_sheds_automation_loads_and_clears(hass: HomeAssistant, monkeypatch) -> None:
    seed(hass)
    await devices(hass)
    e = await start(hass)
    monkeypatch.setattr(ov, "BLIND_SHED_S", 0.2)
    monkeypatch.setattr(ov, "BLIND_CLEAR_S", 0)
    hass.states.async_set(ovm.CURRENT, "unavailable")
    await settle(hass)
    assert hass.states.get("binary_sensor.overload_blind").state == "on"
    assert all((e.registry.data(k).get("bars") or {}).get("overload_blind") for k in e.registry.keys
               if e.registry.data(k))
    assert not [c for c in CALLS if c[1] == "turn_off"]
    e.overload._since["blind"] -= 1  # noqa: SLF001 - 5 minutes later
    e.overload.evaluate()
    await settle(hass)
    assert [c[2]["entity_id"] for c in CALLS if c[1] == "turn_off"] == [B1]  # manual loads are left alone
    assert e.registry.data("bedroom_1_ac")["overload"]["level"] == "blind"
    hass.states.async_set(ovm.CURRENT, "5")
    await settle(hass)
    e.overload.evaluate()
    await settle(hass)
    assert not any((e.registry.data(k).get("bars") or {}).get("overload_blind") for k in e.registry.keys)


async def test_bars_lifted_after_an_hour_and_the_owners_restore(hass: HomeAssistant) -> None:
    seed(hass, current="0")
    await devices(hass)
    hass.states.async_set(CHARGE, "off")
    hass.states.async_set(MAINS4, "off")
    old = "2026-01-01T00:00:00+00:00"
    bar = {"since": old, "until": "2026-01-01T01:00:00+00:00", "reason": "x"}
    rec(hass, "battery_grid_charge", {"links": {"control": CHARGE}, "bars": {"overload": bar},
                                      "overload": {"state": "shed", "level": "1", "at": old}})
    rec(hass, "bedroom_4_ac", {"links": {"control": AC4, "mains": MAINS4}, "bars": {"overload": bar},
                               "overload": {"state": "shed", "level": 2, "at": old, "mains_was_on": True}})
    e = await start(hass)
    await settle(hass)  # the start tick: lift, then the owners
    await e.overload._tick()  # noqa: SLF001 - the next 5-minute tick sees the released records
    await settle(hass)
    assert e.registry.data("battery_grid_charge")["overload"]["state"] == "released"
    assert e.registry.data("battery_grid_charge")["bars"]["overload"] is None
    assert hass.states.get(CHARGE).state == "on"
    own = e.registry.data("battery_grid_charge")["owner"]
    assert own["switch_on"] is True and own["rule"].startswith("room")
    assert hass.states.get(MAINS4).state == "on"
    assert e.registry.data("bedroom_4_ac")["owner"]["ac_resumed_and_forced_off"] is False
    n = len(CALLS)
    await e.overload._tick()  # noqa: SLF001 - restored once only
    await settle(hass)
    assert not [c for c in CALLS[n:] if c[1] == "turn_on"]


async def test_shadow_compares_and_never_acts(hass: HomeAssistant) -> None:
    seed(hass)
    await devices(hass)
    s = hass.states.async_set
    thr = round(5000 / (230 * 0.98), 2)
    s("sensor.overload_grid_import_current", "10.0")
    s("sensor.overload_level1_threshold", str(thr))
    s("binary_sensor.overload_battery_soc_ok", "on")
    s("binary_sensor.overload_level1", "off")
    s("binary_sensor.overload_level2", "off")
    s("binary_sensor.overload_blind", "off")
    s("sensor.overload_shed_plan", "2", {"plan": {"auto": {"step": 2, "keys": ["bedroom_1_ac"]},
                                                  "manual": {"step": 2, "keys": ["bedroom_1_ac"]}}})
    e = await start(hass, "shadow")
    e.overload.evaluate()
    assert e.overload.compare["checks"] >= 1 and e.overload.compare["differences"] == {}
    assert hass.states.get("sensor.house_energy_overload").state == "shadow: agrees"
    hass.states.async_set(ovm.CURRENT, "33")
    await settle(hass)
    assert not [c for c in CALLS if c[1] in ("turn_off", "turn_on", "press")]
    assert e.overload.recent[0]["result"] == "shadow: not acted"
    assert hass.states.get("sensor.overload_level1_threshold").state == str(thr)  # the YAML's, not replaced
