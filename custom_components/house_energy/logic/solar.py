"""Solar controller: overnight grid-charge sizing.

The coming battery day (day_start to day_end local, after the next charge window) is simulated hour by hour for each candidate
08:00 SOC; the cheapest wins. Cost = grid charge at the off-peak price / eta + imports at the peak price - exports at
the surplus price - leftover at day end valued at its off-peak replacement cost.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo

from .pvmodel import Site, expected_wh

STEP = 5  # % between candidate SOCs


def local_at(day: date, hour: int, tz: tzinfo) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=tz)


def battery_day(local: datetime, day_start: int) -> date:
    """The next battery day: today before the day start hour, otherwise tomorrow."""
    return local.date() if local.hour < day_start else (local + timedelta(days=1)).date()


def clearsky_day_kwh(day: date, tz: tzinfo, site: Site) -> float:
    t0 = local_at(day, 0, tz).timestamp()
    return expected_wh(t0, t0 + 86400, 1.0, site) / 1000


def pv_hourly(day: date, day_total_dc_kwh: float, tz: tzinfo, site: Site, inv_eff: float) -> list[float]:
    """AC kWh per local hour 0-23 for `day`: the clear-sky shape scaled to day_total_dc_kwh."""
    t0 = local_at(day, 0, tz).timestamp()
    shape = [expected_wh(t0 + h * 3600, t0 + (h + 1) * 3600, 1.0, site) / 1000 for h in range(24)]
    total = sum(shape)
    if total <= 0:
        return [0.0] * 24
    return [x * day_total_dc_kwh / total * inv_eff for x in shape]


def simulate(e0: float, hours: Sequence[int], pv: Sequence[float], load: Sequence[float], cap: float, reserve: float,
             pmax: float, eta: float) -> tuple[float, float, float, list[tuple]]:
    """Hour by hour from stored energy e0 (kWh). Returns (e_end, imports, exports, rows (h, pv, load, e, import, export))."""
    e, imp, exp, rows = e0, 0.0, 0.0, []
    for h in hours:
        net = pv[h] - load[h]
        if net >= 0:
            charge = min(net, pmax, (cap - e) / eta)
            e += charge * eta
            x = net - charge
            exp += x
            rows.append((h, round(pv[h], 2), round(load[h], 2), round(e, 2), 0.0, round(x, 2)))
        else:
            dis = min(-net, pmax, max(e - reserve, 0.0) * eta)
            e -= dis / eta
            i = -net - dis
            imp += i
            rows.append((h, round(pv[h], 2), round(load[h], 2), round(e, 2), round(i, 2), 0.0))
    return e, imp, exp, rows


def candidate_socs(start: float, hi: float, step: int = STEP) -> list[float]:
    """start, then the next multiples of `step` up to hi."""
    out, s = [], start
    while s <= hi + 1e-6:
        out.append(s)
        s = (int(s) // step + 1) * step if s % step else s + step
    return out


@dataclass
class PlanInputs:
    now: float
    tz: tzinfo
    load: Sequence[float]  # kWh per local hour 0-23
    soc: float | None  # %
    site: Site
    capacity_kwh: float = 5.0
    eod_soc: float = 5.0
    max_power_kw: float = 3.0
    round_trip: float = 0.9
    price_offpeak: float = 0.1
    price_peak: float = 0.2
    price_surplus: float = 0.05
    pv_confidence: float = 0.8
    forecast_correction: float = 1.0
    forecast_today_kwh: float | None = None  # forecast integration's day totals (DC)
    forecast_tomorrow_kwh: float | None = None
    forecast_today_remaining_kwh: float | None = None
    min_target: float = 20
    max_target: float = 100
    day_start: int = 8  # the discharge window (local hours)
    day_end: int = 22
    inverter_eff: float = 0.97
    clear_max: float = 1.2  # the plant's best output as a multiple of the clear-sky model
    reserve_margin: float = 5.0  # % above end-of-discharge


def plan(p: PlanInputs) -> tuple[float | None, dict]:
    """Return (target SOC % or None, info)."""
    local = datetime.fromtimestamp(p.now, tz=p.tz)
    cap = p.capacity_kwh
    eta = p.round_trip ** 0.5
    if p.soc is None:
        return None, {"error": "battery SOC unavailable"}
    reserve = (p.eod_soc + p.reserve_margin) / 100 * cap
    day = battery_day(local, p.day_start)
    fs = p.forecast_today_kwh if day == local.date() else p.forecast_tomorrow_kwh
    pv_day_cs = clearsky_day_kwh(day, p.tz, p.site)
    pv_total = min(pv_day_cs * p.clear_max, (fs or 0) * p.forecast_correction) * p.pv_confidence
    pv = pv_hourly(day, pv_total, p.tz, p.site, p.inverter_eff)
    # SOC expected at the start of the charge window tonight (simulate the rest of today's discharge window)
    e_now = p.soc / 100 * cap
    if p.day_start <= local.hour < p.day_end:
        pv_today = pv_hourly(local.date(), pv_day_cs * p.clear_max * p.pv_confidence, p.tz, p.site, p.inverter_eff)
        rest = list(range(local.hour + 1, p.day_end))
        if p.forecast_today_remaining_kwh is not None:
            tot = sum(pv_today[h] for h in rest)
            scale = min(1.0, (p.forecast_today_remaining_kwh * p.forecast_correction * p.pv_confidence * p.inverter_eff) / tot) \
                if tot > 0 else 0
            pv_today = [x * scale for x in pv_today]
        e22, _, _, _ = simulate(e_now, rest, pv_today, p.load, cap, reserve, p.max_power_kw, eta)
    else:
        e22 = e_now  # the battery does not discharge in the charge window
    soc22 = e22 / cap * 100
    hours = list(range(p.day_start, p.day_end))
    cands = []
    for s in candidate_socs(max(p.min_target, soc22), p.max_target):
        e0 = s / 100 * cap
        charge_cost = max(e0 - e22, 0.0) / eta * p.price_offpeak
        e_end, imp, exp, rows = simulate(e0, hours, pv, p.load, cap, reserve, p.max_power_kw, eta)
        leftover_value = max(e_end - reserve, 0.0) / eta * p.price_offpeak
        cost = charge_cost + imp * p.price_peak - exp * p.price_surplus - leftover_value
        cands.append({"soc": round(s, 1), "cost": round(cost, 3), "grid_charge_kwh": round(max(e0 - e22, 0.0) / eta, 2),
                      "imports_kwh": round(imp, 2), "exports_kwh": round(exp, 2), "rows": rows})
    if not cands:  # soc22 already above the maximum target
        return None, {"error": "expected SOC above the maximum target", "soc_expected_22h": round(soc22, 1)}
    best = min(cands, key=lambda c: (c["cost"], c["soc"]))
    target = max(p.min_target, min(p.max_target, best["soc"]))
    info = {
        "battery_day": day.isoformat(), "soc_now": p.soc, "soc_expected_22h": round(soc22, 1),
        "target_soc": round(target, 1), "pv_forecast_solar_kwh": fs, "pv_correction": p.forecast_correction,
        "pv_confidence": p.pv_confidence, "pv_clear_sky_kwh": round(pv_day_cs, 1), "pv_planned_dc_kwh": round(pv_total, 1),
        "load_day_kwh": round(sum(p.load[h] for h in hours), 1), "grid_charge_kwh": best["grid_charge_kwh"],
        "expected_imports_kwh": best["imports_kwh"], "expected_exports_kwh": best["exports_kwh"],
        "expected_cost_eur": best["cost"],
        "plan": [{"hour": r[0], "pv": r[1], "load": r[2], "battery_kwh": r[3], "import": r[4], "export": r[5]}
                 for r in best["rows"]],
        "candidates": [{k: c[k] for k in ("soc", "cost", "grid_charge_kwh", "imports_kwh", "exports_kwh")} for c in cands],
    }
    return target, info


def charge_power_w(local: datetime, target: float, soc_now: float, soc22: float, cap_kwh: float, eta: float,
                   max_w: float, day_start: int, day_end: int, min_w: float = 200) -> int | None:
    """Grid-charge power to finish by the day start with a 20 % margin, rounded up to 100 W, between min_w and max_w;
    None when nothing is to be charged."""
    in_window = local.hour >= day_end or local.hour < day_start
    if in_window:
        end = local.replace(hour=day_start, minute=0, second=0, microsecond=0)
        if local.hour >= day_end:
            end = end + timedelta(days=1)
        hours = max((end - local).total_seconds() / 3600, 0.25)
        start_soc = soc_now
    else:
        hours = 24 - day_end + day_start
        start_soc = soc22
    need_kwh = max(target - start_soc, 0.0) / 100 * cap_kwh / eta
    if need_kwh <= 0:
        return None
    w = need_kwh * 1.2 / hours * 1000
    w = int(-(-w // 100) * 100)
    return int(max(min_w, min(max_w, w)))


def updated_correction(old: float, actual_kwh: float, forecast_kwh: float | None) -> float | None:
    """Daily forecast correction: 0.7 old + 0.3 actual/forecast, clamped 0.5-3; None when the day is not usable."""
    if not forecast_kwh or forecast_kwh < 1 or actual_kwh < 1:
        return None
    return min(3.0, max(0.5, 0.7 * old + 0.3 * (actual_kwh / forecast_kwh)))


def median(xs: Sequence[float]) -> float | None:
    xs = sorted(xs)
    n = len(xs)
    return None if n == 0 else (xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2)


def _ts(row: Mapping) -> float:
    st = row.get("start")
    return st if isinstance(st, (int, float)) else st.timestamp()


def mean_profile(rows: Sequence[Mapping], tz: tzinfo, fill_default: float = 1.5) -> list[float]:
    """kWh per local hour: mean of hourly statistics rows (W means), gaps filled with the mean of the known hours."""
    sums, counts = [0.0] * 24, [0] * 24
    for r in rows:
        if r.get("mean") is not None:
            h = datetime.fromtimestamp(_ts(r), tz=tz).hour
            sums[h] += float(r["mean"]) / 1000
            counts[h] += 1
    prof = [sums[h] / counts[h] if counts[h] else None for h in range(24)]
    known = [x for x in prof if x is not None]
    fill = sum(known) / len(known) if known else fill_default
    return [x if x is not None else fill for x in prof]


def baseline_profile(stats: Mapping[str, Sequence[Mapping]], total_id: str, managed_ids: Sequence[str], tz: tzinfo,
                     fill_default: float = 0.9) -> list[float]:
    """kWh per local hour: total minus every managed load, median per hour (hours below zero are skipped: tests or
    meter gaps)."""
    rows: dict[float, dict[str, float]] = {}
    for sid in [total_id, *managed_ids]:
        for r in stats.get(sid, []):
            if r.get("mean") is not None:
                rows.setdefault(_ts(r), {})[sid] = float(r["mean"])
    per_hour: list[list[float]] = [[] for _ in range(24)]
    for ts, v in rows.items():
        if total_id not in v:
            continue
        base = v[total_id] - sum(v.get(x, 0.0) for x in managed_ids)
        if base < 0:
            continue
        per_hour[datetime.fromtimestamp(ts, tz=tz).hour].append(base / 1000)
    prof = [median(x) for x in per_hour]
    known = [x for x in prof if x is not None]
    fill = sum(known) / len(known) if known else fill_default
    return [x if x is not None else fill for x in prof]


def sum_announcements(day_iso: str, announcements: Mapping[str, Mapping]) -> tuple[list[float], list[str]]:
    """Sum of the controllers' announced kWh per hour for day_iso (announcements: name -> attributes with forecast_day
    and forecast_kwh), and which controllers announced."""
    kwh, who = [0.0] * 24, []
    for name, a in announcements.items():
        if a.get("forecast_day") != day_iso or not a.get("forecast_kwh"):
            continue
        for h, x in enumerate(a["forecast_kwh"][:24]):
            kwh[h] += float(x)
        who.append(f"{name} {round(sum(float(x) for x in a['forecast_kwh']), 1)} kWh")
    return kwh, who
