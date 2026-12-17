"""Energy prices and the battery cost model: the same as the YAML automation battery_cost_update."""

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.house_energy.logic import prices as pr

T0 = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
PREV = {"avg_cost": 0.1, "stored_kwh": 5.0, "cost_eur": 0.5, "total_charge": 100.0, "total_discharge": 80.0,
        "price_at_boundary": 0.11, "updated_at": (T0 - timedelta(minutes=15)).isoformat()}


def upd(prev=PREV, **kw):
    args = dict(now=T0, rte=0.9, p_surplus=0.06, p_seed=0.11, p_now=0.19, total_charge=101.0, total_discharge=80.0,
                energy_kwh=5.95, import_kwh=0.4, interval="i")
    args.update(kw)
    return pr.battery_cost_update(prev, **args)


def test_charge_mixes_grid_and_solar():
    r = upd()
    eta = 0.9 ** 0.5
    cost_in = 0.4 * 0.11 + 0.6 * 0.06  # grid part at the price of the previous boundary
    e = 5 + 1 * eta
    assert r["last_grid_part_kwh"] == 0.4 and r["last_solar_part_kwh"] == 0.6
    assert r["last_cost_in_eur"] == round(cost_in, 4)
    assert r["avg_cost"] == round((0.5 + cost_in) / e, 4)
    assert not r["resynced"] and r["skipped"] == "" and r["price_at_boundary"] == 0.19


def test_discharge_keeps_average():
    r = upd(total_charge=100.0, total_discharge=81.0, energy_kwh=5 - 1 / 0.9 ** 0.5, import_kwh=0)
    assert r["avg_cost"] == 0.1
    assert r["stored_kwh"] == pytest.approx(5 - 1 / 0.9 ** 0.5, abs=0.001)


def test_resync_and_gap():
    r = upd(energy_kwh=8.0)
    assert r["resynced"] and r["stored_kwh"] == 8.0
    late = dict(PREV, updated_at=(T0 - timedelta(minutes=30)).isoformat())
    r = upd(late)
    assert r["skipped"].startswith("gap") and r["avg_cost"] == 0.1 and r["stored_kwh"] == 5.95
    assert r["last_charge_kwh"] == 0


def test_implausible_and_first_run():
    r = upd(total_charge=150.0)
    assert r["skipped"] == "implausible delta" and r["avg_cost"] == 0.1
    r = upd({})
    assert r["skipped"].startswith("gap") and r["stored_kwh"] == 5.95 and r["avg_cost"] == 0.11


def test_next_interval_flip():
    now = datetime(2026, 12, 9, 7, 50)
    assert pr.next_interval_start(now) == datetime(2026, 12, 9, 8, 0)
    assert pr.offpeak_next(now, True, datetime(2026, 12, 9, 8, 0)) is False
    assert pr.offpeak_next(now, True, datetime(2026, 12, 9, 9, 0)) is True
    assert pr.offpeak_next(now, False, None) is False
    assert pr.delivered_price(0.1, 0.81) == round(0.1 / 0.9, 4)
    assert pr.delivered_price(None, 0.9) is None


def test_offpeak_at_follows_a_weekly_schedule_in_local_time():
    day = [{"from": "00:00:00", "to": "08:00:00"}, {"from": "22:00:00", "to": "24:00:00"}]
    week = {d: day for d in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")}
    week["sunday"] = [{"from": "00:00:00", "to": "24:00:00"}]  # all day off-peak
    assert pr.offpeak_at(week, datetime(2026, 12, 9, 7, 59, 59)) is True  # a Wednesday
    assert pr.offpeak_at(week, datetime(2026, 12, 9, 8, 0)) is False
    assert pr.offpeak_at(week, datetime(2026, 12, 9, 21, 59)) is False
    assert pr.offpeak_at(week, datetime(2026, 12, 9, 22, 0)) is True and pr.offpeak_at(week, datetime(2026, 12, 9, 23, 59)) is True
    assert pr.offpeak_at(week, datetime(2026, 12, 13, 12, 0)) is True  # the Sunday
    assert pr.offpeak_at({}, datetime(2026, 12, 9, 3, 0)) is False


VAZIO = [{"from": "00:00:00", "to": "08:00:00"}, {"from": "22:00:00", "to": "23:59:59.999999"}]  # schedule.get_schedule's shape
WEEK = {d: VAZIO for d in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")}


def test_a_block_ending_where_the_next_begins_does_not_change_the_tariff():
    """22:00-24:00 then 00:00-08:00: at 23:50 the schedule's next_event is 00:00 (the end of the first block) but the state
    stays on. Flipping on the event priced 00:00 as peak every night."""
    now = datetime(2026, 12, 16, 23, 50)  # a Wednesday
    midnight = datetime(2026, 12, 17, 0, 0)
    assert pr.offpeak_next(now, True, midnight) is False  # the event alone cannot tell: the old, wrong answer
    assert pr.offpeak_next(now, True, midnight, WEEK) is True
    assert pr.offpeak_next(datetime(2026, 12, 16, 23, 40), True, midnight, WEEK) is True  # the interval to 23:45 and on
    assert pr.offpeak_next(datetime(2026, 12, 16, 7, 50), True, datetime(2026, 12, 16, 8, 0), WEEK) is False  # real change
    assert pr.offpeak_next(datetime(2026, 12, 16, 21, 50), False, datetime(2026, 12, 16, 22, 0), WEEK) is True
    assert pr.offpeak_next(datetime(2026, 12, 16, 12, 0), False, datetime(2026, 12, 16, 22, 0), WEEK) is False


def test_the_end_of_day_may_be_written_as_24_00_or_23_59_59_999999():
    for end in ("24:00:00", "23:59:59.999999"):
        week = {"wednesday": [{"from": "22:00:00", "to": end}]}
        assert pr.offpeak_at(week, datetime(2026, 12, 16, 23, 59, 59)) is True
        assert pr.offpeak_at(week, datetime(2026, 12, 16, 21, 59, 59)) is False
