# %% Solar controller: overnight grid-charge sizing (PLAN.md, "SOLAR CONTROLLER"). Settings: packages/solar.yaml.
#
# Lever (owner 2026-12-08: the automation may change the battery charge settings): number.batteries_grid_charge_cutoff_soc,
# the SOC at which TOU grid charging stops (Huawei TOU: 22-08 charge from grid at <= 1 kW, 08-22 discharge). The TOU mode
# itself is not changed.
#
# Every 15 min the controller plans the coming "battery day" (08:00-22:00 local after the next charge window):
#   PV       = clear-sky shape (module pvmodel) scaled to the day total = min(clear-sky total x 1.2,
#              Forecast.Solar day total x learned correction) x confidence (input_number.solar_pv_confidence), DC x 0.97
#   load     = BASELINE (house_load - AC total - pool pump - heat pump mains, hourly median over the last 7 days, i.e.
#              everything nobody controls) + the controllers' ANNOUNCED use for that day (forecast_kwh attribute of
#              sensor.comfort_controller and sensor.pool_controller); without announcements the 7-day mean house load
#   battery  = 6.9 kWh, reserve at end-of-discharge + 5 %, max 3.5 kW, eta = sqrt(round trip) per direction
#   SOC at 22:00 tonight is simulated the same way from now (when planning during the day).
#   For each candidate 08:00 SOC (from the SOC already expected, in 5 % steps up to the maximum) the hour-by-hour day is
#   simulated: solar surplus charges the battery (export when full), deficits come from the battery (import when it is at
#   reserve). Cost = grid charge at the vazio price / eta + imports at the fora vazio price - exports at the surplus price
#   - leftover at 22:00 valued at its vazio replacement cost. The cheapest candidate wins (lowest SOC on a tie) and is
#   clamped to [solar_min_target_soc, solar_max_target_soc]; the cutoff is set to it (only when the main switch
#   input_boolean.solar_controller_enabled and input_boolean.solar_controller_act are on; changes at most every 15 min).
# Forecast correction: at 23:50 the day's actual PV (DC) / Forecast.Solar's day total updates
#   input_number.solar_forecast_correction (moving average 0.7 old + 0.3 new, clamped 0.5-3).
# Charge rate: number.batteries_grid_charge_maximum_power is set to the energy still to charge / the hours left until 08:00
#   x 1.2 (margin), rounded up to 100 W, between 200 W and input_number.solar_max_charge_power (owner 2026-12-08: spread
#   the charge over the night so manual loads have more room before the overload protection).
# Published: sensor.solar_controller (state = planned cutoff %, attributes: inputs, the hourly plan, candidate costs).

# %% Imports
import time
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

from pvmodel import expected_wh

from logger import getLogger

# %% Constants
LOGGER = getLogger(pyscript.get_global_ctx())
TZ = ZoneInfo(hass.config.time_zone)
DAY_START_H, DAY_END_H = 8, 22  # TOU discharge window (local)
INV_EFF = 0.97
CLEAR_MAX = 1.2  # the plant has reached 1.2 x the clear-sky model on clear December days
STEP = 5
CUTOFF = "number.batteries_grid_charge_cutoff_soc"
CHARGE_POWER = "number.batteries_grid_charge_maximum_power"
BASE_SENSORS = ["sensor.house_load", "sensor.ac_total_power", "sensor.pool_pump_power", "sensor.pool_heat_pump_mains_power"]
STATE = {"load": None, "load_at": 0, "base": None, "last_set": 0, "last_power_set": 0, "corrected_on": None}


# %% Helpers
@pyscript_compile
def num(entity, default=None):
    s = hass.states.get(entity)
    try:
        return float(s.state)
    except (AttributeError, TypeError, ValueError):
        return default


@pyscript_compile
def on(entity):
    s = hass.states.get(entity)
    return s is not None and s.state == "on"


@pyscript_compile
def local_at(day, hour):
    return datetime(day.year, day.month, day.day, hour, tzinfo=TZ)


@pyscript_compile
def pv_hourly(day, day_total_dc_kwh):
    """AC kWh per local hour 0-23 for `day`, clear-sky shape scaled to day_total_dc_kwh."""
    t0 = local_at(day, 0).timestamp()
    shape = [expected_wh(t0 + h * 3600, t0 + (h + 1) * 3600, 1.0) / 1000 for h in range(24)]
    total = sum(shape)
    if total <= 0:
        return [0.0] * 24, 0.0
    return [x * day_total_dc_kwh / total * INV_EFF for x in shape], total


@pyscript_compile
def simulate(e0, hours, pv, load, cap, reserve, pmax, eta, prices):
    """Hour by hour from stored energy e0 (kWh). Returns (e_end, imports, exports, rows)."""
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


# %% Statistics (house load profile), refreshed hourly
@pyscript_compile
def fetch_stats(start, end, ids):
    """Recorder hourly means (runs in the recorder executor; must be a plain Python function, not a pyscript one)."""
    from homeassistant.components.recorder.statistics import statistics_during_period
    return statistics_during_period(hass, start, end, set(ids), "hour", None, {"mean"})


async def load_profile(now):
    if STATE["load"] is not None and now - STATE["load_at"] < 3600:
        return STATE["load"]
    from homeassistant.components.recorder import get_instance
    end = datetime.fromtimestamp(now, tz=timezone.utc)
    start = end - timedelta(days=7)
    res = await get_instance(hass).async_add_executor_job(fetch_stats, start, end, ["sensor.house_load"])
    sums, counts = [0.0] * 24, [0] * 24
    for row in res.get("sensor.house_load", []):
        st = row.get("start")
        ts = st if isinstance(st, (int, float)) else st.timestamp()
        h = datetime.fromtimestamp(ts, tz=TZ).hour
        if row.get("mean") is not None:
            sums[h] += float(row["mean"]) / 1000
            counts[h] += 1
    prof = [sums[h] / counts[h] if counts[h] else None for h in range(24)]
    known = [x for x in prof if x is not None]
    fill = sum(known) / len(known) if known else 1.5
    prof = [x if x is not None else fill for x in prof]
    STATE["load"], STATE["load_at"] = prof, now
    return prof


@pyscript_compile
def median(xs):
    xs = sorted(xs)
    n = len(xs)
    return None if n == 0 else (xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2)


async def baseline_profile(now):
    """kWh per local hour: house load minus every managed load, median over the last 7 days (refreshed hourly)."""
    if STATE["base"] is not None and now - STATE.get("base_at", 0) < 3600:
        return STATE["base"]
    from homeassistant.components.recorder import get_instance
    end = datetime.fromtimestamp(now, tz=timezone.utc)
    start = end - timedelta(days=7)
    res = await get_instance(hass).async_add_executor_job(fetch_stats, start, end, BASE_SENSORS)
    rows = {}
    for sid in BASE_SENSORS:
        for r in res.get(sid, []):
            st = r.get("start")
            ts = st if isinstance(st, (int, float)) else st.timestamp()
            if r.get("mean") is not None:
                rows.setdefault(ts, {})[sid] = float(r["mean"])
    per_hour = [[] for _ in range(24)]
    for ts, v in rows.items():
        if "sensor.house_load" not in v:
            continue
        base = v["sensor.house_load"] - sum(v.get(x, 0.0) for x in BASE_SENSORS[1:])
        if base < 0:  # hours disturbed by tests or meter gaps
            continue
        per_hour[datetime.fromtimestamp(ts, tz=TZ).hour].append(base / 1000)
    prof = [median(x) for x in per_hour]
    known = [x for x in prof if x is not None]
    fill = sum(known) / len(known) if known else 0.9
    STATE["base"] = [x if x is not None else fill for x in prof]
    STATE["base_at"] = now
    return STATE["base"]


@pyscript_compile
def announced(day_iso):
    """Sum of the controllers' announced kWh per hour for day_iso, and which controllers announced."""
    kwh, who = [0.0] * 24, []
    for ent in ("sensor.comfort_controller", "sensor.pool_controller"):
        s = hass.states.get(ent)
        if s is None or s.attributes.get("forecast_day") != day_iso or not s.attributes.get("forecast_kwh"):
            continue
        for h, x in enumerate(s.attributes["forecast_kwh"][:24]):
            kwh[h] += float(x)
        who.append(f"{ent.split('.')[1]} {round(sum(float(x) for x in s.attributes['forecast_kwh']), 1)} kWh")
    return kwh, who


@pyscript_compile
def charge_power_w(now, target, soc_now, soc22, cap, eta):
    """Grid charge power to finish by 08:00 with a 20 % margin; None when nothing is to be charged."""
    local = datetime.fromtimestamp(now, tz=TZ)
    in_window = local.hour >= DAY_END_H or local.hour < DAY_START_H
    if in_window:
        end = local.replace(hour=DAY_START_H, minute=0, second=0, microsecond=0)
        if local.hour >= DAY_END_H:
            end = end + timedelta(days=1)
        hours = max((end - local).total_seconds() / 3600, 0.25)
        start_soc = soc_now
    else:
        hours = 24 - DAY_END_H + DAY_START_H
        start_soc = soc22
    need_kwh = max(target - start_soc, 0.0) / 100 * cap / eta
    if need_kwh <= 0:
        return None
    w = need_kwh * 1.2 / hours * 1000
    w = int(-(-w // 100) * 100)  # round up to 100 W
    hi = num("input_number.solar_max_charge_power", 1000)
    return max(200, min(int(hi), w))


@pyscript_compile
def set_number(entity, value):
    """Fire-and-forget number.set_value (compiled: inside pyscript code a coroutine would be awaited automatically)."""
    hass.async_create_task(hass.services.async_call("number", "set_value", {"entity_id": entity, "value": value}))


@pyscript_compile
def set_input_number(entity, value):
    hass.async_create_task(hass.services.async_call("input_number", "set_value", {"entity_id": entity, "value": value}))


# %% Plan
@pyscript_compile
def plan(now, load):
    local = datetime.fromtimestamp(now, tz=TZ)
    cap = num("sensor.batteries_rated_capacity", 6900) / 1000
    soc = num("sensor.batteries_state_of_capacity")
    eod = num("number.batteries_end_of_discharge_soc", 5.0)
    pmax = num("number.batteries_maximum_discharging_power", 3500) / 1000
    eta = num("input_number.battery_round_trip_efficiency", 0.95) ** 0.5
    p_vazio = num("input_number.price_vazio_eur_kwh", 0.1099)
    p_fora = num("input_number.price_fora_vazio_eur_kwh", 0.1899)
    p_surplus = num("input_number.price_surplus_eur_kwh", 0.06)
    conf = num("input_number.solar_pv_confidence", 0.8)
    corr = num("input_number.solar_forecast_correction", 1.0)
    lo = num("input_number.solar_min_target_soc", 20)
    hi = num("input_number.solar_max_target_soc", 100)
    if soc is None:
        return None, {"error": "battery SOC unavailable"}
    reserve = (eod + 5) / 100 * cap
    # which battery day is next: before 08:00 -> today, otherwise tomorrow
    day = local.date() if local.hour < DAY_START_H else (local + timedelta(days=1)).date()
    fs_key = "sensor.energy_production_today" if day == local.date() else "sensor.energy_production_tomorrow"
    fs = num(fs_key)
    pv_day_cs = expected_wh(local_at(day, 0).timestamp(), local_at(day, 0).timestamp() + 86400, 1.0) / 1000
    pv_total = min(pv_day_cs * CLEAR_MAX, (fs or 0) * corr) * conf
    pv, _ = pv_hourly(day, pv_total)
    # SOC expected at the start of the charge window tonight (simulate the rest of today's discharge window)
    e_now = soc / 100 * cap
    if DAY_START_H <= local.hour < DAY_END_H:
        today = local.date()
        fs_today = num("sensor.energy_production_today_remaining")
        pv_today, _ = pv_hourly(today, (pv_day_cs * CLEAR_MAX) * conf)  # rest of today: clear-sky shape, capped below
        rest = list(range(local.hour + 1, DAY_END_H))
        if fs_today is not None:
            tot = sum(pv_today[h] for h in rest)
            scale = min(1.0, (fs_today * corr * conf * INV_EFF) / tot) if tot > 0 else 0
            pv_today = [x * scale for x in pv_today]
        e22, _, _, _ = simulate(e_now, rest, pv_today, load, cap, reserve, pmax, eta, None)
    else:
        e22 = e_now  # the battery does not discharge in the charge window
    soc22 = e22 / cap * 100
    hours = list(range(DAY_START_H, DAY_END_H))
    cands = []
    start = max(lo, soc22)
    s = start
    while s <= hi + 1e-6:
        e0 = s / 100 * cap
        charge_cost = max(e0 - e22, 0.0) / eta * p_vazio
        e_end, imp, exp, rows = simulate(e0, hours, pv, load, cap, reserve, pmax, eta, None)
        leftover_value = max(e_end - reserve, 0.0) / eta * p_vazio
        cost = charge_cost + imp * p_fora - exp * p_surplus - leftover_value
        cands.append({"soc": round(s, 1), "cost": round(cost, 3), "grid_charge_kwh": round(max(e0 - e22, 0.0) / eta, 2),
                      "imports_kwh": round(imp, 2), "exports_kwh": round(exp, 2), "rows": rows})
        s = (int(s) // STEP + 1) * STEP if s % STEP else s + STEP
    best = min(cands, key=lambda c: (c["cost"], c["soc"]))
    target = max(lo, min(hi, best["soc"]))
    info = {
        "battery_day": day.isoformat(), "soc_now": soc, "soc_expected_22h": round(soc22, 1), "target_soc": round(target, 1),
        "pv_forecast_solar_kwh": fs, "pv_correction": corr, "pv_confidence": conf, "pv_clear_sky_kwh": round(pv_day_cs, 1),
        "pv_planned_dc_kwh": round(pv_total, 1), "load_day_kwh": round(sum(load[h] for h in hours), 1),
        "grid_charge_kwh": best["grid_charge_kwh"], "expected_imports_kwh": best["imports_kwh"],
        "expected_exports_kwh": best["exports_kwh"], "expected_cost_eur": best["cost"],
        "plan": [{"hour": r[0], "pv": r[1], "load": r[2], "battery_kwh": r[3], "import": r[4], "export": r[5]} for r in best["rows"]],
        "candidates": [{k: c[k] for k in ("soc", "cost", "grid_charge_kwh", "imports_kwh", "exports_kwh")} for c in cands],
    }
    return target, info


# %% Forecast correction (daily)
async def update_correction(now):
    from homeassistant.components.recorder import get_instance
    local = datetime.fromtimestamp(now, tz=TZ)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    end = datetime.fromtimestamp(now, tz=timezone.utc)
    res = await get_instance(hass).async_add_executor_job(fetch_stats, start, end, ["sensor.inverters_input_power"])
    actual = sum(float(r["mean"]) for r in res.get("sensor.inverters_input_power", []) if r.get("mean") is not None) / 1000
    fs = num("sensor.energy_production_today")
    old = num("input_number.solar_forecast_correction", 1.0)
    if not fs or fs < 1 or actual < 1:
        LOGGER.info(f"Solar: correction not updated (actual {actual:.1f} kWh, forecast {fs})")
        return
    new = min(3.0, max(0.5, 0.7 * old + 0.3 * (actual / fs)))
    set_input_number("input_number.solar_forecast_correction", round(new, 3))
    LOGGER.info(f"Solar: forecast correction {old:.3f} -> {new:.3f} (actual {actual:.1f} kWh / forecast {fs:.1f} kWh)")


# %% Triggers
@time_trigger("startup", "period(now, 15min)")
@task_unique("solar_plan", kill_me=True)
async def solar_tick():
    try:
        now = time.time()
        base = await baseline_profile(now)
        local = datetime.fromtimestamp(now, tz=TZ)
        day = local.date() if local.hour < DAY_START_H else (local + timedelta(days=1)).date()
        ann, who = announced(day.isoformat())
        if who:
            load = [base[h] + ann[h] for h in range(24)]
            load_src = "baseline + " + ", ".join(who)
        else:
            load = await load_profile(now)
            load_src = "7-day mean house load (no announcements)"
        target, info = plan(now, load)
        info["load_source"] = load_src
        info["baseline_day_kwh"] = round(sum(base[h] for h in range(DAY_START_H, DAY_END_H)), 1)
        info["announced_day_kwh"] = round(sum(ann[h] for h in range(DAY_START_H, DAY_END_H)), 1)
        enabled = on("input_boolean.solar_controller_enabled")
        act = enabled and on("input_boolean.solar_controller_act")
        current = num(CUTOFF)
        commanded = None
        if target is not None and act and current is not None and abs(current - target) >= 1 and now - STATE["last_set"] >= 840:
            STATE["last_set"] = now
            set_number(CUTOFF, target)
            commanded = target
            LOGGER.info(f"Solar: grid charge cutoff {current} -> {target} % ({info.get('battery_day')})")
        power = None
        if target is not None:
            cap = num("sensor.batteries_rated_capacity", 6900) / 1000
            eta = num("input_number.battery_round_trip_efficiency", 0.95) ** 0.5
            power = charge_power_w(now, target, info.get("soc_now") or 0, info.get("soc_expected_22h") or 0, cap, eta)
        power_now = num(CHARGE_POWER)
        power_cmd = None
        if power is not None and act and power_now is not None and abs(power_now - power) >= 50 and now - STATE["last_power_set"] >= 840:
            STATE["last_power_set"] = now
            set_number(CHARGE_POWER, power)
            power_cmd = power
            LOGGER.info(f"Solar: grid charge power {power_now} -> {power} W")
        info.update(charge_power_planned_w=power, charge_power_now_w=power_now, charge_power_commanded=power_cmd)
        attrs = dict(info, enabled=enabled, act=act, cutoff_now=current, commanded=commanded,
                     updated=datetime.fromtimestamp(now, tz=timezone.utc).isoformat(), unit_of_measurement="%",
                     friendly_name="Solar controller (planned grid-charge cutoff)")
        hass.states.async_set("sensor.solar_controller", "unavailable" if target is None else round(target), attrs)
    except Exception as e:
        LOGGER.error(f"Solar plan failed: {type(e).__name__} {e}")


@time_trigger("cron(50 23 * * *)")
async def solar_correction():
    try:
        await update_correction(time.time())
    except Exception as e:
        LOGGER.error(f"Solar correction failed: {type(e).__name__} {e}")
