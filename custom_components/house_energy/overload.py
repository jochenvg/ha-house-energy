"""Grid overload protection.

Always measures when the grid power and current roles are set (the threshold also feeds the supply stack and the start
budget). It acts only when the parameter `overload_enabled` is on:
  level 1 (import current > threshold for the delay): shed one step at a time (automation-started loads first, then
    manual), wait until the shed load's power dropped or the level cleared (max 2 min), repeat (max 10 steps);
  level 2 (> level 2 threshold for its delay): every mains device and running load off at once, grid charging stopped;
  blind (no grid current or power): bars every load at once; after the blind-shed time still blind, sheds
    automation-started loads (2 minutes apart); the bar is cleared after the blind-clear time of readings;
  every 5 minutes: lifts the bars older than the bar time (never restarts anything) and reconciles.
The owners restore what a level 2 cut: a mains device with `after_overload` restore / restore_and_force_off, and the
grid-charge permission.
Every record goes through the load states.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import GRID_CHARGE_KEY, NOT_AVAILABLE
from .loads import Bar
from .logic import overload as ov
from .logic import tou

if TYPE_CHECKING:
    from .engine import Engine

_LOGGER = logging.getLogger(__name__)
LOG = "Grid overload protection"
STEP_WAIT_S = 120
BLIND_STEP_S = 120
EMERGENCY_SETTLE_S = 20
TICK_S = 300
OWNER_CHARGE_WAIT_S = 30
MAINS_WAIT_S = 20
REPORT_WAIT_S = 180
SETTLE_S = 60
TRIES = 3


class Overload:
    def __init__(self, engine: Engine) -> None:
        self.e = engine
        self.hass = engine.hass
        self.current: float | None = None
        self.thr: dict = {}
        self.soc_ok = False
        self.level1 = self.level2 = self.blind = False
        self.plan: dict = {"auto": {}, "manual": {}}
        self.running = 0
        self._since: dict[str, float | None] = {"level1": None, "level2": None, "blind": None, "seeing": None}
        self._fired: dict[str, bool] = {"blind_shed": False, "blind_clear": False}
        self._tasks: dict[str, asyncio.Task] = {}
        self._running: set[str] = set()
        self.recent: deque[dict] = deque(maxlen=30)
        self._unsub: list[Callable[[], None]] = []
        self.listeners: list[Callable[[], None]] = []
        self._sig: tuple | None = None

    # ---- configuration
    @property
    def measures(self) -> bool:
        return bool(self.e.role("grid_current") and self.e.role("grid_power"))

    @property
    def live(self) -> bool:
        return self.measures and bool(self.e.p.overload_enabled)

    def limits(self) -> ov.Limits:
        p = self.e.p
        return ov.Limits(contracted_w=p.contracted_power_w, reserve_occupied_w=p.overload_reserve_occupied_w,
                         reserve_vacant_w=p.overload_reserve_vacant_w, nominal_v=p.nominal_voltage,
                         default_pf=p.default_power_factor, min_pf=p.min_power_factor, cap_a=p.overload_level1_cap_a)

    def headroom(self) -> tuple[float | None, float | None, float, float] | None:
        """(import current, level 1 threshold, volts, power factor) for the start budget; None when not measured."""
        if not self.measures or not self.thr:
            return None
        return self.current, self.thr.get("state"), self.thr["volts"], self.thr["power_factor"]

    # ---- lifecycle
    @callback
    def start(self) -> None:
        if not self.measures:
            return
        self._unsub += [async_track_time_interval(self.hass, self._second, timedelta(seconds=1)),
                        async_track_time_interval(self.hass, self._tick, timedelta(seconds=TICK_S)),
                        self.e.loads.listen(self._record_changed)]
        self.evaluate()
        if self.live:
            self.hass.async_create_task(self._tick())

    @callback
    def stop(self) -> None:
        while self._unsub:
            self._unsub.pop()()
        for t in self._tasks.values():
            t.cancel()
        self._tasks.clear()
        self._running.clear()

    # ---- shed items and helpers
    def items(self) -> list[ov.ShedItem]:
        out = []
        for k, d in self.e.devices.items():
            if d.role != "load":
                continue
            grid = k == GRID_CHARGE_KEY
            out.append(ov.ShedItem(k, int(self.e.p.grid_charge_shed_step) if grid else d.shed_step, d.entity,
                                   d.power_sensor, self.e.loads.get(k).start.by not in (None, "", "manual"), grid))
        return out

    def _num(self, eid: str, default: float | None = None) -> float | None:
        return ov.num(self.e.st(eid), default)

    def _record(self, action: str, why: str, ok: bool | None, result: str) -> None:
        self.recent.appendleft({"at": dt_util.now().isoformat(timespec="seconds"), "action": action, "why": why,
                                "ok": ok, "result": result})

    def _discharge_period(self, local: datetime) -> dict:
        return tou.period(self.e.rattrs("battery_tou_periods"), local, self.e.p.day_start_hour, self.e.p.day_end_hour)

    # ---- evaluation
    @callback
    def _second(self, _now: datetime | None = None) -> None:
        self.evaluate()

    @callback
    def evaluate(self) -> None:
        try:
            self._evaluate(self.e.now())
        except Exception:
            _LOGGER.exception("Overload evaluation failed")
        sig = (self.current, self.level1, self.level2, self.blind, self.thr.get("state"), self.soc_ok, self.running)
        if sig != self._sig:  # entities update when something they show changed, not every second
            self._sig = sig
            for f in self.listeners:
                f()

    def _evaluate(self, now: float) -> None:
        e, p = self.e, self.e.p
        self.current = ov.import_current(e.rstate("grid_current"), e.rstate("grid_power"))
        self.blind = self.current is None
        self.soc_ok = ov.soc_ok(e.rstate("battery_soc"), self._floor(), self.soc_ok, p.overload_soc_on_margin,
                                p.overload_soc_off_margin)
        local = dt_util.now()
        self.thr = ov.threshold(
            limits=self.limits(), voltage=e.rstate("grid_voltage"), current=e.rstate("grid_current"),
            apparent=e.rstate("grid_apparent_power"), power_factor=e.rstate("grid_power_factor"),
            grid_power=e.rstate("grid_power"), occupied=e.house.occupied(), batt_power=e.rstate("battery_power"),
            max_discharge=self._max_discharge(), soc_is_ok=self.soc_ok,
            discharge_period=self._discharge_period(local)["sign"] == "-")
        cur = self.current or 0.0
        was1, was2 = self.level1, self.level2
        self.level1 = self._held("level1", cur > self.thr["state"], now, p.overload_level1_delay_s)
        self.level2 = self._held("level2", cur > p.overload_level2_a, now, p.overload_level2_delay_s)
        items = self.items()
        self.plan = ov.shed_plan(items, e.st, bool(self.thr.get("grid_charging")))
        self.running = ov.running_count(items, e.st)
        if self.blind:
            if self._since["blind"] is None:
                self._since["blind"] = now
                self._since["seeing"] = None
                self._fired["blind_shed"] = self._fired["blind_clear"] = False
                self._on_blind(True)
            elif not self._fired["blind_shed"] and now - self._since["blind"] >= p.overload_blind_shed_s:
                self._fired["blind_shed"] = True
                self._start("blind_run", self._blind_run, "blind for too long")
        else:
            if self._since["blind"] is not None:
                self._since["blind"] = None
                self._since["seeing"] = now
            if self._since["seeing"] is not None and not self._fired["blind_clear"] \
                    and now - self._since["seeing"] >= p.overload_blind_clear_s:
                self._fired["blind_clear"] = True
                self._on_blind(False)
        if self.level2 and not was2:
            self._start("emergency", self._emergency_stop, f"level 2 at {self.current} A")
        if self.level1 and not was1:
            self._start("level1", self._level1_run, f"level 1 at {self.current} A > {self.thr['state']} A")

    def _floor(self) -> float | None:
        return self.e.rnum("battery_end_of_discharge", float(self.e.p.battery_end_of_discharge_pct))

    def _max_discharge(self) -> float | None:
        return self.e.rnum("battery_max_discharge_power", float(self.e.p.battery_max_discharge_kw) * 1000)

    def _held(self, name: str, cond: bool, now: float, delay: float) -> bool:
        """delay_on: true once the condition held for `delay` seconds; false at once when it does not hold."""
        if not cond:
            self._since[name] = None
            return False
        if self._since[name] is None:
            self._since[name] = now
        return now - self._since[name] >= delay  # type: ignore[operator]

    # ---- actions
    def _start(self, name: str, fn: Callable[[], Any], why: str) -> None:
        if not self.live:
            self._record(name, why, ok=None, result="not acting (overload protection is off)")
            return
        if name in self._running:
            return  # one run at a time (marked before the task starts: it may run its first steps immediately)
        self._running.add(name)

        async def run() -> None:
            try:
                await fn()
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception("Overload %s failed", name)
            finally:
                self._running.discard(name)

        self._tasks[name] = self.hass.async_create_background_task(run(), f"house_energy overload {name}")

    def _t_until(self, now: datetime) -> str:
        return (now + timedelta(seconds=self.e.p.overload_bar_s)).isoformat()

    async def shed(self, key: str, level: str, step: int, reason: str) -> bool:
        """Switch one load off via its control entity (3 tries), record the shed and bar it from restarting."""
        x = self.e.executor
        d = self.e.devices.get(key)
        ctrl = d.entity if d else ""
        dom = ctrl.split(".")[0] if ctrl else ""
        if dom not in ("climate", "switch", "input_boolean", "fan"):
            _LOGGER.error("Overload: %s has no usable control entity (%r)", key, ctrl)
            self._record("shed", f"{key}: {reason}", ok=False, result="no usable control entity")
            return False
        for _ in range(TRIES):
            await x.call(dom, "turn_off", {"entity_id": ctrl})
            if await x.wait(lambda: self.e.st(ctrl) == "off", 20):
                break
        off_ok = self.e.st(ctrl) == "off"
        now = dt_util.now()
        t_now = now.isoformat()
        L = self.e.loads  # noqa: N806
        L.patch(key, "overload", state="shed" if off_ok else "shed_failed", level=level, step=int(step), at=t_now,
                method="control", verified_at=t_now if off_ok else None, released_at=None)
        L.set_bar(key, "overload", Bar(since=t_now, until=self._t_until(now), reason=reason))
        if off_ok:
            L.patch(key, "start", by=None, off_at=t_now)
        await x.log(LOG, f"Level {level} step {step}: {key} {'switched off' if off_ok else 'did NOT switch off'} "
                    f"({reason}); barred.")
        self._record("shed", f"{key}: {reason}", ok=off_ok, result="switched off" if off_ok else "did NOT switch off")
        _LOGGER.warning("Overload: level %s step %s shed %s: %s (%s)", level, step, key,
                        "off" if off_ok else "did NOT switch off", reason)
        if not off_ok:
            await x.notify("Grid overload protection: shed failed",
                           f"{key} ({ctrl}) did not switch off after {TRIES} attempts.", f"house_energy_shed_failed_{key}")
        return off_ok

    async def _level1_run(self) -> None:
        x = self.e.executor
        for _ in range(10):
            if not self.level1:
                return
            pick = self.plan["auto"] or self.plan["manual"]
            cls = "automation-started" if self.plan["auto"] else "manual"
            cur, thr = self.current, self.thr.get("state")
            if not pick:
                await x.notify("Grid overload protection: nothing left to shed",
                               f"Level 1: {cur} A above {thr} A and no managed load is running.",
                               "house_energy_nothing_to_shed")
                self._record("level1", f"{cur} A > {thr} A", ok=False, result="nothing left to shed")
                return
            for k in pick["keys"]:
                await self.shed(k, "1", pick["step"], f"level 1: {cur} A > {thr} A ({cls})")
            power = list(pick["power"])

            def settled(power: list[str] = power) -> bool:
                return not self.level1 or (len(power) > 0 and all((self._num(q, 0.0) or 0.0) <= 100 for q in power))
            await x.wait(settled, STEP_WAIT_S)

    async def _blind_run(self) -> None:
        for _ in range(10):
            if not self.blind:
                return
            pick = self.plan["auto"]
            if not pick:
                self._record("blind run", "grid meter unavailable", ok=True, result="no automation-started load left")
                return
            for k in pick["keys"]:
                await self.shed(k, "blind", pick["step"], "grid meter unavailable for too long")
            await asyncio.sleep(BLIND_STEP_S)

    def _mains_of(self, key: str) -> list[str]:
        from .logic.devices import requirements  # noqa: PLC0415

        return [r for r in requirements(self.e.devices, key) if self.e.devices[r].role == "mains"]

    async def _emergency_stop(self) -> None:
        x, e = self.e.executor, self.e
        cur = self.current
        now = dt_util.now()
        t_now = now.isoformat()
        mains_eids = [d.entity for d in e.devices.values() if d.role == "mains"]
        climates, switches, keys, mains_on = [], [], [], {}
        for k, d in e.devices.items():
            if d.role != "load":
                continue
            on = (e.st(d.entity) or "unknown") not in ov.OFF
            own_mains = self._mains_of(k)
            mains_on[k] = any(e.st(e.devices[m].entity) == "on" for m in own_mains)
            if on and d.entity.startswith("climate."):
                climates.append(d.entity)
            elif on:
                switches.append(d.entity)
            if own_mains or on:
                keys.append(k)
        jobs = []
        by_domain: dict[str, list[str]] = {}
        for q in mains_eids + switches:
            by_domain.setdefault(q.split(".")[0], []).append(q)
        for dom, ids in by_domain.items():
            jobs.append(x.call(dom, "turn_off", {"entity_id": ids}))
        if climates:
            jobs.append(x.call("climate", "turn_off", {"entity_id": climates}))
        stop_btn = e.role("battery_stop_charge")
        if stop_btn and (e.rstate("battery_forcible_state") or "unknown").lower() not in (
                "stopped", "idle", "off", *NOT_AVAILABLE):
            jobs.append(x.call("button", "press", {"entity_id": stop_btn}))
        await asyncio.gather(*jobs)
        for k in keys:
            e.loads.patch(k, "overload", state="shed", level=2, step=0, at=t_now,
                          method="both" if self._mains_of(k) else "control", verified_at=None, released_at=None,
                          mains_was_on=mains_on.get(k, False))
            e.loads.set_bar(k, "overload", Bar(since=t_now, until=self._t_until(now),
                                               reason=f"level 2 emergency stop at {cur} A"))
            e.loads.patch(k, "start", by=None, off_at=t_now)
        await asyncio.sleep(EMERGENCY_SETTLE_S)
        still_on = [q for q in mains_eids + switches + climates if e.st(q) != "off"]
        _LOGGER.error("Overload LEVEL 2 emergency stop at %s A: mains off %s, commanded off %s; still on after %s s: %s",
                      cur, mains_eids, climates + switches, EMERGENCY_SETTLE_S, still_on)
        await x.log(LOG, f"LEVEL 2 emergency stop at {cur} A: mains off {mains_eids}, commanded off "
                    f"{climates + switches}; still on after {EMERGENCY_SETTLE_S} s: {still_on}.")
        await x.notify("Grid overload protection: LEVEL 2 emergency stop",
                       f"Grid import reached {cur} A. Mains off: {', '.join(mains_eids)}. Commanded off: "
                       f"{', '.join(climates + switches)}. Still on: {', '.join(still_on) or 'none'}. "
                       "Loads are barred; nothing is restored automatically except what is configured.",
                       "house_energy_overload_level2")
        self._record("level2", f"{cur} A", ok=not still_on, result=f"still on: {still_on}" if still_on else "all off")

    def _on_blind(self, blind: bool) -> None:
        if self.live:
            self._blind_bars(blind)

    def _blind_bars(self, blind: bool) -> list[str]:
        todo = [k for k, d in self.e.devices.items() if d.role == "load"
                and (("overload_blind" in self.e.loads.get(k).bars) != blind)]
        for k in todo:
            self.e.loads.set_bar(k, "overload_blind", Bar(since=dt_util.now().isoformat(), until=None,
                                                          reason="grid meter unavailable") if blind else None)
        if todo:
            self.hass.async_create_task(self.e.executor.log(LOG, f"Blind bar {'set' if blind else 'cleared'} on {todo}"))
            self._record("blind bar", "grid meter unavailable" if blind else "readings back", ok=True,
                         result=f"{'set' if blind else 'cleared'} on {todo}")
        return todo

    def lift_bars(self) -> list[str]:
        now = dt_util.now()
        expired = []
        for k in list(self.e.devices):
            b = self.e.loads.get(k).bars.get("overload")
            until = dt_util.parse_datetime(str(b.until or "")) if b else None
            if until is not None and until <= now:
                expired.append(k)
        for k in expired:
            self.e.loads.set_bar(k, "overload", None)
            self.e.loads.patch(k, "overload", state="released", released_at=now.isoformat())
            self.hass.async_create_task(self.e.executor.log(LOG, f"Bar lifted on {k}. Nothing restarted."))
            self._record("lift bar", k, ok=True, result="bar lifted (nothing restarted)")
        return expired

    async def _tick(self, _now: datetime | None = None) -> None:
        if not self.live:
            return
        try:
            self.lift_bars()
            if self.level1:
                self._start("level1", self._level1_run, "reconcile: level 1 on")
            if self.blind:
                self._blind_bars(True)
            elif self._since["seeing"] is None or self.e.now() - self._since["seeing"] >= self.e.p.overload_blind_clear_s:
                self._blind_bars(False)
        except Exception:
            _LOGGER.exception("Overload tick failed")
        self._owners()

    # ---- the owners
    @callback
    def _record_changed(self, _key: str) -> None:
        self._owners()

    def _owners(self) -> None:
        if not self.live:
            return
        try:
            if self.charge_owner_due():
                self._start("owner_grid_charge", self._charge_owner, "restore grid-charge permission")
            for m in self.mains_owners_due():
                self._start(f"owner_mains_{m}", lambda m=m: self._mains_owner(m), f"restore mains {m}")
        except Exception:
            _LOGGER.exception("Overload owners check failed")

    @staticmethod
    def _restored_since_shed(restored_at: Any, shed_at: Any) -> bool:
        r = dt_util.parse_datetime(str(restored_at or ""))
        s = dt_util.parse_datetime(str(shed_at or ""))
        return r is not None and s is not None and r >= s

    def _charge_rule(self) -> tuple[bool, bool, float | None, float, float | None]:
        discharge_ok_p = self._discharge_period(dt_util.now())
        volts = ov.num(self.thr.get("volts"), float(self.e.p.nominal_voltage)) or float(self.e.p.nominal_voltage)
        power_eid = self.e.role("battery_grid_charge_power")
        charge_w = (self._num(power_eid, 1000.0) if power_eid else None) or self.e.settings.num("solar_max_charge_power")
        charge_a = charge_w / volts
        cur, thr = self.current, self.thr.get("state")
        room = cur is not None and thr is not None and cur + charge_a <= thr - 2
        discharge_ok = discharge_ok_p["sign"] == "-" and discharge_ok_p["into"] >= 5 and discharge_ok_p["left"] >= 5
        return discharge_ok, room, cur, charge_a, thr

    def charge_owner_due(self) -> bool:
        d = self.e.devices.get(GRID_CHARGE_KEY)
        if d is None:
            return False
        ls = self.e.loads.get(GRID_CHARGE_KEY)
        o = ls.overload
        was_shed = o.state == "released" and o.at is not None and not self._restored_since_shed(ls.owner.restored_at, o.at)
        if not (self.e.st(d.entity) == "off" and was_shed):
            return False
        discharge_ok, room, *_ = self._charge_rule()
        return discharge_ok or room

    async def _charge_owner(self) -> None:
        x, d = self.e.executor, self.e.devices[GRID_CHARGE_KEY]
        if not self.charge_owner_due():
            return
        discharge_ok, _room, cur, charge_a, thr = self._charge_rule()
        g = x.gate(GRID_CHARGE_KEY, "overload_owner", "restore grid-charge permission after overload release")
        if not g["allowed"]:
            self._record("owner grid charge", "release", ok=False, result=f"still barred: {g.get('bars')}")
            return
        await x.call(d.entity.split(".")[0], "turn_on", {"entity_id": d.entity})
        await x.wait(lambda: self.e.st(d.entity) == "on", OWNER_CHARGE_WAIT_S)
        rule = "discharge period" if discharge_ok else \
            f"room ({round(cur or 0, 1)} A + {round(charge_a, 1)} A <= {round(thr or 0, 1)} - 2 A)"
        self.e.loads.patch(GRID_CHARGE_KEY, "owner", restored_at=dt_util.now().isoformat(),
                           switch_on=self.e.st(d.entity) == "on", rule=rule)
        await x.log("Grid-charge owner", f"Grid-charge permission restored ({rule}); switch is {self.e.st(d.entity)}.")
        self._record("owner grid charge", rule, ok=self.e.st(d.entity) == "on", result=f"switch {self.e.st(d.entity)}")

    def _dependents_to_restore(self, mains_key: str) -> list[str]:
        out = []
        for k, d in self.e.devices.items():
            ls = self.e.loads.get(k)
            o = ls.overload
            if d.role == "load" and mains_key in d.requires and o.state == "released" and str(o.level) == "2" \
                    and o.mains_was_on is True and o.at is not None \
                    and not self._restored_since_shed(ls.owner.restored_at, o.at):
                out.append(k)
        return out

    def mains_owners_due(self) -> list[str]:
        return [k for k, m in self.e.devices.items()
                if m.role == "mains" and m.after_overload in ("restore", "restore_and_force_off")
                and self.e.st(m.entity) == "off" and self._dependents_to_restore(k)]

    async def _mains_owner(self, mains_key: str) -> None:
        x, e = self.e.executor, self.e
        m = e.devices[mains_key]
        deps = self._dependents_to_restore(mains_key)
        if not deps or e.st(m.entity) != "off":
            return
        for k in deps:  # a bar on any dependent keeps the mains off
            g = x.gate(k, "overload_owner", "restore mains after overload release", register=False)
            if not g["allowed"]:
                self._record(f"owner mains {mains_key}", "release", ok=False, result=f"still barred: {g.get('bars')}")
                return
        await x.call(m.entity.split(".")[0], "turn_on", {"entity_id": m.entity})
        await x.wait(lambda: e.st(m.entity) == "on", MAINS_WAIT_S)
        resumed_any = False
        for k in deps:
            d = e.devices[k]
            await x.wait(lambda d=d: (e.st(d.entity) or "unknown") not in NOT_AVAILABLE, REPORT_WAIT_S)
        await asyncio.sleep(SETTLE_S)
        for k in deps:
            d = e.devices[k]
            resumed = (e.st(d.entity) or "unknown") not in ov.OFF
            if resumed and m.after_overload == "restore_and_force_off":
                resumed_any = True
                for _ in range(TRIES):
                    await x.call(d.entity.split(".")[0], "turn_off", {"entity_id": d.entity})
                    if await x.wait(lambda d=d: e.st(d.entity) == "off", 20):
                        break
            e.loads.patch(k, "owner", restored_at=dt_util.now().isoformat(), mains_on=e.st(m.entity) == "on",
                          resumed_and_forced_off=resumed and m.after_overload == "restore_and_force_off")
        await x.log("Mains owner", f"{m.name} restored after overload release ({'on' if e.st(m.entity) == 'on' else 'NOT on'});"
                    f" dependents {'had resumed and were forced off' if resumed_any else 'stayed off'}.")
        self._record(f"owner mains {mains_key}", "release", ok=e.st(m.entity) == "on",
                     result=f"mains {e.st(m.entity)}, resumed {resumed_any}")

    # ---- for the sensors
    def summary(self) -> dict:
        return {"enabled": self.live, "current_a": self.current, "threshold_a": self.thr.get("state"),
                "threshold": self.thr, "battery_soc_ok": self.soc_ok, "level1": self.level1, "level2": self.level2,
                "blind": self.blind, "plan": self.plan, "running": self.running,
                "tasks": sorted(self._running), "recent_actions": list(self.recent)}
