"""Energy prices and the battery cost model. All prices in currency/kWh.

Grid price now: off-peak / peak from the tariff schedule. Next interval: from the schedule's weekly blocks at the start of
the next quarter-hour; without the blocks (the role is not a schedule helper), the current state flipped when the schedule's
next_event falls at or before the start of the next quarter-hour. The flip is wrong where one block ends exactly where the
next begins (22:00-24:00 then 00:00-08:00): next_event is the end of the first block but the state does not change.

Battery cost model, once per finished quarter-hour:
  charge / discharge of the interval = delta of the battery's total charge / discharge counters (kWh, AC side)
  grid part = min(charge, gross import of the interval) at the tariff in force at the previous update; the rest is solar,
  priced at the surplus price (the sale it replaced)
  stored in = charge x eta, stored out = discharge / eta, eta = sqrt(round-trip efficiency)
  cost stock += cost in - average cost x stored out; average cost = cost stock / stored energy
  delivered price = average cost / eta
  the stored energy is re-synchronised to the measured energy when it drifts by more than 0.4 kWh; a gap of more than
  20 minutes since the last update (HA down) or a missing input skips the cost update and only re-synchronises.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

GAP_MIN = 20
RESYNC_KWH = 0.4


def _f(v: Any, default: float | None = None) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def next_interval_start(now: datetime) -> datetime:
    return now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0) + timedelta(minutes=15)


def _seconds(clock: str) -> float:
    """Seconds since midnight of "HH:MM[:SS[.ffffff]]" ("24:00:00" is the end of the day)."""
    parts = str(clock).split(":")
    parts += ["0"] * (3 - len(parts))
    return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])


def offpeak_at(week: dict, local: datetime) -> bool:
    """Is the local time inside an off-peak block of a weekly schedule {"monday": [{"from": "00:00:00", "to": "08:00:00"}]}
    (the shape of a Home Assistant schedule helper, or of its schedule.get_schedule response, which ends a day's last block
    at "23:59:59.999999"; "24:00:00" is also the end of the day)?"""
    day = local.strftime("%A").lower()
    t = local.hour * 3600 + local.minute * 60 + local.second
    return any(_seconds(b["from"]) <= t < _seconds(b["to"]) for b in (week.get(day) or []))


def offpeak_next(now: datetime, offpeak_now: bool, next_event: datetime | None, week: dict | None = None) -> bool:
    """Is the next quarter-hour off-peak? From the weekly blocks when known, else from the next event."""
    if week:
        return offpeak_at(week, next_interval_start(now))
    flips = next_event is not None and next_event <= next_interval_start(now)
    return offpeak_now != flips


def battery_cost_update(prev: dict, *, now: datetime, rte: float, p_surplus: float, p_seed: float, p_now: float,
                        total_charge: float | None, total_discharge: float | None, energy_kwh: float | None,
                        import_kwh: float, interval: str | None) -> dict:
    """The new model state (the attributes of sensor.battery_stored_energy_cost) from the previous one."""
    eta = rte ** 0.5
    upd = prev.get("updated_at")
    try:
        last = datetime.fromisoformat(str(upd)) if upd else None
    except ValueError:
        last = None
    have_prev = prev.get("total_charge") is not None and prev.get("stored_kwh") is not None and last is not None
    gap_min = (now - last).total_seconds() / 60 if have_prev and last is not None else 9999
    ok = total_charge is not None and total_discharge is not None and energy_kwh is not None and have_prev \
        and gap_min <= GAP_MIN
    charge = max(total_charge - (_f(prev.get("total_charge"), 0.0) or 0.0), 0.0) if ok else 0.0  # type: ignore[operator]
    discharge = max(total_discharge - (_f(prev.get("total_discharge"), 0.0) or 0.0), 0.0) if ok else 0.0  # type: ignore[operator]
    sane = charge < 10 and discharge < 10
    p_grid = _f(prev.get("price_at_boundary"), p_now)
    p_grid = p_now if p_grid is None else p_grid
    grid_part = min(charge, import_kwh)
    solar_part = charge - grid_part
    cost_in = grid_part * p_grid + solar_part * p_surplus
    e_prev = _f(prev.get("stored_kwh"), energy_kwh if energy_kwh is not None else 0.0) or 0.0
    c_prev = _f(prev.get("cost_eur"), e_prev * p_seed)
    c_prev = e_prev * p_seed if c_prev is None else c_prev
    avg_prev = (c_prev / e_prev) if e_prev > 0.05 else (_f(prev.get("avg_cost"), p_seed) or p_seed)
    stored_in = charge * eta
    stored_out = discharge / eta
    e_new0 = max(e_prev + stored_in - stored_out, 0.0)
    c_new0 = max(c_prev + cost_in - avg_prev * stored_out, 0.0)
    resync = energy_kwh is not None and abs(e_new0 - energy_kwh) > RESYNC_KWH
    avg_calc = (c_new0 / e_new0) if e_new0 > 0.05 else avg_prev
    avg_new = avg_calc if (ok and sane) else avg_prev
    e_new = energy_kwh if (resync or not ok) and energy_kwh is not None else e_new0
    c_new = avg_new * e_new
    skipped = "" if ok and sane else (f"gap {round(gap_min)} min or missing input" if not ok else "implausible delta")
    return {
        "avg_cost": round(avg_new, 4), "stored_kwh": round(e_new, 3), "cost_eur": round(c_new, 4),
        "total_charge": total_charge if total_charge is not None else prev.get("total_charge"),
        "total_discharge": total_discharge if total_discharge is not None else prev.get("total_discharge"),
        "price_at_boundary": p_now, "updated_at": now.isoformat(), "last_interval": interval,
        "last_charge_kwh": round(charge, 3), "last_discharge_kwh": round(discharge, 3),
        "last_grid_part_kwh": round(grid_part, 3), "last_solar_part_kwh": round(solar_part, 3),
        "last_cost_in_eur": round(cost_in, 4), "resynced": resync, "skipped": skipped,
    }


def delivered_price(avg_cost: Any, rte: float) -> float | None:
    a = _f(avg_cost)
    return None if a is None else round(a / (rte ** 0.5), 4)
