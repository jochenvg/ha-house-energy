import pytest
from helpers import local
from logic import tou

PERIODS = {
    "Period 1": "00:00-08:00/1234567/+",
    "Period 2": "08:00-22:00/1234567/-",
    "Period 3": "22:00-00:00/1234567/+",
    "friendly_name": "ignored",
}


@pytest.mark.parametrize(("h", "mi", "sign"), [(0, 0, "+"), (7, 59, "+"), (8, 0, "-"), (21, 59, "-"), (22, 0, "+"),
                                               (23, 59, "+")])
def test_sensor_periods(h, mi, sign):
    assert tou.parse_period(PERIODS, local(2026, 12, 8, h, mi))["sign"] == sign


def test_period_minutes_into_and_left():
    assert tou.parse_period(PERIODS, local(2026, 12, 9, 7, 50)) == {"sign": "+", "into": 470, "left": 10}
    assert tou.parse_period({"Period 1": "08:00-00:00/1234567/-"}, local(2026, 12, 9, 23)) == {
        "sign": "-", "into": 900, "left": 60}  # 00:00 end = 1440


def test_bad_period_and_unlisted_day():
    assert tou.parse_period({"Period 1": "bad"}, local(2026, 12, 9, 7))["sign"] == ""
    assert tou.parse_period({"Period 1": "08:00-09:00/6/-"}, local(2026, 12, 9, 8, 30))["sign"] == ""  # a Wednesday
    assert tou.parse_period({"Period 1": "08:00-22:00/12345/-"}, local(2026, 12, 6, 12))["sign"] == ""  # a Sunday


def test_window_period_is_the_fallback_without_a_sensor():
    assert tou.window_period(local(2026, 12, 9, 12), 8, 22) == {"sign": "-", "into": 240, "left": 600}
    assert tou.window_period(local(2026, 12, 9, 23), 8, 22) == {"sign": "+", "into": 60, "left": 540}
    assert tou.window_period(local(2026, 12, 9, 7), 8, 22) == {"sign": "+", "into": 540, "left": 60}
    assert tou.period({}, local(2026, 12, 9, 12), 9, 17)["sign"] == "-"
    assert tou.period({"friendly_name": "x"}, local(2026, 12, 9, 18), 9, 17)["sign"] == "+"
    assert tou.period(PERIODS, local(2026, 12, 9, 12), 9, 17)["sign"] == "-"
