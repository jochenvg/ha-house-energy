# %% Comfort controller (PLAN.md, "COMFORT"). Settings in packages/comfort.yaml.
#
# Every 30 s, per room AC:
#   policy   = occupied or vacant (binary_sensor.house_occupancy), each with heat/cool switches and targets, allowed energy
#              sources and a price ceiling (owner: occupied 21 / 26 any source; vacant 18 heat from solar + battery, no cooling)
#   demand   = from the room reference temperature (wall panels for now, a cold-surface reference): heat when below
#              heat target - 0.5 and continue until above heat target + 0.5; cool when above cool target + 0.5 and continue
#              until below cool target - 0.5. Heat wins if both would apply.
#   request  = written into the load's load_state (`request`: controller, want, mode, setpoint, ceiling, sources, reason)
#              when it changes; the allocator grants or denies it per quarter-hour.
#   act      = only when input_boolean.comfort_controller_act is on (otherwise SHADOW, decisions in sensor.comfort_controller):
#              granted and wanted and off -> script.load_start_climate(by comfort, mode, target + per-unit offset);
#              running by comfort and (not wanted, or grant denied/expired) -> script.load_stop_climate(by comfort);
#              running by comfort with other mode/setpoint -> load_start_climate again (re-set).
#   MANUAL runs (guest/owner) are never touched and get no request (want false, reason manual).
# One command per room at a time: a command is not repeated within 3 minutes (the scripts take up to a minute).

# %% Imports
import time
from datetime import datetime, timezone

from logger import getLogger

# %% Constants
LOGGER = getLogger(pyscript.get_global_ctx())
HYST = 0.5
RETRY_S = 180
ROOMS = {
    "bedroom_1_ac": ["sensor.bedroom_1_temperature"],
    "bedroom_2_ac": ["sensor.bedroom_2_temperature"],
    "bedroom_3_ac": ["sensor.hallway_2_temperature"],  # no panel of its own
    "bedroom_4_ac": ["sensor.hallway_2_temperature"],  # no panel of its own
    "lounge_1_ac": ["sensor.lounge_1_front_temperature", "sensor.lounge_1_back_temperature"],  # average
}
SOURCES = {"Solar only": ["pv"], "Solar + battery": ["pv", "battery"], "Solar + battery + grid": ["pv", "battery", "grid"]}
GRACE_S = 120  # a missing/denied grant stops our AC only after this long (allocator restarts, boundary timing)
STATE = {"last_cmd": {}, "ungranted_since": {}}


# %% Helpers
@pyscript_compile
def iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


@pyscript_compile
def st(entity):
    s = hass.states.get(entity)
    return None if s is None else s.state


@pyscript_compile
def num(entity, default=None):
    try:
        return float(st(entity))
    except (TypeError, ValueError):
        return default


@pyscript_compile
def on(entity):
    return st(entity) == "on"


@pyscript_compile
def room_temp(key):
    vals = [num(e) for e in ROOMS[key]]
    vals = [v for v in vals if v is not None]
    return sum(vals) / len(vals) if vals else None


@pyscript_compile
def policy(occupied):
    p = "occupied" if occupied else "vacant"
    return {
        "name": p,
        "heat": on(f"input_boolean.comfort_{p}_heating"),
        "cool": on(f"input_boolean.comfort_{p}_cooling"),
        "heat_target": num(f"input_number.comfort_{p}_heat_target"),
        "cool_target": num(f"input_number.comfort_{p}_cool_target"),
        "ceiling": num(f"input_number.comfort_{p}_price_ceiling"),
        "sources": SOURCES.get(st(f"input_select.comfort_{p}_sources") or "", ["pv"]),
    }


@pyscript_compile
def demand(pol, temp, running_mode):
    """Return (mode or None, target, reason)."""
    if temp is None:
        return None, None, "no room temperature"
    ht, ct = pol["heat_target"], pol["cool_target"]
    if pol["heat"] and ht is not None:
        if temp < ht - HYST or (running_mode == "heat" and temp < ht + HYST):
            return "heat", ht, f"room {temp:.1f}, heat target {ht} (on below {ht - HYST}, off above {ht + HYST})"
    if pol["cool"] and ct is not None:
        if temp > ct + HYST or (running_mode == "cool" and temp > ct - HYST):
            return "cool", ct, f"room {temp:.1f}, cool target {ct} (on above {ct + HYST}, off below {ct - HYST})"
    return None, None, f"room {temp:.1f} within targets"


@pyscript_compile
def banking(temp, running_banking, soc):
    """Vacant solar banking (owner 2026-12-08): heat towards the banking target from SOLAR ONLY while the battery is nearly
    full, so surplus heats the house instead of being exported. Separate switch. Returns (target, reason) or None."""
    if not on("input_boolean.comfort_banking"):
        return None
    bt = num("input_number.comfort_banking_target")
    ms = num("input_number.comfort_banking_min_battery_soc")
    if temp is None or bt is None or ms is None or soc is None:
        return None
    if running_banking:
        ok = temp < bt + HYST and soc >= ms - 3  # keep going a little below the start SOC (hysteresis)
    else:
        ok = temp < bt - HYST and soc >= ms
    if not ok:
        return None
    return bt, f"solar banking: room {temp:.1f}, target {bt}, battery {soc:.0f} % (min {ms:.0f} %)"


@pyscript_compile
def call_script(name, data):
    hass.async_create_task(hass.services.async_call("script", name, data, blocking=False))


# %% Overnight cooling model (owner 2026-12-08: the cooling rate depends on the outside temperature)
# Per room: dT/dt = -k x (T_room - T_out). k is learned every hour from the last 7 nights (20:00-08:00 local, consecutive
# hourly means with the room's AC(s) idle < 60 W and T_room - T_out > 1 C; median of the hourly estimates; at least 4,
# otherwise K_DEFAULT). The night is projected hour by hour with IPMA's hourly forecast (weather.home), falling back to the
# measured outdoor temperature. Rooms use their reference panel(s) (Bed3/4 share the Hallway 2 panel).
OUTDOOR = "sensor.lounge_lounge_1_ac_outdoor_temperature"  # AC outdoor unit, whole degrees
WEATHER = "weather.home"
K_DEFAULT = 0.009  # per hour, from the night of 2026-12-07/08 (Bed2 0.007, Hallway 2 0.011)
AC_POWER = {
    "bedroom_1_ac": ["sensor.air_conditioner_shelly_energy_meter_power"],
    "bedroom_2_ac": ["sensor.air_conditioner_shelly_energy_meter_power"],
    "lounge_1_ac": ["sensor.air_conditioner_shelly_energy_meter_power"],
    "bedroom_3_ac": ["sensor.bedroom_3_ac_power", "sensor.bedroom_4_ac_mains_power"],
    "bedroom_4_ac": ["sensor.bedroom_3_ac_power", "sensor.bedroom_4_ac_mains_power"],
}
AC_IDLE_W = 60
AC_AVG_KW = 0.5  # occupied heating: five ACs averaged 2.1-3.1 kW together on 2026-12-08 (about 0.5 kW each)
VACANT_RUN_KW, VACANT_RUN_H = 1.0, [9, 10, 11]  # a vacant room projected below its start point: about 3 h of heating


@pyscript_compile
def fetch_stats(start, end, ids):
    """Recorder hourly means (executor; must be a plain Python function)."""
    from homeassistant.components.recorder.statistics import statistics_during_period
    return statistics_during_period(hass, start, end, set(ids), "hour", None, {"mean"})


@pyscript_compile
def learn_k(res, tz):
    """k per room from hourly statistics `res` (dict entity -> rows)."""
    def series(eid):
        out = {}
        for r in res.get(eid, []):
            st = r.get("start")
            ts = st if isinstance(st, (int, float)) else st.timestamp()
            if r.get("mean") is not None:
                out[int(ts)] = float(r["mean"])
        return out
    tout = series(OUTDOOR)
    ks = {}
    for key, sensors in ROOMS.items():
        temps = [series(e) for e in sensors]
        powers = [series(e) for e in AC_POWER[key]]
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


async def refresh_model(now):
    """Hourly: learn k per room and read the IPMA hourly forecast."""
    if now - STATE.get("model_at", 0) < 3600:
        return
    from datetime import timedelta as _td
    from zoneinfo import ZoneInfo as _Z
    from homeassistant.components.recorder import get_instance
    tz = _Z(hass.config.time_zone)
    end = datetime.fromtimestamp(now, tz=timezone.utc)
    ids = [OUTDOOR] + sorted({e for v in ROOMS.values() for e in v} | {e for v in AC_POWER.values() for e in v})
    res = await get_instance(hass).async_add_executor_job(fetch_stats, end - _td(days=7), end, ids)
    STATE["k"] = learn_k(res, tz)
    try:
        resp = await hass.services.async_call("weather", "get_forecasts", {"entity_id": WEATHER, "type": "hourly"},
                                              blocking=True, return_response=True)
        fc = (resp or {}).get(WEATHER, {}).get("forecast", [])
        STATE["tout_fc"] = [((f["datetime"] if isinstance(f["datetime"], datetime) else datetime.fromisoformat(f["datetime"])).timestamp(),
                             float(f["temperature"])) for f in fc if f.get("temperature") is not None]
    except Exception as e:
        LOGGER.warning(f"Comfort: no hourly forecast ({type(e).__name__} {e})")
    STATE["model_at"] = now


@pyscript_compile
def outdoor_at(ts):
    fc = STATE.get("tout_fc") or []
    best = None
    for t, v in fc:
        if t <= ts:
            best = v
    if best is None and fc:
        best = fc[0][1]
    return best if best is not None else num(OUTDOOR, 12.0)


@pyscript_compile
def project(key, t_now, now, until_ts):
    """Room reference temperature projected to until_ts with the cooling model (AC off)."""
    k = ((STATE.get("k") or {}).get(key) or {}).get("k", K_DEFAULT)
    t, ts = t_now, now
    while ts < until_ts:
        step = min(3600.0, until_ts - ts)
        t -= k * (t - outdoor_at(ts + step / 2)) * step / 3600
        ts += step
    return t


# %% Forecast announcement for the solar controller: expected kWh per local hour of the next battery day (08-22)
@pyscript_compile
def forecast_announcement(now, occupied, enabled, pol):
    from datetime import timedelta as _td
    from zoneinfo import ZoneInfo as _Z
    tz = _Z(hass.config.time_zone)
    local = datetime.fromtimestamp(now, tz=tz)
    day = local.date() if local.hour < 8 else (local + _td(days=1)).date()
    start_ts = datetime(day.year, day.month, day.day, 8, tzinfo=tz).timestamp()
    kwh = [0.0] * 24
    projected = {}
    for key in ROOMS:
        t = room_temp(key)
        if t is not None:
            projected[key] = round(project(key, t, now, start_ts), 2)
    if enabled and (pol["heat"] or pol["cool"]):
        if occupied:  # tomorrow assumed like now (until the booking calendar is connected)
            for h in range(8, 22):
                kwh[h] = AC_AVG_KW * len(ROOMS)
        elif pol["heat"] and pol["heat_target"] is not None:
            for key, t8 in projected.items():
                if t8 < pol["heat_target"] - HYST:
                    for h in VACANT_RUN_H:
                        kwh[h] += VACANT_RUN_KW
    return {"forecast_day": day.isoformat(), "forecast_kwh": [round(x, 3) for x in kwh],
            "forecast_total_kwh": round(sum(kwh), 2), "projected_08h": projected,
            "cooling_k": {k: v for k, v in (STATE.get("k") or {}).items()},
            "outdoor_forecast_min": min([v for t, v in (STATE.get("tout_fc") or []) if now <= t <= start_ts] or [None])
            if STATE.get("tout_fc") else None}


# %% Control step
@pyscript_compile
def step(now):
    occupied = on("binary_sensor.house_occupancy")
    pol = policy(occupied)
    # main switch (dashboard "Climate control"): off = no requests and no commands; ACs are left as they are
    enabled = on("input_boolean.comfort_controller_enabled")
    act = enabled and on("input_boolean.comfort_controller_act")
    soc = num("sensor.batteries_state_of_capacity")
    rooms = {}
    started = False  # at most ONE start per cycle: parallel starts would each pass the safe-start budget check before the
    # others are registered (seen in the live test 2026-12-08: five starts in one cycle); a 30 s gap lets the reservation work
    for key in ROOMS:
        s = hass.states.get(f"sensor.load_state_{key}")
        d = dict(s.attributes.get("data") or {}) if s is not None else {}
        ctrl = (d.get("links") or {}).get("control") or ""
        cs = hass.states.get(ctrl)
        ac_state = cs.state if cs is not None else "unavailable"
        is_on = ac_state not in ("off", "unavailable", "unknown")
        by = (d.get("start") or {}).get("by")
        manual = is_on and by == "manual"
        ours = is_on and by == "comfort"
        temp = room_temp(key)
        mode, target, why = demand(pol, temp, ac_state if ours else None)
        req_policy, req_sources, req_ceiling = pol["name"], pol["sources"], pol["ceiling"]
        if mode is None and not manual and enabled and not occupied:
            was_banking = ours and ac_state == "heat" and (d.get("request") or {}).get("policy") == "banking"
            b = banking(temp, was_banking, soc)
            if b is not None:
                mode, target, why = "heat", b[0], b[1]
                req_policy, req_sources = "banking", ["pv"]  # solar only, never battery or grid
        if manual:
            mode, why = None, "manual run: left alone"
        if not enabled:
            mode, why = None, "climate control is off"
        offset = num(f"input_number.comfort_offset_{key}", 0.0)
        setpoint = None
        if mode is not None:
            a = cs.attributes if cs is not None else {}
            stp = float(a.get("target_temp_step") or 0.5)
            setpoint = round((target + offset) / stp) * stp
            setpoint = min(max(setpoint, float(a.get("min_temp") or 16)), float(a.get("max_temp") or 30))
        req = {"controller": "comfort", "want": mode is not None, "mode": mode, "setpoint": setpoint,
               "ceiling": req_ceiling, "sources": req_sources, "policy": req_policy, "reason": why}
        old = (d.get("request") or {})
        if any(old.get(x) != req[x] for x in ("controller", "want", "mode", "setpoint", "ceiling", "sources", "policy")):
            hass.bus.async_fire("load_state_set", {"key": key, "patch": {"request": dict(req, at=iso(now))},
                                                    "nonce": f"comfort-{key}-{now}"})
        grant = d.get("grant") or {}
        try:
            granted = grant.get("state") == "granted" and datetime.fromisoformat(grant["until"]).timestamp() > now
        except (KeyError, TypeError, ValueError):
            granted = False
        if granted or not ours:
            STATE["ungranted_since"].pop(key, None)
        else:
            STATE["ungranted_since"].setdefault(key, now)
        grace_over = now - STATE["ungranted_since"].get(key, now) >= GRACE_S
        settings = (d.get("start") or {}).get("settings") or {}
        action = None
        if not enabled:
            pass
        elif ours and (mode is None or (not granted and grace_over)):
            action = ("load_stop_climate", {"key": key, "by": "comfort",
                                            "reason": why if mode is None else f"grant {grant.get('state', 'missing')}"})
        elif mode is not None and granted and not is_on:
            action = ("load_start_climate", {"key": key, "by": "comfort", "hvac_mode": mode, "temperature": setpoint,
                                             "reason": f"{pol['name']}: {why}"})
        elif ours and mode is not None and granted and (ac_state != mode or settings.get("temperature") != setpoint):
            action = ("load_start_climate", {"key": key, "by": "comfort", "hvac_mode": mode, "temperature": setpoint,
                                             "reason": f"re-set {pol['name']}: {why}"})
        done = None
        is_start = action is not None and action[0] == "load_start_climate" and not is_on
        if is_start and started:
            action = (action[0] + " (waiting: one start per cycle)", action[1])
        elif action is not None and act and now - STATE["last_cmd"].get(key, 0) >= RETRY_S:
            started = started or is_start
            STATE["last_cmd"][key] = now
            call_script(action[0], action[1])
            LOGGER.info(f"Comfort {key}: {action[0]} {action[1]}")
            done = action[0]
        rooms[key] = {"temp": None if temp is None else round(temp, 2), "ac": ac_state, "by": by, "want": req["want"],
                      "mode": mode, "setpoint": setpoint, "grant": grant.get("state"), "reason": why,
                      "action": None if action is None else action[0], "commanded": done}
    fc = forecast_announcement(now, occupied, enabled, pol)
    attrs = {"policy": pol, "occupied": occupied, "enabled": enabled, "act": act, "rooms": rooms, "updated": iso(now), **fc,
             "friendly_name": "Comfort controller (rooms wanting heat/cool)"}
    hass.states.async_set("sensor.comfort_controller", sum(1 for r in rooms.values() if r["want"]), attrs)


# %% Trigger
@time_trigger("startup", "period(now, 30s)")
@task_unique("comfort_tick", kill_me=True)
async def comfort_tick():
    try:
        now = time.time()
        try:
            await refresh_model(now)
        except Exception as e:
            LOGGER.warning(f"Comfort: cooling model not refreshed ({type(e).__name__} {e})")
        step(now)
    except Exception as e:
        LOGGER.error(f"Comfort step failed: {type(e).__name__} {e}")
