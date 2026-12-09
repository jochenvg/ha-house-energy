"""Overload protection, the pure parts."""

from logic import overload as ov
from logic.overload import Limits, ShedItem

LIM = Limits(contracted_w=6900, reserve_occupied_w=1900, reserve_vacant_w=900, nominal_v=230, default_pf=0.95,
             min_pf=0.9, cap_a=30)


def thr(**kw):
    args = dict(limits=LIM, voltage=230, current=10, apparent=2300, power_factor=0.98, grid_power=2200, occupied=True,
                batt_power=-500, max_discharge=5000, soc_is_ok=True, discharge_period=True)
    args.update(kw)
    return ov.threshold(**args)


def test_import_current():
    assert ov.import_current("12.345", "2500") == 12.35
    assert ov.import_current("12", "-300") == 0
    assert ov.import_current("unavailable", "100") is None
    assert ov.import_current("3", None) is None


def test_soc_ok_hysteresis():
    assert ov.soc_ok(16, 10, False, 6, 5) is True
    assert ov.soc_ok(15.5, 10, True, 6, 5) is True
    assert ov.soc_ok(15.5, 10, False, 6, 5) is False
    assert ov.soc_ok(14.9, 10, True, 6, 5) is False
    assert ov.soc_ok(None, 10, True, 6, 5) is False
    assert ov.soc_ok(12, 10, False, 2, 1) is True  # the margins are parameters


def test_threshold_occupied_discharging():
    t = thr()
    # base 5000 + min(spare 4500, reserve 1900) = 6900 W / (230 x 0.98)
    assert t["threshold_w"] == 6900 and t["spare_battery_w"] == 4500
    assert t["state"] == 30  # capped (30.6 A)
    t = thr(occupied=False)
    assert t["base_w"] == 6000 and t["reserve_w"] == 900 and t["threshold_w"] == 6900


def test_threshold_follows_the_installation():
    small = Limits(contracted_w=3450, reserve_occupied_w=500, reserve_vacant_w=200, nominal_v=230, default_pf=0.95,
                   min_pf=0.9, cap_a=14)
    t = thr(limits=small, discharge_period=False)
    assert t["threshold_w"] == 2950 and t["state"] == round(2950 / (230 * 0.98), 2)
    assert thr(limits=small)["cap_a"] == 14


def test_threshold_without_battery():
    t = thr(discharge_period=False)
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


def items(**on):
    steps = {"hp": 1, "b1": 2, "b2": 2, "b3": 3, "lounge": 5, "grid_charge": 90}
    return [ShedItem(k, step, f"x.{k}", f"sensor.{k}_power", auto=on.get(k) not in (None, "manual"),
                     grid_charge=k == "grid_charge") for k, step in steps.items()]


def states(on):
    return lambda eid: "on" if eid.split(".", 1)[1] in on else "off"


def test_shed_plan_auto_first_then_manual():
    it = items(b1="comfort", b3="manual", lounge="comfort")
    plan = ov.shed_plan(it, states({"b1", "b3", "lounge"}), False)
    assert plan["auto"] == {"step": 2, "keys": ["b1"], "power": ["sensor.b1_power"]}
    assert plan["manual"]["step"] == 2
    it = items(b1="comfort", b2="manual", lounge="comfort")
    plan = ov.shed_plan(it, states({"b1", "b2", "lounge"}), False)
    assert plan["auto"]["keys"] == ["lounge"]  # the pair is not all automation-started
    assert plan["manual"]["keys"] == ["b1", "b2"]


def test_steps_are_numbered_among_the_steps_that_exist():
    plan = ov.shed_plan(items(lounge="comfort"), states({"lounge"}), False)
    assert plan["auto"]["step"] == 4  # steps 1, 2, 3, 5 -> the 4th


def test_shed_plan_grid_charge_only_while_charging():
    it = items()
    st = states({"grid_charge"})
    assert ov.shed_plan(it, st, False) == {"auto": {}, "manual": {}}
    assert ov.shed_plan(it, st, True)["auto"]["keys"] == ["grid_charge"]
    assert ov.running_count(it, st) == 0


def test_missing_control_entity_counts_as_off():
    it = [ShedItem("a", 1, "climate.gone", None, True)]
    assert ov.shed_plan(it, lambda e: None, False) == {"auto": {}, "manual": {}}
    assert ov.running_count(it, lambda e: None) == 0
