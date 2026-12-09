"""The device executor: the one implementation of "start / stop a device safely" for every device and every installation.

Start (a load):
  gate        refuse while a bar is set or the load runs as a manual load; register the start (by, at, reason) so the start
              classifier keeps the owner
  interlock   the loads it requires must be running
  validate    a climate device: reachable, mode supported, temperature rounded to its step and within limits, fan supported
  budget      from off only: grid import + the peaks of loads recently started by an automation + its own peak must fit
              under the level 1 threshold (when overload protection can measure it)
  mains       the mains devices it requires are switched on; wait until the device is available (`start_timeout_s`)
  presets     entity -> value, set just before the start
  command     climate: hvac mode -> temperature -> fan, each verified (3 x 20 s); other devices: turn on, verified
  followers   started after their leader
Stop (any load): the devices that depend on it (followers, devices that require it) first, then the device, each verified
and, with a stop sensor, until its power is quiet; then the mains policy decides whether a mains device is cut.
Sequences are serialised (one start at a time, one stop at a time) and not queued twice for the same device.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .const import NOT_AVAILABLE, OFF_STATES
from .logic import devices as dv
from .logic.devices import Device

if TYPE_CHECKING:
    from .engine import Engine

_LOGGER = logging.getLogger(__name__)

POLL_S = 1.0
TRY_S = 20  # per verified command, 3 tries
TRIES = 3
RESERVE_WINDOW_S = 600  # a load started by an automation this recently counts at its peak in the power budget


def _f(v: Any, default: float | None = None) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


class Executor:
    def __init__(self, engine: Engine) -> None:
        self.e = engine
        self.hass = engine.hass
        self.recent: deque[dict] = deque(maxlen=20)
        self._start_lock = asyncio.Lock()
        self._stop_lock = asyncio.Lock()
        self._busy: set[tuple[str, str]] = set()

    # ---- scheduling
    def submit(self, action: str, key: str, **data: Any) -> bool:
        """Run `start`, `stop` or `allowed` in the background; False when one for the same device is pending."""
        tag = (action, key)
        if tag in self._busy:
            _LOGGER.info("%s %s already running or waiting: not queued again", *tag)
            return False
        self._busy.add(tag)

        async def go() -> None:
            try:
                if action == "start":
                    async with self._start_lock:
                        result = await self.start(key, **data)
                elif action == "stop":
                    async with self._stop_lock:
                        result = await self.stop(key, **data)
                else:
                    result = await self.apply_allowed(key, **data)
            except Exception:
                _LOGGER.exception("%s %s failed", action, key)
                result = {"ok": False, "reason": "error (see the log)"}
            finally:
                self._busy.discard(tag)
            self._done(action, key, data, result)

        self.hass.async_create_background_task(go(), f"house_energy {action} {key}")
        return True

    def _done(self, action: str, key: str, data: dict, result: dict) -> None:
        self.recent.appendleft({"at": dt_util.now().isoformat(timespec="seconds"), "action": action, "key": key,
                                "reason": data.get("reason"), "ok": result.get("ok"), "result": result.get("reason")})
        (_LOGGER.info if result.get("ok") else _LOGGER.warning)("%s %s: %s", action, key, result.get("reason"))

    # ---- helpers
    def state(self, eid: str) -> str:
        return self.e.st(eid) or "unknown"

    def attr(self, eid: str, name: str) -> Any:
        return self.e.attr(eid, name)

    async def call(self, domain: str, service: str, data: dict) -> bool:
        try:
            async with asyncio.timeout(30):
                await self.hass.services.async_call(domain, service, data, blocking=True)
            return True
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Call %s.%s %s failed: %s %s", domain, service, data, type(err).__name__, err)
            return False

    async def wait(self, cond: Callable[[], bool], timeout: float) -> bool:
        end = asyncio.get_running_loop().time() + timeout
        while not cond():
            if asyncio.get_running_loop().time() >= end:
                return False
            await asyncio.sleep(POLL_S)
        return True

    async def verified(self, domain: str, service: str, data: dict, cond: Callable[[], bool]) -> bool:
        for _ in range(TRIES):
            await self.call(domain, service, data)
            if await self.wait(cond, TRY_S):
                return True
        return cond()

    async def log(self, name: str, message: str) -> None:
        if self.hass.services.has_service("logbook", "log"):
            await self.call("logbook", "log", {"name": name, "message": message})

    async def notify(self, title: str, message: str, nid: str) -> None:
        await self.call("persistent_notification", "create", {"title": title, "message": message,
                                                                "notification_id": nid})

    # ---- the gate
    def gate(self, key: str, by: str, reason: str = "", register: bool = True) -> dict:
        ls = self.e.loads.get(key)
        d = self.e.devices.get(key)
        if ls.active_bars:
            return {"allowed": False, "bars": ls.active_bars}
        if d is not None and self.state(d.entity) not in OFF_STATES and ls.start.by == "manual":
            return {"allowed": False, "bars": [], "manual": True}
        if register:
            self.e.loads.patch(key, "start", by=by, at=dt_util.now().isoformat(), reason=reason or "")
        return {"allowed": True, "bars": []}

    def adopt(self, key: str, by: str, reason: str = "adopted") -> dict:
        """Hand a load that is running now to a controller (or mark it "manual"): the record says `by` started it."""
        d = self.e.devices.get(key)
        if d is None or d.role != "load":
            return {"ok": False, "reason": f"{key} is not a managed load"}
        if not self.e.is_on(d):
            return {"ok": False, "reason": f"{d.name} is not running"}
        ls = self.e.loads.get(key)
        now = dt_util.now().isoformat()
        settings = ls.start.settings
        if d.entity.startswith("climate.") and not settings:
            settings = {"hvac_mode": self.state(d.entity), "temperature": _f(self.attr(d.entity, "temperature")),
                        "fan_mode": None}
        self.e.loads.patch(key, "start", by=by, at=now, on_at=ls.start.on_at or now, reason=reason, settings=settings)
        return {"ok": True, "reason": "ok"}

    @staticmethod
    def _refused(gate: dict) -> dict:
        return {"ok": False, "reason": "running as a manual load" if gate.get("manual")
                else "barred: " + ", ".join(gate.get("bars") or [])}

    # ---- budget
    def _reserved_a(self, key: str, volts: float, pf: float) -> float:
        """Peaks of the other loads started by an automation recently and still running."""
        now = dt_util.utcnow()
        total = 0.0
        for k, d in self.e.devices.items():
            if k == key or d.role != "load":
                continue
            s = self.e.loads.get(k).start
            at = dt_util.parse_datetime(str(s.at or ""))
            if s.by not in (None, "", "manual") and at is not None and (now - at).total_seconds() < RESERVE_WINDOW_S \
                    and self.state(d.entity) not in OFF_STATES:
                total += d.power_w / (volts * pf)
        return total

    # ---- start
    async def start(self, key: str, by: str, reason: str = "", mode: str | None = None, temperature: Any = None,
                    fan_mode: str | None = None, check_budget: bool = True) -> dict:
        devices = self.e.devices
        d = devices.get(key)
        if d is None or d.role != "load":
            return {"ok": False, "reason": f"{key} is not a managed load"}
        ctrl = d.entity
        was_on = self.state(ctrl) not in OFF_STATES
        for r in dv.requirements(devices, key):  # interlock: required loads must run
            rd = devices[r]
            if rd.role == "load" and not self.e.is_on(rd):
                return {"ok": False, "reason": f"{rd.name} is not running (required)"}
        climate = ctrl.startswith("climate.")
        step = _f(self.attr(ctrl, "target_temp_step"), 0.5) or 0.5
        tmin, tmax = _f(self.attr(ctrl, "min_temp"), 0.0), _f(self.attr(ctrl, "max_temp"), 99.0)
        t = _f(temperature)
        temp = None if t is None else round(t / step) * step
        fan = fan_mode or None
        invalid = ""
        if climate:
            if self.state(ctrl) in NOT_AVAILABLE and not self._behind_mains(d):
                invalid = f"{ctrl} is {self.state(ctrl)}"
            elif mode is None or mode == "off" or (self.state(ctrl) not in NOT_AVAILABLE
                                                    and mode not in (self.attr(ctrl, "hvac_modes") or [])):
                invalid = f"hvac_mode {mode} not supported"
            elif temp is not None and (temp < tmin or temp > tmax):
                invalid = f"temperature {temp} outside {tmin}-{tmax}"
            elif fan is not None and fan not in (self.attr(ctrl, "fan_modes") or []):
                invalid = f"fan_mode {fan} not supported"
        elif self.state(ctrl) == "unknown" and not self._behind_mains(d):
            invalid = f"{ctrl} is unknown"
        if invalid:
            return {"ok": False, "reason": invalid}
        if check_budget and not was_on:
            h = self.e.overload.headroom()
            if h is not None:
                cur, thr, volts, pf = h
                peak_a = d.power_w / (volts * pf)
                reserved = self._reserved_a(key, volts, pf)
                if cur is None or thr is None or cur + reserved + peak_a > thr:
                    return {"ok": False, "reason": f"no room: {cur} A import + {reserved:.1f} A reserved for recent "
                                                   f"starts + {peak_a:.1f} A peak ({d.power_w:.0f} W) > {thr} A threshold"}
        gate = self.gate(key, by, reason)
        if not gate["allowed"]:
            return self._refused(gate)
        for r in dv.requirements(devices, key):  # mains on demand
            rd = devices[r]
            if rd.role == "mains" and self.state(rd.entity) != "on":
                await self.call(rd.entity.split(".")[0], "turn_on", {"entity_id": rd.entity})
        if self.state(ctrl) in NOT_AVAILABLE:
            await self.wait(lambda: self.state(ctrl) not in NOT_AVAILABLE, d.start_timeout_s)
        await self._apply_presets(d.presets)
        ok, detail = (await self._start_climate(d, mode or "", temp, fan, by, reason) if climate
                      else await self._start_switch(d, by, reason))
        for f in dv.followers(devices, key):  # followers after their leader
            fd = devices[f]
            for r in dv.requirements(devices, f):
                rd = devices[r]
                if rd.role == "mains" and self.state(rd.entity) != "on":
                    await self.call(rd.entity.split(".")[0], "turn_on", {"entity_id": rd.entity})
            await self.call(fd.entity.split(".")[0], "turn_on", {"entity_id": fd.entity})
        await self.log(d.name, f"start by {by}: {'OK' if ok else 'FAILED'} ({reason}) {detail}")
        return {"ok": ok, "reason": "ok" if ok else "device did not accept the start", "state": self.state(ctrl)}

    def _behind_mains(self, d: Device) -> bool:
        return any(self.e.devices[r].role == "mains" for r in dv.requirements(self.e.devices, d.key))

    async def _apply_presets(self, presets: dict[str, Any]) -> None:
        for eid, value in presets.items():
            domain = eid.split(".")[0]
            if domain == "select":
                await self.call("select", "select_option", {"entity_id": eid, "option": str(value)})
            elif domain in ("number", "input_number"):
                await self.call(domain, "set_value", {"entity_id": eid, "value": _f(value, 0.0)})
            elif domain in ("switch", "input_boolean", "fan"):
                on = str(value).lower() in ("1", "true", "on", "yes")
                await self.call(domain, "turn_on" if on else "turn_off", {"entity_id": eid})

    async def _start_switch(self, d: Device, by: str, reason: str) -> tuple[bool, str]:
        domain = d.entity.split(".")[0]
        ok = await self.verified(domain, "turn_on", {"entity_id": d.entity}, lambda: self.state(d.entity) == "on")
        self.e.loads.patch(d.key, "start", settings={}, settings_at=dt_util.now().isoformat(), settings_ok=ok)
        if not ok:
            await self.notify(f"Start failed: {d.name}", f"{by} could not switch {d.entity} on (now "
                               f"{self.state(d.entity)}).", f"house_energy_start_failed_{d.key}")
        return ok, ""

    async def _start_climate(self, d: Device, mode: str, temp: float | None, fan: str | None, by: str, reason: str
                             ) -> tuple[bool, str]:
        ctrl = d.entity
        target = {"entity_id": ctrl}
        await self.verified("climate", "set_hvac_mode", {**target, "hvac_mode": mode}, lambda: self.state(ctrl) == mode)

        def temp_ok() -> bool:
            return temp is None or abs((_f(self.attr(ctrl, "temperature"), -99.0) or -99.0) - temp) < 0.01

        if temp is not None and self.state(ctrl) == mode:
            await self.verified("climate", "set_temperature", {**target, "temperature": temp}, temp_ok)
        if fan is not None and self.state(ctrl) == mode:
            await self.verified("climate", "set_fan_mode", {**target, "fan_mode": fan},
                                 lambda: self.attr(ctrl, "fan_mode") == fan)
        ok_mode, ok_temp = self.state(ctrl) == mode, temp_ok()
        ok_fan = fan is None or self.attr(ctrl, "fan_mode") == fan
        ok = ok_mode and ok_temp and ok_fan
        self.e.loads.patch(d.key, "start", settings={"hvac_mode": mode, "temperature": temp, "fan_mode": fan},
                           settings_at=dt_util.now().isoformat(), settings_ok=ok)
        if not ok:
            await self.notify(f"Start failed: {d.name}", f"{by} asked {ctrl} for {mode}"
                               f"{f' {temp} C' if temp is not None else ''}. Now: {self.state(ctrl)}, setpoint "
                               f"{self.attr(ctrl, 'temperature')}, fan {self.attr(ctrl, 'fan_mode')}.",
                               f"house_energy_start_failed_{d.key}")
        return ok, f"{mode}{f' {temp} C' if temp is not None else ''}{f' fan {fan}' if fan else ''}"

    # ---- stop
    async def _turn_off(self, d: Device) -> bool:
        domain = d.entity.split(".")[0]
        ok = await self.verified(domain, "turn_off", {"entity_id": d.entity}, lambda: self.state(d.entity) == "off")
        if d.stop_sensor and ok:
            ok = await self.wait(lambda: (_f(self.state(d.stop_sensor), 0.0) or 0.0) < d.stop_below_w,
                                  d.stop_timeout_s)
        return ok

    async def stop(self, key: str, by: str, reason: str = "", force: bool = False) -> dict:
        devices = self.e.devices
        d = devices.get(key)
        if d is None or d.role != "load":
            return {"ok": False, "reason": f"{key} is not a managed load"}
        manual_run = self.e.is_on(d) and self.e.loads.get(key).start.by == "manual"
        if manual_run and not force:
            return {"ok": False, "reason": "running as a manual load (only the user or the shedder end a manual run)",
                    "state": self.state(d.entity)}
        result = True
        stopped: list[str] = []
        for k in dv.stop_order(devices, key):
            dev = devices[k]
            if dev.role == "mains" or (k != key and not self.e.is_on(dev)):
                continue
            stopped.append(k)
            ok = await self._turn_off(dev)
            if dev.role == "load":
                self.e.loads.patch(k, "stop", by=by, at=dt_util.now().isoformat(), reason=reason or "", verified=ok,
                                   forced_manual=manual_run and k == key)
            if k == key:
                result = ok
        for k in stopped:
            await self._enforce_mains(k)
        await self.log(d.name, f"stop by {by}: {'switched off' if result else 'did NOT switch off'}"
                        f"{' (forced stop of a manual run)' if manual_run else ''} ({reason})")
        if not result:
            await self.notify(f"Stop failed: {d.name}", f"{by} could not switch {d.entity} off after {TRIES} attempts "
                               f"(now {self.state(d.entity)}).", f"house_energy_stop_failed_{d.key}")
        return {"ok": result, "reason": "ok" if result else "device did not switch off, or still draws power",
                "state": self.state(d.entity)}

    # ---- mains policy
    def _allowed(self, dep: Device) -> bool:
        key = f"{dep.key}.allowed"
        return self.e.settings.on(key) if key in self.e.settings.defs else True

    def mains_wanted(self, mains: Device) -> bool:
        deps = [x for x in self.e.devices.values() if mains.key in x.requires]
        if any(self.e.is_on(x) for x in deps):
            return True
        if mains.mains_policy == "keep_on":
            return True
        if mains.mains_policy == "while_allowed":
            return any(self._allowed(x) for x in deps)
        return False

    async def _enforce_mains(self, key: str) -> None:
        for r in dv.requirements(self.e.devices, key):
            m = self.e.devices[r]
            if m.role == "mains" and self.state(m.entity) == "on" and not self.mains_wanted(m):
                await self.call(m.entity.split(".")[0], "turn_off", {"entity_id": m.entity})

    async def apply_allowed(self, key: str, on: bool, reason: str = "") -> dict:
        """A device's `allowed` setting changed. Off: stop it (verified) and cut mains the policy no longer wants. On:
        restore the mains it needs unless it is barred; the controller starts it again."""
        d = self.e.devices.get(key)
        if d is None:
            return {"ok": False, "reason": f"{key} unknown"}
        result: dict = {"ok": True, "reason": "ok"}
        for _ in range(3):
            if not on:
                if self.e.is_on(d):
                    async with self._stop_lock:
                        result = await self.stop(key, "settings", "heating switched off", force=True)
                await self._enforce_mains(key)
            else:
                g = self.gate(key, "settings", "allowed", register=False)
                if g["allowed"]:
                    for r in dv.requirements(self.e.devices, key):
                        m = self.e.devices[r]
                        if m.role == "mains" and m.mains_policy == "while_allowed" and self.state(m.entity) != "on":
                            await self.call(m.entity.split(".")[0], "turn_on", {"entity_id": m.entity})
                    result = {"ok": True, "reason": "mains on"}
                else:
                    result = self._refused(g)
            now_on = self._allowed(d)
            if now_on == on:
                return result
            on = now_on
        return result
