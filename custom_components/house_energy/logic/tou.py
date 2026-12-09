"""Charge / discharge periods of the battery: parsed from the battery's period sensor, or from the day window.

The sensor's attributes are "Period N": "HH:MM-HH:MM/days/sign" with days as ISO weekday digits (1 = Monday) and sign
"+" (charge) or "-" (discharge). Without such a sensor the discharge window is [day_start_h, day_end_h) every day.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any


def parse_period(periods: Mapping[str, Any], local: datetime) -> dict:
    """The period containing `local`: {sign, into, left} in minutes; sign '' when none."""
    out = {"sign": "", "into": 0, "left": 0}
    mins = local.hour * 60 + local.minute
    wd = str(local.isoweekday())
    for k, v in periods.items():
        if not str(k).startswith("Period"):
            continue
        parts = str(v).split("/")
        if len(parts) != 3 or "-" not in parts[0]:
            continue
        se = parts[0].split("-")
        try:
            s = int(se[0].split(":")[0]) * 60 + int(se[0].split(":")[1])
            e = int(se[1].split(":")[0]) * 60 + int(se[1].split(":")[1])
        except (ValueError, IndexError):
            continue
        e = 1440 if e == 0 else e
        if wd in parts[1] and s <= mins < e:
            out = {"sign": parts[2], "into": mins - s, "left": e - mins}
    return out


def window_period(local: datetime, day_start_h: int, day_end_h: int) -> dict:
    """The day window as a period: discharge between the two hours, charge outside."""
    mins = local.hour * 60 + local.minute
    s, e = day_start_h * 60, day_end_h * 60
    if s <= mins < e:
        return {"sign": "-", "into": mins - s, "left": e - mins}
    nxt = s + 1440 if mins >= e else s
    start = e if mins >= e else e - 1440
    return {"sign": "+", "into": mins - start, "left": nxt - mins}


def period(periods: Mapping[str, Any] | None, local: datetime, day_start_h: int, day_end_h: int) -> dict:
    """The period from the sensor's attributes when they hold periods, else from the day window."""
    if periods and any(str(k).startswith("Period") for k in periods):
        return parse_period(periods, local)
    return window_period(local, day_start_h, day_end_h)
