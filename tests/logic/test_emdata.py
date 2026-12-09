import pytest
from logic.allocation import group_source
from logic.emdata import (
    EMDATA_KEYS,
    FINALIZE_DELAY,
    HISTORY,
    IntervalAccounting,
    chunks,
    edge_gaps,
    make_rows,
    missing_minutes,
    records_of_event,
)

CHANNELS = {"em1data:2": "grid", "em1data:1": "ac", "em1data:0": "inverters"}
T0 = 1_796_774_400  # a quarter-hour boundary
GRID = "em1data:2"
N = len(EMDATA_KEYS["em1data"])


def rec(act: float, ret: float = 0.0) -> list[float]:
    v = [0.0] * N
    v[0], v[1], v[10] = act, ret, 230.0
    return v


def test_keys_match_the_device_layout():
    assert len(EMDATA_KEYS["em1data"]) == 14
    assert len(EMDATA_KEYS["emdata"]) == 51
    assert EMDATA_KEYS["emdata"][:3] == ["a_total_act_energy", "a_fund_act_energy", "a_total_act_ret_energy"]
    assert EMDATA_KEYS["emdata"][-1] == "n_avg_current"


def test_rows_and_events():
    rows = make_rows("dev", GRID, T0, 60, [rec(1), rec(2)])
    assert len(rows) == 2 and rows[1][2].timestamp() == T0 + 60 and rows[1][3] == 2.0 and len(rows[0]) == 3 + N
    with pytest.raises(ValueError):
        make_rows("dev", GRID, T0, 60, [[1.0]])
    params = {"events": [
        {"component": GRID, "event": "data", "data": {"ts": T0, "period": 60, "values": [rec(1)]}},
        {"component": "em1data:1", "event": "other"},
        {"component": "switch:0", "event": "data", "data": {}},
    ]}
    assert records_of_event(params) == [(GRID, T0, 60, [rec(1)])]


def test_gap_planning():
    assert edge_gaps(None, None, 0, 600) == [(0, 600)]
    assert edge_gaps(120, 300, 0, 600) == [(0, 60), (360, 600)]
    assert edge_gaps(0, 600, 0, 600) == []
    assert chunks(0, 7200, 3600) == [(0, 3540), (3600, 7140), (7200, 7200)]
    assert missing_minutes(0, 240, {0, 120}) == [60, 180, 240]


def test_group_source_names_the_members_on():
    assert group_source("sensor.ac", ["b", "a"]) == "group:sensor.ac|a,b"
    assert group_source("sensor.ac", []) == "group:sensor.ac|"


def test_interval_closes_complete_with_the_exact_net():
    a = IntervalAccounting(channels=CHANNELS)
    for m in range(15):
        a.on_record(GRID, T0 + m * 60, 60, rec(10, 2), now=T0 + m * 60 + 66)
    changed, _ = a.tick(T0 + 900 + 6)
    assert changed == [GRID]  # all 15 minutes: closed without waiting
    value, attrs = a.last(GRID)
    assert value == pytest.approx(120) and attrs["import_wh"] == 150 and attrs["export_wh"] == 30
    assert attrs["complete"] is True and attrs["minutes"] == 15 and attrs["interval_start"] == "2026-12-09T00:00:00+00:00"
    assert a.last("em1data:1") is None


def test_current_interval_bridges_the_unreported_minutes():
    a = IntervalAccounting(channels=CHANNELS)
    a.on_record(GRID, T0, 60, rec(5), now=T0 + 66)
    value, attrs = a.current(GRID, T0 + 150, live_power=1200.0)  # minute 0 exact, 90 s bridged at 1200 W
    assert attrs["exact_wh"] == 5 and attrs["bridged_wh"] == pytest.approx(30)
    assert value == pytest.approx(35) and attrs["minutes_received"] == 1 and attrs["minutes_expected"] == 2
    assert attrs["stale"] is False
    assert attrs["projected_net_wh_if_power_holds"] == pytest.approx(35 + 1200 * 750 / 3600, abs=0.1)
    _, attrs = a.current(GRID, T0 + 400, live_power=None)
    assert attrs["stale"] is True and attrs["bridged_wh"] == 0


def test_incomplete_interval_waits_then_late_minute_recloses():
    a = IntervalAccounting(channels=CHANNELS)
    for m in range(14):  # the last minute is missing
        a.on_record(GRID, T0 + m * 60, 60, rec(10), now=T0 + m * 60 + 66)
    assert a.tick(T0 + 900 + 5)[0] == []  # waits for the last minute
    changed, need_replay = a.tick(T0 + 900 + FINALIZE_DELAY)
    assert changed == [GRID] and a.last(GRID)[1]["complete"] is False and need_replay is True
    a.on_record(GRID, T0 + 840, 60, rec(10), now=T0 + 930, replay=True)  # replayed late minute
    changed, _ = a.tick(T0 + 945)
    assert changed == [GRID] and a.last(GRID)[0] == 150 and a.last(GRID)[1]["complete"] is True
    assert len(a.last(GRID)[1]["history"]) == 1  # the same interval, replaced


def test_replay_asks_twice_per_missing_minute_and_history_is_bounded():
    a = IntervalAccounting(channels=CHANNELS)
    now = T0 + 200
    assert a.tick(now)[1] is True
    assert a.tick(now)[1] is True
    assert a.tick(now)[1] is False  # every missing minute asked MAX_ASKS times already
    for i in range(HISTORY + 3):
        start = T0 + i * 900
        for m in range(15):
            a.on_record(GRID, start + m * 60, 60, rec(1), now=start + m * 60 + 66)
        a.tick(start + 906)
    assert len(a.last(GRID)[1]["history"]) == HISTORY
