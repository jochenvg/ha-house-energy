"""The controllers: comfort, pool, solar and the PV nowcast (pyscript: apps/{comfort,pool,solar,pv_nowcast}.py).

Each reads the same Home Assistant states as its pyscript version, decides with the shared logic (step) and publishes the
decision under its own sensor. Live (option "live"), act() then does what pyscript did: the request into the load's record
(load_state_set, when it changed) and the device scripts / battery settings, behind the controller's act switch and with
the same rate limits (one AC start per cycle, a command per device at most every 3 min, battery settings every 14 min).
In shadow (not live) nothing is written; the only service call is weather.get_forecasts, a read.

Comparison (shadow): when the pyscript controller publishes (its sensor updates), the shadow controller decides from the same states
at the same moment and compares the decisions (logic.shadow.Comparison). Without a fresh pyscript sensor (pyscript turned
off) the controller runs on its own timer.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import State
from homeassistant.util import dt as dt_util

from .logic import SOURCES, cooling, pool, solar
from .logic import comfort as cf
from .logic.balance import iso
from .logic.nowcast import Nowcast
from .logic.shadow import Comparison

if TYPE_CHECKING:
    from .engine import Engine

_LOGGER = logging.getLogger(__name__)

RETRY_S = 180  # a command for the same device is not repeated within this (the scripts take up to a minute)
GRACE_S = 120  # a missing/denied grant stops our load only after this long
FRESH_S = 75  # a pyscript sensor updated within this is "running": the shadow decides on its updates, not on a timer


def _strip_waiting(action: str | None) -> str | None:
    return None if action is None else action.split(" (waiting")[0]


class _Controller:
    name = ""
    pyscript_entity = ""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.hass = engine.hass
        self.shadow = Comparison()
        self.state: Any = None
        self.attributes: dict[str, Any] = {}
        self.ungranted_since: dict[str, float] = {}
        self.last_cmd: dict[str, float] = {}
        self.requests: list[tuple[str, dict, dict]] = []  # (load key, its record, request): written live when changed
        self.planned: list[tuple[str, str, dict, bool]] = []  # (device key, script, data, urgent)

    def act(self, now: float) -> None:
        """Live: write the requests, run the planned scripts (act switch on, not repeated within RETRY_S unless urgent)."""
        for key, d, req in self.requests:
            self.engine.write_request(key, d, req, now)
        acting = self.engine.acting(self.name)
        done = []
        for dev, script, data, urgent in self.planned:
            if acting and (urgent or now - self.last_cmd.get(dev, 0) >= RETRY_S):
                self.last_cmd[dev] = now
                self.engine.call("script", script, data)
                _LOGGER.info("%s %s: %s %s", self.name.capitalize(), dev, script, data)
                done.append(script)
        self.attributes.update(act=acting, commanded=done)

    def pyscript_fresh(self, now: float) -> bool:
        s = self.hass.states.get(self.pyscript_entity)
        return s is not None and now - s.last_updated.timestamp() < FRESH_S

    def grace_over(self, key: str, ok: bool, now: float) -> bool:
        if ok:
            self.ungranted_since.pop(key, None)
            return False
        self.ungranted_since.setdefault(key, now)
        return now - self.ungranted_since[key] >= GRACE_S

    def local(self, now: float) -> datetime:
        return dt_util.as_local(dt_util.utc_from_timestamp(now))


# ---------------------------------------------------------------------------------------------------------------- comfort
ROOMS = {
    "bedroom_1_ac": ["sensor.bedroom_1_temperature"],
    "bedroom_2_ac": ["sensor.bedroom_2_temperature"],
    "bedroom_3_ac": ["sensor.hallway_2_temperature"],  # no panel of its own
    "bedroom_4_ac": ["sensor.hallway_2_temperature"],
    "lounge_1_ac": ["sensor.lounge_1_front_temperature", "sensor.lounge_1_back_temperature"],  # average
}
AC_POWER = {
    "bedroom_1_ac": ["sensor.air_conditioner_shelly_energy_meter_power"],
    "bedroom_2_ac": ["sensor.air_conditioner_shelly_energy_meter_power"],
    "lounge_1_ac": ["sensor.air_conditioner_shelly_energy_meter_power"],
    "bedroom_3_ac": ["sensor.bedroom_3_ac_power", "sensor.bedroom_4_ac_mains_power"],
    "bedroom_4_ac": ["sensor.bedroom_3_ac_power", "sensor.bedroom_4_ac_mains_power"],
}


class ComfortController(_Controller):
    name = "comfort"
    pyscript_entity = "sensor.comfort_controller"

    def __init__(self, engine: Engine) -> None:
        super().__init__(engine)
        self.k: dict[str, dict] = {}
        self.tout_fc: list[tuple[float, float]] = []
        self.model_at = 0.0

    def room_temp(self, key: str) -> float | None:
        vals = [v for v in (self.engine.num(e) for e in ROOMS[key]) if v is not None]
        return sum(vals) / len(vals) if vals else None

    def policy(self, occupied: bool) -> cf.Policy:
        p = "occupied" if occupied else "vacant"
        e = self.engine
        return cf.Policy(name=p, heat=e.is_state(f"input_boolean.comfort_{p}_heating", "on"),
                         cool=e.is_state(f"input_boolean.comfort_{p}_cooling", "on"),
                         heat_target=e.num(f"input_number.comfort_{p}_heat_target"),
                         cool_target=e.num(f"input_number.comfort_{p}_cool_target"),
                         ceiling=e.num(f"input_number.comfort_{p}_price_ceiling"),
                         sources=SOURCES.get(e.state(f"input_select.comfort_{p}_sources") or "", ["pv"]))

    async def refresh_model(self, now: float) -> None:
        """Hourly: learn the cooling rate k per room (7 days of hourly statistics) and read the hourly forecast."""
        if now - self.model_at < 3600:
            return
        e = self.engine
        end = dt_util.utc_from_timestamp(now)
        ids = [e.outdoor] + sorted({x for v in ROOMS.values() for x in v} | {x for v in AC_POWER.values() for x in v})
        stats = await self.engine.statistics(end - timedelta(days=7), end, ids)
        if stats is None:
            return
        self.k = cooling.learn_k(stats, e.outdoor, ROOMS, AC_POWER, dt_util.get_default_time_zone())
        try:
            resp = await self.hass.services.async_call("weather", "get_forecasts", {"entity_id": e.weather, "type": "hourly"},
                                                       blocking=True, return_response=True)
            fc = (resp or {}).get(e.weather, {}).get("forecast", [])
            self.tout_fc = [((f["datetime"] if isinstance(f["datetime"], datetime) else datetime.fromisoformat(f["datetime"])
                              ).timestamp(), float(f["temperature"])) for f in fc if f.get("temperature") is not None]
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("Comfort: no hourly forecast (%s %s)", type(e).__name__, e)
        self.model_at = now

    def step(self, now: float) -> None:
        e = self.engine
        occupied = e.is_state(e.occupancy, "on")
        pol = self.policy(occupied)
        enabled = e.is_state("input_boolean.comfort_controller_enabled", "on")
        soc = e.num("sensor.batteries_state_of_capacity")
        rooms = {}
        self.requests, self.planned = [], []
        for key in ROOMS:
            d = e.load_data(key)
            cs = self.hass.states.get((d.get("links") or {}).get("control") or "")
            ac_state = cs.state if cs is not None else "unavailable"
            is_on = ac_state not in ("off", "unavailable", "unknown")
            by = (d.get("start") or {}).get("by")
            manual = is_on and by == "manual"
            ours = is_on and by == "comfort"
            temp = self.room_temp(key)
            mode, target, why = cf.demand(pol, temp, ac_state if ours else None)
            req_policy, req_sources, req_ceiling = pol.name, pol.sources, pol.ceiling
            if mode is None and not manual and enabled and not occupied:
                was_banking = ours and ac_state == "heat" and (d.get("request") or {}).get("policy") == "banking"
                b = cf.banking(e.is_state("input_boolean.comfort_banking", "on"), temp, was_banking, soc,
                               e.num("input_number.comfort_banking_target"),
                               e.num("input_number.comfort_banking_min_battery_soc"))
                if b is not None:
                    mode, target, why = "heat", b[0], b[1]
                    req_policy, req_sources = "banking", ["pv"]  # solar only, never battery or grid
            if manual:
                mode, why = None, "manual run: left alone"
            if not enabled:
                mode, why = None, "climate control is off"
            sp = None
            if mode is not None and target is not None:
                sp = cf.setpoint(target, e.num(f"input_number.comfort_offset_{key}", 0.0) or 0.0,
                                 cs.attributes if cs is not None else {})
            grant = d.get("grant") or {}
            ok = cf.granted(grant, now)
            grace = self.grace_over(key, ok or not ours, now)
            current_sp = ((d.get("start") or {}).get("settings") or {}).get("temperature")
            act = cf.climate_action(enabled, ours, is_on, ac_state, mode, ok, grace, current_sp, sp)
            action = {"stop": "load_stop_climate", "start": "load_start_climate", "reset": "load_start_climate"}.get(act or "")
            self.requests.append((key, d, {"controller": "comfort", "want": mode is not None, "mode": mode, "setpoint": sp,
                                           "ceiling": req_ceiling, "sources": req_sources, "policy": req_policy,
                                           "reason": why}))
            if act == "stop":
                self.planned.append((key, action, {"key": key, "by": "comfort", "reason": why if mode is None
                                                   else f"grant {grant.get('state', 'missing')}"}, False))
            elif act is not None:
                self.planned.append((key, action, {"key": key, "by": "comfort", "hvac_mode": mode, "temperature": sp,
                                                   "reason": ("re-set " if act == "reset" else "") + f"{pol.name}: {why}"},
                                     False))
            rooms[key] = {"temp": None if temp is None else round(temp, 2), "ac": ac_state, "by": by,
                          "want": mode is not None, "mode": mode, "setpoint": sp, "grant": grant.get("state"),
                          "reason": why, "action": action}
        local = self.local(now)
        start_ts = cf.day_start_ts(local, dt_util.get_default_time_zone())
        fallback = e.num(e.outdoor, 12.0) or 12.0
        projected = {}
        for key in ROOMS:
            t = self.room_temp(key)
            if t is not None:
                k = (self.k.get(key) or {}).get("k", cooling.K_DEFAULT)
                projected[key] = round(cooling.project(k, t, now, start_ts, self.tout_fc, fallback), 2)
        ann = cf.announcement(local, len(ROOMS), occupied, enabled, pol, projected)
        fc_min = [v for t, v in self.tout_fc if now <= t <= start_ts]
        self.state = sum(1 for r in rooms.values() if r["want"])
        self.attributes = {"policy": pol.name, "occupied": occupied, "enabled": enabled, "rooms": rooms, "updated": iso(now),
                           **ann, "projected_08h": projected, "cooling_k": self.k,
                           "outdoor_forecast_min": min(fc_min) if fc_min else None}

    def act(self, now: float) -> None:
        """At most ONE start (AC off -> on) per cycle: parallel starts would each pass the safe-start budget check of
        load_start_climate before the others are registered (five starts in one cycle in the live test of 2026-12-08)."""
        rooms = self.attributes.get("rooms") or {}
        started, keep = False, []
        for p in self.planned:
            r = rooms.get(p[0]) or {}
            is_start = p[1] == "load_start_climate" and r.get("ac") in ("off", "unavailable", "unknown")
            if is_start and started:
                r["action"] = f"{p[1]} (waiting: one start per cycle)"
                continue
            if is_start and now - self.last_cmd.get(p[0], 0) >= RETRY_S and self.engine.acting(self.name):
                started = True
            keep.append(p)
        self.planned = keep
        super().act(now)

    def compare(self, now: float, theirs: State) -> None:
        their_rooms = theirs.attributes.get("rooms") or {}
        fields: dict[str, tuple] = {}
        for key, r in (self.attributes.get("rooms") or {}).items():
            t = their_rooms.get(key) or {}
            fields[f"{key}.want"] = (r["want"], t.get("want"), 0)
            fields[f"{key}.mode"] = (r["mode"], t.get("mode"), 0)
            fields[f"{key}.setpoint"] = (r["setpoint"], t.get("setpoint"), 0)
            fields[f"{key}.action"] = (r["action"], _strip_waiting(t.get("action")), 0)
        fields["forecast_total_kwh"] = (self.attributes.get("forecast_total_kwh"), theirs.attributes.get("forecast_total_kwh"),
                                        0.01)
        self.shadow.compare(now, fields)


# ------------------------------------------------------------------------------------------------------------------- pool
PUMP = "switch.back_garden_pool_pump_power"
HP = "climate.pool_heat_pump"


class PoolController(_Controller):
    name = "pool"
    pyscript_entity = "sensor.pool_controller"

    def __init__(self, engine: Engine) -> None:
        super().__init__(engine)
        self.smoother = pool.TempSmoother()
        self.circ: dict[str, Any] = {}
        self.circ_h: float | None = None

    async def refresh_run_time(self, now: float) -> None:
        """Pump run time in the circulation day (08:00-08:00 local) from the recorder, cached 5 min."""
        start_local = pool.circulation_day_start(self.local(now))
        if self.circ.get("start") != start_local or now - self.circ.get("at", 0) > 300:
            changes = await self.engine.state_changes(PUMP, start_local, dt_util.utc_from_timestamp(now))
            if changes is None:
                return
            closed, open_since = pool.on_seconds(changes, start_local)
            self.circ = {"start": start_local, "at": now, "closed": closed,
                         "open": None if open_since is None else open_since.timestamp()}
        total = self.circ["closed"] + ((now - self.circ["open"]) if self.circ["open"] else 0.0)
        ps = self.hass.states.get(PUMP)
        if ps is not None and ps.state == "on" and not self.circ["open"] and ps.last_changed.timestamp() > self.circ["at"]:
            total += now - ps.last_changed.timestamp()
        self.circ_h = total / 3600

    def step(self, now: float) -> None:
        e = self.engine
        enabled = e.is_state("input_boolean.pool_controller_enabled", "on")
        pd, hd = e.load_data("pool_pump"), e.load_data("pool_heat_pump")
        ps = self.hass.states.get(PUMP)
        pump_on = ps is not None and ps.state == "on"
        pump_on_s = (now - ps.last_changed.timestamp()) if pump_on and ps is not None else 0.0
        hs = e.state(HP)
        hp_on = hs not in (None, "off", "unavailable", "unknown")
        pump_by = (pd.get("start") or {}).get("by") if pump_on else None
        hp_by = (hd.get("start") or {}).get("by") if hp_on else None
        dev = pool.Devices(pump_on=pump_on, pump_on_s=pump_on_s, pump_ours=pump_on and pump_by == "pool",
                           pump_manual=pump_by == "manual", hp_on=hp_on, hp_ours=hp_on and hp_by == "pool",
                           hp_manual=hp_by == "manual",
                           hp_setpoint=((hd.get("start") or {}).get("settings") or {}).get("temperature"))
        run_h = self.circ_h or 0.0
        min_h = e.num("input_number.pool_pump_minimum_daily_run_time", 0.0) or 0.0
        circ = pool.circulation(self.local(now), run_h, min_h)
        ceiling = e.num("input_number.pool_price_ceiling")
        heat_sources = SOURCES.get(e.state("input_select.pool_heat_sources") or "", ["pv"])
        circ_sources = SOURCES.get(e.state("input_select.pool_circulation_sources") or "", ["pv"])
        heating_allowed = e.is_state("input_boolean.pool_heating", "on")
        temp = self.smoother.update(now, pump_on_s, e.num("sensor.pool_temperature"),
                                    hs not in (None, "unavailable", "unknown"))
        hp_policy = (hd.get("request") or {}).get("policy") if dev.hp_ours else None
        soc = e.num("sensor.batteries_state_of_capacity")
        want, policy, sp, why = pool.heat_want(heating_allowed, e.num("input_number.pool_heat_target"), temp, hp_policy,
                                               e.is_state("input_boolean.pool_banking", "on"),
                                               e.num("input_number.pool_banking_target"),
                                               e.num("input_number.pool_banking_min_battery_soc"), soc)
        if not enabled:
            want, policy, sp, why = False, None, None, "pool control is off"
        heat_srcs = ["pv"] if policy == "banking" else heat_sources
        heat_ceiling = 1.0 if policy == "banking" else ceiling
        h_granted, p_granted = cf.granted(hd.get("grant"), now), cf.granted(pd.get("grant"), now)
        preq = pool.pump_request(enabled, circ, min_h, run_h, want, policy, h_granted or dev.hp_ours, ceiling, heat_ceiling,
                                 heat_srcs, circ_sources, e.is_state("input_boolean.pool_pump_solar", "on"), dev.pump_manual)
        hreq = {"controller": "pool", "want": want and not dev.hp_manual, "mode": "heat" if want else None, "setpoint": sp,
                "policy": policy, "ceiling": heat_ceiling if want else None, "sources": heat_srcs if want else None,
                "reason": "manual run: left alone" if dev.hp_manual else why}
        p_grace = self.grace_over("pool_pump", p_granted or not dev.pump_ours, now)
        h_grace = self.grace_over("pool_heat_pump", h_granted or not dev.hp_ours, now)
        acts = pool.actions(enabled, dev, preq["want"], p_granted, p_grace, want, h_granted, h_grace, sp)
        self.requests = [("pool_pump", pd, preq), ("pool_heat_pump", hd, hreq)]
        self.planned = []
        for device, script, urgent in acts:
            if urgent:
                data = {"reason": "SAFETY: pool pump not running"}
            elif script == "pool_pump_stop":
                data = {"reason": preq["reason"] if not preq["want"]
                        else "grant " + str((pd.get("grant") or {}).get("state", "missing"))}
            elif script == "pool_pump_start":
                data = {"reason": f"{preq.get('policy')}: {preq['reason']}"}
            elif script == "pool_heat_stop":
                data = {"reason": why if not want else "grant " + str((hd.get("grant") or {}).get("state", "missing"))}
            else:  # pool_heat_start: a start, or the re-set at the heating <-> banking hand-over
                data = {"target": sp, "reason": ("re-set: " if dev.hp_on else "") + why}
            self.planned.append((device, script, data, urgent))
        ann = pool.announcement(self.local(now), min_h, circ_sources, heat_sources, heating_allowed, enabled)
        self.state = "heating" if (pump_on and hp_on) else ("circulating" if pump_on else "off")
        self.attributes = {
            "enabled": enabled, "pump_on": pump_on, "pump_on_min": round(pump_on_s / 60, 1), "pump_by": pump_by,
            "heat_pump": hs, "heat_pump_by": hp_by, "pool_temperature": None if temp is None else round(temp, 2),
            "temperature_samples": len(self.smoother.samples), "battery_soc": soc, "run_today_h": round(run_h, 2),
            "minimum_h": min_h, "hours_left_today": round(circ.left_h, 2), "must_run": circ.must_run,
            "pump_request": preq, "heat_request": hreq, "pump_grant": (pd.get("grant") or {}).get("state"),
            "heat_grant": (hd.get("grant") or {}).get("state"), "actions": [a[1] for a in acts], "updated": iso(now), **ann,
        }

    def compare(self, now: float, theirs: State) -> None:
        a, t = self.attributes, theirs.attributes
        tp, th = t.get("pump_request") or {}, t.get("heat_request") or {}
        self.shadow.compare(now, {
            "pump_want": (a["pump_request"]["want"], tp.get("want"), 0),
            "pump_policy": (a["pump_request"].get("policy"), tp.get("policy"), 0),
            "heat_want": (a["heat_request"]["want"], th.get("want"), 0),
            "heat_policy": (a["heat_request"]["policy"], th.get("policy"), 0),
            "heat_setpoint": (a["heat_request"]["setpoint"], th.get("setpoint"), 0),
            "actions": (a["actions"], t.get("actions"), 0),
            "must_run": (a["must_run"], t.get("must_run"), 0),
            "run_today_h": (a["run_today_h"], t.get("run_today_h"), 0.05),
            "forecast_total_kwh": (a["forecast_total_kwh"], t.get("forecast_total_kwh"), 0.01),
        })


# ------------------------------------------------------------------------------------------------------------------ solar
BASE_SENSORS = ["sensor.house_load", "sensor.ac_total_power", "sensor.pool_pump_power", "sensor.pool_heat_pump_mains_power"]
PV_DC = "sensor.inverters_input_power"
CUTOFF = "number.batteries_grid_charge_cutoff_soc"
CHARGE_POWER = "number.batteries_grid_charge_maximum_power"
CORRECTION = "input_number.solar_forecast_correction"
SET_S = 840  # the battery settings change at most every 14 min


class SolarController(_Controller):
    name = "solar"
    pyscript_entity = "sensor.solar_controller"

    def __init__(self, engine: Engine, comfort: ComfortController, pool_: PoolController) -> None:
        super().__init__(engine)
        self.comfort, self.pool = comfort, pool_
        self.base: list[float] | None = None
        self.mean: list[float] | None = None
        self.profiles_at = 0.0
        self.correction: dict | None = None
        self.last_own: float | None = None
        self.last_set = 0.0
        self.last_power_set = 0.0

    def pyscript_fresh(self, now: float) -> bool:
        s = self.hass.states.get(self.pyscript_entity)
        return s is not None and now - s.last_updated.timestamp() < 1200

    async def refresh_profiles(self, now: float) -> None:
        """Hourly: baseline (house load minus managed loads, median) and mean house load per local hour, last 7 days."""
        if self.base is not None and now - self.profiles_at < 3600:
            return
        end = dt_util.utc_from_timestamp(now)
        stats = await self.engine.statistics(end - timedelta(days=7), end, BASE_SENSORS)
        if stats is None:
            return
        tz = dt_util.get_default_time_zone()
        self.base = solar.baseline_profile(stats, BASE_SENSORS[0], BASE_SENSORS[1:], tz)
        self.mean = solar.mean_profile(stats.get(BASE_SENSORS[0], []), tz)
        self.profiles_at = now

    def plan_inputs(self, now: float, load: list[float]) -> solar.PlanInputs:
        e = self.engine
        return solar.PlanInputs(
            now=now, tz=dt_util.get_default_time_zone(), load=load, soc=e.num("sensor.batteries_state_of_capacity"),
            capacity_kwh=(e.num("sensor.batteries_rated_capacity", 6900) or 6900) / 1000,
            eod_soc=e.num("number.batteries_end_of_discharge_soc", 5.0) or 0.0,
            max_power_kw=(e.num("number.batteries_maximum_discharging_power", 3500) or 3500) / 1000,
            round_trip=e.num("input_number.battery_round_trip_efficiency", 0.95) or 0.95,
            price_vazio=e.num("input_number.price_vazio_eur_kwh", 0.1099) or 0.0,
            price_fora_vazio=e.num("input_number.price_fora_vazio_eur_kwh", 0.1899) or 0.0,
            price_surplus=e.num("input_number.price_surplus_eur_kwh", 0.06) or 0.0,
            pv_confidence=e.num("input_number.solar_pv_confidence", 0.8) or 0.0,
            forecast_correction=e.num("input_number.solar_forecast_correction", 1.0) or 1.0,
            forecast_today_kwh=e.num("sensor.energy_production_today"),
            forecast_tomorrow_kwh=e.num("sensor.energy_production_tomorrow"),
            forecast_today_remaining_kwh=e.num("sensor.energy_production_today_remaining"),
            min_target=e.num("input_number.solar_min_target_soc", 20) or 0.0,
            max_target=e.num("input_number.solar_max_target_soc", 100) or 100.0)

    def step(self, now: float) -> None:
        if self.base is None or self.mean is None:
            return
        e = self.engine
        day = solar.battery_day(self.local(now)).isoformat()
        ann, who = solar.sum_announcements(day, {"comfort_controller": self.comfort.attributes,
                                                 "pool_controller": self.pool.attributes})
        if who:
            load = [self.base[h] + ann[h] for h in range(24)]
            load_src = "baseline + " + ", ".join(who)
        else:
            load, load_src = self.mean, "7-day mean house load (no announcements)"
        p = self.plan_inputs(now, load)
        target, info = solar.plan(p)
        hours = range(solar.DAY_START_H, solar.DAY_END_H)
        info.update(load_source=load_src, baseline_day_kwh=round(sum(self.base[h] for h in hours), 1),
                    announced_day_kwh=round(sum(ann[h] for h in hours), 1))
        power = None
        if target is not None:
            power = solar.charge_power_w(self.local(now), target, info.get("soc_now") or 0, info.get("soc_expected_22h") or 0,
                                         p.capacity_kwh, p.round_trip ** 0.5, e.num("input_number.solar_max_charge_power", 1000)
                                         or 1000)
        self.state = None if target is None else round(target)
        self.attributes = dict(info, charge_power_planned_w=power, cutoff_now=e.num(CUTOFF),
                               charge_power_now_w=e.num(CHARGE_POWER), updated=iso(now),
                               forecast_correction_shadow=self.correction)

    def act(self, now: float) -> None:
        """Live: the grid-charge cutoff (when off by >= 1 %) and charge power (>= 50 W), each at most every 14 min."""
        a, e = self.attributes, self.engine
        acting = e.acting(self.name)
        target, power = self.state, a.get("charge_power_planned_w")
        cut, pw = e.num(CUTOFF), e.num(CHARGE_POWER)
        commanded = power_cmd = None
        if acting and target is not None and cut is not None and abs(cut - target) >= 1 and now - self.last_set >= SET_S:
            self.last_set = now
            e.call("number", "set_value", {"entity_id": CUTOFF, "value": target})
            commanded = target
            _LOGGER.info("Solar: grid charge cutoff %s -> %s %% (%s)", cut, target, a.get("battery_day"))
        if acting and power is not None and pw is not None and abs(pw - power) >= 50 and now - self.last_power_set >= SET_S:
            self.last_power_set = now
            e.call("number", "set_value", {"entity_id": CHARGE_POWER, "value": power})
            power_cmd = power
            _LOGGER.info("Solar: grid charge power %s -> %s W", pw, power)
        if a:
            a.update(act=acting, commanded=commanded, charge_power_commanded=power_cmd)

    def apply_correction(self) -> None:
        """Live, at 23:49:30: set the day's forecast correction (pyscript did this at 23:50)."""
        new = (self.correction or {}).get("would_set")
        if new is None:
            _LOGGER.info("Solar: forecast correction not updated (%s)", self.correction)
            return
        self.engine.call("input_number", "set_value", {"entity_id": CORRECTION, "value": new})
        _LOGGER.info("Solar: forecast correction %s -> %s (actual %s kWh)", self.correction["old"], new,
                     self.correction["actual_kwh"])

    def compare(self, now: float, theirs: State) -> None:
        a, t = self.attributes, theirs.attributes
        if not a or a.get("battery_day") is None:
            return
        self.shadow.compare(now, {
            "target_soc": (a.get("target_soc"), t.get("target_soc"), 0.5),
            "charge_power_planned_w": (a.get("charge_power_planned_w"), t.get("charge_power_planned_w"), 0),
            "baseline_day_kwh": (a.get("baseline_day_kwh"), t.get("baseline_day_kwh"), 0.05),
            "announced_day_kwh": (a.get("announced_day_kwh"), t.get("announced_day_kwh"), 0.05),
        })

    async def compute_correction(self, now: float) -> None:
        """At 23:49:30 local: the forecast correction pyscript sets at 23:50 (0.7 old + 0.3 actual/forecast)."""
        local = self.local(now)
        start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        stats = await self.engine.statistics(dt_util.as_utc(start), dt_util.utc_from_timestamp(now), [PV_DC])
        if stats is None:
            return
        actual = sum(float(r["mean"]) for r in stats.get(PV_DC, []) if r.get("mean") is not None) / 1000
        old = self.engine.num("input_number.solar_forecast_correction", 1.0) or 1.0
        new = solar.updated_correction(old, actual, self.engine.num("sensor.energy_production_today"))
        self.correction = {"day": local.date().isoformat(), "actual_kwh": round(actual, 2), "old": old,
                           "would_set": None if new is None else round(new, 3)}

    def compare_correction(self, now: float) -> None:
        if not self.correction or self.correction["day"] != self.local(now).date().isoformat():
            return
        expected = self.correction["would_set"]
        expected = self.correction["old"] if expected is None else expected
        self.shadow.compare(now, {"forecast_correction": (expected, self.engine.num("input_number.solar_forecast_correction"),
                                                          0.0005)})


# ---------------------------------------------------------------------------------------------------------------- nowcast
class NowcastController(_Controller):
    name = "pv_nowcast"
    pyscript_entity = "sensor.pv_expected_next_interval_wh"

    def __init__(self, engine: Engine) -> None:
        super().__init__(engine)
        self.model = Nowcast()

    def step(self, now: float) -> None:
        r = self.model.update(now, self.engine.num(PV_DC))
        self.state = r["next_interval_wh"]
        self.attributes = {**r, "last_valid": None if r["last_valid"] is None else iso(r["last_valid"]),
                           "interval_start": iso(r["interval_start"]), "updated": iso(now)}

    def compare(self, now: float, theirs: State) -> None:
        try:
            their_next = float(theirs.state)
        except (TypeError, ValueError):
            return
        ours = self.state
        clearness = self.engine.num("sensor.pv_clearness")
        self.shadow.compare(now, {
            "next_interval_wh": (ours, their_next, max(10.0, 0.05 * their_next)),
            "clearness": (self.attributes.get("clearness"), clearness, 0.03),
        })
