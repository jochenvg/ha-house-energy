"""Comfort controller decisions: keep rooms between a heat and a cool target with the cheapest allowed energy."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo


@dataclass
class Policy:
    name: str  # occupied | vacant
    heat: bool
    cool: bool
    heat_target: float | None
    cool_target: float | None
    ceiling: float | None = None
    sources: list[str] = field(default_factory=lambda: ["pv"])
    hyst: float = 0.5  # degrees above / below the target before a run starts / stops


def demand(pol: Policy, temp: float | None, running_mode: str | None) -> tuple[str | None, float | None, str]:
    """Return (heat | cool | None, target, reason). Heat when below target - 0.5 and continue until above target + 0.5;
    cool mirrored. Heat wins if both apply. running_mode = the mode our own run is in (None if not ours)."""
    if temp is None:
        if running_mode in ("heat", "cool"):  # a sensor that drops out for a moment does not stop a run
            tgt = pol.heat_target if running_mode == "heat" else pol.cool_target
            return running_mode, tgt, "room temperature unknown: keeping the run"
        return None, None, "no room temperature"
    ht, ct = pol.heat_target, pol.cool_target
    hy = pol.hyst
    if pol.heat and ht is not None:
        if temp < ht - hy or (running_mode == "heat" and temp < ht + hy):
            return "heat", ht, f"room {temp:.1f}, heat target {ht} (on below {ht - hy}, off above {ht + hy})"
    if pol.cool and ct is not None:
        if temp > ct + hy or (running_mode == "cool" and temp > ct - hy):
            return "cool", ct, f"room {temp:.1f}, cool target {ct} (on above {ct + hy}, off below {ct - hy})"
    return None, None, f"room {temp:.1f} within targets"


def banking(enabled: bool, temp: float | None, running_banking: bool, soc: float | None, target: float | None,
            min_soc: float | None, hyst: float = 0.5) -> tuple[float, str] | None:
    """Vacant solar banking: heat towards the banking target from solar only while the battery is at or above min_soc
    (continues down to 3 % below it). Returns (target, reason) or None."""
    if not enabled or temp is None or target is None or min_soc is None:
        return None
    if soc is None:  # the battery reading dropped out: keep a running run, never start one
        return (target, "solar banking: battery unknown, keeping the run") if running_banking else None
    if running_banking:
        ok = temp < target + hyst and soc >= min_soc - 3
    else:
        ok = temp < target - hyst and soc >= min_soc
    if not ok:
        return None
    return target, f"solar banking: room {temp:.1f}, target {target}, battery {soc:.0f} % (min {min_soc:.0f} %)"


def setpoint(target: float, offset: float, attrs: Mapping) -> float:
    """Setpoint: target + per-device offset, rounded to the device's step and clamped to its range (climate attributes)."""
    stp = float(attrs.get("target_temp_step") or 0.5)
    sp = round((target + offset) / stp) * stp
    return min(max(sp, float(attrs.get("min_temp") or 7)), float(attrs.get("max_temp") or 35))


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
                 projected_at_day_start: Mapping[str, float], day_start: int, solar_hours: list[int], avg_kw: float,
                 vacant_kw: float, vacant_hours: int) -> dict:
    """Expected kWh per local hour of the next battery day for the solar controller. Occupied: every room runs
    `avg_kw` through the day; vacant: a room projected below its start point heats for `vacant_hours` solar hours."""
    day = local.date() if local.hour < day_start else (local + timedelta(days=1)).date()
    kwh = [0.0] * 24
    if enabled and (pol.heat or pol.cool):
        if occupied:  # tomorrow assumed like now
            for h in range(day_start, 22):
                kwh[h] = avg_kw * n_rooms
        elif pol.heat and pol.heat_target is not None:
            hours = sorted(solar_hours[:vacant_hours])
            for t0 in projected_at_day_start.values():
                if t0 < pol.heat_target - pol.hyst:
                    for h in hours:
                        kwh[h] += vacant_kw
    return {"forecast_day": day.isoformat(), "forecast_kwh": [round(x, 3) for x in kwh],
            "forecast_total_kwh": round(sum(kwh), 2)}


def day_start_ts(local: datetime, tz: tzinfo, day_start: int) -> float:
    """Start of the next battery day (local `day_start` hour), as an epoch."""
    day = local.date() if local.hour < day_start else (local + timedelta(days=1)).date()
    return datetime(day.year, day.month, day.day, day_start, tzinfo=tz).timestamp()
