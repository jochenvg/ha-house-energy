from logic import settlement as st


def test_split_nets_inside_the_interval():
    assert st.split(1500.0) == (1.5, 0.0)
    assert st.split(-250.0) == (0.0, 0.25)
    assert st.split(0.0) == (0.0, 0.0)


def test_each_interval_counts_once_and_a_correction_replaces_it():
    s = st.Settlement()
    assert s.apply("2026-12-10T10:00:00+00:00", 400.0, "meter", True) is True
    assert s.apply("2026-12-10T10:00:00+00:00", 400.0, "meter", True) is False  # again: nothing changes
    assert s.apply("2026-12-10T10:15:00+00:00", -1000.0, "meter", True)
    assert (s.import_kwh, s.export_kwh) == (0.4, 1.0)
    assert s.apply("2026-12-10T10:00:00+00:00", -100.0, "meter", True)  # a late record turned the import into export
    assert (round(s.import_kwh, 6), round(s.export_kwh, 6)) == (0.0, 1.1)
    assert s.last_start == "2026-12-10T10:15:00+00:00"


def test_the_window_is_bounded_and_the_totals_persist():
    s = st.Settlement()
    for i in range(30):
        s.apply(f"2026-12-10T{i // 4:02d}:{i % 4 * 15:02d}:00+00:00", 100.0, "meter", i % 7 != 0)
    assert len(s.contrib) == st.KEEP and round(s.import_kwh, 6) == 3.0
    again = st.Settlement.from_dict(s.to_dict())
    assert again.import_kwh == s.import_kwh and again.contrib == s.contrib and again.incomplete == s.incomplete


def test_choose_prefers_a_complete_meter_interval_then_a_complete_derived_one():
    meter = [{"start": "a", "net_wh": 10.0, "complete": True}, {"start": "b", "net_wh": 20.0, "complete": False},
             {"start": "c", "net_wh": 30.0, "complete": False}]
    derived = [{"interval_start": "a", "grid_net": 11.0, "partial": False},
               {"interval_start": "b", "grid_net": 21.0, "partial": False},
               {"interval_start": "c", "grid_net": 31.0, "partial": True},
               {"interval_start": "d", "grid_net": 41.0, "partial": True}]
    assert st.choose(meter, derived) == [("a", 10.0, "meter", True), ("b", 21.0, "derived", True),
                                         ("c", 30.0, "meter", False), ("d", 41.0, "derived", False)]


def test_from_intervals_builds_the_cumulative_totals_per_hour():
    t = 1_700_000_400 // 3600 * 3600  # an hour start
    rows = [(t, 500.0, 0.0, 15), (t + 900, 0.0, 200.0, 15), (t + 1800, 300.0, 100.0, 14), (t + 3600, 100.0, 600.0, 15)]
    s, hours, summary = st.from_intervals(rows)
    assert summary["intervals"] == 4 and summary["incomplete"] == 1
    assert (summary["import_kwh"], summary["export_kwh"]) == (0.7, 0.7)  # 0.5 + 0.2, 0.2 + 0.5
    assert hours == [(t, 0.7, 0.2, 0.0, 0.0), (t + 3600, 0.7, 0.7, 0.0, 0.0)]  # no prices given: no cost
    assert s.contrib and s.last_start is not None


def test_each_interval_is_priced_at_the_prices_in_force_and_a_correction_reprices_it():
    s = st.Settlement()
    s.apply("a", 1000.0, "meter", True, (0.19, 0.06))  # 1 kWh bought at the peak price
    s.apply("b", -500.0, "meter", True, (0.11, 0.06))  # 0.5 kWh sold
    assert (s.cost, s.compensation) == (0.19, 0.03)
    s.apply("a", 400.0, "meter", True, (0.19, 0.06))  # a late record: only 0.4 kWh were bought
    assert (round(s.cost, 6), round(s.compensation, 6)) == (0.076, 0.03)
    again = st.Settlement.from_dict(s.to_dict())
    assert (again.cost, again.compensation) == (s.cost, s.compensation)


def test_a_stored_window_without_costs_still_loads():
    old = {"import_kwh": 1.0, "export_kwh": 0.5, "last_start": "a", "last_source": "meter",
           "contrib": {"a": [1.0, 0.0, "meter", True]}}
    s = st.Settlement.from_dict(old)
    assert s.cost == 0.0 and s.contrib["a"] == [1.0, 0.0, "meter", True, 0.0, 0.0]
    assert s.apply("a", 1000.0, "meter", True, (0.2, 0.05)) is True and s.cost == 0.2


def test_from_intervals_prices_each_interval_and_accumulates_per_hour():
    t = 1_700_000_400 // 3600 * 3600
    rows = [(t, 500.0, 0.0, 15), (t + 900, 0.0, 200.0, 15), (t + 3600, 1000.0, 0.0, 15)]
    prices = lambda start: (0.10, 0.05) if start < t + 3600 else (0.20, 0.05)  # noqa: E731
    s, hours, summary = st.from_intervals(rows, prices)
    assert hours == [(t, 0.5, 0.2, 0.05, 0.01), (t + 3600, 1.5, 0.2, 0.25, 0.01)]
    assert (summary["cost"], summary["compensation"]) == (0.25, 0.01)


def test_the_utilitys_readings_win_where_they_exist_and_the_meter_fills_the_rest():
    t = 1_700_000_400 // 900 * 900
    meter = [(t, 800.0, 0.0, 15), (t + 900, 0.0, 300.0, 15), (t + 1800, 500.0, 0.0, 15)]
    reference = [(t, 1.0, 0.0), (t + 900, 0.0, 0.4)]  # kWh: the utility read more than the meter
    rows, counts = st.merge_reference(meter, reference)
    assert counts == {"from_reference": 2, "from_meter": 1, "meter_intervals_replaced": 2}
    assert [(r[0], r[1], r[2], r[4]) for r in rows] == [(t, 1000.0, 0.0, "reference"), (t + 900, 0.0, 400.0, "reference"),
                                                       (t + 1800, 500.0, 0.0, "meter")]
    s, hours, summary = st.from_intervals(rows)
    assert (summary["import_kwh"], summary["export_kwh"], summary["incomplete"]) == (1.5, 0.4, 0)
    assert s.contrib[next(iter(s.contrib))][2] == "reference"
