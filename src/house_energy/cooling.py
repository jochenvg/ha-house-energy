"""Overnight room cooling model (pyscript: apps/comfort.py; PLAN.md "COMFORT", cooling model).

Per room: dT/dt = -k x (T_room - T_out). k is learned from the last nights' hourly means (20:00-07:00 local start hours,
the room's AC(s) idle, room more than 1 C above outside); the median of the hourly estimates, at least 4, else the default.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, tzinfo

K_DEFAULT = 0.009  # per hour, from the night of 2026-12-07/08
AC_IDLE_W = 60


def series(rows: Sequence[Mapping]) -> dict[int, float]:
    """Hourly statistics rows -> {start epoch: mean}."""
    out = {}
    for r in rows:
        st = r.get("start")
        ts = st if isinstance(st, (int, float)) else st.timestamp()
        if r.get("mean") is not None:
            out[int(ts)] = float(r["mean"])
    return out


def learn_k(stats: Mapping[str, Sequence[Mapping]], outdoor: str, rooms: Mapping[str, Sequence[str]],
            ac_power: Mapping[str, Sequence[str]], tz: tzinfo) -> dict[str, dict]:
    """k per room: {key: {"k": k, "samples": n}}. rooms: key -> temperature sensors (averaged); ac_power: key -> the
    power sensors that must show the room's AC idle."""
    tout = series(stats.get(outdoor, []))
    ks = {}
    for key, sensors in rooms.items():
        temps = [series(stats.get(e, [])) for e in sensors]
        powers = [series(stats.get(e, [])) for e in ac_power.get(key, [])]
        est = []
        for ts in sorted(tout):
            nxt = ts + 3600
            hour = datetime.fromtimestamp(ts, tz=tz).hour
            if not (hour >= 20 or hour < 7):
                continue
            if not all(ts in t and nxt in t for t in temps) or nxt not in tout:
                continue
            if not all(p.get(ts, 999) < AC_IDLE_W and p.get(nxt, 999) < AC_IDLE_W for p in powers):
                continue
            t0 = sum(t[ts] for t in temps) / len(temps)
            t1 = sum(t[nxt] for t in temps) / len(temps)
            d = (t0 + t1) / 2 - (tout[ts] + tout[nxt]) / 2
            if d > 1:
                est.append((t0 - t1) / d)
        est = sorted(x for x in est if -0.05 < x < 0.1)
        ks[key] = {"k": est[len(est) // 2] if len(est) >= 4 else K_DEFAULT, "samples": len(est)}
    return ks


def outdoor_at(forecast: Sequence[tuple[float, float]], ts: float, fallback: float = 12.0) -> float:
    """Outdoor temperature at ts from an hourly forecast [(epoch, temp)]: the last entry at or before ts, else the first,
    else the fallback (measured outdoor temperature)."""
    best = None
    for t, v in forecast:
        if t <= ts:
            best = v
    if best is None and forecast:
        best = forecast[0][1]
    return best if best is not None else fallback


def project(k: float, t_now: float, now: float, until_ts: float, forecast: Sequence[tuple[float, float]],
            fallback: float = 12.0) -> float:
    """Room temperature projected to until_ts with the AC off, in steps of at most an hour."""
    t, ts = t_now, now
    while ts < until_ts:
        step = min(3600.0, until_ts - ts)
        t -= k * (t - outdoor_at(forecast, ts + step / 2, fallback)) * step / 3600
        ts += step
    return t
