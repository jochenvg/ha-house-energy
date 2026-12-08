"""Supply stack for the next quarter-hour (pyscript: modules/energystack.py; PLAN.md "PRICING = MARGINAL PRICE").

What energy is expected to be available for NEW grants in the next interval, per source and price, cheapest first:
  surplus = max(PV AC - consumption, 0)           -> tranche "pv" at the surplus price
  deficit = max(consumption - PV AC, 0)           -> covered by the battery first in a TOU discharge period, then grid
  battery = room left under max discharge power and the energy above (end-of-discharge + margin), at the battery price
  grid    = room under the level-1 overload threshold, at the grid price of the next interval
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from . import INTERVAL

INVERTER_EFF = 0.97  # DC -> AC (assumption; Huawei datasheet about 98 %)
PF_ASSUMED = 0.9  # conservative power factor to turn the level-1 threshold (A) into W
SOC_MARGIN = 5.0  # % above the end-of-discharge SOC kept in reserve
MIN_COVER_S = 300


def tou_sign(periods: Mapping[str, object], local_dt: datetime) -> str | None:
    """'+' (charge), '-' (discharge) or None for the Huawei TOU period that contains local_dt.

    `periods` are the attributes of sensor.batteries_tou_charging_and_discharging_periods: "Period N": "HH:MM-HH:MM/days/sign"
    with days as ISO weekday digits (1 = Monday).
    """
    minute = local_dt.hour * 60 + local_dt.minute
    day = str(local_dt.isoweekday())
    for k, v in periods.items():
        if not k.startswith("Period") or not isinstance(v, str) or v.count("/") != 2:
            continue
        span, days, sign = v.split("/")
        a_s, b_s = span.split("-")
        a_m = int(a_s[:2]) * 60 + int(a_s[3:])
        b_m = int(b_s[:2]) * 60 + int(b_s[3:])
        b_m = 1440 if b_m == 0 else b_m
        if day in days and a_m <= minute < b_m:
            return sign
    return None


def consumption_w(last: Mapping | None, cur: Mapping | None) -> float | None:
    """Persisted house consumption in W: the higher of the last finished interval and the current one once 5 min are
    covered; the instantaneous value when neither is usable. Arguments are the energy balance sensors' attributes."""
    cand = []
    if last and not last.get("partial") and last.get("consumption") is not None:
        cand.append(float(last["consumption"]) * 3600 / INTERVAL)
    if cur and (cur.get("covered_s") or 0) >= MIN_COVER_S:
        cand.append(float(cur["consumption"]) * 3600 / cur["covered_s"])
    if not cand and cur and cur.get("now_w"):
        cand.append(float(cur["now_w"]["consumption"]))
    return max(cand) if cand else None


@dataclass
class StackInputs:
    pv_dc_wh: float | None  # expected PV (DC) in the next interval
    consumption_w: float | None
    tou: str | None  # tou_sign() of the next interval's start
    soc: float | None  # %
    eod_soc: float = 5.0  # end-of-discharge SOC %
    capacity_wh: float = 0.0
    max_discharge_w: float = 0.0
    round_trip: float = 0.9
    grid_threshold_a: float = 0.0  # level-1 overload threshold
    voltage: float = 230.0
    price_surplus: float | None = None
    price_battery: float | None = None  # delivered battery price
    price_grid: float | None = None  # grid price of the next interval


def build(inp: StackInputs, exclude_wh: float = 0.0) -> tuple[float | None, dict]:
    """Return (price of the first available Wh or None, info). `exclude_wh` = committed energy of running allocated loads,
    taken out of the persisted consumption so the allocator can re-stack them by priority."""
    h = INTERVAL / 3600
    if inp.pv_dc_wh is None or inp.consumption_w is None:
        return None, {"error": "missing input", "pv_dc_wh": inp.pv_dc_wh, "consumption_w": inp.consumption_w}
    pv_ac = inp.pv_dc_wh * INVERTER_EFF
    cons = max(inp.consumption_w * h - exclude_wh, 0.0)
    surplus = max(pv_ac - cons, 0.0)
    deficit = max(cons - pv_ac, 0.0)

    eta = inp.round_trip ** 0.5
    soc = inp.soc
    bat_energy = 0.0 if soc is None else max(soc - (inp.eod_soc + SOC_MARGIN), 0.0) / 100 * inp.capacity_wh * eta
    bat_ok = inp.tou == "-" and soc is not None
    pmax_wh = inp.max_discharge_w * h
    bat_base = min(deficit, pmax_wh, bat_energy) if bat_ok else 0.0
    bat_room = max(min(pmax_wh, bat_energy) - bat_base, 0.0) if bat_ok else 0.0

    grid_base = deficit - bat_base
    grid_room = max(inp.grid_threshold_a * inp.voltage * PF_ASSUMED * h - grid_base, 0.0)

    tr = [
        {"source": "pv", "wh": round(surplus, 1), "price": inp.price_surplus},
        {"source": "battery", "wh": round(bat_room, 1), "price": inp.price_battery},
        {"source": "grid", "wh": round(grid_room, 1), "price": inp.price_grid},
    ]
    tr = [x for x in tr if x["wh"] > 0 and x["price"] is not None]
    tr.sort(key=lambda x: x["price"])
    cum = 0.0
    for x in tr:
        cum += x["wh"]
        x["cumulative_wh"] = round(cum, 1)
    info = {
        "tranches": tr,
        "pv_ac_wh": round(pv_ac, 1),
        "consumption_wh": round(cons, 1),
        "consumption_w": round(inp.consumption_w),
        "excluded_wh": round(exclude_wh, 1),
        "deficit_wh": round(deficit, 1),
        "battery_covers_base_wh": round(bat_base, 1),
        "grid_covers_base_wh": round(grid_base, 1),
        "tou_period": {"+": "charge", "-": "discharge"}.get(inp.tou or "", "unknown"),
        "battery_soc": soc,
        "battery_reserve_soc": inp.eod_soc + SOC_MARGIN,
        "grid_threshold_a": inp.grid_threshold_a,
    }
    return (tr[0]["price"] if tr else None), info
