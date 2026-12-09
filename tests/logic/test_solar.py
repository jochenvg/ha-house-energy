from datetime import date

import pytest
from helpers import local, site
from logic.solar import (
    PlanInputs,
    baseline_profile,
    candidate_socs,
    charge_power_w,
    clearsky_day_kwh,
    plan,
    pv_hourly,
    simulate,
    sum_announcements,
    updated_correction,
)

ETA = 0.95 ** 0.5
INV_EFF = 0.97


def test_simulate_exports_when_full_and_imports_at_reserve():
    pv = [0.0] * 24
    load = [0.0] * 24
    pv[12], load[13] = 5.0, 9.0
    e_end, imp, exp, rows = simulate(6.0, [12, 13], pv, load, cap=6.9, reserve=0.69, pmax=3.5, eta=ETA)
    # hour 12: charge limited by room (0.9 kWh stored = 0.923 kWh in), rest exported
    assert rows[0][3] == pytest.approx(6.9, abs=0.01)
    assert exp == pytest.approx(5.0 - 0.9 / ETA, abs=0.01)
    # hour 13: discharge limited by pmax 3.5, the rest imported
    assert imp == pytest.approx(9.0 - 3.5, abs=0.01)
    assert e_end == pytest.approx(6.9 - 3.5 / ETA, abs=0.01)


def test_candidate_socs():
    assert candidate_socs(23.4, 40) == [23.4, 25, 30, 35, 40]
    assert candidate_socs(20, 30) == [20, 25, 30]
    assert candidate_socs(101, 100) == []


def test_charge_power_spreads_over_the_night(tz):
    # 22:00, 20 % -> 60 %: 2.83 kWh x 1.2 over 10 h = 340 W -> 400 W (the live plan of 2026-12-08)
    w = charge_power_w(local(2026, 12, 8, 22), 60, 20, 20, 6.9, ETA, 1000, 8, 22)
    assert w == 400
    assert charge_power_w(local(2026, 12, 8, 22), 20, 30, 30, 6.9, ETA, 1000, 8, 22) is None
    assert charge_power_w(local(2026, 12, 9, 7, 30), 100, 10, 10, 6.9, ETA, 1000, 8, 22) == 1000  # clamped
    assert charge_power_w(local(2026, 12, 8, 22), 22, 20, 20, 6.9, ETA, 1000, 8, 22) == 200  # floor
    # in the day it plans from the SOC expected at 22:00 over the 10 h window
    assert charge_power_w(local(2026, 12, 8, 15), 60, 90, 20, 6.9, ETA, 1000, 8, 22) == 400


def test_correction():
    assert updated_correction(1.0, 28.9, 13.3) == pytest.approx(0.7 + 0.3 * 28.9 / 13.3)
    assert updated_correction(2.9, 100, 10) == 3.0
    assert updated_correction(0.5, 1.0, 10) == 0.5
    assert updated_correction(1.0, 20, 0.5) is None
    assert updated_correction(1.0, 0.5, 10) is None


def test_pv_hourly_shape(tz):
    pv = pv_hourly(date(2026, 12, 9), 20.0, tz, site(), INV_EFF)
    assert sum(pv) == pytest.approx(20.0 * INV_EFF)
    assert pv[0] == pv[23] == 0.0
    assert max(range(24), key=lambda h: pv[h]) in (12, 13)


def test_clear_sky_day_plausible(tz):
    # owner's plant made 28.9 kWh DC on 2026-12-08, about 1.2 x clear sky
    assert 18 < clearsky_day_kwh(date(2026, 12, 8), tz, site()) < 30


def inputs(tz, fc, hour=23, soc=20.0, load_kw=0.6, **kw):
    return PlanInputs(now=local(2026, 12, 8, hour).timestamp(), tz=tz, load=[load_kw] * 24, soc=soc,
                      forecast_today_kwh=fc, forecast_tomorrow_kwh=fc, forecast_today_remaining_kwh=0.0,
                      forecast_correction=1.0, site=site(), capacity_kwh=6.9, max_power_kw=3.5, round_trip=0.95,
                      price_offpeak=0.1099, price_peak=0.1899, price_surplus=0.06, **kw)


def test_plan_charges_more_for_a_dark_day(tz):
    dark, info_dark = plan(inputs(tz, fc=2.0))
    sunny, info_sunny = plan(inputs(tz, fc=40.0))
    assert info_dark["battery_day"] == "2026-12-09"
    assert sunny == 20  # the sun refills the battery: no grid charge
    assert dark > sunny
    assert 20 <= dark <= 100
    assert info_dark["grid_charge_kwh"] > 0
    # the winner is the cheapest candidate
    assert info_dark["expected_cost_eur"] == min(c["cost"] for c in info_dark["candidates"])


def test_plan_respects_bounds(tz):
    t, _ = plan(inputs(tz, fc=2.0, max_target=40))
    assert t <= 40
    t, _ = plan(inputs(tz, fc=40.0, min_target=50))
    assert t >= 50


def test_plan_without_soc(tz):
    t, info = plan(inputs(tz, fc=2.0, soc=None))
    assert t is None and "error" in info


def test_plan_in_the_day_simulates_to_22h(tz):
    _, info = plan(inputs(tz, fc=10.0, hour=15, soc=80.0, load_kw=1.0))
    assert info["soc_expected_22h"] < 80.0


def test_baseline_profile_subtracts_managed_loads_and_skips_negative(tz):
    t0 = local(2026, 12, 8, 3).timestamp()
    stats = {
        "house": [{"start": t0, "mean": 1500.0}, {"start": t0 + 86400, "mean": 700.0}, {"start": t0 + 2 * 86400, "mean": 100.0}],
        "ac": [{"start": t0, "mean": 1000.0}, {"start": t0 + 2 * 86400, "mean": 900.0}],
    }
    prof = baseline_profile(stats, "house", ["ac"], tz)
    assert prof[3] == pytest.approx(0.6)  # median of 0.5 and 0.7; the negative day is skipped
    assert prof[4] == pytest.approx(0.6)  # gaps take the mean of the known hours


def test_announcements_only_count_for_the_planned_day():
    a = {"comfort": {"forecast_day": "2026-12-09", "forecast_kwh": [1.0] * 24},
         "schedule": {"forecast_day": "2026-12-08", "forecast_kwh": [5.0] * 24}}
    kwh, who = sum_announcements("2026-12-09", a)
    assert sum(kwh) == 24 and who == ["comfort 24.0 kWh"]
