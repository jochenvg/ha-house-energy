"""Overload protection, the pure parts: the same results as the YAML templates."""

from datetime import datetime

from custom_components.house_energy.logic import overload as ov

PERIODS = {"Period 1": "00:00-08:00/1234567/+", "Period 2": "08:00-00:00/1234567/-"}


def thr(**kw):
    args = dict(voltage=230, current=10, apparent=2300, power_factor=0.98, grid_power=2200, occupied=True,
                batt_power=-500, max_discharge=5000, soc_is_ok=True, tou_discharge=True, cap_a=30)
    args.update(kw)
    return ov.threshold(**args)


def test_import_current():
    assert ov.import_current("12.345", "2500") == 12.35
    assert ov.import_current("12", "-300") == 0
    assert ov.import_current("unavailable", "100") is None
    assert ov.import_current("3", None) is None


def test_tou_period():
    t = ov.tou_period(PERIODS, datetime(2026, 12, 9, 7, 50))
    assert t == {"sign": "+", "into": 470, "left": 10}
    t = ov.tou_period(PERIODS, datetime(2026, 12, 9, 23, 0))
    assert t == {"sign": "-", "into": 900, "left": 60}  # 00:00 end = 1440
    assert ov.tou_period({"Period 1": "bad"}, datetime(2026, 12, 9, 7))["sign"] == ""
    assert ov.tou_period({"Period 1": "08:00-09:00/6/-"}, datetime(2026, 12, 9, 8, 30))["sign"] == ""  # Wednesday


def test_soc_ok_hysteresis():
    assert ov.soc_ok(16, 10, False) is True
    assert ov.soc_ok(15.5, 10, True) is True
    assert ov.soc_ok(15.5, 10, False) is False
    assert ov.soc_ok(14.9, 10, True) is False
    assert ov.soc_ok(None, 10, True) is False


def test_threshold_occupied_discharging():
    t = thr()
    # base 5000 + min(spare 4500, reserve 1900) = 6900 W / (230 x 0.98)
    assert t["threshold_w"] == 6900 and t["spare_battery_w"] == 4500
    assert t["state"] == 30  # capped (30.6 A)
    t = thr(occupied=False)
    assert t["base_w"] == 6000 and t["reserve_w"] == 900 and t["threshold_w"] == 6900


def test_threshold_without_battery():
    t = thr(tou_discharge=False)
    assert t["threshold_w"] == 5000 and t["state"] == round(5000 / (230 * 0.98), 2)
    t = thr(batt_power=800, grid_power=1500)  # grid charging
    assert t["grid_charging"] and not t["battery_may_discharge"] and t["threshold_w"] == 5000
    t = thr(soc_is_ok=False)
    assert t["threshold_w"] == 5000


def test_threshold_voltage_and_pf_fallbacks():
    t = thr(voltage=0, current=10, apparent=2400, power_factor=-1)
    assert t["volts"] == 240 and t["power_factor"] == 0.95
    t = thr(voltage=None, current=0.1, apparent=0, power_factor=0.5)
    assert t["volts"] == 230 and t["power_factor"] == 0.9


def records(**on):
    out = {}
    for k in ("pool_heat_pump", "bedroom_1_ac", "bedroom_2_ac", "bedroom_3_ac", "lounge_1_ac", "battery_grid_charge"):
        out[k] = {"links": {"control": f"x.{k}", "power": f"sensor.{k}_power"},
                  "start": {"by": on.get(k)} if k in on else {}}
    return out


def states(on):
    return lambda eid: "on" if eid.split(".", 1)[1] in on else "off"


def test_shed_plan_auto_first_then_manual():
    r = records(bedroom_1_ac="comfort", bedroom_3_ac="manual", lounge_1_ac="comfort")
    plan = ov.shed_plan(r, states({"bedroom_1_ac", "bedroom_3_ac", "lounge_1_ac"}), False)
    assert plan["auto"] == {"step": 2, "keys": ["bedroom_1_ac"], "power": ["sensor.bedroom_1_ac_power"]}
    assert plan["manual"]["step"] == 2
    r = records(bedroom_1_ac="comfort", bedroom_2_ac="manual", lounge_1_ac="comfort")
    plan = ov.shed_plan(r, states({"bedroom_1_ac", "bedroom_2_ac", "lounge_1_ac"}), False)
    assert plan["auto"]["keys"] == ["lounge_1_ac"]  # the pair is not all automation-started
    assert plan["manual"]["keys"] == ["bedroom_1_ac", "bedroom_2_ac"]


def test_shed_plan_grid_charge_only_while_charging():
    r = records()
    st = states({"battery_grid_charge"})
    assert ov.shed_plan(r, st, False) == {"auto": {}, "manual": {}}
    assert ov.shed_plan(r, st, True)["auto"]["keys"] == ["battery_grid_charge"]
    assert ov.running_count(r, st) == 0


def test_missing_control_entity_counts_as_off():
    r = {"bedroom_1_ac": {"links": {"control": "climate.gone"}}}
    assert ov.shed_plan(r, lambda e: None, False) == {"auto": {}, "manual": {}}
    assert ov.running_count(r, lambda e: None) == 0
