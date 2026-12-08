from datetime import timedelta

import pytest
from conftest import local

from house_energy import pool as p


def test_circulation_day_and_must_run():
    assert p.circulation_day_start(local(2026, 12, 9, 7)) == local(2026, 12, 8, 8)
    assert p.circulation_day_start(local(2026, 12, 9, 8)) == local(2026, 12, 9, 8)
    c = p.circulation(local(2026, 12, 8, 20), run_h=0, min_h=6)
    assert (c.need_h, c.left_h, c.must_run) == (6, 12, False)
    c = p.circulation(local(2026, 12, 9, 1, 30), run_h=0, min_h=6)
    assert c.left_h == 6.5 and c.must_run  # needed >= left - 30 min
    assert not p.circulation(local(2026, 12, 9, 1, 30), run_h=6, min_h=6).must_run


def test_on_seconds_counts_open_and_closed_periods():
    start = local(2026, 12, 8, 8)
    changes = [(start - timedelta(hours=1), "on"), (start + timedelta(hours=2), "off"),
               (start + timedelta(hours=5), "on")]
    closed, open_since = p.on_seconds(changes, start)
    assert closed == 2 * 3600
    assert open_since == start + timedelta(hours=5)


def test_heat_want_hysteresis_and_measuring():
    assert p.heat_want(True, 28, None, None, False, None, None, None)[:3] == (True, "heating", 28)
    assert p.heat_want(True, 28, 27.4, None, False, None, None, None)[0]
    assert not p.heat_want(True, 28, 27.6, None, False, None, None, None)[0]
    assert p.heat_want(True, 28, 28.4, "heating", False, None, None, None)[0]
    assert not p.heat_want(False, 28, 20, None, False, None, None, None)[0]


def test_banking_only_when_heating_not_wanted():
    w = p.heat_want(False, 28, 25.0, None, True, 30, 95, 96)
    assert w[:3] == (True, "banking", 30)
    assert not p.heat_want(False, 28, 25.0, None, True, 30, 95, 94)[0]
    assert p.heat_want(False, 28, 25.0, "banking", True, 30, 95, 93)[0]  # continues to min - 3
    assert p.heat_want(True, 28, 25.0, None, True, 30, 95, 100)[1] == "heating"


def preq(**kw):
    d = dict(enabled=True, circ=p.Circulation(3, 12, False), min_h=6, run_h=3, heat_want_=False, heat_policy=None,
             heat_granted_or_ours=False, ceiling=0.12, heat_ceiling=0.12, heat_sources=["pv", "battery", "grid"],
             circ_sources=["pv"], pump_solar=False, pump_manual=False)
    d.update(kw)
    return p.pump_request(**d)


def test_pump_request_order():
    assert preq()["policy"] == "circulation" and preq()["sources"] == ["pv"]
    r = preq(circ=p.Circulation(6, 6.4, True))
    assert r["policy"] == "must-run" and r["ceiling"] == 1.0 and r["sources"] == ["pv", "battery", "grid"]
    # circulation for heating only once the heat pump has its grant
    assert preq(heat_want_=True, heat_policy="heating")["policy"] == "circulation"
    assert preq(heat_want_=True, heat_policy="heating", heat_granted_or_ours=True)["policy"] == "heating"
    assert not preq(circ=p.Circulation(0, 12, False))["want"]
    assert preq(circ=p.Circulation(0, 12, False), pump_solar=True)["policy"] == "solar"
    assert not preq(pump_manual=True)["want"]
    assert not preq(enabled=False)["want"]
    assert preq()["controller"] == "pool"


def dev(**kw):
    d = dict(pump_on=True, pump_on_s=600, pump_ours=True, pump_manual=False, hp_on=False, hp_ours=False,
             hp_manual=False, hp_setpoint=None)
    d.update(kw)
    return p.Devices(**d)


def act(d, **kw):
    a = dict(enabled=True, dev=d, pump_want=True, pump_granted=True, pump_grace_over=False, heat_want_=False,
             heat_granted=False, heat_grace_over=False, setpoint=None)
    a.update(kw)
    return [x[1] for x in p.actions(**a)]


def test_safety_stop_comes_first_even_when_disabled():
    d = dev(pump_on=False, pump_ours=False, hp_on=True, hp_manual=True)
    assert p.actions(False, d, False, False, False, False, False, False, None) == [("pool_heat_pump", "pool_heat_stop", True)]


def test_pump_stop_suppresses_a_separate_heat_stop():
    assert act(dev(hp_on=True, hp_ours=True), pump_want=False) == ["pool_pump_stop"]


def test_grant_loss_waits_for_grace():
    assert act(dev(), pump_granted=False) == []
    assert act(dev(), pump_granted=False, pump_grace_over=True) == ["pool_pump_stop"]


def test_heat_pump_starts_only_after_the_pump_settles():
    kw = dict(heat_want_=True, heat_granted=True, setpoint=28)
    assert act(dev(pump_on_s=60), **kw) == []
    assert act(dev(pump_on_s=120), **kw) == ["pool_heat_start"]
    assert act(dev(pump_on=False, pump_ours=False, pump_on_s=0), **kw) == ["pool_pump_start"]


def test_setpoint_hand_over_re_sets():
    d = dev(hp_on=True, hp_ours=True, hp_setpoint=28)
    assert act(d, heat_want_=True, heat_granted=True, setpoint=30) == ["pool_heat_start"]
    assert act(d, heat_want_=True, heat_granted=True, setpoint=28) == []


def test_manual_runs_left_alone():
    assert act(dev(pump_on=False, pump_ours=False, pump_manual=True)) == []


def test_announcement_solar_hours():
    a = p.announcement(local(2026, 12, 8, 20), 6, ["pv"], ["pv"], False, True)
    assert a["forecast_day"] == "2026-12-09"
    assert [h for h, x in enumerate(a["forecast_kwh"]) if x] == list(p.SOLAR_HOURS)
    assert a["forecast_total_kwh"] == pytest.approx(6 * p.PUMP_KW)
    a = p.announcement(local(2026, 12, 8, 20), 6, ["pv"], ["pv", "battery", "grid"], True, True)
    assert a["forecast_total_kwh"] == pytest.approx(6 * p.PUMP_KW + 14 * p.HEAT_PUMP_KW + 8 * p.PUMP_KW)


def test_temp_smoother():
    s = p.TempSmoother()
    assert s.update(0, 100, 27.0, True) is None  # not trusted yet
    assert s.update(400, 400, 27.0, True) == 27.0
    assert s.update(430, 430, 28.0, True) == 27.5
    assert s.update(2000, 0, None, False) == 27.5  # pump off: kept
    assert s.update(400 + 6 * 3600 + 431, 0, None, False) is None  # after 6 h
