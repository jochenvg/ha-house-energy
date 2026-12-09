"""Grid overload protection, the pure parts.

Level 1 (graceful): grid import current > T for `level1_delay` s. T (A) = min(T_W / (V x PF), cap), T_W = base +
min(spare battery W, reserve R), R = reserve_occupied_w when the house is occupied else reserve_vacant_w,
base = contracted_power_w - R. Spare battery W only while the battery may discharge: a discharge period, SOC ok
(floor + soc_on on, below floor + soc_off off), not grid charging.
Level 2 (emergency): import current > the level 2 threshold for `level2_delay` s.
Blind: grid current or power not a number.
Shed order: by `step` (ascending, loads sharing a step are shed together); automation-started loads first, then manual.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

OFF = ("off", "unavailable", "unknown")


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


def soc_ok(soc: Any, floor: Any, prev: bool, on_margin: float, off_margin: float) -> bool:
    """On at floor + on_margin, off below floor + off_margin (hysteresis); off when SOC or floor is not a number."""
    s, f = num(soc), num(floor)
    if s is None or f is None:
        return False
    if s >= f + on_margin:
        return True
    if s < f + off_margin:
        return False
    return prev


@dataclass(frozen=True)
class Limits:
    contracted_w: float
    reserve_occupied_w: float
    reserve_vacant_w: float
    nominal_v: float
    default_pf: float
    min_pf: float
    cap_a: float


def threshold(*, limits: Limits, voltage: Any, current: Any, apparent: Any, power_factor: Any, grid_power: Any,
              occupied: bool, batt_power: Any, max_discharge: Any, soc_is_ok: bool, discharge_period: bool) -> dict:
    """The level 1 threshold (A) and how it was built."""
    v_raw, i_raw, va_raw = num(voltage, 0.0) or 0.0, num(current, 0.0) or 0.0, num(apparent, 0.0) or 0.0
    volts = v_raw if v_raw > 150 else ((va_raw / i_raw) if (i_raw > 0.5 and va_raw > 0) else limits.nominal_v)
    pf_raw = num(power_factor, -1.0)
    pf = min(max(pf_raw, limits.min_pf), 1.0) if pf_raw is not None and pf_raw >= 0 else limits.default_pf
    r_w = limits.reserve_occupied_w if occupied else limits.reserve_vacant_w
    base_w = limits.contracted_w - r_w
    p_batt = num(batt_power)
    grid_p = num(grid_power, 0.0) or 0.0
    maxd = num(max_discharge)
    grid_charging = p_batt is not None and p_batt > 0 and grid_p > 100
    may_discharge = discharge_period and soc_is_ok and not grid_charging and p_batt is not None and maxd is not None
    spare_w = max(maxd + p_batt, 0.0) if may_discharge else 0.0  # type: ignore[operator]
    t_w = base_w + min(spare_w, r_w)
    t_a = min(t_w / (volts * pf), limits.cap_a)
    return {"state": round(t_a, 2), "threshold_w": round(t_w), "base_w": base_w, "reserve_w": r_w,
            "spare_battery_w": round(spare_w), "volts": round(volts, 1), "power_factor": round(pf, 3),
            "occupied": occupied, "discharge_period": discharge_period, "grid_charging": grid_charging,
            "battery_may_discharge": may_discharge, "cap_a": limits.cap_a}


@dataclass
class ShedItem:
    key: str
    step: int
    control: str | None
    power: str | None
    auto: bool  # started by an automation (shed before manual runs)
    grid_charge: bool = False  # on only while the battery really charges from the grid


def _st(state: Callable[[str], str | None], eid: str) -> str:
    return state(eid) or "unknown"


def shed_plan(items: list[ShedItem], state: Callable[[str], str | None], grid_charging: bool) -> dict:
    """The next step per class: {'auto': {step, keys, power}, 'manual': {...}} ({} when nothing runs).
    'auto' = the first step whose running loads were all started by an automation; 'manual' = the first running step."""
    auto: dict = {}
    manual: dict = {}
    steps = sorted({i.step for i in items})
    for n, step in enumerate(steps, start=1):
        run, allauto, pw = [], True, []
        for it in (i for i in items if i.step == step):
            if it.grid_charge:
                on = grid_charging and it.control is not None and _st(state, it.control) == "on"
                is_auto = True
            else:
                on = it.control is not None and _st(state, it.control) not in OFF
                is_auto = it.auto
            if on:
                run.append(it.key)
                allauto = allauto and is_auto
                if it.power:
                    pw.append(it.power)
        if run:
            pick = {"step": n, "keys": run, "power": pw}
            if allauto and not auto:
                auto = pick
            if not manual:
                manual = pick
    return {"auto": auto, "manual": manual}


def running_count(items: list[ShedItem], state: Callable[[str], str | None]) -> int:
    """Managed loads running, battery grid charging not counted."""
    return sum(1 for i in items if not i.grid_charge and i.control and _st(state, i.control) not in OFF)
