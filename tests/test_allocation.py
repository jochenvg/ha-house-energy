import pytest

from house_energy.allocation import H, Request, allocate, group_share_w, marginal_price, need_wh

PV = {"source": "pv", "wh": 300.0, "price": 0.06}
BAT = {"source": "battery", "wh": 400.0, "price": 0.12}
GRID = {"source": "grid", "wh": 1000.0, "price": 0.19}


def test_most_expensive_first_keeps_cheap_energy_for_low_ceilings():
    a = Request("pool_pump", "pool", 200, priority=7, ceiling=1.0)
    b = Request("lounge_1_ac", "comfort", 250, priority=5, ceiling=0.1, sources=["pv", "battery"])
    grants, left = allocate([a, b], [PV, BAT, GRID])
    assert grants["pool_pump"]["state"] == "granted" and grants["pool_pump"]["fit_price"] == 0.19
    assert grants["lounge_1_ac"]["state"] == "granted" and grants["lounge_1_ac"]["fit_price"] == 0.06
    assert {t["source"]: t["left"] for t in left} == {"pv": 50, "battery": 400, "grid": 800}


def test_lower_priority_is_shed_when_energy_is_short():
    a = Request("a", "comfort", 250, priority=7, ceiling=0.1, sources=["pv"])
    b = Request("b", "comfort", 100, priority=2, ceiling=0.1, sources=["pv"])
    grants, _ = allocate([b, a], [PV])
    assert grants["a"]["state"] == "granted"
    assert grants["b"]["state"] == "denied" and "not enough energy" in grants["b"]["reason"]


def test_sources_are_honoured_even_under_the_ceiling():
    r = Request("x", "comfort", 100, ceiling=1.0, sources=["pv", "battery"])
    grants, _ = allocate([r], [GRID])
    assert grants["x"]["state"] == "denied"


def test_ceiling_is_honoured():
    r = Request("x", "pool", 100, ceiling=0.11)
    grants, _ = allocate([r], [BAT, GRID])
    assert grants["x"]["state"] == "denied"


def test_manual_runs_are_not_allocated_and_use_nothing():
    m = Request("m", "comfort", 500, priority=9, manual=True, ceiling=1.0)
    r = Request("r", "comfort", 300, ceiling=1.0, sources=["pv"])
    grants, _ = allocate([m, r], [PV])
    assert grants["m"]["state"] == "manual"
    assert grants["r"]["state"] == "granted"


def test_disabled_controller_or_no_ceiling_is_denied():
    grants, _ = allocate([Request("a", "solar", 10, enabled=False, ceiling=1.0), Request("b", "pool", 10)], [GRID])
    assert grants["a"]["state"] == grants["b"]["state"] == "denied"


def test_running_load_wins_a_priority_tie():
    run = Request("z_running", "comfort", 200, priority=4, running=True, ceiling=1.0)
    new = Request("a_new", "comfort", 200, priority=4, ceiling=1.0)
    grants, _ = allocate([new, run], [PV])
    assert grants["z_running"]["state"] == "granted"
    assert grants["a_new"]["state"] == "denied"


def test_marginal_price_of_the_granted_set():
    grants, _ = allocate([Request("a", "pool", 200, ceiling=1.0), Request("b", "pool", 250, ceiling=1.0)],
                         [PV, BAT, GRID])
    assert grants["a"]["marginal_price"] == grants["b"]["marginal_price"] == 0.12  # 450 Wh: pv 300 then battery
    assert marginal_price([PV, GRID], 0) is None
    assert marginal_price([GRID, PV], 300) == 0.06


def test_need_uses_peak_in_the_first_interval_then_measured():
    assert need_wh(2000, 120.0, first_interval=True) == pytest.approx(2000 * H)
    assert need_wh(2000, 120.0, first_interval=False) == 120.0
    assert need_wh(2000, None, first_interval=False) == pytest.approx(500)


def test_shared_meter_split_by_peaks_of_members_on():
    peaks = {"bedroom_1_ac": 1000.0, "lounge_1_ac": 3000.0}
    assert group_share_w(800, peaks, "lounge_1_ac") == pytest.approx(600)
    assert group_share_w(800, peaks, "bedroom_2_ac") is None
    assert group_share_w(800, {}, "lounge_1_ac") is None
