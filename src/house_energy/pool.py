"""Pool controller decisions (pyscript: apps/pool.py; PLAN.md "POOL").

Circulation day 08:00-08:00 local. The heat pump may only run while the pump runs (interlock; the device scripts in
packages/pool.yaml enforce it too).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

HYST = 0.5
PUMP_SETTLE_S = 120  # pump on this long before the heat pump may start
MUST_RUN_MARGIN_H = 0.5
PUMP_KW = 0.145
HEAT_PUMP_KW = 1.2  # planning figure: winter draw about 1.0 kW (cold water), summer up to 1.8 kW
SOLAR_HOURS = (10, 11, 12, 13, 14, 15)  # where a solar-only load lands in December
ALL = ["pv", "battery", "grid"]


def on_seconds(changes: Sequence[tuple[datetime, str]], start: datetime) -> tuple[float, datetime | None]:
    """Seconds `on` since start from a state history [(last_changed, state)] that includes the state at start.
    Returns (closed on-time, start of a still open on-period or None)."""
    total, on_since = 0.0, None
    for changed, state in changes:
        t = max(changed, start)
        if state == "on" and on_since is None:
            on_since = t
        elif state != "on" and on_since is not None:
            total += (t - on_since).total_seconds()
            on_since = None
    return total, on_since


def circulation_day_start(local: datetime) -> datetime:
    start = local.replace(hour=8, minute=0, second=0, microsecond=0)
    return start - timedelta(days=1) if local < start else start


@dataclass
class Circulation:
    need_h: float
    left_h: float
    must_run: bool


def circulation(local: datetime, run_h: float, min_h: float) -> Circulation:
    """Hours still needed, hours left until 08:00, and must-run (needed >= left - 30 min)."""
    day_end = local.replace(hour=8, minute=0, second=0, microsecond=0)
    if local >= day_end:
        day_end = day_end + timedelta(days=1)
    left_h = (day_end - local).total_seconds() / 3600
    need_h = max(min_h - run_h, 0.0)
    return Circulation(need_h, left_h, need_h > 0 and need_h >= left_h - MUST_RUN_MARGIN_H)


def heat_want(heating_allowed: bool, target: float | None, temp: float | None, hp_policy: str | None,
              banking_on: bool, banking_target: float | None, banking_min_soc: float | None, soc: float | None
              ) -> tuple[bool, str | None, float | None, str]:
    """Return (want, policy heating | banking | None, setpoint, reason). temp None = not measured: heat to measure.
    hp_policy = the policy of our own running heat pump request (None if not ours)."""
    want, why, policy, sp = False, "pool heating is off (circulation only)", None, None
    if heating_allowed and target is not None:
        if temp is None:
            want, why = True, f"pool temperature not measured yet (target {target})"
        elif temp < target - HYST or (hp_policy == "heating" and temp < target + HYST):
            want, why = True, f"pool {temp:.1f} (15 min mean), target {target} (on below {target - HYST}, off above {target + HYST})"
        else:
            why = f"pool {temp:.1f} (15 min mean) at target {target}"
        if want:
            policy, sp = "heating", target
    if not want and banking_on and banking_target is not None and banking_min_soc is not None and soc is not None:
        banking_now = hp_policy == "banking"
        soc_ok = soc >= (banking_min_soc - 3 if banking_now else banking_min_soc)
        bt = banking_target
        if soc_ok and (temp is None or temp < bt - HYST or (banking_now and temp < bt + HYST)):
            want, policy, sp = True, "banking", bt
            why = (f"solar banking: pool {'not measured yet' if temp is None else f'{temp:.1f}'}, target {bt}, "
                   f"battery {soc:.0f} % (min {banking_min_soc:.0f} %)")
    return want, policy, sp, why


def pump_request(enabled: bool, circ: Circulation, min_h: float, run_h: float, heat_want_: bool, heat_policy: str | None,
                 heat_granted_or_ours: bool, ceiling: float | None, heat_ceiling: float | None, heat_sources: list[str],
                 circ_sources: list[str], pump_solar: bool, pump_manual: bool) -> dict:
    """The pump's allocator request. Circulation FOR heating only while the heat pump has a grant (or runs): otherwise
    the cheap, high-priority pump would be granted and run without the heat pump ever starting."""
    if not enabled:
        r = {"want": False, "policy": None, "reason": "pool control is off"}
    elif circ.must_run:
        r = {"want": True, "policy": "must-run", "ceiling": 1.0, "sources": list(ALL),
             "reason": f"minimum {min_h} h: {circ.need_h:.1f} h still needed, {circ.left_h:.1f} h left until 08:00"}
    elif heat_want_ and heat_granted_or_ours:
        r = {"want": True, "policy": heat_policy, "ceiling": heat_ceiling, "sources": heat_sources,
             "reason": f"circulation for {heat_policy}"}
    elif circ.need_h > 0:
        r = {"want": True, "policy": "circulation", "ceiling": ceiling, "sources": circ_sources,
             "reason": f"minimum {min_h} h: {circ.need_h:.1f} h still needed"}
    elif pump_solar:
        r = {"want": True, "policy": "solar", "ceiling": ceiling, "sources": ["pv"], "reason": "extra circulation on solar"}
    else:
        r = {"want": False, "policy": None, "reason": f"minimum {min_h} h met ({run_h:.1f} h since 08:00)"}
    if pump_manual:
        r = {"want": False, "policy": None, "reason": "manual run: left alone"}
    r["controller"] = "pool"
    return r


@dataclass
class Devices:
    pump_on: bool
    pump_on_s: float
    pump_ours: bool
    pump_manual: bool
    hp_on: bool
    hp_ours: bool
    hp_manual: bool
    hp_setpoint: float | None  # the setpoint our running heat pump was started with


def actions(enabled: bool, dev: Devices, pump_want: bool, pump_granted: bool, pump_grace_over: bool, heat_want_: bool,
            heat_granted: bool, heat_grace_over: bool, setpoint: float | None) -> list[tuple[str, str, bool]]:
    """[(device, script, urgent)]. SAFETY first: heat pump on while the pump is off -> stop it at once (even manual
    runs). A pump stop needs no separate heat stop: its script stops the heat pump first."""
    out: list[tuple[str, str, bool]] = []
    if dev.hp_on and not dev.pump_on:
        return [("pool_heat_pump", "pool_heat_stop", True)]
    if not enabled:
        return out
    if dev.pump_ours and (not pump_want or (not pump_granted and pump_grace_over)):
        out.append(("pool_pump", "pool_pump_stop", False))
        return out
    if pump_want and pump_granted and not dev.pump_on and not dev.pump_manual:
        out.append(("pool_pump", "pool_pump_start", False))
    if dev.hp_ours and (not heat_want_ or (not heat_granted and heat_grace_over)):
        out.append(("pool_heat_pump", "pool_heat_stop", False))
    elif heat_want_ and heat_granted and dev.pump_on and dev.pump_on_s >= PUMP_SETTLE_S and not dev.hp_on \
            and not dev.hp_manual:
        out.append(("pool_heat_pump", "pool_heat_start", False))
    elif dev.hp_ours and heat_want_ and heat_granted and dev.hp_setpoint != setpoint:
        out.append(("pool_heat_pump", "pool_heat_start", False))  # heating <-> banking hand-over: re-set
    return out


def announcement(local: datetime, min_h: float, circ_sources: list[str], heat_sources: list[str], heating_allowed: bool,
                 enabled: bool) -> dict:
    """Expected kWh per local hour of the next battery day for the solar controller."""
    day = local.date() if local.hour < 8 else (local + timedelta(days=1)).date()
    kwh = [0.0] * 24
    if enabled:
        hours = SOLAR_HOURS if circ_sources == ["pv"] else range(8, 22)
        left = min_h
        for h in sorted(hours, key=lambda x: abs(x - 12.5)):
            if left <= 0:
                break
            kwh[h] += PUMP_KW * min(1.0, left)
            left -= 1.0
        if heating_allowed:  # upper estimate: the pool needs many hours to gain a degree
            for h in (SOLAR_HOURS if heat_sources == ["pv"] else range(8, 22)):
                kwh[h] += HEAT_PUMP_KW + (0.0 if kwh[h] else PUMP_KW)
    return {"forecast_day": day.isoformat(), "forecast_kwh": [round(x, 3) for x in kwh],
            "forecast_total_kwh": round(sum(kwh), 2)}


class TempSmoother:
    """15-minute mean of the heat pump's whole-degree pool readings, trusted after 5 min of pumping, kept up to 6 h."""

    TRUST_S, AVG_S, KEEP_S = 300, 900, 6 * 3600

    def __init__(self) -> None:
        self.samples: list[tuple[float, float]] = []
        self.temp: float | None = None
        self.temp_at = 0.0

    def update(self, now: float, pump_on_s: float, reading: float | None, hp_reporting: bool) -> float | None:
        if pump_on_s >= self.TRUST_S and hp_reporting:
            if reading is not None:
                self.samples = [x for x in self.samples if x[0] >= now - self.AVG_S] + [(now, reading)]
                self.temp = sum(x[1] for x in self.samples) / len(self.samples)
                self.temp_at = now
        else:
            self.samples = []
        return self.temp if now - self.temp_at <= self.KEEP_S else None
