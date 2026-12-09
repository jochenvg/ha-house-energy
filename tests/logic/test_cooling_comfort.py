import pytest
from helpers import local
from logic import comfort as c
from logic.cooling import learn_k, outdoor_at, project

K_DEFAULT = 0.009


def night_stats(k, tz, ac_w=0.0, nights=2, t_room=20.0, t_out=8.0):
    rows = {"out": [], "room": [], "ac": []}
    for n in range(nights):
        t = t_room
        for h in range(12):  # 20:00 -> 07:00 start hours
            ts = local(2026, 12, 1 + n, 20).timestamp() + h * 3600
            rows["out"].append({"start": ts, "mean": t_out})
            rows["room"].append({"start": ts, "mean": t})
            rows["ac"].append({"start": ts, "mean": ac_w})
            t -= k * (t - t_out)
    return rows


def test_learn_k_recovers_the_rate(tz):
    ks = learn_k(night_stats(0.012, tz), "out", {"bed": ["room"]}, {"bed": ["ac"]}, tz, K_DEFAULT)
    assert ks["bed"]["k"] == pytest.approx(0.012, rel=0.02)
    assert ks["bed"]["samples"] >= 4


def test_learn_k_ignores_hours_with_the_ac_running(tz):
    ks = learn_k(night_stats(0.012, tz, ac_w=900.0), "out", {"bed": ["room"]}, {"bed": ["ac"]}, tz, K_DEFAULT)
    assert ks["bed"] == {"k": K_DEFAULT, "samples": 0}


def test_outdoor_at_and_project():
    fc = [(1000.0, 10.0), (4600.0, 5.0)]
    assert outdoor_at(fc, 500) == 10.0
    assert outdoor_at(fc, 5000) == 5.0
    assert outdoor_at([], 5000, fallback=7.0) == 7.0
    assert project(0.0, 20.0, 0, 36000, fc) == 20.0
    t = project(0.01, 20.0, 0, 10 * 3600, [(0.0, 10.0)])
    assert t == pytest.approx(10 + 10 * 0.99 ** 10)


SOLAR = [10, 9, 11, 12, 13]  # solar hours, best first
OCC = c.Policy("occupied", heat=True, cool=True, heat_target=21, cool_target=26, ceiling=1.0,
               sources=["pv", "battery", "grid"])


@pytest.mark.parametrize(("temp", "running", "mode"), [
    (20.4, None, "heat"), (20.6, None, None), (21.4, "heat", "heat"), (21.6, "heat", None),
    (26.6, None, "cool"), (25.6, "cool", "cool"), (25.4, "cool", None), (None, None, None),
])
def test_demand_hysteresis(temp, running, mode):
    assert c.demand(OCC, temp, running)[0] == mode


def test_heat_wins_when_both_apply():
    pol = c.Policy("x", heat=True, cool=True, heat_target=25, cool_target=20)
    assert c.demand(pol, 21.0, None)[0] == "heat"


def test_banking_hysteresis():
    assert c.banking(True, 21.0, False, 95, 22, 95) is not None
    assert c.banking(True, 21.0, False, 94, 22, 95) is None
    assert c.banking(True, 22.3, True, 92, 22, 95) is not None  # continues to target + 0.5 and min - 3
    assert c.banking(True, 22.6, True, 95, 22, 95) is None
    assert c.banking(False, 15.0, False, 100, 22, 95) is None


def test_hysteresis_is_a_policy_field():
    pol = c.Policy("x", heat=True, cool=False, heat_target=20, cool_target=None, hyst=1.0)
    assert c.demand(pol, 19.5, None)[0] is None and c.demand(pol, 18.9, None)[0] == "heat"


def test_setpoint_offset_step_and_clamp():
    assert c.setpoint(21, 3.5, {"target_temp_step": 1}) == 24  # 24.5 rounds to even
    assert c.setpoint(21, 1.5, {"target_temp_step": 0.5}) == 22.5
    assert c.setpoint(29, 3.5, {"max_temp": 30}) == 30


def test_climate_action():
    kw = dict(enabled=True, ac_state="heat", current_setpoint=24.0, new_setpoint=24.0)
    assert c.climate_action(ours=True, is_on=True, mode=None, granted_now=True, grace_over=False, **kw) == "stop"
    assert c.climate_action(ours=True, is_on=True, mode="heat", granted_now=False, grace_over=False, **kw) is None
    assert c.climate_action(ours=True, is_on=True, mode="heat", granted_now=False, grace_over=True, **kw) == "stop"
    assert c.climate_action(ours=False, is_on=False, mode="heat", granted_now=True, grace_over=False, **kw) == "start"
    assert c.climate_action(ours=False, is_on=True, mode="heat", granted_now=True, grace_over=False, **kw) is None  # manual
    kw["new_setpoint"] = 24.5
    assert c.climate_action(ours=True, is_on=True, mode="heat", granted_now=True, grace_over=False, **kw) == "reset"
    assert c.climate_action(enabled=False, ours=True, is_on=True, ac_state="heat", mode=None, granted_now=False,
                            grace_over=True, current_setpoint=None, new_setpoint=None) is None


def test_granted_needs_an_unexpired_grant():
    g = {"state": "granted", "until": "2026-12-08T20:15:00+00:00"}
    t = local(2026, 12, 8, 20).timestamp()
    assert c.granted(g, t)
    assert not c.granted(g, t + 3600)
    assert not c.granted({"state": "denied", "until": g["until"]}, t)
    assert not c.granted(None, t)


def test_announcement(tz):
    a = c.announcement(local(2026, 12, 8, 20), 5, True, True, OCC, {}, 8, SOLAR, 0.5, 1.0, 3)
    assert a["forecast_day"] == "2026-12-09" and a["forecast_total_kwh"] == pytest.approx(0.5 * 5 * 14)
    vac = c.Policy("vacant", heat=True, cool=False, heat_target=18, cool_target=None)
    a = c.announcement(local(2026, 12, 8, 20), 5, False, True, vac, {"b1": 17.4, "b2": 17.6, "l": 16.7}, 8, SOLAR, 0.5, 1.0, 3)
    assert a["forecast_total_kwh"] == pytest.approx(2 * 3 * 1.0)
    assert a["forecast_kwh"][9] == 2.0
    assert c.announcement(local(2026, 12, 8, 20), 5, True, False, OCC, {}, 8, SOLAR, 0.5, 1.0, 3)["forecast_total_kwh"] == 0
