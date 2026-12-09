import pytest
from helpers import local
from logic import schedule as sc
from logic.schedule import Circulation, TempSmoother


def test_circulation_needs_and_must_run():
    c = sc.circulation(local(2026, 12, 9, 20), 2.0, 6.0, 8, 0.5)
    assert c.need_h == 4.0 and c.left_h == 12.0 and not c.must_run
    c = sc.circulation(local(2026, 12, 9, 4), 1.0, 6.0, 8, 0.5)  # 5 h needed, 4 h left
    assert c.must_run
    assert not sc.circulation(local(2026, 12, 9, 4), 6.0, 6.0, 8, 0.5).must_run
    assert sc.circulation(local(2026, 12, 9, 12), 0, 3.0, 10, 0.5).left_h == 22.0  # the day start is a parameter


def test_day_start_of():
    assert sc.day_start_of(local(2026, 12, 9, 7), 8) == local(2026, 12, 8, 8)
    assert sc.day_start_of(local(2026, 12, 9, 9), 8) == local(2026, 12, 9, 8)


def test_on_seconds():
    t0 = local(2026, 12, 9, 8)
    ch = [(local(2026, 12, 9, 7), "on"), (local(2026, 12, 9, 9), "off"), (local(2026, 12, 9, 11), "on")]
    closed, open_ = sc.on_seconds(ch, t0)
    assert closed == 3600 and open_ == local(2026, 12, 9, 11)


def test_heat_want_with_hysteresis():
    kw = dict(banking_on=False, banking_target=None, banking_min_soc=None, soc=None, hyst=0.5)
    assert sc.heat_want(True, 28, 27.4, None, **kw)[:3] == (True, "heating", 28)
    assert sc.heat_want(True, 28, 27.6, None, **kw)[0] is False
    assert sc.heat_want(True, 28, 28.4, "heating", **kw)[0] is True  # continues to target + hysteresis
    assert sc.heat_want(True, 28, 28.6, "heating", **kw)[0] is False
    assert sc.heat_want(False, 28, 10, None, **kw)[0] is False  # not allowed
    assert sc.heat_want(True, 28, None, None, **kw)[0] is True  # not measured: heat to measure
    assert sc.heat_want(True, 28, 27.4, None, banking_on=False, banking_target=None, banking_min_soc=None, soc=None,
                        hyst=1.0)[0] is False


def test_banking_when_not_heating():
    w = sc.heat_want(False, 28, 29.0, None, True, 30, 90, 95, 0.5)
    assert w[:3] == (True, "banking", 30)
    assert sc.heat_want(False, 28, 29.0, None, True, 30, 90, 80, 0.5)[0] is False


def test_timed_request_policies():
    must = Circulation(5, 5.2, True)
    r = sc.timed_request(True, must, 6, 1, False, None, False, 0.1, None, [], ["pv"], False, False)
    assert r["want"] and r["policy"] == "must-run" and r["ceiling"] == 1.0
    need = Circulation(2, 12, False)
    r = sc.timed_request(True, need, 6, 4, False, None, False, 0.1, None, [], ["pv"], False, False)
    assert r["policy"] == "minimum" and r["sources"] == ["pv"]
    r = sc.timed_request(True, need, 6, 4, True, "heating", False, 0.1, 0.12, ["pv"], ["pv"], False, False)
    assert r["policy"] == "minimum"  # the dependent has no grant yet: not run for it
    r = sc.timed_request(True, need, 6, 4, True, "heating", True, 0.1, 0.12, ["pv"], ["pv"], False, False)
    assert r["policy"] == "heating" and r["ceiling"] == 0.12
    met = Circulation(0, 12, False)
    assert sc.timed_request(True, met, 6, 6, False, None, False, 0.1, None, [], ["pv"], False, False)["want"] is False
    assert sc.timed_request(True, met, 6, 6, False, None, False, 0.1, None, [], ["pv"], True, False)["policy"] == "solar"
    assert sc.timed_request(True, need, 6, 4, False, None, False, 0.1, None, [], ["pv"], False, True)["want"] is False
    assert sc.timed_request(False, need, 6, 4, False, None, False, 0.1, None, [], ["pv"], False, False)["want"] is False


def test_timed_and_thermal_actions():
    assert sc.timed_action(True, False, False, False, True, True, False) == "start"
    assert sc.timed_action(True, True, True, False, False, True, False) == "stop"
    assert sc.timed_action(True, True, True, False, True, False, True) == "stop"
    assert sc.timed_action(True, True, True, False, True, False, False) is None
    assert sc.timed_action(True, False, False, True, True, True, False) is None  # manual
    assert sc.timed_action(False, True, True, False, False, False, True) is None
    kw = dict(enabled=True, manual=False, grace_over=False, current_setpoint=28, setpoint=28)
    assert sc.thermal_action(on=False, ours=False, want=True, granted=True, ready=True, **kw) == "start"
    assert sc.thermal_action(on=False, ours=False, want=True, granted=True, ready=False, **kw) is None  # not ready
    assert sc.thermal_action(on=True, ours=True, want=True, granted=True, ready=True, **{**kw, "setpoint": 30}) == "reset"
    assert sc.thermal_action(on=True, ours=True, want=False, granted=True, ready=True, **kw) == "stop"


def test_announcement_from_the_parameters():
    solar = [12, 13, 11, 14, 10]
    a = sc.announcement(local(2026, 12, 8, 20), 8, True, [(2.0, 0.15, True)], [], solar)
    assert a["forecast_day"] == "2026-12-09" and a["forecast_total_kwh"] == pytest.approx(0.3)
    assert a["forecast_kwh"][12] == 0.15 and a["forecast_kwh"][13] == 0.15
    a = sc.announcement(local(2026, 12, 8, 20), 8, True, [], [(1.2, True, 0.15)], solar)
    assert a["forecast_total_kwh"] == pytest.approx(5 * 1.2 + 0.15 * 5)
    assert sc.announcement(local(2026, 12, 8, 20), 8, False, [(2.0, 0.15, True)], [], solar)["forecast_total_kwh"] == 0


def test_temperature_smoother_trust_and_keep():
    sm = TempSmoother(trust_s=300, avg_s=900, keep_s=3600)
    assert sm.update(0, 100, 20.0, True) is None  # not trusted yet
    assert sm.update(10, 400, 20.0, True) == 20.0
    assert sm.update(20, 400, 22.0, True) == pytest.approx(21.0)
    assert sm.update(30, 0, 25.0, True) == pytest.approx(21.0)  # not trusted: keeps the last value
    assert sm.update(4000, 0, None, True) is None  # too old


def test_heat_want_keeps_a_banking_run_while_the_battery_is_unknown():
    from custom_components.house_energy.logic import schedule as sc
    want, policy, _, _ = sc.heat_want(False, 24, 20, "banking", True, 28, 90, None, 0.5)
    assert want and policy == "banking"
    want, *_ = sc.heat_want(False, 24, 20, None, True, 28, 90, None, 0.5)
    assert not want


def test_effective_changes_counts_an_unavailable_load_that_draws_power():
    h = lambda hh, mm=0: local(2026, 12, 9, hh, mm)  # noqa: E731
    entity = [(h(8), "off"), (h(8, 45), "on"), (h(9, 18), "unavailable"), (h(10, 59), "on"), (h(16, 17), "off")]
    power = [(h(8), "7.7"), (h(8, 45), "143"), (h(10), "141"), (h(16, 17), "7.8")]
    eff = sc.effective_changes(entity, power, 50)
    assert eff == [(h(8), "off"), (h(8, 45), "on"), (h(16, 17), "off")]
    closed, open_ = sc.on_seconds(eff, h(8))
    assert closed == 7 * 3600 + 32 * 60 and open_ is None


def test_effective_changes_an_unavailable_load_at_standby_is_off():
    h = lambda hh, mm=0: local(2026, 12, 9, hh, mm)  # noqa: E731
    entity = [(h(8), "on"), (h(9), "unavailable"), (h(10), "on")]
    power = [(h(8), "143"), (h(9, 5), "7.7"), (h(9, 40), "143")]
    eff = sc.effective_changes(entity, power, 50)
    assert eff == [(h(8), "on"), (h(9, 5), "off"), (h(9, 40), "on")]
    assert sc.effective_changes(entity, [], 50) == [(h(8), "on"), (h(9), "off"), (h(10), "on")]  # no reading: off
