"""The controllers: comfort (climate loads), schedule (timed and thermal loads) and the PV nowcast.

Each reads settings, roles and the devices' states, decides with the pure logic (`step`) and publishes its decision. `act`
then writes the requests into the load states and hands the planned commands to the executor (skipped while the master
`act` setting or the controller's own switch is off). The battery planner is in solar.py.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .const import NOT_AVAILABLE, OFF_STATES
from .loads import Grant
from .logic import comfort as cf
from .logic import cooling, schedule
from .logic import devices as dv
from .logic.balance import iso
from .logic.nowcast import Nowcast

if TYPE_CHECKING:
    from .engine import Engine

_LOGGER = logging.getLogger(__name__)


def granted_now(g: Grant | None, now: float) -> bool:
    """A grant that says granted and has not run out."""
    if g is None or g.state != "granted" or not g.until:
        return False
    until = dt_util.parse_datetime(g.until)
    return until is not None and until.timestamp() > now


class Controller:
    name = ""

    def __init__(self, engine: Engine) -> None:
        self.e = engine
        self.hass = engine.hass
        self.state: Any = None
        self.attributes: dict[str, Any] = {}
        self.ungranted_since: dict[str, float] = {}
        self.last_cmd: dict[str, float] = {}
        self.requests: list[tuple[str, dict]] = []  # (device key, request) written when changed
        self.planned: list[tuple[str, str, dict, bool]] = []  # (device key, start | stop, data, urgent)
        self.held: dict[str, str] = {}  # device key -> why a planned command waits (minimum run / off time)

    def hold_reason(self, key: str, action: str, urgent: bool, now: float) -> str | None:
        """Why a planned command waits: a load started or stopped by a controller keeps its minimum run time and its
        minimum off time (compressors). Safety stops (urgent) never wait."""
        if urgent:
            return None
        s = self.e.settings
        st = self.e.loads.get(key).start
        if action == "stop" and f"{key}.min_run_min" in s.defs:
            at = dt_util.parse_datetime(st.on_at or "")
            left = (at.timestamp() + s.num(f"{key}.min_run_min") * 60 - now) if at else 0
            if left > 0:
                return f"minimum run time, {left / 60:.0f} min left"
        elif action == "start" and f"{key}.min_off_min" in s.defs:
            at = dt_util.parse_datetime(st.off_at or "")
            left = (at.timestamp() + s.num(f"{key}.min_off_min") * 60 - now) if at else 0
            if left > 0:
                return f"minimum off time, {left / 60:.0f} min left"
        return None

    def apply_holds(self, now: float) -> None:
        """Drop the planned commands that must wait, and say so where the decision is shown."""
        keep, held = [], {}
        for item in self.planned:
            why = self.hold_reason(item[0], item[1], item[3], now)
            if why:
                held[item[0]] = f"{item[1]} waits: {why}"
            else:
                keep.append(item)
        self.planned, self.held = keep, held
        for key, msg in held.items():
            for group in ("rooms", "devices"):
                ent = (self.attributes.get(group) or {}).get(key)
                if ent is not None:
                    ent["action"] = msg

    def act(self, now: float) -> None:
        """Write the requests; carry out the planned commands (not repeated within command_retry_s unless urgent)."""
        for key, req in self.requests:
            self.e.loads.set_request(key, **req, at=iso(now))
        acting = self.e.acting(self.name)
        done = []
        for key, action, data, urgent in self.planned:
            if acting and (urgent or now - self.last_cmd.get(key, 0) >= self.e.p.command_retry_s):
                self.last_cmd[key] = now
                self.e.executor.submit(action, key, **data)
                _LOGGER.info("%s %s: %s %s", self.name.capitalize(), key, action, data)
                done.append(f"{action} {key}")
        self.attributes.update(act=acting, commanded=done, held=self.held)

    def grace_over(self, key: str, ok: bool, now: float) -> bool:
        if ok:
            self.ungranted_since.pop(key, None)
            return False
        self.ungranted_since.setdefault(key, now)
        return now - self.ungranted_since[key] >= self.e.p.grant_grace_s

    def local(self, now: float) -> datetime:
        return dt_util.as_local(dt_util.utc_from_timestamp(now))


# ---------------------------------------------------------------------------------------------------------------- comfort
class ComfortController(Controller):
    name = "comfort"

    def __init__(self, engine: Engine) -> None:
        super().__init__(engine)
        self.k: dict[str, dict] = {}
        self.tout_fc: list[tuple[float, float]] = []
        self.model_at = 0.0

    def rooms(self) -> list:
        return [d for d in self.e.devices.values() if d.kind == "climate"]

    def room_temp(self, d: dv.Device) -> float | None:
        vals = [v for v in (self.e.num(x) for x in d.temperature_sensors) if v is not None]
        return sum(vals) / len(vals) if vals else None

    def policy(self, occupied: bool) -> cf.Policy:
        p = "occupied" if occupied else "vacant"
        s = self.e.settings
        return cf.Policy(name=p, heat=s.on(f"comfort_{p}_heating"), cool=s.on(f"comfort_{p}_cooling"),
                         heat_target=s.num(f"comfort_{p}_heat_target"), cool_target=s.num(f"comfort_{p}_cool_target"),
                         ceiling=s.num(f"comfort_{p}_price_ceiling"), sources=s.sources(f"comfort_{p}_sources"),
                         hyst=float(self.e.p.hysteresis_c))

    def _idle_sensors(self, d: dv.Device) -> list[str]:
        return [x for x in (d.power_sensor, d.shared_power_sensor) if x]

    async def refresh_model(self, now: float) -> None:
        """Hourly: learn the cooling rate k per room (7 days of statistics) and read the hourly forecast."""
        if now - self.model_at < 3600:
            return
        e = self.e
        rooms = {d.key: list(d.temperature_sensors) for d in self.rooms()}
        power = {d.key: self._idle_sensors(d) for d in self.rooms()}
        outdoor = e.role("outdoor_temperature")
        if outdoor and rooms:
            end = dt_util.utc_from_timestamp(now)
            ids = [outdoor] + sorted({x for v in rooms.values() for x in v} | {x for v in power.values() for x in v})
            stats = await e.statistics(end - timedelta(days=7), end, ids)
            if stats is None:
                return
            p = e.p
            self.k = cooling.learn_k(stats, outdoor, rooms, power, dt_util.get_default_time_zone(),
                                     float(p.cooling_rate_default), float(p.idle_power_w), int(p.night_start_hour),
                                     int(p.night_end_hour))
        weather = e.role("weather")
        if weather:
            try:
                resp = await self.hass.services.async_call("weather", "get_forecasts",
                                                           {"entity_id": weather, "type": "hourly"}, blocking=True,
                                                           return_response=True)
                fc = (resp or {}).get(weather, {}).get("forecast", [])
                self.tout_fc = [((f["datetime"] if isinstance(f["datetime"], datetime)
                                  else datetime.fromisoformat(f["datetime"])).timestamp(), float(f["temperature"]))
                                for f in fc if f.get("temperature") is not None]
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Comfort: no hourly forecast (%s %s)", type(err).__name__, err)
        self.model_at = now

    def step(self, now: float) -> None:
        e, s, p = self.e, self.e.settings, self.e.p
        occupied = e.house.occupied()
        pol = self.policy(occupied)
        enabled = s.on("comfort_enabled")
        soc = e.rnum("battery_soc")
        rooms = {}
        self.requests, self.planned = [], []
        devs = self.rooms()
        for d in devs:
            ls = e.loads.get(d.key)
            cs = self.hass.states.get(d.entity)
            ac_state = cs.state if cs is not None else "unavailable"
            if e.unreachable(d):  # no decision while its integration is away: the request and the run stay as they were
                rooms[d.key] = {"temp": None, "ac": ac_state, "by": ls.start.by, "want": ls.request.want,
                                "mode": ls.request.mode, "setpoint": ls.request.setpoint, "policy": ls.request.policy,
                                "sources": ls.request.sources, "grant": ls.grant.state if ls.grant else None,
                                "reason": "device unavailable: no decision", "action": None}
                continue
            is_on = ac_state not in OFF_STATES
            by = ls.start.by
            manual = is_on and by == "manual"
            ours = is_on and by == self.name
            temp = self.room_temp(d)
            mode, target, why = cf.demand(pol, temp, ac_state if ours else None)
            req_policy, req_sources, req_ceiling = pol.name, pol.sources, pol.ceiling
            if mode is None and not manual and enabled and not occupied:
                was_banking = ours and ac_state == "heat" and ls.request.policy == "banking"
                b = cf.banking(s.on("comfort_banking"), temp, was_banking, soc, s.num("comfort_banking_target"),
                               s.num("comfort_banking_min_battery_soc"), pol.hyst)
                if b is not None:
                    mode, target, why = "heat", b[0], b[1]
                    # solar only, or the battery above the banking minimum too; never grid
                    req_policy, req_sources = "banking", (["pv", "battery"] if s.on("comfort_banking_use_battery") else ["pv"])
            if manual:
                mode, why = None, "manual run: left alone"
            if not enabled:
                mode, why = None, "comfort control is off"
            sp = None
            if mode is not None and target is not None:
                sp = cf.setpoint(target, s.num(f"{d.key}.setpoint_offset"), cs.attributes if cs is not None else {})
            ok = granted_now(ls.grant, now)
            grace = self.grace_over(d.key, ok or not ours, now)
            current_sp = ls.start.settings.get("temperature")
            act = cf.climate_action(enabled, ours, is_on, ac_state, mode, ok, grace, current_sp, sp)
            self.requests.append((d.key, {"controller": self.name, "want": mode is not None, "mode": mode, "setpoint": sp,
                                          "ceiling": req_ceiling, "sources": req_sources, "policy": req_policy,
                                          "reason": why}))
            gstate = ls.grant.state if ls.grant else "missing"
            if act == "stop":
                self.planned.append((d.key, "stop", {"by": self.name, "reason": why if mode is None
                                                     else f"grant {gstate}"}, False))
            elif act is not None:
                self.planned.append((d.key, "start", {"by": self.name, "mode": mode, "temperature": sp,
                                                      "reason": ("re-set " if act == "reset" else "") + f"{pol.name}: {why}"},
                                     False))
            rooms[d.key] = {"temp": None if temp is None else round(temp, 2), "ac": ac_state, "by": by,
                            "want": mode is not None, "mode": mode, "setpoint": sp,
                            "policy": req_policy if mode is not None else None,
                            "sources": req_sources if mode is not None else None,
                            "grant": ls.grant.state if ls.grant else None, "reason": why, "action": act}
        local = self.local(now)
        tz = dt_util.get_default_time_zone()
        start_ts = cf.day_start_ts(local, tz, int(p.day_start_hour))
        outdoor = e.rnum("outdoor_temperature")
        projected = {}
        if outdoor is not None or self.tout_fc:
            for d in devs:
                t = self.room_temp(d)
                if t is not None:
                    k = (self.k.get(d.key) or {}).get("k", float(p.cooling_rate_default))
                    projected[d.key] = round(cooling.project(k, t, now, start_ts, self.tout_fc,
                                                             outdoor if outdoor is not None else 12.0), 2)
        ann = cf.announcement(local, len(devs), occupied, enabled, pol, projected, int(p.day_start_hour),
                              e.solar_hours(now), float(p.comfort_avg_kw_per_room), float(p.comfort_vacant_run_kw),
                              int(p.comfort_vacant_run_hours))
        fc_min = [v for t, v in self.tout_fc if now <= t <= start_ts]
        self.state = sum(1 for r in rooms.values() if r["want"])
        self.attributes = {"policy": pol.name, "occupied": occupied, "enabled": enabled, "rooms": rooms,
                           "updated": iso(now), **ann, "projected_at_day_start": projected, "cooling_k": self.k,
                           "outdoor_forecast_min": min(fc_min) if fc_min else None}
        self.apply_holds(now)

    def act(self, now: float) -> None:
        """At most ONE start (off -> on) per cycle: parallel starts would each pass the start budget before the others
        are registered."""
        rooms = self.attributes.get("rooms") or {}
        started, keep = False, []
        for p in self.planned:
            r = rooms.get(p[0]) or {}
            is_start = p[1] == "start" and r.get("ac") in OFF_STATES
            if is_start and started:
                r["action"] = "start (waiting: one start per cycle)"
                continue
            if is_start and now - self.last_cmd.get(p[0], 0) >= self.e.p.command_retry_s and self.e.acting(self.name):
                started = True
            keep.append(p)
        self.planned = keep
        super().act(now)


# ------------------------------------------------------------------------------------------------------------- schedule
class ScheduleController(Controller):
    """Timed loads (minimum run time per day) and thermal loads (heat to a target), interlocked through `requires`."""

    name = "schedule"

    def __init__(self, engine: Engine) -> None:
        super().__init__(engine)
        self.smoothers: dict[str, schedule.TempSmoother] = {}
        self.circ: dict[str, dict[str, Any]] = {}
        self.run_h: dict[str, float] = {}

    def _kind(self, kind: str) -> list[dv.Device]:
        return [d for d in self.e.devices.values() if d.kind == kind]

    async def refresh_run_time(self, now: float) -> None:
        """Run time of each timed load in the day (from the recorder, cached 5 min)."""
        e = self.e
        start_local = schedule.day_start_of(self.local(now), int(e.p.day_start_hour))
        for d in self._kind("timed"):
            c = self.circ.get(d.key) or {}
            if c.get("start") != start_local or now - c.get("at", 0) > 300:
                changes = await e.state_changes(d.entity, start_local, dt_util.utc_from_timestamp(now))
                if changes is None:
                    continue
                if d.power_sensor and any(st in NOT_AVAILABLE for _, st in changes):
                    pch = await e.state_changes(d.power_sensor, start_local, dt_util.utc_from_timestamp(now))
                    if pch is not None:
                        changes = schedule.effective_changes(changes, pch, float(e.p.running_power_w))
                closed, open_since = schedule.on_seconds(changes, start_local)
                c = self.circ[d.key] = {"start": start_local, "at": now, "closed": closed,
                                        "open": None if open_since is None else open_since.timestamp()}
            if not c:
                continue
            total = c["closed"] + ((now - c["open"]) if c["open"] else 0.0)
            ps = self.hass.states.get(d.entity)
            if ps is not None and ps.state == "on" and not c["open"] and ps.last_changed.timestamp() > c["at"]:
                total += now - ps.last_changed.timestamp()
            self.run_h[d.key] = total / 3600

    def _on_s(self, d: dv.Device, now: float) -> float:
        st = self.hass.states.get(d.entity)
        return (now - st.last_changed.timestamp()) if st is not None and st.state == "on" else 0.0

    def _step_thermal(self, now: float, enabled: bool, soc: float | None) -> dict[str, dict]:
        e, s, p = self.e, self.e.settings, self.e.p
        out = {}
        for d in self._kind("thermal"):
            ls = e.loads.get(d.key)
            if e.unreachable(d):  # no decision while its integration is away
                r = ls.request
                req = {"controller": self.name, "want": r.want, "mode": r.mode, "setpoint": r.setpoint,
                       "policy": r.policy, "ceiling": r.ceiling, "sources": r.sources, "reason": "device unavailable: no decision"}
                out[d.key] = {"kind": "thermal", "on": e.is_on(d), "by": ls.start.by, "temperature": None, "samples": 0,
                              "request": req, "grant": ls.grant.state if ls.grant else None, "action": None,
                              "ready": False, "granted": granted_now(ls.grant, now), "ours": False,
                              "srcs": r.sources or [], "ceiling": r.ceiling}
                continue
            on = e.is_on(d)
            by = ls.start.by if on else None
            ours, manual = on and by == self.name, by == "manual"
            req_loads = [e.devices[r] for r in dv.requirements(e.devices, d.key) if e.devices[r].role == "load"]
            running = all(e.is_on(r) for r in req_loads)
            ready_s = min((self._on_s(r, now) for r in req_loads), default=1e9) if running else 0.0
            ready = running and all(self._on_s(r, now) >= r.ready_after_s for r in req_loads)
            vals = [v for v in (e.num(x) for x in d.temperature_sensors) if v is not None]
            sm = self.smoothers.setdefault(d.key, schedule.TempSmoother(float(p.temp_trust_s), float(p.temp_average_s),
                                                                         float(p.temp_keep_s)))
            temp = sm.update(now, ready_s, sum(vals) / len(vals) if vals else None,
                             (e.st(d.entity) or "unavailable") not in NOT_AVAILABLE)
            want, policy, sp, why = schedule.heat_want(
                s.on(f"{d.key}.allowed"), s.num(f"{d.key}.target"), temp, ls.request.policy if ours else None,
                s.on(f"{d.key}.banking"), s.num(f"{d.key}.banking_target"), s.num(f"{d.key}.banking_min_battery_soc"),
                soc, float(p.hysteresis_c))
            if not enabled:
                want, policy, sp, why = False, None, None, "scheduled control is off"
            if policy == "banking":
                srcs = ["pv", "battery"] if s.on(f"{d.key}.banking_use_battery") else ["pv"]
            else:
                srcs = s.sources(f"{d.key}.sources")
            ceiling = 1.0 if policy == "banking" else s.num(f"{d.key}.price_ceiling")
            granted = granted_now(ls.grant, now)
            grace = self.grace_over(d.key, granted or not ours, now)
            unsafe = on and not running
            act = None
            if unsafe:  # SAFETY: a required load stopped: stop at once, even a manual run
                act = "stop"
                self.planned.append((d.key, "stop", {"by": self.name, "reason": "SAFETY: a required load is not running",
                                                     "force": True}, True))
            else:
                act = schedule.thermal_action(enabled, on, ours, manual, want and not manual, granted, grace, ready,
                                              ls.start.settings.get("temperature"), sp)
                if act == "stop":
                    self.planned.append((d.key, "stop", {"by": self.name, "reason": why if not want
                                                         else f"grant {ls.grant.state if ls.grant else 'missing'}"}, False))
                elif act in ("start", "reset"):
                    self.planned.append((d.key, "start", {"by": self.name, "mode": "heat", "temperature": sp,
                                                          "reason": ("re-set: " if act == "reset" else "") + why}, False))
            req = {"controller": self.name, "want": want and not manual, "mode": "heat" if want else None,
                   "setpoint": sp, "policy": policy, "ceiling": ceiling if want else None,
                   "sources": srcs if want else None, "reason": "manual run: left alone" if manual else why}
            self.requests.append((d.key, req))
            out[d.key] = {"kind": "thermal", "on": on, "by": by, "temperature": None if temp is None else round(temp, 2),
                          "samples": len(sm.samples), "request": req, "grant": ls.grant.state if ls.grant else None,
                          "action": act, "ready": ready, "granted": granted, "ours": ours, "srcs": srcs,
                          "ceiling": ceiling}
        return out

    def _step_timed(self, now: float, enabled: bool, thermal: dict[str, dict]) -> dict[str, dict]:
        e, s, p = self.e, self.e.settings, self.e.p
        out = {}
        local = self.local(now)
        for d in self._kind("timed"):
            ls = e.loads.get(d.key)
            if e.unreachable(d):  # no decision while its integration is away
                out[d.key] = {"kind": "timed", "on": e.is_on(d), "by": ls.start.by,
                              "run_today_h": round(self.run_h.get(d.key, 0.0), 2),
                              "minimum_h": s.num(f"{d.key}.minimum_run_h"), "hours_left_today": None, "must_run": False,
                              "request": {"want": ls.request.want, "reason": "device unavailable: no decision"},
                              "grant": ls.grant.state if ls.grant else None, "action": None}
                continue
            on = e.is_on(d)
            by = ls.start.by if on else None
            ours, manual = on and by == self.name, by == "manual"
            run_h = self.run_h.get(d.key, 0.0)
            min_h = s.num(f"{d.key}.minimum_run_h")
            circ = schedule.circulation(local, run_h, min_h, int(p.day_start_hour), float(p.must_run_margin_h))
            deps = [k for k, t in thermal.items() if d.key in dv.requirements(e.devices, k)]
            wanting = [k for k in deps if thermal[k]["request"]["want"]]
            first = thermal[wanting[0]] if wanting else None
            srcs = s.sources(f"{d.key}.sources")
            req = schedule.timed_request(
                enabled, circ, min_h, run_h, bool(wanting), first["request"]["policy"] if first else None,
                any(thermal[k]["granted"] or thermal[k]["ours"] for k in wanting),
                s.num(f"{d.key}.price_ceiling"), first["ceiling"] if first else None, first["srcs"] if first else [],
                srcs, s.on(f"{d.key}.extra_on_solar"), manual)
            req["controller"] = self.name
            granted = granted_now(ls.grant, now)
            grace = self.grace_over(d.key, granted or not ours, now)
            act = schedule.timed_action(enabled, on, ours, manual, req["want"], granted, grace)
            if act == "stop":
                self.planned.append((d.key, "stop", {"by": self.name, "reason": req["reason"] if not req["want"]
                                                     else f"grant {ls.grant.state if ls.grant else 'missing'}"}, False))
            elif act == "start":
                self.planned.append((d.key, "start", {"by": self.name, "reason": f"{req.get('policy')}: {req['reason']}"},
                                     False))
            self.requests.append((d.key, {k: v for k, v in req.items() if k in (
                "controller", "want", "policy", "ceiling", "sources", "reason")}))
            out[d.key] = {"kind": "timed", "on": on, "by": by, "run_today_h": round(run_h, 2), "minimum_h": min_h,
                          "hours_left_today": round(circ.left_h, 2), "must_run": circ.must_run, "request": req,
                          "grant": ls.grant.state if ls.grant else None, "action": act}
        return out

    def step(self, now: float) -> None:
        e, s = self.e, self.e.settings
        enabled = s.on("schedule_enabled")
        self.requests, self.planned = [], []
        soc = e.rnum("battery_soc")
        thermal = self._step_thermal(now, enabled, soc)
        timed = self._step_timed(now, enabled, thermal)
        devs = {**{k: {x: y for x, y in v.items() if x not in ("granted", "ours", "srcs", "ceiling")}
                   for k, v in thermal.items()}, **timed}
        timed_plan = [(s.num(f"{d.key}.minimum_run_h"), d.run_w / 1000, s.sources(f"{d.key}.sources") == ["pv"])
                      for d in self._kind("timed")]
        thermal_plan = []
        for d in self._kind("thermal"):
            if s.on(f"{d.key}.allowed"):
                req_kw = sum(e.devices[r].run_w for r in dv.requirements(e.devices, d.key)
                             if e.devices[r].role == "load") / 1000
                thermal_plan.append((d.run_w / 1000, s.sources(f"{d.key}.sources") == ["pv"], req_kw))
        ann = schedule.announcement(self.local(now), int(e.p.day_start_hour), enabled, timed_plan, thermal_plan,
                                    e.solar_hours(now))
        self.state = sum(1 for v in devs.values() if v.get("on"))
        self.attributes = {"enabled": enabled, "devices": devs, "battery_soc": soc, "updated": iso(now),
                           "actions": [f"{p[1]} {p[0]}" for p in self.planned], **ann}
        self.apply_holds(now)


# ---------------------------------------------------------------------------------------------------------------- nowcast
class NowcastController(Controller):
    name = "nowcast"

    def __init__(self, engine: Engine) -> None:
        super().__init__(engine)
        self.model: Nowcast | None = None

    def step(self, now: float) -> None:
        site = self.e.pv_site()
        if self.model is None or self.model.site != site:
            self.model = Nowcast(site=site)
        r = self.model.update(now, self.e.rnum("pv_power"))
        self.state = r["next_interval_wh"]
        self.attributes = {**r, "last_valid": None if r["last_valid"] is None else iso(r["last_valid"]),
                           "interval_start": iso(r["interval_start"]), "updated": iso(now)}
