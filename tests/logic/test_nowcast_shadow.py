import pytest
from logic.nowcast import CLEARNESS_KEEP_S, Nowcast
from logic.pvmodel import clearsky_w
from logic.shadow import Comparison, same

NOON = 1_796_733_000  # 2026-12-08 12:30 UTC


def test_clearness_is_measured_over_the_same_samples_and_kept():
    n = Nowcast()
    for i in range(20):
        t = NOON + i * 15
        r = n.update(t, 0.5 * clearsky_w(t))
    assert r["valid_now"] and r["clearness"] == pytest.approx(0.5, abs=0.001)
    assert r["next_interval_wh"] > 0 and r["samples"] == 20
    r = n.update(NOON + CLEARNESS_KEEP_S + 400, None)  # no samples for over 3 h: forgotten
    assert r["clearness"] == 0 and r["next_interval_wh"] == 0


def test_nothing_is_promised_before_output_is_seen():
    r = Nowcast().update(NOON, None)
    assert r["clearness"] == 0 and r["next_interval_wh"] == 0 and r["smoothed_w"] is None


def test_same_with_tolerances():
    assert same(1.0, 1.04, 0.05) and not same(1.0, 1.1, 0.05)
    assert same([1, 2], [1, 2]) and not same([1], [1, 2])
    assert not same(True, 1) and same(None, None) and not same("heat", None)


def test_comparison_episodes():
    c = Comparison()
    assert c.compare(0, {"a": (1, 1, 0)}) == "agree"
    assert c.compare(30, {"a": (1, 2, 0)}) == "differ"
    assert c.compare(60, {"a": (1, 2, 0)}) == "differ"
    assert c.differences["a"]["since"] == 30
    assert c.compare(90, {"a": (2, 2, 0)}) == "agree"
    s = c.summary()
    assert (s["checks"], s["agreeing"], s["differences"]) == (4, 2, {})
    assert s["recent_episodes"][0]["field"] == "a" and s["recent_episodes"][0]["seconds"] == 60
