import pytest
from conftest import local

from house_energy.stack import PF_ASSUMED, StackInputs, build, consumption_w, tou_sign

# Huawei TOU as configured: charge 22-08, discharge 08-22, every day
PERIODS = {
    "Period 1": "00:00-08:00/1234567/+",
    "Period 2": "08:00-22:00/1234567/-",
    "Period 3": "22:00-00:00/1234567/+",
    "friendly_name": "ignored",
}


@pytest.mark.parametrize(("h", "mi", "sign"), [(0, 0, "+"), (7, 59, "+"), (8, 0, "-"), (21, 59, "-"), (22, 0, "+"),
                                               (23, 59, "+")])
def test_tou_sign(h, mi, sign):
    assert tou_sign(PERIODS, local(2026, 12, 8, h, mi)) == sign


def test_tou_sign_day_not_listed():
    assert tou_sign({"Period 1": "08:00-22:00/12345/-"}, local(2026, 12, 6, 12)) is None  # a Sunday


def test_consumption_takes_the_higher_of_last_and_current():
    last = {"consumption": 250.0}  # Wh in 15 min = 1000 W
    cur = {"consumption": 200.0, "covered_s": 600}  # 1200 W
    assert consumption_w(last, cur) == pytest.approx(1200)
    assert consumption_w(last, {"consumption": 10.0, "covered_s": 100}) == pytest.approx(1000)  # too short
    assert consumption_w({"consumption": 250.0, "partial": True}, None) is None
    assert consumption_w(None, {"covered_s": 10, "consumption": 1, "now_w": {"consumption": 640}}) == 640


def base(**kw):
    d = dict(pv_dc_wh=0.0, consumption_w=1000.0, tou="-", soc=80.0, eod_soc=5.0, capacity_wh=6900.0,
             max_discharge_w=3500.0, round_trip=0.95, grid_threshold_a=20.0, voltage=230.0, price_surplus=0.06,
             price_battery=0.12, price_grid=0.19)
    d.update(kw)
    return StackInputs(**d)


def test_missing_input():
    price, info = build(base(pv_dc_wh=None))
    assert price is None and info["error"] == "missing input"


def test_surplus_is_the_cheapest_tranche():
    price, info = build(base(pv_dc_wh=1000.0))  # 970 Wh AC against 250 Wh consumption
    assert price == 0.06
    tr = {t["source"]: t for t in info["tranches"]}
    assert tr["pv"]["wh"] == pytest.approx(720.0)
    assert [t["source"] for t in info["tranches"]] == ["pv", "battery", "grid"]
    assert info["tranches"][-1]["cumulative_wh"] == pytest.approx(sum(t["wh"] for t in info["tranches"]), abs=0.2)


def test_deficit_comes_from_the_battery_in_discharge_period():
    price, info = build(base())  # 250 Wh deficit, battery can give 875 Wh in 15 min
    assert info["battery_covers_base_wh"] == pytest.approx(250)
    assert info["grid_covers_base_wh"] == pytest.approx(0)
    tr = {t["source"]: t["wh"] for t in info["tranches"]}
    assert tr["battery"] == pytest.approx(875 - 250)
    assert tr["grid"] == pytest.approx(20 * 230 * PF_ASSUMED / 4)


def test_no_battery_in_charge_period():
    _, info = build(base(tou="+"))
    assert "battery" not in [t["source"] for t in info["tranches"]]
    tr = {t["source"]: t["wh"] for t in info["tranches"]}
    assert tr["grid"] == pytest.approx(20 * 230 * PF_ASSUMED / 4 - 250)


def test_battery_limited_by_reserve():
    _, info = build(base(soc=10.0))  # exactly at end-of-discharge + 5 %
    assert info["battery_covers_base_wh"] == 0
    assert "battery" not in [t["source"] for t in info["tranches"]]


def test_exclude_takes_running_loads_out():
    _, info = build(base(pv_dc_wh=1000.0), exclude_wh=200.0)
    assert info["consumption_wh"] == pytest.approx(50.0)
    assert {t["source"]: t["wh"] for t in info["tranches"]}["pv"] == pytest.approx(920.0)


def test_battery_dearer_than_grid_sorts_after_it():
    _, info = build(base(price_battery=0.25, price_grid=0.11))
    assert [t["source"] for t in info["tranches"]] == ["grid", "battery"]
