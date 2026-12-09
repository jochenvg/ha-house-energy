"""Grid overload protection (formerly packages/overload.yaml, battery_grid_charge_owner.yaml, bedroom_4_mains_owner.yaml).

Option "overload":
- off: the YAML runs; nothing here.
- shadow: the YAML runs and acts. This computes the same values (import current, level 1 threshold, battery SOC ok, levels,
  blind, shed plan) from the same inputs, compares them with the YAML entities and logs what it would do; it writes nothing.
- live: the YAML is gone. This publishes the same entity ids and does what the automation and its scripts did:
  level 1 (import current > threshold for 15 s): shed one step at a time (automation-started loads first, then manual),
    wait until the shed load's power dropped or the level cleared (max 2 min), repeat (max 10 steps);
  level 2 (> level 2 threshold for 5 s): all managed mains and running loads off at once, grid charging stopped;
  blind (no grid current or power): bars every load at once; after 5 minutes still blind, sheds automation-started loads
    (2 minutes apart); the bar is cleared after 5 minutes of readings;
  every 5 minutes: lifts the bars older than 1 hour (never restarts anything) and reconciles.
  The owners: battery grid charge (restores the grid-charge permission after a release, in a discharge period or with
  room) and the Bedroom 4 AC mains (restores a mains cut by level 2; forces the AC off if it resumed by itself).
Every write goes through the load records (load_state_set events), as the scripts did.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import Event, EventStateChangedData, callback
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.util import dt as dt_util

from . import const as c
from .logic import overload as ov

if TYPE_CHECKING:
    from .engine import Engine

_LOGGER = logging.getLogger(__name__)

CURRENT = "sensor.grid_shelly_energy_meter_current"
POWER = "sensor.grid_shelly_energy_meter_power"
VOLTAGE = "sensor.grid_shelly_energy_meter_voltage"
PF = "sensor.grid_shelly_energy_meter_power_factor"
APPARENT = "sensor.grid_shelly_energy_meter_apparent_power"
BATT_POWER = "sensor.batteries_charge_discharge_power"
MAX_DISCHARGE = "sensor.batteries_maximum_discharge_power"
EOD = "number.batteries_end_of_discharge_soc"
FORCIBLE = "sensor.batteries_forcible_charge"
STOP_FORCIBLE = "button.batteries_stop_forcible_charge"
CHARGE_POWER = "number.batteries_grid_charge_maximum_power"
INPUTS = [CURRENT, POWER, VOLTAGE, PF, APPARENT, BATT_POWER, MAX_DISCHARGE, c.SOC, EOD, c.TOU_PERIODS]
CAP = "input_number.overload_level1_cap_a"
LEVEL2 = "input_number.overload_level2_a"
LOG = "Grid overload protection"

# the YAML entities compared against in shadow mode
YAML = {"current": "sensor.overload_grid_import_current", "threshold": "sensor.overload_level1_threshold",
        "soc_ok": "binary_sensor.overload_battery_soc_ok", "level1": "binary_sensor.overload_level1",
        "level2": "binary_sensor.overload_level2", "blind": "binary_sensor.overload_blind",
        "plan": "sensor.overload_shed_plan"}

POLL_S = 1.0
TRY_S = 20
TRIES = 3
STEP_WAIT_S = 120
BLIND_STEP_S = 120
EMERGENCY_SETTLE_S = 20
TICK_S = 300
OWNER_CHARGE_WAIT_S = 30
MAINS_WAIT_S = 20
AC_REPORT_WAIT_S = 180
AC_SETTLE_S = 60


class Overload:
    def __init__(self, engine: Engine, mode: str) -> None:
        self.e = engine
        self.hass = engine.hass
        self.mode = mode if mode in ("shadow", "live") else "off"
        self.current: float | None = None
        self.thr: dict = {}
        self.soc_ok = False
        self.level1 = self.level2 = self.blind = False
        self.plan: dict = {"auto": {}, "manual": {}}
        self.running = 0
        self._since: dict[str, float | None] = {"level1": None, "level2": None, "blind": None, "seeing": None}
        self._fired: dict[str, bool] = {"blind_shed": False, "blind_clear": False}
        self._tasks: dict[str, asyncio.Task] = {}
        self.recent: deque[dict] = deque(maxlen=30)
        self.recent_changed = False
        self.compare: dict[str, Any] = {"checks": 0, "agree": 0, "differences": {}, "recent_differences": []}
        self._unsub: list[Callable[[], None]] = []
        self.listeners: list[Callable[[], None]] = []

    # ---- lifecycle
    @callback
    def start(self) -> None:
        if self.mode == "off":
            return
        if self.mode == "live":
            self._safe_thresholds()
        self._unsub += [
            async_track_state_change_event(self.hass, INPUTS + [self.e.occupancy], self._input_changed),
            async_track_time_interval(self.hass, self._second, timedelta(seconds=POLL_S)),
            async_track_time_interval(self.hass, self._tick, timedelta(seconds=TICK_S)),
        ]
        if self.mode == "live":
            self._unsub.append(async_track_state_change_event(
                self.hass, [c.LOAD_STATE.format("battery_grid_charge"), c.LOAD_STATE.format("bedroom_4_ac")],
                self._record_changed))
        self.evaluate()
        if self.mode == "live":  # as the YAML automations at start: reconcile and run the owners once
            self.hass.async_create_task(self._tick())

    @callback
    def stop(self) -> None:
        while self._unsub:
            self._unsub.pop()()
        for t in self._tasks.values():
            t.cancel()
        self._tasks.clear()

    def _safe_thresholds(self) -> None:
        """The YAML helpers had `initial`: a restart always restored 30 A / 32 A. Same here."""
        for key, eid in (("overload_level1_cap_a", CAP), ("overload_level2_a", LEVEL2)):
            from .settings import BY_KEY  # noqa: PLC0415

            default = BY_KEY[key].default
            if self.e.settings.own and self.e.num(eid) != default:
                _LOGGER.warning("Overload: %s reset to its safe value %s A at start (was %s)", key, default,
                                self.e.num(eid))
                self.e.settings.set(key, default)

    # ---- inputs
    def _st(self, eid: str) -> str | None:
        s = self.hass.states.get(eid)
        return None if s is None else s.state

    def _num(self, eid: str, default: float | None = None) -> float | None:
        return ov.num(self._st(eid), default)

    def records(self) -> dict[str, dict]:
        return {k: self.e.registry.data(k) for k in self.e.registry.keys}

    @callback
    def _input_changed(self, _event: Event[EventStateChangedData]) -> None:
        self.evaluate()

    @callback
    def _second(self, _now: datetime | None = None) -> None:
        self.evaluate()

    @callback
    def evaluate(self) -> None:
        try:
            self._evaluate(self.e.now())
        except Exception:
            _LOGGER.exception("Overload evaluation failed")
        for f in self.listeners:
            f()

    def _evaluate(self, now: float) -> None:
        self.current = ov.import_current(self._st(CURRENT), self._st(POWER))
        self.blind = self.current is None
        self.soc_ok = ov.soc_ok(self._st(c.SOC), self._st(EOD), self.soc_ok)
        local = dt_util.now()
        tou = ov.tou_period(self.e.attrs(c.TOU_PERIODS), local)
        self.thr = ov.threshold(
            voltage=self._st(VOLTAGE), current=self._st(CURRENT), apparent=self._st(APPARENT),
            power_factor=self._st(PF), grid_power=self._st(POWER), occupied=self._st(self.e.occupancy) != "off",
            batt_power=self._st(BATT_POWER), max_discharge=self._st(MAX_DISCHARGE), soc_is_ok=self.soc_ok,
            tou_discharge=tou["sign"] == "-", cap_a=self.e.num(CAP, 30.0) or 30.0)
        cur = self.current or 0.0
        cond1 = cur > self.thr["state"]
        cond2 = cur > (self.e.num(LEVEL2, 32.0) or 32.0)
        was1, was2, was_blind = self.level1, self.level2, self.blind
        self.level1 = self._held("level1", cond1, now, ov.LEVEL1_DELAY_S)
        self.level2 = self._held("level2", cond2, now, ov.LEVEL2_DELAY_S)
        records = self.records()
        self.plan = ov.shed_plan(records, self._st, bool(self.thr.get("grid_charging")))
        self.running = ov.running_count(records, self._st)
        # blind timing: since when blind / since when seeing again
        if self.blind:
            if self._since["blind"] is None:
                self._since["blind"] = now
                self._since["seeing"] = None
                self._fired["blind_shed"] = self._fired["blind_clear"] = False
                self._on_blind(True)
            elif not self._fired["blind_shed"] and now - self._since["blind"] >= ov.BLIND_SHED_S:
                self._fired["blind_shed"] = True
                self._start("blind_run", self._blind_run, "blind for 5 minutes")
        else:
            if self._since["blind"] is not None:
                self._since["blind"] = None
                self._since["seeing"] = now
            if self._since["seeing"] is not None and not self._fired["blind_clear"] \
                    and now - self._since["seeing"] >= ov.BLIND_CLEAR_S:
                self._fired["blind_clear"] = True
                self._on_blind(False)
        if self.level2 and not was2:
            self._start("emergency", self._emergency_stop, f"level 2 at {self.current} A")
        if self.level1 and not was1:
            self._start("level1", self._level1_run, f"level 1 at {self.current} A > {self.thr['state']} A")
        if self.mode == "shadow":
            self._compare(now)
        _ = was_blind

    def _held(self, name: str, cond: bool, now: float, delay: float) -> bool:
        """delay_on: true once the condition held for `delay` seconds; false at once when it does not hold."""
        if not cond:
            self._since[name] = None
            return False
        if self._since[name] is None:
            self._since[name] = now
        return now - self._since[name] >= delay  # type: ignore[operator]

    # ---- shadow: the same values as the YAML entities?
    def _compare(self, now: float) -> None:
        theirs = {k: self.hass.states.get(e) for k, e in YAML.items()}
        if any(s is None for s in theirs.values()):
            return
        diffs = {}
        t_cur = ov.num(theirs["current"].state)  # type: ignore[union-attr]
        if (t_cur is None) != (self.current is None) or (t_cur is not None and self.current is not None
                                                          and abs(t_cur - self.current) > 0.5):
            diffs["current"] = {"ours": self.current, "yaml": t_cur}
        t_thr = ov.num(theirs["threshold"].state)  # type: ignore[union-attr]
        if t_thr is None or abs(t_thr - self.thr["state"]) > 0.3:
            diffs["threshold"] = {"ours": self.thr["state"], "yaml": t_thr,
                                  "ours_attrs": {k: self.thr[k] for k in ("threshold_w", "spare_battery_w", "volts",
                                                                          "power_factor", "battery_may_discharge")},
                                  "yaml_attrs": {k: theirs["threshold"].attributes.get(k)  # type: ignore[union-attr]
                                                 for k in ("threshold_w", "spare_battery_w", "volts", "power_factor",
                                                           "battery_may_discharge")}}
        for k in ("soc_ok", "level1", "level2", "blind"):
            if (theirs[k].state == "on") != getattr(self, k):  # type: ignore[union-attr]
                diffs[k] = {"ours": getattr(self, k), "yaml": theirs[k].state}  # type: ignore[union-attr]
        t_plan = theirs["plan"].attributes.get("plan")  # type: ignore[union-attr]
        if isinstance(t_plan, str):
            t_plan = None
        if isinstance(t_plan, dict) and _plan_keys(t_plan) != _plan_keys(self.plan):
            diffs["plan"] = {"ours": self.plan, "yaml": t_plan}
        # once a second; values move with the meter, so count a difference only when it persists 10 s
        cm = self.compare
        cm["checks"] += 1
        pend = cm.setdefault("_pending", {})
        for k in list(pend):
            if k not in diffs:
                del pend[k]
        lasting = {k: v for k, v in diffs.items() if now - pend.setdefault(k, now) >= 10}
        if lasting:
            cm["differences"] = lasting
            sig = tuple(sorted(lasting))
            rd = cm["recent_differences"]
            if not rd or rd[-1]["fields"] != list(sig):
                rd.append({"at": dt_util.now().isoformat(timespec="seconds"), "fields": list(sig),
                           "detail": lasting})
                del rd[:-10]
                _LOGGER.info("Overload shadow: differs from the YAML in %s: %s", list(sig), lasting)
        else:
            cm["agree"] += 1
            cm["differences"] = {}

    # ---- actions
    def _start(self, name: str, fn: Callable[[], Any], why: str) -> None:
        if self.mode != "live":
            if self.mode == "shadow":
                _LOGGER.warning("Overload shadow: would start %s (%s)", name, why)
                self._note(name, why, ok=None, result="shadow: not acted")
            return
        t = self._tasks.get(name)
        if t is not None and not t.done():
            return  # mode: single, max_exceeded: silent

        async def run() -> None:
            try:
                await fn()
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception("Overload %s failed", name)

        self._tasks[name] = self.hass.async_create_background_task(run(), f"house_energy overload {name}")

    def _note(self, action: str, why: str, ok: bool | None, result: str) -> None:
        self.recent_changed = True
        self.recent.appendleft({"at": dt_util.now().isoformat(timespec="seconds"), "action": action, "why": why,
                                "ok": ok, "result": result})

    async def _call(self, domain: str, service: str, data: dict) -> bool:
        try:
            async with asyncio.timeout(30):
                await self.hass.services.async_call(domain, service, data, blocking=True)
            return True
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Overload call %s.%s %s failed: %s %s", domain, service, data, type(err).__name__, err)
            return False

    async def _wait(self, cond: Callable[[], bool], timeout: float) -> bool:
        end = asyncio.get_running_loop().time() + timeout
        while not cond():
            if asyncio.get_running_loop().time() >= end:
                return False
            await asyncio.sleep(POLL_S)
        return True

    def _write(self, key: str, patch: dict) -> None:
        self.e.write_load_state(key, patch, "overload", self.e.now())

    async def _log(self, message: str, name: str = LOG) -> None:
        await self._call("logbook", "log", {"name": name, "message": message})

    async def _notify(self, title: str, message: str, nid: str) -> None:
        await self._call("persistent_notification", "create", {"title": title, "message": message,
                                                                "notification_id": nid})

    async def shed(self, key: str, level: str, step: int, reason: str) -> bool:
        """overload_shed_load: switch one load off via its control link (3 tries), record the shed and a 1-hour bar."""
        d = self.e.registry.data(key)
        ctrl = (d.get("links") or {}).get("control") or ""
        dom = ctrl.split(".")[0] if ctrl else ""
        if dom not in ("climate", "switch"):
            _LOGGER.error("Overload: %s has no usable control link (%r)", key, ctrl)
            self._note("shed", f"{key}: {reason}", ok=False, result="no usable control link")
            return False
        for _ in range(TRIES):
            await self._call(dom, "turn_off", {"entity_id": ctrl})
            if await self._wait(lambda: self._st(ctrl) == "off", TRY_S):
                break
        off_ok = self._st(ctrl) == "off"
        now = dt_util.now()
        t_now, t_until = now.isoformat(), (now + timedelta(hours=1)).isoformat()
        self._write(key, {"overload": {"state": "shed" if off_ok else "shed_failed", "level": level, "step": int(step),
                                       "at": t_now, "method": "control", "verified_at": t_now if off_ok else None,
                                       "released_at": None},
                          "bars": {"overload": {"since": t_now, "until": t_until, "reason": reason}},
                          "start": ({"by": None, "off_at": t_now} if off_ok else {})})
        await self._log(f"Level {level} step {step}: {key} {'switched off' if off_ok else 'did NOT switch off'} "
                        f"({reason}); barred for 1 hour.")
        self._note("shed", f"{key}: {reason}", ok=off_ok, result="switched off" if off_ok else "did NOT switch off")
        _LOGGER.warning("Overload: level %s step %s shed %s: %s (%s)", level, step, key,
                        "off" if off_ok else "did NOT switch off", reason)
        if not off_ok:
            await self._notify("Grid overload protection: shed failed",
                               f"{key} ({ctrl}) did not switch off after 3 attempts.", f"overload_shed_failed_{key}")
        return off_ok

    async def _level1_run(self) -> None:
        for _ in range(10):
            if not self.level1:
                return
            pick = self.plan["auto"] or self.plan["manual"]
            cls = "automation-started" if self.plan["auto"] else "manual"
            cur, thr = self.current, self.thr.get("state")
            if not pick:
                await self._notify("Grid overload protection: nothing left to shed",
                                   f"Level 1: {cur} A above {thr} A and no managed load is running.",
                                   "overload_nothing_to_shed")
                self._note("level1", f"{cur} A > {thr} A", ok=False, result="nothing left to shed")
                return
            for k in pick["keys"]:
                await self.shed(k, "1", pick["step"], f"level 1: {cur} A > {thr} A ({cls})")
            power = list(pick["power"])

            def settled(power: list[str] = power) -> bool:
                return not self.level1 or (len(power) > 0
                                           and all((self._num(p, 0.0) or 0.0) <= 100 for p in power))
            await self._wait(settled, STEP_WAIT_S)

    async def _blind_run(self) -> None:
        for _ in range(10):
            if not self.blind:
                return
            pick = self.plan["auto"]
            if not pick:
                self._note("blind run", "grid meter unavailable", ok=True, result="no automation-started load left")
                return
            for k in pick["keys"]:
                await self.shed(k, "blind", pick["step"], "grid meter unavailable for more than 5 minutes")
            await asyncio.sleep(BLIND_STEP_S)

    async def _emergency_stop(self) -> None:
        cur = self.current
        now = dt_util.now()
        t_now, t_until = now.isoformat(), (now + timedelta(hours=1)).isoformat()
        mains, climates, switches, keys, mains_on = [], [], [], [], []
        for k, d in self.records().items():
            ln = d.get("links") or {}
            ctl, m = ln.get("control"), ln.get("mains")
            on = ctl is not None and (self._st(ctl) or "unknown") not in ov.OFF
            if m:
                mains.append(m)
                if self._st(m) == "on":
                    mains_on.append(k)
            if on and ctl.startswith("climate."):
                climates.append(ctl)
            if on and ctl.startswith("switch."):
                switches.append(ctl)
            if m or on:
                keys.append(k)
        jobs = []
        if mains + switches:
            jobs.append(self._call("switch", "turn_off", {"entity_id": mains + switches}))
        if climates:
            jobs.append(self._call("climate", "turn_off", {"entity_id": climates}))
        if (self._st(FORCIBLE) or "unknown") not in ("Stopped", "unavailable", "unknown"):
            jobs.append(self._call("button", "press", {"entity_id": STOP_FORCIBLE}))
        await asyncio.gather(*jobs)
        for k in keys:
            ln = self.e.registry.data(k).get("links") or {}
            self._write(k, {"overload": {"state": "shed", "level": 2, "step": 0, "at": t_now,
                                         "method": "both" if ln.get("mains") else "control", "verified_at": None,
                                         "released_at": None, "mains_was_on": k in mains_on},
                            "bars": {"overload": {"since": t_now, "until": t_until,
                                                  "reason": f"level 2 emergency stop at {cur} A"}},
                            "start": {"by": None, "off_at": t_now}})
        await asyncio.sleep(EMERGENCY_SETTLE_S)
        still_on = [x for x in mains + switches + climates if self._st(x) != "off"]
        _LOGGER.error("Overload LEVEL 2 emergency stop at %s A: mains off %s, commanded off %s; still on after 20 s: %s",
                      cur, mains, climates + switches, still_on)
        await self._log(f"LEVEL 2 emergency stop at {cur} A: mains off {mains}, commanded off {climates + switches}; "
                        f"still on after 20 s: {still_on}.")
        await self._notify("Grid overload protection: LEVEL 2 emergency stop",
                           f"Grid import reached {cur} A. Mains off: {', '.join(mains)}. Commanded off: "
                           f"{', '.join(climates + switches)}. Still on after 20 s: {', '.join(still_on) or 'none'}. "
                           "Loads are barred for 1 hour; nothing is restored automatically.", "overload_level2")
        self._note("level2", f"{cur} A", ok=not still_on, result=f"still on: {still_on}" if still_on else "all off")

    def _on_blind(self, blind: bool) -> None:
        if self.mode != "live":
            if self.mode == "shadow":
                _LOGGER.warning("Overload shadow: would %s the blind bar", "set" if blind else "clear")
            return
        self._blind_bars(blind)

    def _blind_bars(self, blind: bool) -> list[str]:
        todo = []
        for k, d in self.records().items():
            b = (d.get("bars") or {}).get("overload_blind")
            if (blind and not b) or (not blind and b):
                todo.append(k)
        bar = {"since": dt_util.now().isoformat(), "until": None, "reason": "grid meter unavailable"} if blind else None
        for k in todo:
            self._write(k, {"bars": {"overload_blind": bar}})
        if todo:
            self.hass.async_create_task(self._log(f"Blind bar {'set' if blind else 'cleared'} on {todo}"))
            self._note("blind bar", "grid meter unavailable" if blind else "readings back for 5 minutes", ok=True,
                       result=f"{'set' if blind else 'cleared'} on {todo}")
        return todo

    def lift_bars(self) -> list[str]:
        now = dt_util.now()
        expired = []
        for k, d in self.records().items():
            b = (d.get("bars") or {}).get("overload")
            until = dt_util.parse_datetime(str((b or {}).get("until") or "")) if b else None
            if until is not None and until <= now:
                expired.append(k)
        for k in expired:
            self._write(k, {"bars": {"overload": None}, "overload": {"state": "released", "released_at": now.isoformat()}})
            self.hass.async_create_task(self._log(f"Bar lifted on {k} (1 hour passed). Nothing restarted."))
            self._note("lift bar", k, ok=True, result="bar lifted (nothing restarted)")
        return expired

    async def _tick(self, _now: datetime | None = None) -> None:
        if self.mode != "live":
            return
        try:
            self.lift_bars()
            if self.level1:
                self._start("level1", self._level1_run, "reconcile: level 1 on")
            if self.blind:
                self._blind_bars(True)
            elif self._since["seeing"] is None or self.e.now() - self._since["seeing"] >= ov.BLIND_CLEAR_S:
                self._blind_bars(False)
        except Exception:
            _LOGGER.exception("Overload tick failed")
        self._owners()

    # ---- the owners
    @callback
    def _record_changed(self, _event: Event[EventStateChangedData]) -> None:
        self._owners()

    def _owners(self) -> None:
        if self.mode != "live":
            return
        try:
            if self.charge_owner_due():
                self._start("owner_grid_charge", self._charge_owner, "restore grid-charge permission")
            if self.mains_owner_due():
                self._start("owner_bedroom_4_mains", self._mains_owner, "restore Bedroom 4 AC mains")
        except Exception:
            _LOGGER.exception("Overload owners check failed")

    @staticmethod
    def _restored_since_shed(own: dict, shed_at: Any) -> bool:
        r = dt_util.parse_datetime(str(own.get("restored_at") or ""))
        s = dt_util.parse_datetime(str(shed_at or ""))
        return r is not None and s is not None and r >= s

    def _charge_rule(self) -> tuple[bool, bool, float | None, float, float | None]:
        tou = ov.tou_period(self.e.attrs(c.TOU_PERIODS), dt_util.now())
        volts = ov.num(self.thr.get("volts"), 230.0) or 230.0
        charge_a = (self._num(CHARGE_POWER, 1000.0) or 1000.0) / volts
        cur, thr = self.current, self.thr.get("state")
        room = cur is not None and thr is not None and cur + charge_a <= thr - 2
        discharge_ok = tou["sign"] == "-" and tou["into"] >= 5 and tou["left"] >= 5
        return discharge_ok, room, cur, charge_a, thr

    def charge_owner_due(self) -> bool:
        d = self.e.registry.data("battery_grid_charge")
        o, own = d.get("overload") or {}, d.get("owner") or {}
        ctrl = (d.get("links") or {}).get("control") or ""
        was_shed = o.get("state") == "released" and o.get("at") is not None \
            and not self._restored_since_shed(own, o.get("at"))
        if not (ctrl and self._st(ctrl) == "off" and was_shed):
            return False
        discharge_ok, room, *_ = self._charge_rule()
        return discharge_ok or room

    async def _charge_owner(self) -> None:
        name = "Battery grid charge owner"
        if not self.charge_owner_due():
            return
        discharge_ok, _room, cur, charge_a, thr = self._charge_rule()
        d = self.e.registry.data("battery_grid_charge")
        ctrl = (d.get("links") or {}).get("control") or ""
        g = self.e.actions.gate("battery_grid_charge", "battery_tou",
                                "restore grid-charge permission after overload release")
        if not g["allowed"]:
            self._note("owner grid charge", "release", ok=False, result=f"still barred: {g.get('bars')}")
            return
        await self._call("switch", "turn_on", {"entity_id": ctrl})
        await self._wait(lambda: self._st(ctrl) == "on", OWNER_CHARGE_WAIT_S)
        rule = "discharge period" if discharge_ok else \
            f"room ({round(cur or 0, 1)} A + {round(charge_a, 1)} A <= {round(thr or 0, 1)} - 2 A)"
        self._write("battery_grid_charge", {"owner": {"restored_at": dt_util.now().isoformat(),
                                                      "switch_on": self._st(ctrl) == "on", "rule": rule}})
        await self._log(f"Grid-charge permission restored after overload release "
                        f"({'discharge period' if discharge_ok else 'room available'}); switch is {self._st(ctrl)}.",
                        name)
        self._note("owner grid charge", rule, ok=self._st(ctrl) == "on", result=f"switch {self._st(ctrl)}")

    def mains_owner_due(self) -> bool:
        d = self.e.registry.data("bedroom_4_ac")
        o, own = d.get("overload") or {}, d.get("owner") or {}
        ln = d.get("links") or {}
        mains, ctrl = ln.get("mains") or "", ln.get("control") or ""
        return bool(mains and ctrl and self._st(mains) == "off" and o.get("state") == "released"
                    and str(o.get("level")) == "2" and o.get("mains_was_on") is True and o.get("at") is not None
                    and not self._restored_since_shed(own, o.get("at")))

    async def _mains_owner(self) -> None:
        name = "Bedroom 4 AC mains owner"
        if not self.mains_owner_due():
            return
        ln = self.e.registry.data("bedroom_4_ac").get("links") or {}
        mains, ctrl = ln["mains"], ln["control"]
        g = self.e.actions.gate("bedroom_4_ac", "bedroom_4_mains_owner", "restore mains after overload release",
                                register=False)
        if not g["allowed"]:
            self._note("owner bedroom 4 mains", "release", ok=False, result=f"still barred: {g.get('bars')}")
            return
        await self._call("switch", "turn_on", {"entity_id": mains})
        await self._wait(lambda: self._st(mains) == "on", MAINS_WAIT_S)
        await self._wait(lambda: (self._st(ctrl) or "unknown") not in ("unavailable", "unknown"), AC_REPORT_WAIT_S)
        await asyncio.sleep(AC_SETTLE_S)
        resumed = (self._st(ctrl) or "unknown") not in ov.OFF
        if resumed:
            for _ in range(TRIES):
                await self._call("climate", "turn_off", {"entity_id": ctrl})
                if await self._wait(lambda: self._st(ctrl) == "off", TRY_S):
                    break
        self._write("bedroom_4_ac", {"owner": {"restored_at": dt_util.now().isoformat(),
                                               "mains_on": self._st(mains) == "on",
                                               "ac_resumed_and_forced_off": resumed, "ac_state": self._st(ctrl)}})
        await self._log(f"Mains restored after overload release ({'on' if self._st(mains) == 'on' else 'NOT on'}); "
                        f"AC {'had resumed and was forced off' if resumed else 'stayed off'} (now {self._st(ctrl)}).",
                        name)
        self._note("owner bedroom 4 mains", "release", ok=self._st(mains) == "on",
                   result=f"mains {self._st(mains)}, AC {'forced off' if resumed else 'stayed off'}")

    # ---- for the sensors
    def summary(self) -> dict:
        return {"mode": self.mode, "current_a": self.current, "threshold_a": self.thr.get("state"),
                "threshold": self.thr, "battery_soc_ok": self.soc_ok, "level1": self.level1, "level2": self.level2,
                "blind": self.blind, "plan": self.plan, "running": self.running,
                "tasks": sorted(k for k, t in self._tasks.items() if not t.done()),
                "recent_actions": list(self.recent),
                "shadow": {k: v for k, v in self.compare.items() if not k.startswith("_")}}


def _plan_keys(plan: dict) -> tuple:
    return tuple(tuple((plan.get(cls) or {}).get("keys") or ()) for cls in ("auto", "manual"))
