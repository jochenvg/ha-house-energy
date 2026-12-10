from logic import production as pr


def test_each_quarter_hour_counts_once_and_the_floor_keeps_older_ones_out():
    p = pr.Production(floor="2026-12-10T10:00:00+00:00")
    rows = [{"interval_start": "2026-12-10T09:45:00+00:00", "pv_dc": 900.0},
            {"interval_start": "2026-12-10T10:00:00+00:00", "pv_dc": 1500.0},
            {"interval_start": "2026-12-10T10:15:00+00:00", "pv_dc": 2000.0}]
    assert p.apply_all(rows) is True and p.total_kwh == 3.5  # 1.5 + 2.0, the 09:45 one is the backfill's
    assert p.apply_all(rows) is False and p.total_kwh == 3.5  # again: nothing changes
    assert p.last_start == "2026-12-10T10:15:00+00:00"


def test_a_negative_or_missing_value_adds_nothing_and_the_state_persists():
    p = pr.Production()
    p.apply_all([{"interval_start": "a", "pv_dc": -5.0}, {"interval_start": "b"}, {"interval_start": "c", "pv_dc": 250.0}])
    assert p.total_kwh == 0.25
    again = pr.Production.from_dict(p.to_dict())
    assert again.total_kwh == 0.25 and again.contrib == p.contrib


def test_cumulate_turns_hourly_mean_power_into_energy_and_counts_the_gaps():
    t = 1_700_000_400 // 3600 * 3600
    rows = [{"start": t, "mean": 1000.0}, {"start": t + 3600, "mean": 2500.0}, {"start": t + 3 * 3600, "mean": 500.0},
            {"start": t + 4 * 3600, "mean": None}, {"start": t + 5 * 3600, "mean": 4000.0}]
    total, cum, summary = pr.cumulate(rows, until=t + 5 * 3600)  # the last hour is not complete
    assert total == 4.0 and cum == [(t, 1.0), (t + 3600, 3.5), (t + 3 * 3600, 4.0)]
    assert summary["hours"] == 3 and summary["missing_hours"] == 1 and summary["kwh"] == 4.0


def test_a_stuck_reading_is_left_out_but_a_constant_zero_is_production_free_night():
    t = 1_700_000_400 // 3600 * 3600
    rows = [{"start": t, "mean": 3740.0, "min": 3740.0, "max": 3740.0},  # the sensor held its last value
            {"start": t + 3600, "mean": 3000.0, "min": 2500.0, "max": 3400.0},
            {"start": t + 7200, "mean": 0.0, "min": 0.0, "max": 0.0}]  # night
    total, cum, summary = pr.cumulate(rows, until=t + 3 * 3600)
    assert total == 3.0 and summary["stale_hours"] == 1 and summary["hours"] == 2
