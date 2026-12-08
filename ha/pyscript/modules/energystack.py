# %% Shared supply-stack computation (used by apps/supply_stack.py and apps/allocator.py). See apps/supply_stack.py for the model.
# build(now, exclude_wh): exclude_wh = energy of running ALLOCATED loads taken out of the persisted consumption, so the
# allocator can re-stack them by priority (their measured draw is otherwise inside "consumption").

# %% Imports
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

# %% Constants
INTERVAL = 900
INVERTER_EFF = 0.97  # DC -> AC (assumption; Huawei datasheet about 98 %)
PF_ASSUMED = 0.9  # conservative power factor to turn the level-1 threshold (A) into W
SOC_MARGIN = 5.0  # % above the end-of-discharge SOC kept in reserve (owner, component 1)
MIN_COVER_S = 300
TZ = ZoneInfo(hass.config.time_zone)  # created once (ZoneInfo reads tz data from disk); the inverter TOU clock is local


# %% Helpers
@pyscript_compile
def num(entity, default=None):
    st = hass.states.get(entity)
    if st is None:
        return default
    try:
        return float(st.state)
    except (TypeError, ValueError):
        return default


@pyscript_compile
def attrs(entity):
    st = hass.states.get(entity)
    return {} if st is None else dict(st.attributes)


@pyscript_compile
def tou_sign(local_dt):
    """'+' (charge), '-' (discharge) or None for the Huawei TOU period that contains local_dt."""
    a = attrs("sensor.batteries_tou_charging_and_discharging_periods")
    minute = local_dt.hour * 60 + local_dt.minute
    day = str(local_dt.isoweekday())
    for k, v in a.items():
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


@pyscript_compile
def consumption_w():
    cand = []
    last = attrs("sensor.energy_balance_last_interval")
    if last and not last.get("partial") and last.get("consumption") is not None:
        cand.append(float(last["consumption"]) * 3600 / INTERVAL)
    cur = attrs("sensor.energy_balance_interval")
    if cur and (cur.get("covered_s") or 0) >= MIN_COVER_S:
        cand.append(float(cur["consumption"]) * 3600 / cur["covered_s"])
    if not cand and cur and cur.get("now_w"):
        cand.append(float(cur["now_w"]["consumption"]))
    return max(cand) if cand else None


# %% Stack
@pyscript_compile
def build(now=None, exclude_wh=0.0):
    t = time.time() if now is None else now
    nstart = (int(t) // INTERVAL + 1) * INTERVAL
    local = datetime.fromtimestamp(nstart, tz=TZ)
    h = INTERVAL / 3600
    pv_dc = num("sensor.pv_expected_next_interval_wh")
    cons_w = consumption_w()
    if pv_dc is None or cons_w is None:
        return None, {"error": "missing input", "pv_dc_wh": pv_dc, "consumption_w": cons_w}
    pv_ac = pv_dc * INVERTER_EFF
    cons = max(cons_w * h - exclude_wh, 0.0)
    surplus = max(pv_ac - cons, 0.0)
    deficit = max(cons - pv_ac, 0.0)

    # battery
    sign = tou_sign(local)
    soc = num("sensor.batteries_state_of_capacity")
    eod = num("number.batteries_end_of_discharge_soc", 5.0)
    cap = num("sensor.batteries_rated_capacity", 0.0)
    pmax = num("number.batteries_maximum_discharging_power", 0.0)
    rte = num("input_number.battery_round_trip_efficiency", 0.9)
    eta = rte ** 0.5
    bat_energy = 0.0 if soc is None else max(soc - (eod + SOC_MARGIN), 0.0) / 100 * cap * eta
    bat_ok = sign == "-" and soc is not None
    bat_base = min(deficit, pmax * h, bat_energy) if bat_ok else 0.0
    bat_room = max(min(pmax * h, bat_energy) - bat_base, 0.0) if bat_ok else 0.0

    # grid
    thr_a = num("sensor.overload_level1_threshold", 0.0)
    volt = num("sensor.grid_shelly_energy_meter_voltage", 230.0)
    grid_base = deficit - bat_base
    grid_room = max(thr_a * volt * PF_ASSUMED * h - grid_base, 0.0)

    p_surplus = num("input_number.price_surplus_eur_kwh")
    p_bat = num("sensor.energy_price_battery_delivered")
    p_grid = num("sensor.energy_price_grid_next_interval")
    tr = [
        {"source": "pv", "wh": round(surplus, 1), "price": p_surplus},
        {"source": "battery", "wh": round(bat_room, 1), "price": p_bat},
        {"source": "grid", "wh": round(grid_room, 1), "price": p_grid},
    ]
    tr = [x for x in tr if x["wh"] > 0 and x["price"] is not None]
    tr.sort(key=lambda x: x["price"])
    cum = 0.0
    for x in tr:
        cum += x["wh"]
        x["cumulative_wh"] = round(cum, 1)
    info = {
        "interval_start": datetime.fromtimestamp(nstart, tz=timezone.utc).isoformat(),
        "tranches": tr,
        "pv_ac_wh": round(pv_ac, 1),
        "consumption_wh": round(cons, 1),
        "consumption_w": round(cons_w),
        "excluded_wh": round(exclude_wh, 1),
        "deficit_wh": round(deficit, 1),
        "battery_covers_base_wh": round(bat_base, 1),
        "grid_covers_base_wh": round(grid_base, 1),
        "tou_period": {"+": "charge", "-": "discharge"}.get(sign, "unknown"),
        "battery_soc": soc,
        "battery_reserve_soc": eod + SOC_MARGIN,
        "grid_threshold_a": thr_a,
    }
    return (tr[0]["price"] if tr else None), info
