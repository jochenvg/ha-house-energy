# %% Pool controller (PLAN.md, "POOL"). Device sequences and the pump <-> heat pump interlock: packages/pool.yaml.
#
# Every 30 s:
#   circulation  = the pump must run input_number.pool_pump_minimum_daily_run_time hours per CIRCULATION DAY, 08:00 to
#                  08:00 local (from the recorder history of the pump switch). While the minimum is not met the pump is
#                  requested with input_select.pool_circulation_sources (Solar only = in the day on surplus) at the pool
#                  price ceiling; when the hours still needed reach the hours left until 08:00 (minus 30 min margin) it
#                  becomes MUST-RUN: any source, no price limit, i.e. in the early hours on the night tariff. With
#                  input_boolean.pool_pump_solar on, the pump also runs on solar surplus only once the minimum is met.
#   heating      = only when input_boolean.pool_heating is on: heat when the pool is below target - 0.5,
#                  continue until target + 0.5 (pool temperature from the heat pump, trusted after 5 min of pumping with the
#                  heat pump powered, reused up to 6 h; unknown = heat, to measure); heating needs circulation, so while
#                  the heat pump has a grant (or runs) it also requests the pump at the heating policy, whatever the
#                  pump's hours; the pump stops only when heating is done AND the daily minimum is met.
#   temperature  = whole degrees that flicker between neighbours: the controller uses the 15-minute mean of the readings.
#   banking      = input_boolean.pool_banking: when heating is not wanted (or pool heating is off), heat towards
#                  input_number.pool_banking_target from SOLAR ONLY while the battery is at or above
#                  input_number.pool_banking_min_battery_soc (continues down to 3 % below it).
#   requests     = load_state `request` of pool_pump and pool_heat_pump (controller pool), the allocator grants per 15 min.
#   act          = only when input_boolean.pool_controller_act is on (and the main switch pool_controller_enabled):
#                  SAFETY first: heat pump running while the pump is off -> script.pool_heat_stop at once;
#                  pump granted + wanted + off -> script.pool_pump_start;
#                  pump ours + (not wanted, or grant denied/missing for 2 min) -> script.pool_pump_stop (heat pump first);
#                  heat granted + wanted + pump on >= 2 min + heat pump off -> script.pool_heat_start(target);
#                  heat ours + (not wanted, or grant denied/missing for 2 min) -> script.pool_heat_stop.
#                  Manual runs are left alone (except the safety stop). At most one command per device per 3 min.

# %% Imports
import time
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

from logger import getLogger

# %% Constants
LOGGER = getLogger(pyscript.get_global_ctx())
TZ = ZoneInfo(hass.config.time_zone)
HYST = 0.5
PUMP_SETTLE_S = 120  # pump on this long before the heat pump may start
TEMP_TRUST_S = 300  # pump on this long before the pool temperature is trusted
GRACE_S = 120
RETRY_S = 180
MUST_RUN_MARGIN_H = 0.5
PUMP = "switch.back_garden_pool_pump_power"
HP = "climate.pool_heat_pump"
SOURCES = {"Solar only": ["pv"], "Solar + battery": ["pv", "battery"], "Solar + battery + grid": ["pv", "battery", "grid"]}
TEMP_KEEP_S = 6 * 3600  # last trusted pool temperature is reused this long while the pump is off
TEMP_AVG_S = 900  # the heat pump reports whole degrees and flickers between two: average 15 min of readings
STATE = {"last_cmd": {}, "ungranted_since": {}, "temp": None, "temp_at": 0, "samples": []}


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
def data_of(key):
    s = hass.states.get(f"sensor.load_state_{key}")
    return dict(s.attributes.get("data") or {}) if s is not None else {}


@pyscript_compile
def granted(d, now):
    g = d.get("grant") or {}
    try:
        return g.get("state") == "granted" and datetime.fromisoformat(g["until"]).timestamp() > now
    except (KeyError, TypeError, ValueError):
        return False


@pyscript_compile
def grace_over(key, ok, now):
    if ok:
        STATE["ungranted_since"].pop(key, None)
        return False
    STATE["ungranted_since"].setdefault(key, now)
    return now - STATE["ungranted_since"][key] >= GRACE_S


@pyscript_compile
def write_request(key, d, req, now):
    old = d.get("request") or {}
    if any(old.get(x) != req.get(x) for x in ("controller", "want", "mode", "setpoint", "ceiling", "sources", "policy")):
        hass.bus.async_fire("load_state_set", {"key": key, "patch": {"request": dict(req, at=iso(now))},
                                                "nonce": f"pool-{key}-{now}"})


@pyscript_compile
def call_script(name, data):
    hass.async_create_task(hass.services.async_call("script", name, data, blocking=False))


# %% Circulation-day run time (08:00 -> 08:00 local) from the recorder: restart-safe, no extra integration
@pyscript_compile
def fetch_on_seconds(start, end):
    from homeassistant.components.recorder import history
    states = history.state_changes_during_period(hass, start, end, PUMP, include_start_time_state=True).get(PUMP, [])
    total, on_since = 0.0, None
    for s in states:
        t = max(s.last_changed, start)
        if s.state == "on" and on_since is None:
            on_since = t
        elif s.state != "on" and on_since is not None:
            total += (t - on_since).total_seconds()
            on_since = None
    return total, (on_since.timestamp() if on_since is not None else None)


async def circulation_run_h(now):
    from homeassistant.components.recorder import get_instance
    local = datetime.fromtimestamp(now, tz=TZ)
    start_local = local.replace(hour=8, minute=0, second=0, microsecond=0)
    if local < start_local:
        start_local = start_local - timedelta(days=1)
    if STATE.get("circ_start") != start_local or now - STATE.get("circ_at", 0) > 300:
        closed, open_since = await get_instance(hass).async_add_executor_job(
            fetch_on_seconds, start_local.astimezone(timezone.utc), datetime.fromtimestamp(now, tz=timezone.utc))
        STATE.update(circ_start=start_local, circ_at=now, circ_closed=closed, circ_open=open_since)
    total = STATE["circ_closed"] + ((now - STATE["circ_open"]) if STATE["circ_open"] else 0.0)
    # a pump state change after the cache was taken: count the live period from the switch itself
    ps = hass.states.get(PUMP)
    if ps is not None and ps.state == "on" and not STATE["circ_open"] and ps.last_changed.timestamp() > STATE["circ_at"]:
        total += now - ps.last_changed.timestamp()
    return total / 3600


# %% Forecast announcement for the solar controller: expected kWh per local hour of the next battery day (08-22)
PUMP_KW = 0.145
HEAT_PUMP_KW = 1.2  # planning figure: winter draw about 1.0 kW (cold water), summer up to 1.8 kW
SOLAR_HOURS = [10, 11, 12, 13, 14, 15]  # where a solar-only load lands in December (widest clear-sky surplus)


@pyscript_compile
def forecast_announcement(now, min_h, circ_sources, heat_sources, heating_allowed, enabled):
    local = datetime.fromtimestamp(now, tz=TZ)
    day = local.date() if local.hour < 8 else (local + timedelta(days=1)).date()
    kwh = [0.0] * 24
    if enabled:
        # circulation: the minimum, in the sunniest hours when solar only, else from 08:00
        hours = SOLAR_HOURS if circ_sources == ["pv"] else list(range(8, 22))
        left = min_h
        for h in sorted(hours, key=lambda x: abs(x - 12.5)):
            if left <= 0:
                break
            kwh[h] += PUMP_KW * min(1.0, left)
            left -= 1.0
        # heating: assume it runs all allowed hours (upper estimate; the pool needs many hours to gain a degree)
        if heating_allowed:
            for h in (SOLAR_HOURS if heat_sources == ["pv"] else list(range(8, 22))):
                kwh[h] += HEAT_PUMP_KW + (0.0 if kwh[h] else PUMP_KW)
    return {"forecast_day": day.isoformat(), "forecast_kwh": [round(x, 3) for x in kwh],
            "forecast_total_kwh": round(sum(kwh), 2)}


# %% Control step
@pyscript_compile
def step(now, circ_h=None):
    enabled = on("input_boolean.pool_controller_enabled")
    act = enabled and on("input_boolean.pool_controller_act")
    pd, hd = data_of("pool_pump"), data_of("pool_heat_pump")
    ps = hass.states.get(PUMP)
    pump_on = ps is not None and ps.state == "on"
    pump_on_s = (now - ps.last_changed.timestamp()) if pump_on else 0
    hs = st(HP)
    hp_on = hs not in (None, "off", "unavailable", "unknown")
    pump_by = (pd.get("start") or {}).get("by") if pump_on else None
    hp_by = (hd.get("start") or {}).get("by") if hp_on else None
    pump_manual, hp_manual = pump_by == "manual", hp_by == "manual"
    pump_ours, hp_ours = pump_on and pump_by == "pool", hp_on and hp_by == "pool"

    # circulation
    run_h = circ_h if circ_h is not None else num("sensor.pool_pump_run_time_circulation_day", 0.0)  # (offline tests)
    min_h = num("input_number.pool_pump_minimum_daily_run_time", 0.0)
    local = datetime.fromtimestamp(now, tz=TZ)
    day_end = local.replace(hour=8, minute=0, second=0, microsecond=0)  # circulation day ends at 08:00 local
    if local >= day_end:
        day_end = day_end + timedelta(days=1)
    left_h = (day_end - local).total_seconds() / 3600
    need_h = max(min_h - run_h, 0.0)
    must_run = need_h > 0 and need_h >= left_h - MUST_RUN_MARGIN_H
    ceiling = num("input_number.pool_price_ceiling")
    heat_sources = SOURCES.get(st("input_select.pool_heat_sources") or "", ["pv"])
    circ_sources = SOURCES.get(st("input_select.pool_circulation_sources") or "", ["pv"])

    # heating
    heating_allowed = on("input_boolean.pool_heating")
    target = num("input_number.pool_heat_target")
    # the heat pump measures the water while it has mains power and water flows: trust it after 5 min of pumping,
    # otherwise reuse the last trusted value for up to 6 h (so the heat pump is never started just to measure)
    # it reports whole degrees and flickers between two neighbours, so the controller uses the 15-minute mean
    if pump_on and pump_on_s >= TEMP_TRUST_S and hs not in (None, "unavailable", "unknown"):
        t_now = num("sensor.pool_temperature")
        if t_now is not None:
            STATE["samples"] = [x for x in STATE["samples"] if x[0] >= now - TEMP_AVG_S] + [(now, t_now)]
            STATE["temp"] = sum(x[1] for x in STATE["samples"]) / len(STATE["samples"])
            STATE["temp_at"] = now
    else:
        STATE["samples"] = []
    temp = STATE["temp"] if now - STATE["temp_at"] <= TEMP_KEEP_S else None
    hp_policy = (hd.get("request") or {}).get("policy") if hp_ours else None
    soc = num("sensor.batteries_state_of_capacity")
    heat_want, heat_why, heat_policy, setpoint = False, "pool heating is off (circulation only)", None, None
    if heating_allowed and target is not None:
        if temp is None:
            heat_want, heat_why = True, f"pool temperature not measured yet (target {target})"
        elif temp < target - HYST or (hp_policy == "heating" and temp < target + HYST):
            heat_want, heat_why = True, f"pool {temp:.1f} (15 min mean), target {target} (on below {target - HYST}, off above {target + HYST})"
        else:
            heat_why = f"pool {temp:.1f} (15 min mean) at target {target}"
        if heat_want:
            heat_policy, setpoint = "heating", target
    # pool solar banking (owner 2026-12-08): separate switch, SOLAR ONLY, battery at or above the minimum; works even in
    # circulation-only mode (the heat pump start powers its mains, the stop cuts it again)
    bt = num("input_number.pool_banking_target")
    ms = num("input_number.pool_banking_min_battery_soc")
    if not heat_want and on("input_boolean.pool_banking") and bt is not None and ms is not None and soc is not None:
        banking_now = hp_policy == "banking"
        soc_ok = soc >= (ms - 3 if banking_now else ms)
        if soc_ok and (temp is None or temp < bt - HYST or (banking_now and temp < bt + HYST)):
            heat_want, heat_policy, setpoint = True, "banking", bt
            heat_why = (f"solar banking: pool {'not measured yet' if temp is None else f'{temp:.1f}'}, target {bt}, "
                        f"battery {soc:.0f} % (min {ms:.0f} %)")
    if not enabled:
        heat_want, heat_why, heat_policy, setpoint = False, "pool control is off", None, None
    heat_srcs = ["pv"] if heat_policy == "banking" else heat_sources
    heat_ceiling = 1.0 if heat_policy == "banking" else ceiling

    # pump request
    if not enabled:
        preq = {"want": False, "policy": None, "reason": "pool control is off"}
    elif must_run:
        preq = {"want": True, "policy": "must-run", "ceiling": 1.0, "sources": ["pv", "battery", "grid"],
                "reason": f"minimum {min_h} h: {need_h:.1f} h still needed, {left_h:.1f} h left until 08:00"}
    elif heat_want and (granted(hd, now) or hp_ours):
        # circulation FOR heating only while the heat pump has a grant (or runs): otherwise the cheap, high-priority pump
        # would be granted and run without the heat pump ever starting
        preq = {"want": True, "policy": heat_policy, "ceiling": heat_ceiling, "sources": heat_srcs,
                "reason": f"circulation for {heat_policy}"}
    elif need_h > 0:
        preq = {"want": True, "policy": "circulation", "ceiling": ceiling, "sources": circ_sources,
                "reason": f"minimum {min_h} h: {need_h:.1f} h still needed"}
    elif on("input_boolean.pool_pump_solar"):
        preq = {"want": True, "policy": "solar", "ceiling": ceiling, "sources": ["pv"], "reason": "extra circulation on solar"}
    else:
        preq = {"want": False, "policy": None, "reason": f"minimum {min_h} h met ({run_h:.1f} h since 08:00)"}
    if pump_manual:
        preq = {"want": False, "policy": None, "reason": "manual run: left alone"}
    preq.update(controller="pool")
    hreq = {"controller": "pool", "want": heat_want and not hp_manual, "mode": "heat" if heat_want else None,
            "setpoint": setpoint, "policy": heat_policy,
            "ceiling": heat_ceiling if heat_want else None, "sources": heat_srcs if heat_want else None,
            "reason": "manual run: left alone" if hp_manual else heat_why}
    write_request("pool_pump", pd, preq, now)
    write_request("pool_heat_pump", hd, hreq, now)

    p_granted, h_granted = granted(pd, now), granted(hd, now)
    p_grace = grace_over("pool_pump", p_granted or not pump_ours, now)
    h_grace = grace_over("pool_heat_pump", h_granted or not hp_ours, now)

    actions = []
    if hp_on and not pump_on:
        actions.append(("pool_heat_pump", "pool_heat_stop", {"reason": "SAFETY: pool pump not running"}, True))
    elif enabled:
        if pump_ours and (not preq["want"] or (not p_granted and p_grace)):
            actions.append(("pool_pump", "pool_pump_stop",
                            {"reason": preq["reason"] if not preq["want"] else "grant " + str((pd.get("grant") or {}).get("state", "missing"))}, False))
        elif preq["want"] and p_granted and not pump_on and not pump_manual:
            actions.append(("pool_pump", "pool_pump_start", {"reason": f"{preq['policy']}: {preq['reason']}"}, False))
        pump_stopping = any(x[1] == "pool_pump_stop" for x in actions)  # its script stops the heat pump first anyway
        if pump_stopping:
            pass
        elif hp_ours and (not heat_want or (not h_granted and h_grace)):
            actions.append(("pool_heat_pump", "pool_heat_stop",
                            {"reason": heat_why if not heat_want else "grant " + str((hd.get("grant") or {}).get("state", "missing"))}, False))
        elif heat_want and h_granted and pump_on and pump_on_s >= PUMP_SETTLE_S and not hp_on and not hp_manual:
            actions.append(("pool_heat_pump", "pool_heat_start", {"target": setpoint, "reason": heat_why}, False))
        elif hp_ours and heat_want and h_granted and ((hd.get("start") or {}).get("settings") or {}).get("temperature") != setpoint:
            # heating <-> banking hand-over: same heat pump run, new setpoint (load_start_climate re-sets a running unit)
            actions.append(("pool_heat_pump", "pool_heat_start", {"target": setpoint, "reason": "re-set: " + heat_why}, False))
    done = []
    for dev, script_name, data, urgent in actions:
        if act and (urgent or now - STATE["last_cmd"].get(dev, 0) >= RETRY_S):
            STATE["last_cmd"][dev] = now
            call_script(script_name, data)
            LOGGER.info(f"Pool {dev}: {script_name} {data}")
            done.append(script_name)
    attrs = {
        "enabled": enabled, "act": act, "pump_on": pump_on, "pump_on_min": round(pump_on_s / 60, 1), "pump_by": pump_by,
        "heat_pump": hs, "heat_pump_by": hp_by, "pool_temperature": None if temp is None else round(temp, 2),
        "temperature_samples": len(STATE["samples"]), "battery_soc": soc, "run_today_h": round(run_h, 2), "minimum_h": min_h,
        "hours_left_today": round(left_h, 2), "must_run": must_run, "pump_request": preq, "heat_request": hreq,
        "pump_grant": (pd.get("grant") or {}).get("state"), "heat_grant": (hd.get("grant") or {}).get("state"),
        "actions": [a[1] for a in actions], "commanded": done, "updated": iso(now),
        "friendly_name": "Pool controller",
    }
    attrs.update(forecast_announcement(now, min_h, circ_sources, heat_sources, heating_allowed, enabled))
    state = "heating" if (pump_on and hp_on) else ("circulating" if pump_on else "off")
    hass.states.async_set("sensor.pool_controller", state, attrs)


# %% Trigger
@time_trigger("startup", "period(now, 30s)")
@task_unique("pool_tick", kill_me=True)
async def pool_tick():
    try:
        now = time.time()
        try:
            circ_h = await circulation_run_h(now)
        except Exception as e:  # recorder not ready: keep the last value rather than inventing a shortfall
            LOGGER.warning(f"Pool: circulation run time unavailable ({type(e).__name__} {e})")
            circ_h = STATE.get("circ_last", 0.0)
        STATE["circ_last"] = circ_h
        step(now, circ_h)
    except Exception as e:
        LOGGER.error(f"Pool step failed: {type(e).__name__} {e}")
