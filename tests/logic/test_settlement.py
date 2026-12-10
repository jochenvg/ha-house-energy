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
    assert hours == [(t, 0.7, 0.2), (t + 3600, 0.7, 0.7)]
    assert s.contrib and s.last_start is not None
