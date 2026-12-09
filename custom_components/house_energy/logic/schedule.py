"""Scheduled loads.

A *timed* load must run a minimum number of hours per day (a pump). A *thermal* load heats to a target from a temperature
sensor (a heat pump) and may require other loads to be running first (the pump). The day starts at `day_start` local.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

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


def effective_changes(entity: Sequence[tuple[datetime, str]], power: Sequence[tuple[datetime, str]],
                      threshold: float) -> list[tuple[datetime, str]]:
    """[(time, "on" | "off")] from the entity's history and its power sensor's history. While the entity is unavailable
    or unknown the load counts as on when its power is above the threshold (its integration lost the link, not the load)."""
    events = sorted([(t, 0, s) for t, s in entity] + [(t, 1, s) for t, s in power], key=lambda e: (e[0], e[1]))
    state: str | None = None
    watts: float | None = None
    out: list[tuple[datetime, str]] = []
    for t, kind, s in events:
        if kind == 0:
            state = s
        else:
            try:
                watts = float(s)
            except ValueError:
                watts = None
        if state is None:
            continue
        on = state == "on" or (state in ("unavailable", "unknown") and watts is not None and watts > threshold)
        eff = "on" if on else "off"
        if not out or out[-1][1] != eff:
            out.append((t, eff))
    return out


def day_start_of(local: datetime, day_start_h: int) -> datetime:
    start = local.replace(hour=day_start_h, minute=0, second=0, microsecond=0)
    return start - timedelta(days=1) if local < start else start


@dataclass
class Circulation:
    need_h: float
    left_h: float
    must_run: bool


def circulation(local: datetime, run_h: float, min_h: float, day_start_h: int, margin_h: float) -> Circulation:
    """Hours still needed, hours left in the day, and must-run (needed >= left - margin)."""
    day_end = local.replace(hour=day_start_h, minute=0, second=0, microsecond=0)
    if local >= day_end:
        day_end = day_end + timedelta(days=1)
    left_h = (day_end - local).total_seconds() / 3600
    need_h = max(min_h - run_h, 0.0)
    return Circulation(need_h, left_h, need_h > 0 and need_h >= left_h - margin_h)


def heat_want(allowed: bool, target: float | None, temp: float | None, policy_now: str | None, banking_on: bool,
              banking_target: float | None, banking_min_soc: float | None, soc: float | None, hyst: float
              ) -> tuple[bool, str | None, float | None, str]:
    """Return (want, policy heating | banking | None, setpoint, reason). temp None = not measured: heat to measure.
    policy_now = the policy of the device's own running request (None if not ours)."""
    want, why, policy, sp = False, "heating is off", None, None
    if allowed and target is not None:
        if temp is None:
            want, why = True, f"temperature not measured yet (target {target})"
        elif temp < target - hyst or (policy_now == "heating" and temp < target + hyst):
            want, why = True, f"{temp:.1f} (mean), target {target} (on below {target - hyst}, off above {target + hyst})"
        else:
            why = f"{temp:.1f} (mean) at target {target}"
        if want:
            policy, sp = "heating", target
    banking_now = policy_now == "banking"
    if not want and banking_on and banking_target is not None and banking_min_soc is not None \
            and (soc is not None or banking_now):  # a battery reading that drops out keeps a running run
        soc_ok = True if soc is None else soc >= (banking_min_soc - 3 if banking_now else banking_min_soc)
        bt = banking_target
        if soc_ok and (temp is None or temp < bt - hyst or (banking_now and temp < bt + hyst)):
            want, policy, sp = True, "banking", bt
            batt = "battery unknown, keeping the run" if soc is None else f"battery {soc:.0f} % (min {banking_min_soc:.0f} %)"
            why = f"solar banking: {'not measured yet' if temp is None else f'{temp:.1f}'}, target {bt}, {batt}"
    return want, policy, sp, why


def timed_request(enabled: bool, circ: Circulation, min_h: float, run_h: float, dep_want: bool, dep_policy: str | None,
                  dep_ok: bool, ceiling: float | None, dep_ceiling: float | None, dep_sources: list[str],
                  sources: list[str], extra_on_solar: bool, manual: bool) -> dict:
    """A timed load's allocator request. It also runs FOR a dependent thermal load, but only while that load has a grant
    (or runs): otherwise the cheap, high-priority load would be granted and run without the dependent ever starting."""
    if not enabled:
        r = {"want": False, "policy": None, "reason": "control is off"}
    elif circ.must_run:
        r = {"want": True, "policy": "must-run", "ceiling": 1.0, "sources": list(ALL),
             "reason": f"minimum {min_h} h: {circ.need_h:.1f} h still needed, {circ.left_h:.1f} h left in the day"}
    elif dep_want and dep_ok:
        r = {"want": True, "policy": dep_policy, "ceiling": dep_ceiling, "sources": dep_sources,
             "reason": f"running for {dep_policy}"}
    elif circ.need_h > 0:
        r = {"want": True, "policy": "minimum", "ceiling": ceiling, "sources": sources,
             "reason": f"minimum {min_h} h: {circ.need_h:.1f} h still needed"}
    elif extra_on_solar:
        r = {"want": True, "policy": "solar", "ceiling": ceiling, "sources": ["pv"], "reason": "extra run on solar"}
    else:
        r = {"want": False, "policy": None, "reason": f"minimum {min_h} h met ({run_h:.1f} h today)"}
    if manual:
        r = {"want": False, "policy": None, "reason": "manual run: left alone"}
    return r


def timed_action(enabled: bool, on: bool, ours: bool, manual: bool, want: bool, granted: bool, grace_over: bool
                 ) -> str | None:
    """stop | start | None for a timed load."""
    if not enabled:
        return None
    if ours and (not want or (not granted and grace_over)):
        return "stop"
    if want and granted and not on and not manual:
        return "start"
    return None


def thermal_action(enabled: bool, on: bool, ours: bool, manual: bool, want: bool, granted: bool, grace_over: bool,
                   ready: bool, current_setpoint: float | None, setpoint: float | None) -> str | None:
    """stop | start | reset | None for a thermal load (`ready` = its required loads have run long enough)."""
    if not enabled:
        return None
    if ours and (not want or (not granted and grace_over)):
        return "stop"
    if want and granted and ready and not on and not manual:
        return "start"
    if ours and want and granted and current_setpoint != setpoint:
        return "reset"  # heating <-> banking hand-over
    return None


def announcement(local: datetime, day_start: int, enabled: bool, timed: Sequence[tuple[float, float, bool]],
                 thermal: Sequence[tuple[float, bool, float]], solar_hours: list[int]) -> dict:
    """Expected kWh per local hour of the next battery day for the solar controller.
    timed = [(minimum hours, typical kW, solar only)]; thermal = [(typical kW, solar only, required loads' typical kW)]
    for the thermal loads that are allowed to run."""
    day = local.date() if local.hour < day_start else (local + timedelta(days=1)).date()
    kwh = [0.0] * 24
    all_hours = list(range(day_start, 22))
    if enabled:
        for min_h, kw, pv_only in timed:
            left = min_h
            for h in (solar_hours if pv_only else all_hours):
                if left <= 0:
                    break
                kwh[h] += kw * min(1.0, left)
                left -= 1.0
        for kw, pv_only, req_kw in thermal:  # an upper estimate: heating needs many hours to gain a degree
            for h in (solar_hours if pv_only else all_hours):
                kwh[h] += kw + (0.0 if kwh[h] else req_kw)
    return {"forecast_day": day.isoformat(), "forecast_kwh": [round(x, 3) for x in kwh],
            "forecast_total_kwh": round(sum(kwh), 2)}


class TempSmoother:
    """Mean of a thermal load's temperature readings, trusted once its required loads ran for `trust_s`, kept `keep_s`."""

    def __init__(self, trust_s: float = 300, avg_s: float = 900, keep_s: float = 6 * 3600) -> None:
        self.trust_s, self.avg_s, self.keep_s = trust_s, avg_s, keep_s
        self.samples: list[tuple[float, float]] = []
        self.temp: float | None = None
        self.temp_at = 0.0

    def update(self, now: float, ready_s: float, reading: float | None, reporting: bool) -> float | None:
        if ready_s >= self.trust_s and reporting:
            if reading is not None:
                self.samples = [x for x in self.samples if x[0] >= now - self.avg_s] + [(now, reading)]
                self.temp = sum(x[1] for x in self.samples) / len(self.samples)
                self.temp_at = now
        else:
            self.samples = []
        return self.temp if now - self.temp_at <= self.keep_s else None
