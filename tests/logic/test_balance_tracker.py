import pytest
from logic.balance import EnergyBalance, rates
from logic.tracker import PowerTracker

T0 = 1_796_774_400  # a quarter-hour boundary (2026-12-08 22:00 UTC)
assert T0 % 900 == 0


def test_rates_split_the_battery_charge_by_source():
    r = rates({"grid": 500.0, "inv_ac": -300.0, "pv": 0.0, "bat": 780.0})  # night: grid-charging
    assert r["consumption"] == 200.0 and r["grid_to_battery"] == 780.0 and r["solar_surplus"] == 0.0
    r = rates({"grid": -1000.0, "inv_ac": 1500.0, "pv": 3000.0, "bat": 1400.0})  # day: export + PV into the battery
    assert r["pv_to_battery"] == 1400.0 and r["solar_surplus"] == 2400.0 and r["consumption"] == 500.0
    assert rates({"grid": 1.0}) is None


def test_balance_integrates_and_closes_at_the_boundary():
    b = EnergyBalance()
    b.advance(T0 - 100)  # starts a partial interval
    for k, v in {"grid": 400.0, "inv_ac": 0.0, "pv": 0.0, "bat": 0.0}.items():
        b.set_value(k, v, T0 - 100)
    b.advance(T0 + 450)  # crosses the boundary
    assert b.last["consumption"] == pytest.approx(400 * 100 / 3600, abs=0.1)
    assert b.last["partial"] is True
    cur = b.current()
    assert cur["consumption"] == pytest.approx(400 * 450 / 3600, abs=0.1) and cur["covered_s"] == 450
    assert cur["now_w"]["consumption"] == 400
    b.set_value("grid", 800.0, T0 + 450)
    seen = []
    b.advance(T0 + 900, annotate=lambda e: seen.append(e["interval_start"]))
    assert b.last["consumption"] == pytest.approx(50 + 100, abs=0.1)
    assert b.last["partial"] is False and seen == [b.last["interval_start"]]
    assert len(b.history) == 2


def test_balance_marks_gaps_partial():
    b = EnergyBalance()
    b.advance(T0)
    b.advance(T0 + 900)  # no values at all: nothing covered
    assert b.last["covered_s"] == 0 and b.last["partial"] is True


def test_tracker_uses_the_higher_of_last_and_current():
    t = PowerTracker()
    for s in range(0, 900, 5):
        t.sample(T0 + s, 5, {"a": 1000.0})
    t.sample(T0 + 900, 5, {"a": 200.0})
    assert t.mean_w("a") == 1000.0  # last finished interval
    for s in range(905, 1300, 5):
        t.sample(T0 + s, 5, {"a": 2000.0})
    assert t.mean_w("a") > 1000.0
    assert t.mean_w("missing", instant=-5) == 0.0
    assert t.mean_w("missing") is None
