"""Grid overload protection, the pure parts (formerly the templates of packages/overload.yaml and the owner automations).

Level 1 (graceful): grid import current > T for 15 s. T (A) = min(T_W / (V x PF), cap), T_W = base + min(spare battery W,
reserve R), R = 1900 W occupied / 900 W vacant, base = 6900 W - R. Spare battery W only while the battery may discharge:
a TOU discharge period, SOC ok (floor + 6 % on, below floor + 5 % off), not grid charging.
Level 2 (emergency): import current > level 2 threshold for 5 s.
Blind: grid current or power not a number.
Shed order (one step at a time; automation-started loads first, then manual loads): pool heat pump, Bedroom 1+2 pair,
Bedroom 3, Bedroom 4, lounge, battery grid charging, pool pump.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

STEPS: tuple[tuple[str, ...], ...] = (("pool_heat_pump",), ("bedroom_1_ac", "bedroom_2_ac"), ("bedroom_3_ac",),
                                      ("bedroom_4_ac",), ("lounge_1_ac",), ("battery_grid_charge",), ("pool_pump",))
GRID_CHARGE = "battery_grid_charge"
OFF = ("off", "unavailable", "unknown")
LEVEL1_DELAY_S = 15
LEVEL2_DELAY_S = 5
BLIND_SHED_S = 300  # blind this long: shed automation-started loads
BLIND_CLEAR_S = 300  # readings back this long: clear the blind bar
BAR_S = 3600


def num(v: Any, default: float | None = None) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def import_current(current: Any, power: Any) -> float | None:
    """Grid import current in A (0 while exporting); None when the meter gives no number (blind)."""
    i, p = num(current), num(power)
    if i is None or p is None:
        return None
    return round(i if p > 0 else 0.0, 2)


def tou_period(periods: Mapping[str, Any], local: datetime) -> dict:
    """The Huawei TOU period containing `local`: {sign, into, left} in minutes; sign '' when none.
    Same parser as the YAML (packages/overload.yaml, battery_grid_charge_owner.yaml)."""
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


def soc_ok(soc: Any, floor: Any, prev: bool) -> bool:
    """On at floor + 6 %, off below floor + 5 % (hysteresis); off when SOC or floor is not a number."""
    s, f = num(soc), num(floor)
    if s is None or f is None:
        return False
    if s >= f + 6:
        return True
    if s < f + 5:
        return False
    return prev


def threshold(*, voltage: Any, current: Any, apparent: Any, power_factor: Any, grid_power: Any, occupied: bool,
              batt_power: Any, max_discharge: Any, soc_is_ok: bool, tou_discharge: bool, cap_a: float) -> dict:
    """The level 1 threshold (A) and how it was built (the attributes of sensor.overload_level1_threshold)."""
    v_raw, i_raw, va_raw = num(voltage, 0.0) or 0.0, num(current, 0.0) or 0.0, num(apparent, 0.0) or 0.0
    volts = v_raw if v_raw > 150 else ((va_raw / i_raw) if (i_raw > 0.5 and va_raw > 0) else 230.0)
    pf_raw = num(power_factor, -1.0)
    pf = min(max(pf_raw, 0.90), 1.0) if pf_raw is not None and pf_raw >= 0 else 0.95
    r_w = 1900 if occupied else 900
    base_w = 6900 - r_w
    p_batt = num(batt_power)
    grid_p = num(grid_power, 0.0) or 0.0
    maxd = num(max_discharge)
    grid_charging = p_batt is not None and p_batt > 0 and grid_p > 100
    may_discharge = tou_discharge and soc_is_ok and not grid_charging and p_batt is not None and maxd is not None
    spare_w = max(maxd + p_batt, 0.0) if may_discharge else 0.0  # type: ignore[operator]
    t_w = base_w + min(spare_w, r_w)
    t_a = min(t_w / (volts * pf), cap_a)
    return {"state": round(t_a, 2), "threshold_w": round(t_w), "base_w": base_w, "reserve_w": r_w,
            "spare_battery_w": round(spare_w), "volts": round(volts, 1), "power_factor": round(pf, 3),
            "occupied": occupied, "tou_discharge_period": tou_discharge, "grid_charging": grid_charging,
            "battery_may_discharge": may_discharge, "cap_a": cap_a}


def _st(state: Callable[[str], str | None], eid: str) -> str:
    """states(): "unknown" for an entity that does not exist."""
    return state(eid) or "unknown"


def shed_plan(records: Mapping[str, dict], state: Callable[[str], str | None], grid_charging: bool) -> dict:
    """The next step per class: {'auto': {step, keys, power}, 'manual': {...}} ({} when nothing runs).
    'auto' = the first step whose running loads were all started by an automation; 'manual' = the first running step."""
    auto: dict = {}
    manual: dict = {}
    for i, step in enumerate(STEPS, start=1):
        run, allauto, pw = [], True, []
        for k in step:
            d = records.get(k) or {}
            ln = d.get("links") or {}
            ctrl = ln.get("control")
            if k == GRID_CHARGE:
                on = grid_charging and ctrl is not None and _st(state, ctrl) == "on"
                is_auto = True
            else:
                on = ctrl is not None and _st(state, ctrl) not in OFF
                is_auto = (d.get("start") or {}).get("by") not in (None, "", "manual")
            if on:
                run.append(k)
                if not is_auto:
                    allauto = False
                if ln.get("power"):
                    pw.append(ln["power"])
        if run:
            pick = {"step": i, "keys": run, "power": pw}
            if allauto and not auto:
                auto = pick
            if not manual:
                manual = pick
    return {"auto": auto, "manual": manual}


def running_count(records: Mapping[str, dict], state: Callable[[str], str | None]) -> int:
    """Managed loads running (the state of sensor.overload_shed_plan), battery grid charging not counted."""
    n = 0
    for k, d in records.items():
        c = (d.get("links") or {}).get("control")
        if c and _st(state, c) not in OFF and k != GRID_CHARGE:
            n += 1
    return n
