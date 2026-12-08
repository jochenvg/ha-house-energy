"""Comfort controller decisions (pyscript: apps/comfort.py; PLAN.md "COMFORT")."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo

HYST = 0.5
AC_AVG_KW = 0.5  # occupied heating: five ACs averaged 2.1-3.1 kW together on 2026-12-08
VACANT_RUN_KW, VACANT_RUN_H = 1.0, (9, 10, 11)  # a vacant room projected below its start point: about 3 h of heating


@dataclass
class Policy:
    name: str  # occupied | vacant
    heat: bool
    cool: bool
    heat_target: float | None
    cool_target: float | None
    ceiling: float | None = None
    sources: list[str] = field(default_factory=lambda: ["pv"])


def demand(pol: Policy, temp: float | None, running_mode: str | None) -> tuple[str | None, float | None, str]:
    """Return (heat | cool | None, target, reason). Heat when below target - 0.5 and continue until above target + 0.5;
    cool mirrored. Heat wins if both apply. running_mode = the mode our own run is in (None if not ours)."""
    if temp is None:
        return None, None, "no room temperature"
    ht, ct = pol.heat_target, pol.cool_target
    if pol.heat and ht is not None:
        if temp < ht - HYST or (running_mode == "heat" and temp < ht + HYST):
            return "heat", ht, f"room {temp:.1f}, heat target {ht} (on below {ht - HYST}, off above {ht + HYST})"
    if pol.cool and ct is not None:
        if temp > ct + HYST or (running_mode == "cool" and temp > ct - HYST):
            return "cool", ct, f"room {temp:.1f}, cool target {ct} (on above {ct + HYST}, off below {ct - HYST})"
    return None, None, f"room {temp:.1f} within targets"


def banking(enabled: bool, temp: float | None, running_banking: bool, soc: float | None, target: float | None,
            min_soc: float | None) -> tuple[float, str] | None:
    """Vacant solar banking: heat towards the banking target from solar only while the battery is at or above min_soc
    (continues down to 3 % below it). Returns (target, reason) or None."""
    if not enabled or temp is None or target is None or min_soc is None or soc is None:
        return None
    if running_banking:
        ok = temp < target + HYST and soc >= min_soc - 3
    else:
        ok = temp < target - HYST and soc >= min_soc
    if not ok:
        return None
    return target, f"solar banking: room {temp:.1f}, target {target}, battery {soc:.0f} % (min {min_soc:.0f} %)"


def setpoint(target: float, offset: float, attrs: Mapping) -> float:
    """AC setpoint: target + per-unit offset, rounded to the unit's step and clamped to its range (climate attributes)."""
    stp = float(attrs.get("target_temp_step") or 0.5)
    sp = round((target + offset) / stp) * stp
    return min(max(sp, float(attrs.get("min_temp") or 16)), float(attrs.get("max_temp") or 30))


def granted(grant: Mapping | None, now: float) -> bool:
    g = grant or {}
    try:
        return g.get("state") == "granted" and datetime.fromisoformat(g["until"]).timestamp() > now
    except (KeyError, TypeError, ValueError):
        return False


def climate_action(enabled: bool, ours: bool, is_on: bool, ac_state: str, mode: str | None, granted_now: bool,
                   grace_over: bool, current_setpoint: float | None, new_setpoint: float | None) -> str | None:
    """stop | start | reset | None for one AC."""
    if not enabled:
        return None
    if ours and (mode is None or (not granted_now and grace_over)):
        return "stop"
    if mode is not None and granted_now and not is_on:
        return "start"
    if ours and mode is not None and granted_now and (ac_state != mode or current_setpoint != new_setpoint):
        return "reset"
    return None


def announcement(local: datetime, n_rooms: int, occupied: bool, enabled: bool, pol: Policy,
                 projected_08h: Mapping[str, float]) -> dict:
    """Expected kWh per local hour of the next battery day for the solar controller."""
    day = local.date() if local.hour < 8 else (local + timedelta(days=1)).date()
    kwh = [0.0] * 24
    if enabled and (pol.heat or pol.cool):
        if occupied:  # tomorrow assumed like now (until the booking calendar is connected)
            for h in range(8, 22):
                kwh[h] = AC_AVG_KW * n_rooms
        elif pol.heat and pol.heat_target is not None:
            for t8 in projected_08h.values():
                if t8 < pol.heat_target - HYST:
                    for h in VACANT_RUN_H:
                        kwh[h] += VACANT_RUN_KW
    return {"forecast_day": day.isoformat(), "forecast_kwh": [round(x, 3) for x in kwh],
            "forecast_total_kwh": round(sum(kwh), 2)}


def day_start_ts(local: datetime, tz: tzinfo) -> float:
    """08:00 local of the next battery day, as an epoch."""
    day = local.date() if local.hour < 8 else (local + timedelta(days=1)).date()
    return datetime(day.year, day.month, day.day, 8, tzinfo=tz).timestamp()
