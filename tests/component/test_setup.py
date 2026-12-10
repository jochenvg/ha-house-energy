"""Setting up the integration from a config entry; the entities, services and the configuration round trip."""

from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from custom_components.house_energy.const import DOMAIN
from tests.component.harness import DEVICES, ROLES, reloaded, setup_house


def entity_ids(hass, domain, entry):
    reg = er.async_get(hass)
    return [e for e in er.async_entries_for_config_entry(reg, entry.entry_id) if e.domain == domain]


async def test_setup_creates_entities_for_the_configuration(hass):
    entry, engine, _ = await setup_house(hass)
    assert engine.ready and set(engine.devices) == {d["key"] for d in DEVICES}
    reg = er.async_get(hass)
    uids = {e.unique_id for e in er.async_entries_for_config_entry(reg, entry.entry_id)}
    assert f"{entry.entry_id}_balance_now" in uids and f"{entry.entry_id}_pv_nowcast" in uids
    assert f"{entry.entry_id}_setting_pump.minimum_run_h" in uids  # a timed load's settings
    assert f"{entry.entry_id}_setting_hp.allowed" in uids  # a thermal load's settings
    assert f"{entry.entry_id}_setting_room1.setpoint_offset" in uids
    assert f"{entry.entry_id}_setting_pump_mains.priority" not in uids  # mains have no priority
    assert f"{entry.entry_id}_load_state_room1" in uids
    assert f"{entry.entry_id}_price_grid_now" not in uids  # no tariff role: no price sensors
    assert f"{entry.entry_id}_overload_import_current" not in uids  # no grid current role
    assert hass.states.get(
        next(e.entity_id for e in entity_ids(hass, "binary_sensor", entry) if e.unique_id.endswith("_occupancy"))
    ) is not None


async def test_optional_roles_switch_features_on(hass):
    entry, engine, _ = await setup_house(hass, roles={
        "offpeak_schedule": "binary_sensor.t_offpeak", "grid_current": "sensor.t_grid_current",
        "battery_total_charge": "sensor.t_tc", "battery_total_discharge": "sensor.t_td", "battery_energy": "sensor.t_be"},
        states={"binary_sensor.t_offpeak": "on", "sensor.t_grid_current": "1", "sensor.t_tc": "100", "sensor.t_td": "80",
                "sensor.t_be": "3000"})
    uids = {e.unique_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}
    for k in ("price_grid_now", "price_grid_next", "price_battery_delivered", "battery_stored_energy_cost",
              "overload_import_current", "overload_level1_threshold", "overload_level1", "overload_level2"):
        assert f"{entry.entry_id}_{k}" in uids, k
    assert engine.house.grid_now() == (0.10, "offpeak")  # the default price settings: nothing house-specific
    engine.settings.set("price_offpeak", 0.07)
    assert engine.house.grid_now() == (0.07, "offpeak")


async def test_missing_roles_do_not_break_the_setup(hass):
    entry, engine, _ = await setup_house(hass, roles={}, devices=[])
    entry2_roles = dict(entry.options["roles"])
    assert set(entry2_roles) == set(ROLES)
    assert engine.devices == {} and engine.config_problems() == []


async def test_inconsistent_devices_raise_a_repair_issue(hass):
    bad = [dict(DEVICES[1], requires=["nobody"])]
    await setup_house(hass, devices=bad)
    assert ir.async_get(hass).async_get_issue(DOMAIN, "devices_invalid") is not None


async def test_config_problems_lists_missing_entities(hass):
    _, engine, _ = await setup_house(hass, roles={"weather": "weather.nowhere"})
    assert "role weather = weather.nowhere" in engine.config_problems()
    hass.states.async_remove("sensor.t_room1_temp")
    assert "room1.temperature = sensor.t_room1_temp" in engine.config_problems()


async def test_export_and_import_round_trip(hass):
    entry, engine, _ = await setup_house(hass)
    exported = await hass.services.async_call(DOMAIN, "export_config", {}, blocking=True, return_response=True)
    assert exported["roles"] == ROLES and {d["key"] for d in exported["devices"]} == set(engine.devices)
    exported["devices"] = [d for d in exported["devices"] if d["key"] in ("pump_mains", "pump", "dosing")]
    exported["params"] = {"contracted_power_w": 6000}
    res = await hass.services.async_call(DOMAIN, "import_config", {"config": exported}, blocking=True, return_response=True)
    assert res == {"ok": True, "problems": []}
    await reloaded(hass)
    engine = entry.runtime_data  # the entry reloaded
    assert set(engine.devices) == {"pump_mains", "pump", "dosing"} and engine.p.contracted_power_w == 6000


async def test_import_refuses_a_bad_configuration(hass):
    entry, engine, _ = await setup_house(hass)
    bad = {"roles": {"nonsense": "sensor.x"}, "params": {"nope": 1},
           "devices": [{"key": "a", "name": "A", "role": "load", "kind": "timed", "entity": "switch.a",
                        "requires": ["gone"]}, {"name": "no key"}]}
    res = await hass.services.async_call(DOMAIN, "import_config", {"config": bad}, blocking=True, return_response=True)
    assert res["ok"] is False
    assert any("unknown role" in p for p in res["problems"]) and any("unknown parameter" in p for p in res["problems"])
    assert any("unknown_requirement" in p for p in res["problems"])
    assert set(entry.runtime_data.devices) == {d["key"] for d in DEVICES}  # nothing changed


async def test_a_renamed_entity_is_followed(hass):
    entry, engine, _ = await setup_house(hass)
    reg = er.async_get(hass)
    hass.states.async_remove("switch.t_pump")
    reg.async_get_or_create("switch", "test", "pump_uid", suggested_object_id="t_pump")
    reg.async_update_entity("switch.t_pump", new_entity_id="switch.renamed_pump")
    await reloaded(hass)
    engine = entry.runtime_data
    assert engine.devices["pump"].entity == "switch.renamed_pump"
    assert engine.devices["dosing"].follows == "pump"


async def test_the_example_configuration_is_valid(hass):
    import json
    from pathlib import Path

    from custom_components.house_energy.services import async_import_config

    example = json.loads((Path(__file__).resolve().parents[2] / "examples" / "example-house.json").read_text())
    entry, _, _ = await setup_house(hass, devices=[])
    assert async_import_config(hass, entry, example) == []
    await reloaded(hass)
    engine = entry.runtime_data
    assert len(engine.devices) == 12 and engine.device_errors == []  # 11 devices and the implicit grid charge
    assert engine.p.contracted_power_w == 6900 and engine.role("battery_grid_charge_switch")


def _device(reg, entry, key):
    from homeassistant.helpers import device_registry as dr

    ident = entry.entry_id if key is None else f"{entry.entry_id}_{key}"
    return next(d for d in dr.async_entries_for_config_entry(reg, entry.entry_id) if (DOMAIN, ident) in d.identifiers)


async def test_a_loads_device_belongs_to_its_sub_entry(hass):
    from homeassistant.helpers import device_registry as dr

    entry, engine, _ = await setup_house(hass)
    reg, er_reg = dr.async_get(hass), er.async_get(hass)
    sid = next(s for s, sub in entry.subentries.items() if sub.data["key"] == "pump")
    dev = _device(reg, entry, "pump")
    assert dev.config_subentry_id == sid
    assert all(e.config_subentry_id == sid for e in er.async_entries_for_device(er_reg, dev.id))
    house = _device(reg, entry, None)
    assert house.config_subentry_id is None


async def test_a_device_linked_to_the_entry_is_moved_to_its_sub_entry(hass):
    from homeassistant.helpers import device_registry as dr

    from custom_components.house_energy.entities import link_devices

    entry, engine, _ = await setup_house(hass)
    reg = dr.async_get(hass)
    sid = next(s for s, sub in entry.subentries.items() if sub.data["key"] == "pump")
    dev = _device(reg, entry, "pump")
    reg.async_update_device(dev.id, new_config_subentry_id=None)  # as in 1.0.0
    assert reg.async_get(dev.id).config_subentry_id is None
    link_devices(hass, entry)
    assert reg.async_get(dev.id).config_subentry_id == sid


async def test_a_load_whose_entity_is_unavailable_counts_as_running_while_its_power_says_so(hass):
    from tests.component.harness import set_states

    _, e, _ = await setup_house(hass, states={"switch.t_pump_mains": "on"})
    pump = e.devices["pump"]
    assert hass.states.get("switch.t_pump").state == "unavailable"
    set_states(hass, {"sensor.t_pump_power": "7.7"})  # standby of the meter
    assert not e.is_on(pump)
    set_states(hass, {"sensor.t_pump_power": "143"})
    assert e.is_on(pump)
    set_states(hass, {"switch.t_pump_mains": "off"})  # behind a switched-off mains it does not run
    assert not e.is_on(pump)
    set_states(hass, {"switch.t_pump_mains": "on", "switch.t_pump": "off"})  # a reachable entity is believed
    assert not e.is_on(pump)
    set_states(hass, {"sensor.t_pump_power": "143", "switch.t_pump": "unavailable"})
    room = e.devices["room1"]  # a shared meter says nothing about one load
    set_states(hass, {"sensor.t_ac_meter": "900", "climate.t_room1": "unavailable"})
    assert not e.is_on(room)


async def test_the_running_power_is_a_parameter(hass):
    from tests.component.harness import set_states

    _, e, _ = await setup_house(hass, params={"running_power_w": 200}, states={"switch.t_pump_mains": "on"})
    set_states(hass, {"sensor.t_pump_power": "143"})
    assert not e.is_on(e.devices["pump"])
    set_states(hass, {"sensor.t_pump_power": "250"})
    assert e.is_on(e.devices["pump"])


class _FakeDb:
    def __init__(self, rows, reference=None):
        self.rows, self.args, self.reference, self.reference_args = rows, None, reference or [], None

    async def interval_reference(self, *names, **options):
        self.reference_args = (names, options)
        return self.reference

    async def interval_sums(self, device, component, since, until):
        self.args = (device, component, since, until)
        return self.rows


def _with_meter(e, rows, reference=None):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    e.emdata = SimpleNamespace(db=_FakeDb(rows, reference), device_id="shelly1",
                               accounting=SimpleNamespace(channels={"em1data:0": "grid"}),
                               async_close=AsyncMock(), stop=lambda: None)
    return e.emdata.db


async def test_backfill_billing_reports_a_dry_run_and_changes_nothing(hass):
    _, e, _ = await setup_house(hass)
    t = 1_700_000_400 // 3600 * 3600
    db = _with_meter(e, [(t, 500.0, 0.0, 15), (t + 900, 0.0, 200.0, 15), (t + 1800, 300.0, 100.0, 14)])
    res = await hass.services.async_call(DOMAIN, "backfill_billing", {}, blocking=True, return_response=True)
    assert res["dry_run"] is True and res["written"] is False and res["intervals"] == 3 and res["incomplete_intervals"] == 1
    assert (res["billed_import_kwh"], res["credited_export_kwh"]) == (0.7, 0.2) and res["channel"] == "em1data:0"
    assert db.args[:2] == ("shelly1", "em1data:0") and e.house.settlement.import_kwh == 0.0


async def test_backfill_billing_needs_the_database(hass):
    import pytest
    from homeassistant.exceptions import ServiceValidationError

    _, e, _ = await setup_house(hass)
    e.emdata = None
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "backfill_billing", {}, blocking=True, return_response=True)


async def test_backfill_billing_writes_statistics_and_the_totals(hass):
    from unittest.mock import MagicMock, patch

    _, e, _ = await setup_house(hass)
    t = 1_700_000_400 // 3600 * 3600
    _with_meter(e, [(t, 500.0, 0.0, 15), (t + 900, 0.0, 200.0, 15), (t + 3600, 100.0, 600.0, 15)])
    imported = []
    recorder = MagicMock()
    recorder.async_clear_statistics.side_effect = lambda ids, on_done=None: on_done()
    with patch("homeassistant.components.recorder.get_instance", return_value=recorder), \
            patch("custom_components.house_energy.backfill.async_call_later"), \
            patch("homeassistant.components.recorder.statistics.async_import_statistics",
                  side_effect=lambda hass_, meta, stats: imported.append((meta["statistic_id"], list(stats)))):
        res = await hass.services.async_call(DOMAIN, "backfill_billing", {"dry_run": False}, blocking=True,
                                             return_response=True)
    assert res["written"] is True and res["hours"] == 2
    by_id = dict(imported)
    assert set(by_id) == {"sensor.house_energy_grid_import_billed_15_min_net",
                          "sensor.house_energy_grid_export_credited_15_min_net"}
    billed = by_id["sensor.house_energy_grid_import_billed_15_min_net"]
    assert [(s["sum"], s["state"]) for s in billed] == [(0.5, 0.5), (0.5, 0.5)]
    credited = by_id["sensor.house_energy_grid_export_credited_15_min_net"]
    assert [s["sum"] for s in credited] == [0.2, 0.7]
    assert e.house.settlement.import_kwh == 0.5 and e.house.settlement.export_kwh == 0.7
    recorder.async_clear_statistics.assert_called_once()


WEEK = {d: [{"from": "00:00:00", "to": "08:00:00"}, {"from": "22:00:00", "to": "24:00:00"}]
        for d in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")}


async def test_backfill_billing_prices_the_history_when_the_off_peak_hours_are_given(hass):
    from unittest.mock import MagicMock, patch

    _, e, _ = await setup_house(hass, settings={"price_offpeak": 0.1, "price_peak": 0.2, "price_surplus": 0.05})
    await hass.config.async_set_time_zone("UTC")
    t = 1_765_353_600  # 2025-12-10 08:00:00 UTC, a Wednesday: peak
    rows = [(t, 1000.0, 0.0, 15), (t + 900, 0.0, 400.0, 15), (t + 14 * 3600, 1000.0, 0.0, 15)]  # the last one at 22:00: off-peak
    _with_meter(e, rows)
    imported = []
    recorder = MagicMock()
    recorder.async_clear_statistics.side_effect = lambda ids, on_done=None: on_done()
    with patch("homeassistant.components.recorder.get_instance", return_value=recorder), \
            patch("custom_components.house_energy.backfill.async_call_later"), \
            patch("homeassistant.components.recorder.statistics.async_import_statistics",
                  side_effect=lambda hass_, meta, stats: imported.append((meta["statistic_id"], meta["unit_of_measurement"],
                                                                          list(stats)))):
        res = await hass.services.async_call(DOMAIN, "backfill_billing", {"dry_run": False, "offpeak_hours": WEEK},
                                             blocking=True, return_response=True)
    assert res["written"] is True and (res["cost"], res["compensation"]) == (0.3, 0.02)  # 1 x 0.2 + 1 x 0.1; 0.4 x 0.05
    by_id = {i: (u, s) for i, u, s in imported}
    assert len(by_id) == 4
    cost_unit, cost = by_id["sensor.house_energy_grid_import_cost_15_min_net"]
    assert cost_unit == hass.config.currency and [s["sum"] for s in cost] == [0.2, 0.3]
    assert e.house.settlement.cost == 0.3 and e.house.settlement.compensation == 0.02


async def test_the_backfill_realigns_a_sum_that_restarted_from_zero(hass):
    from unittest.mock import MagicMock, patch

    from custom_components.house_energy.backfill import async_realign

    instance = MagicMock()

    async def run(fn):
        return fn()
    instance.async_add_executor_job = run
    rows = {"sensor.a": [{"state": 693.794, "sum": 0.0}], "sensor.b": [{"state": 81.64, "sum": 81.64}],
            "sensor.c": []}
    with patch("homeassistant.components.recorder.get_instance", return_value=instance), \
            patch("homeassistant.components.recorder.statistics.get_last_short_term_statistics",
                  side_effect=lambda hass_, n, sid, conv, types: {sid: rows[sid]}):
        done = await async_realign(hass, {"sensor.a": "kWh", "sensor.b": "EUR", "sensor.c": "kWh"}, 1_796_936_000)
    assert done == ["sensor.a"]
    sid, start, missing, unit = instance.async_adjust_statistics.call_args.args
    assert (sid, round(missing, 3), unit) == ("sensor.a", 693.794, "kWh")
    assert start.minute == 0 and start.second == 0  # from the hour of the backfill
    instance.async_adjust_statistics.assert_called_once()


async def test_backfill_production_reports_a_dry_run_and_writes_hourly_statistics(hass):
    from unittest.mock import AsyncMock, MagicMock, patch

    _, e, _ = await setup_house(hass)
    t = 1_700_000_400 // 3600 * 3600
    e.statistics = AsyncMock(return_value={"sensor.t_pv_power": [{"start": t, "mean": 1000.0}, {"start": t + 3600, "mean": 2500.0},
                                                                  {"start": t + 3 * 3600, "mean": 500.0}]})
    res = await hass.services.async_call(DOMAIN, "backfill_production", {}, blocking=True, return_response=True)
    assert res["dry_run"] is True and res["written"] is False and res["hours"] == 3 and res["missing_hours"] == 1
    assert res["production_kwh"] == 4.0 and res["source"] == "sensor.t_pv_power" and e.house.production.total_kwh == 0.0
    imported = []
    recorder = MagicMock()
    recorder.async_clear_statistics.side_effect = lambda ids, on_done=None: on_done()
    with patch("homeassistant.components.recorder.get_instance", return_value=recorder), \
            patch("custom_components.house_energy.backfill.async_call_later"), \
            patch("homeassistant.components.recorder.statistics.async_import_statistics",
                  side_effect=lambda hass_, meta, stats: imported.append((meta["statistic_id"], list(stats)))):
        res = await hass.services.async_call(DOMAIN, "backfill_production", {"dry_run": False}, blocking=True,
                                             return_response=True)
    assert res["written"] is True
    sid, stats = imported[0]
    assert sid == "sensor.house_energy_pv_production_dc_before_the_battery" and [s["sum"] for s in stats] == [1.0, 3.5, 4.0]
    assert e.house.production.total_kwh == 4.0 and e.house.production.floor is not None


async def test_backfill_billing_uses_the_utilitys_readings_where_a_reference_table_has_them(hass):
    _, e, _ = await setup_house(hass)
    t = 1_700_000_400 // 900 * 900
    db = _with_meter(e, [(t, 800.0, 0.0, 15), (t + 900, 800.0, 0.0, 15)], reference=[(t, 1.0, 0.0)])
    res = await hass.services.async_call(DOMAIN, "backfill_billing", {"reference": True}, blocking=True, return_response=True)
    assert res["from_reference"] == 1 and res["from_meter"] == 1 and res["meter_intervals_replaced"] == 1
    assert res["billed_import_kwh"] == 1.8 and res["reference_table"] == "eredes"  # 1.0 (utility) + 0.8 (meter)
    names, options = db.reference_args
    assert names == ("eredes", "time", "consumed", "returned") and options["factor"] == 0.25 and options["time_is_end"] is True
    res = await hass.services.async_call(DOMAIN, "backfill_billing", {}, blocking=True, return_response=True)
    assert res["billed_import_kwh"] == 1.6 and "reference_table" not in res  # without the option: the meter only


async def test_the_reference_table_options_are_checked(hass):
    import pytest
    from homeassistant.exceptions import ServiceValidationError

    from custom_components.house_energy.backfill import reference_options

    assert reference_options(None) is None and reference_options(False) is None
    assert reference_options({"unit": "kWh", "time_is": "start"})["table"] == "eredes"
    with pytest.raises(ServiceValidationError):
        reference_options({"unit": "MW"})


async def test_table_and_column_names_are_not_put_into_a_query_unchecked():
    import pytest

    from custom_components.house_energy.db import Database

    with pytest.raises(ValueError, match="letters"):
        await Database("postgres://x").interval_reference(
            'eredes"; DROP TABLE x; --', "time", "a", "b", factor=1, time_is_end=True, since=None, until=1)
