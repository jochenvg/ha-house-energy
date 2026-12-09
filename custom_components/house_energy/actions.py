"""Device actions: the safe start/stop sequences, formerly the YAML scripts (packages/load_start.yaml, load_climate.yaml,
pool.yaml). Option "actions": the controllers run these instead of calling the scripts; the scripts stay for the YAML
that still uses them (the pool heating switch, overload).

Ported step by step, with the same checks, waits and records:
- gate (script.load_start): refuses while a bar is set or the load runs as a manual load; registers start = {by, at,
  reason} so the start classifier keeps the owner.
- load_start_climate: validate (reachable, mode supported, temperature rounded to the step and within limits, fan),
  budget from off (import current + the peaks of loads started by an automation in the last 10 min + its own peak under
  the level 1 threshold), gate, then hvac_mode -> temperature -> fan_mode, each verified (3 tries of 20 s); records
  start.settings; a failure raises a persistent notification. Serialised (one at a time), as the queued script.
- load_stop_climate: off, verified (3 x 20 s); refuses a manual run unless forced; records stop.
- pool_pump_start / pool_pump_stop / pool_heat_start / pool_heat_stop: the pump <-> heat pump interlock sequences.
Each sequence is serialised per name; a sequence already running or waiting for the same load is not queued again.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    from .engine import Engine

_LOGGER = logging.getLogger(__name__)

OFF = ("off", "unavailable", "unknown")
POLL_S = 1.0
TRY_S = 20  # per verified command, 3 tries
TRIES = 3

THRESHOLD = "sensor.overload_level1_threshold"
IMPORT_CURRENT = "sensor.overload_grid_import_current"

PUMP = "switch.back_garden_pool_pump_power"
PUMP_MAINS = "switch.pool_pump_mains"
PUMP_MODE = "select.back_garden_pool_pump_mode"
PUMP_SPEED = "number.back_garden_pool_pump_speed_setpoint"
PH_ORP = "switch.pool_ph_orp"
HEAT_PUMP = "climate.pool_heat_pump"
HP_MAINS = "switch.pool_heat_pump_mains"
HP_POWER = "sensor.pool_heat_pump_mains_power"
POOL_HEATING = "input_boolean.pool_heating"

ACTIONS = ("load_start_climate", "load_stop_climate", "pool_pump_start", "pool_pump_stop", "pool_heat_start",
           "pool_heat_stop", "pool_heating_switch")


def _f(v: Any, default: float | None = None) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


class Actions:
    def __init__(self, engine: Engine) -> None:
        self.e = engine
        self.hass = engine.hass
        self.recent: deque[dict] = deque(maxlen=20)  # the last results, for the registry sensor
        self._locks: dict[str, asyncio.Lock] = {}
        self._busy: set[tuple[str, str]] = set()

    # ---- running
    def run(self, name: str, data: dict) -> bool:
        """Start a sequence in the background (as script.turn_on did); False when one for the same load is pending."""
        tag = (name, str(data.get("key") or ""))
        if tag in self._busy:
            _LOGGER.info("Action %s %s already running or waiting: not queued again", *tag)
            return False
        self._busy.add(tag)

        async def go() -> None:
            try:
                async with self._locks.setdefault(name, asyncio.Lock()):
                    result = await getattr(self, name)(**data)
            except Exception:
                _LOGGER.exception("Action %s %s failed", name, data)
                result = {"ok": False, "reason": "error (see the log)"}
            finally:
                self._busy.discard(tag)
            self._done(name, data, result)

        self.hass.async_create_background_task(go(), f"house_energy {name}")
        return True

    def _done(self, name: str, data: dict, result: dict) -> None:
        entry = {"at": dt_util.now().isoformat(timespec="seconds"), "action": name,
                 "key": data.get("key"), "reason": data.get("reason"), "ok": result.get("ok"),
                 "result": result.get("reason")}
        self.recent.appendleft(entry)
        (_LOGGER.info if result.get("ok") else _LOGGER.warning)("Action %s %s: %s", name, data.get("key") or "",
                                                                 result.get("reason"))

    async def _call(self, domain: str, service: str, data: dict) -> bool:
        """continue_on_error: a failing call is logged, the sequence goes on (and verifies)."""
        try:
            async with asyncio.timeout(30):
                await self.hass.services.async_call(domain, service, data, blocking=True)
            return True
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Action call %s.%s %s failed: %s %s", domain, service, data, type(err).__name__, err)
            return False

    async def _wait(self, cond: Callable[[], bool], timeout: float) -> bool:
        end = asyncio.get_running_loop().time() + timeout
        while not cond():
            if asyncio.get_running_loop().time() >= end:
                return False
            await asyncio.sleep(POLL_S)
        return True

    async def _verified(self, domain: str, service: str, data: dict, cond: Callable[[], bool]) -> bool:
        for _ in range(TRIES):
            await self._call(domain, service, data)
            if await self._wait(cond, TRY_S):
                return True
        return cond()

    def _state(self, eid: str) -> str:
        s = self.e.state(eid)  # a setting's helper is answered by the setting once they are owned
        return "unknown" if s is None else s

    def _attr(self, eid: str, name: str) -> Any:
        s = self.hass.states.get(eid)
        return None if s is None else s.attributes.get(name)

    def _write(self, key: str, patch: dict, who: str) -> None:
        self.e.write_load_state(key, patch, who, self.e.now())

    async def _log(self, name: str, message: str) -> None:
        await self._call("logbook", "log", {"name": name, "message": message})

    # ---- the gate (script.load_start)
    def gate(self, key: str, by: str, reason: str = "", register: bool = True) -> dict:
        d = self.e.registry.data(key)
        bars = [k for k, v in (d.get("bars") or {}).items() if v]
        if bars:
            return {"allowed": False, "bars": bars}
        ctrl = (d.get("links") or {}).get("control") or ""
        if ctrl and self._state(ctrl) not in OFF and (d.get("start") or {}).get("by") == "manual":
            return {"allowed": False, "bars": [], "manual": True}
        if register:
            self._write(key, {"start": {"by": by, "at": dt_util.now().isoformat(), "reason": reason or ""}}, by)
        return {"allowed": True, "bars": []}

    @staticmethod
    def _refused(gate: dict) -> dict:
        return {"ok": False, "reason": "running as a manual load" if gate.get("manual")
                else "barred: " + ", ".join(gate.get("bars") or [])}

    # ---- climate (packages/load_climate.yaml)
    def _reserved_a(self, key: str, volts: float, pf: float) -> float:
        """Peaks of the other loads started by an automation in the last 10 minutes and still running."""
        now = dt_util.utcnow()
        total = 0.0
        for k in self.e.registry.keys:
            if k == key:
                continue
            dd = self.e.registry.data(k)
            s = dd.get("start") or {}
            ctrl = (dd.get("links") or {}).get("control")
            at = dt_util.parse_datetime(str(s.get("at") or ""))
            if s.get("by") not in (None, "", "manual") and at is not None and (now - at).total_seconds() < 600 \
                    and ctrl and self._state(ctrl) not in OFF:
                total += (_f((dd.get("profile") or {}).get("peak_w"), 1500.0) or 1500.0) / (volts * pf)
        return total

    async def load_start_climate(self, key: str, by: str, hvac_mode: str, reason: str = "", temperature: Any = None,
                                 fan_mode: str | None = None, check_budget: bool = True) -> dict:
        d = self.e.registry.data(key)
        ctrl = (d.get("links") or {}).get("control") or ""
        was_on = bool(ctrl) and self._state(ctrl) not in OFF
        step = _f(self._attr(ctrl, "target_temp_step"), 0.5) or 0.5
        tmin = _f(self._attr(ctrl, "min_temp"), 0.0)
        tmax = _f(self._attr(ctrl, "max_temp"), 99.0)
        t = _f(temperature)
        temp = None if t is None else round(t / step) * step
        fan = fan_mode or None
        invalid = ""
        if not ctrl.startswith("climate."):
            invalid = "no climate control link"
        elif self._state(ctrl) in ("unavailable", "unknown"):
            invalid = f"{ctrl} is {self._state(ctrl)}"
        elif hvac_mode not in (self._attr(ctrl, "hvac_modes") or []) or hvac_mode == "off":
            invalid = f"hvac_mode {hvac_mode} not supported"
        elif temp is not None and (temp < tmin or temp > tmax):
            invalid = f"temperature {temp} outside {tmin}-{tmax}"
        elif fan is not None and fan not in (self._attr(ctrl, "fan_modes") or []):
            invalid = f"fan_mode {fan} not supported"
        if invalid:
            return {"ok": False, "reason": invalid}
        # budget, only when starting from off
        peak_w = _f((d.get("profile") or {}).get("peak_w"), 1500.0) or 1500.0
        volts = _f(self._attr(THRESHOLD, "volts"), 230.0) or 230.0
        pf = _f(self._attr(THRESHOLD, "power_factor"), 0.95) or 0.95
        peak_a = peak_w / (volts * pf)
        reserved_a = self._reserved_a(key, volts, pf)
        cur = _f(self._state(IMPORT_CURRENT))
        thr = _f(self._state(THRESHOLD))
        room = cur is not None and thr is not None and cur + reserved_a + peak_a <= thr
        if check_budget and not was_on and not room:
            return {"ok": False, "reason": f"no room: {cur} A import + {reserved_a:.1f} A reserved for recent starts + "
                                           f"{peak_a:.1f} A peak ({peak_w:.0f} W) > {thr} A threshold"}
        gate = self.gate(key, by, reason)
        if not gate["allowed"]:
            return self._refused(gate)
        # mode first, then temperature, then fan; each verified
        target = {"entity_id": ctrl}
        await self._verified("climate", "set_hvac_mode", {**target, "hvac_mode": hvac_mode},
                             lambda: self._state(ctrl) == hvac_mode)

        def temp_ok() -> bool:
            return temp is None or abs((_f(self._attr(ctrl, "temperature"), -99.0) or -99.0) - temp) < 0.01

        if temp is not None and self._state(ctrl) == hvac_mode:
            await self._verified("climate", "set_temperature", {**target, "temperature": temp}, temp_ok)
        if fan is not None and self._state(ctrl) == hvac_mode:
            await self._verified("climate", "set_fan_mode", {**target, "fan_mode": fan},
                                 lambda: self._attr(ctrl, "fan_mode") == fan)
        ok_mode = self._state(ctrl) == hvac_mode
        ok_temp = temp_ok()
        ok_fan = fan is None or self._attr(ctrl, "fan_mode") == fan
        all_ok = ok_mode and ok_temp and ok_fan
        self._write(key, {"start": {"settings": {"hvac_mode": hvac_mode, "temperature": temp, "fan_mode": fan},
                                    "settings_at": dt_util.now().isoformat(), "settings_ok": all_ok}}, by)
        await self._log("Load start climate", f"{key} by {by}: {hvac_mode}{f' {temp} C' if temp is not None else ''}"
                        f"{f' fan {fan}' if fan else ''} "
                        f"{'OK' if all_ok else f'FAILED (mode {ok_mode}, temperature {ok_temp}, fan {ok_fan})'} ({reason})")
        if not all_ok:
            await self._call("persistent_notification", "create", {
                "title": f"AC start failed: {key}", "notification_id": f"load_start_climate_failed_{key}",
                "message": f"{by} asked {ctrl} for {hvac_mode}{f' {temp} C' if temp is not None else ''}. Now: "
                           f"{self._state(ctrl)}, setpoint {self._attr(ctrl, 'temperature')}, fan "
                           f"{self._attr(ctrl, 'fan_mode')}."})
        return {"ok": all_ok, "reason": "ok" if all_ok else "device did not accept all settings",
                "state": self._state(ctrl)}

    async def load_stop_climate(self, key: str, by: str, reason: str = "", force: bool = False) -> dict:
        d = self.e.registry.data(key)
        ctrl = (d.get("links") or {}).get("control") or ""
        manual_run = bool(ctrl) and self._state(ctrl) not in OFF and (d.get("start") or {}).get("by") == "manual"
        if not ctrl.startswith("climate."):
            return {"ok": False, "reason": "no climate control link"}
        if manual_run and not force:
            return {"ok": False, "reason": "running as a manual load (only the user or the shedder end a manual run)",
                    "state": self._state(ctrl)}
        off_ok = await self._verified("climate", "turn_off", {"entity_id": ctrl}, lambda: self._state(ctrl) == "off")
        self._write(key, {"stop": {"by": by, "at": dt_util.now().isoformat(), "reason": reason or "", "verified": off_ok,
                                   "forced_manual": manual_run}}, by)
        await self._log("Load stop climate", f"{key} by {by}: {'switched off' if off_ok else 'did NOT switch off'}"
                        f"{' (forced stop of a manual run)' if manual_run else ''} ({reason})")
        if not off_ok:
            await self._call("persistent_notification", "create", {
                "title": f"AC stop failed: {key}", "notification_id": f"load_stop_climate_failed_{key}",
                "message": f"{by} could not switch {ctrl} off after 3 attempts (now {self._state(ctrl)})."})
        return {"ok": off_ok, "reason": "ok" if off_ok else "device did not switch off", "state": self._state(ctrl)}

    # ---- pool (packages/pool.yaml)
    async def pool_pump_start(self, reason: str = "pool") -> dict:
        gate = self.gate("pool_pump", "pool", reason)
        if not gate["allowed"]:
            return self._refused(gate)
        await self._call("switch", "turn_on", {"entity_id": PUMP_MAINS})
        if self._state(PUMP) == "unavailable":
            await self._wait(lambda: self._state(PUMP) != "unavailable", 300)
        await self._call("select", "select_option", {"entity_id": PUMP_MODE, "option": "manual_inverter"})
        await self._call("number", "set_value", {"entity_id": PUMP_SPEED, "value": 50})
        await self._call("switch", "turn_on", {"entity_id": PUMP})
        await self._wait(lambda: self._state(PUMP) == "on", 30)
        await self._call("switch", "turn_on", {"entity_id": PH_ORP})
        ok = self._state(PUMP) == "on"
        result = {"ok": ok, "reason": "ok" if ok else "pump did not switch on"}
        await self._log("Pool", f"Pump start ({reason}): {result['reason']}")
        return result

    async def pool_heat_start(self, target: Any = 28, reason: str = "pool heating") -> dict:
        if self._state(PUMP) != "on":
            return {"ok": False, "reason": "pool pump is not running (interlock)"}
        gate = self.gate("pool_heat_pump", "pool", reason, register=False)
        if not gate["allowed"]:
            return self._refused(gate)
        await self._call("switch", "turn_on", {"entity_id": HP_MAINS})
        if self._state(HEAT_PUMP) == "unavailable":
            await self._wait(lambda: self._state(HEAT_PUMP) != "unavailable", 300)
        async with self._locks.setdefault("load_start_climate", asyncio.Lock()):
            hp = await self.load_start_climate("pool_heat_pump", "pool", "heat", reason, _f(target, 28.0))
        await self._log("Pool", f"Heat pump start ({reason}): {hp['reason']}")
        return hp

    def _hp_quiet(self) -> bool:
        return (_f(self._state(HP_POWER), 0.0) or 0.0) < 1

    async def pool_heat_stop(self, reason: str = "") -> dict:
        if self._state(HEAT_PUMP) not in OFF:
            await self._call("climate", "turn_off", {"entity_id": HEAT_PUMP})
        if (_f(self._state(HP_POWER), 0.0) or 0.0) > 1:
            await self._wait(self._hp_quiet, 600)
        if self._state(POOL_HEATING) == "off":
            await self._call("switch", "turn_off", {"entity_id": HP_MAINS})
        ok = self._hp_quiet()
        self._write("pool_heat_pump", {"stop": {"by": "pool", "at": dt_util.now().isoformat(), "reason": reason or "",
                                                "verified": ok}}, "pool")
        result = {"ok": ok, "reason": "ok" if ok else "still drawing power"}
        await self._log("Pool", f"Heat pump stop ({reason}): {result['reason']}")
        return result

    async def pool_heating_switch(self, on: bool) -> dict:
        """The 'Pool heating' setting changed (formerly the automation pool_circulation_only_switch_pkg). Off: the heat
        pump is stopped (verified) and its mains cut, the pump keeps circulating. On: the mains is restored unless the
        heat pump is barred; heating itself resumes through the controller. A change while this runs is not queued
        (run() de-duplicates): the setting is read again at the end and the sequence repeated for the newer value."""
        for _ in range(3):
            if not on:
                async with self._locks.setdefault("pool_heat_stop", asyncio.Lock()):
                    result = await self.pool_heat_stop("pool heating switched off")
            else:
                g = self.gate("pool_heat_pump", "pool", "pool heating switched on", register=False)
                if g["allowed"]:
                    await self._call("switch", "turn_on", {"entity_id": HP_MAINS})
                    result = {"ok": True, "reason": "heat pump mains on"}
                else:
                    await self._log("Pool", f"Heat pump mains left off: pool heat pump is barred ({g.get('bars')}).")
                    result = self._refused(g)
            now_on = self._state(POOL_HEATING) == "on"
            if now_on == on:
                return result
            on = now_on
        return result

    async def pool_pump_stop(self, reason: str = "") -> dict:
        async with self._locks.setdefault("pool_heat_stop", asyncio.Lock()):
            hp = await self.pool_heat_stop(f"pump stopping: {reason}")
        await self._call("switch", "turn_off", {"entity_id": PH_ORP})
        await self._call("switch", "turn_off", {"entity_id": PUMP})
        await self._wait(lambda: self._state(PUMP) == "off", 30)
        ok = self._state(PUMP) == "off"
        self._write("pool_pump", {"stop": {"by": "pool", "at": dt_util.now().isoformat(), "reason": reason or "",
                                           "verified": ok}}, "pool")
        result = {"ok": ok, "reason": "ok" if ok else "pump did not switch off"}
        await self._log("Pool", f"Pump stop ({reason}): {result['reason']}; heat pump: {hp['reason']}")
        return result
