"""The integration's engine: reads Home Assistant states, runs the logic, keeps the results for the sensors.

Two modes (option "live"):
- shadow: nothing is written (no load_state_set events, no service calls except the weather forecast read). It decides
  exactly what the pyscript allocator and controllers decide, publishes it under its own sensors and compares the two
  (ShadowComparison for the allocator, logic.shadow.Comparison per controller).
- live: the pyscript apps are off and this integration acts in their place: grants and requests into the loads' records,
  the device scripts, the battery settings and the forecast correction; the supply stack uses its own PV nowcast.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_change, async_track_time_interval
from homeassistant.util import dt as dt_util

from . import const as c
from .actions import ACTIONS, Actions
from .controllers import ComfortController, NowcastController, PoolController, SolarController
from .db import Database
from .emdata import EmDataIngest
from .house import House
from .logic import INTERVAL
from .logic.allocation import H, Request, allocate, group_share_w, group_source, need_wh
from .logic.balance import EnergyBalance, iso
from .logic.devices import Device, validate
from .logic.emdata import IntervalAccounting
from .logic.stack import StackInputs, build, consumption_w, tou_sign
from .logic.tracker import PowerTracker
from .overload import Overload
from .registry import LoadRegistry
from .settings import BY_HELPER, SettingsStore

_LOGGER = logging.getLogger(__name__)
BALANCE_SRC = "balance:grid_to_battery"


def _num(state: State | None, default: float | None = None) -> float | None:
    try:
        return float(state.state)  # type: ignore[union-attr]
    except (AttributeError, TypeError, ValueError):
        return default


class Engine:
    def __init__(self, hass: HomeAssistant, options: dict | None = None, dsn: str | None = None) -> None:
        self.hass = hass
        options = options or {}
        self.dsn = dsn  # the database connection string (entry data: a secret)
        self.options = dict(options)  # the entry options this engine was built with: a change reloads the entry
        self.occupancy = options.get(c.OPT_OCCUPANCY) or c.DEFAULT_OCCUPANCY
        self.outdoor = options.get(c.OPT_OUTDOOR) or c.DEFAULT_OUTDOOR
        self.weather = options.get(c.OPT_WEATHER) or c.DEFAULT_WEATHER
        self.live = bool(options.get(c.OPT_LIVE))  # act; otherwise shadow next to pyscript
        self._grants_written: dict[str, tuple | None] = {}
        self.settings = SettingsStore(hass)
        self.registry = LoadRegistry(hass, bool(options.get(c.OPT_REGISTRY)))
        self.own_settings = bool(options.get(c.OPT_SETTINGS))  # see settings.py (the cutover)
        self.own_actions = bool(options.get(c.OPT_ACTIONS))  # device sequences here, not the YAML scripts
        self.settings.on_change.append(self._setting_changed)
        self.actions = Actions(self)
        self.house = House(self, bool(options.get(c.OPT_PRICES)), bool(options.get(c.OPT_OWN_OCCUPANCY)))
        self.overload = Overload(self, options.get(c.OPT_OVERLOAD) or "off")
        self.devices: dict[str, Device] = {}
        self.device_errors: list[tuple[str, str]] = []
        self.seeding = False
        self.emdata: EmDataIngest | None = None
        if options.get(c.OPT_EMDATA):
            dsn = (self.dsn or "").strip()
            db = Database(dsn) if options.get(c.OPT_LOGGING) and dsn else None
            self.emdata = EmDataIngest(hass, options.get(c.OPT_HOST) or c.DEFAULT_HOST,
                                       options.get(c.OPT_DEVICE_ID) or c.DEFAULT_DEVICE_ID, IntervalAccounting(), db,
                                       self._emdata_changed)
        self.balance = EnergyBalance()
        self.tracker = PowerTracker()
        self.stack: tuple[float | None, dict] = (None, {})
        self.allocation: dict[str, Any] | None = None
        self.shadow = ShadowComparison()
        self._decided_for: int | None = None
        self._requests_sig: tuple | None = None
        self._last_tick: float | None = None
        self._unsub: list[Callable[[], None]] = []
        self.comfort = ComfortController(self)
        self.pool = PoolController(self)
        self.solar = SolarController(self, self.comfort, self.pool)
        self.nowcast = NowcastController(self)
        self.controllers = {x.pyscript_entity: x for x in (self.comfort, self.pool, self.solar)}
        self._refresh_lock = asyncio.Lock()

    # ---- helpers
    def _setting(self, entity_id: str) -> str | None:
        return self.settings.helper_state(entity_id) if self.settings.own else None

    def num(self, entity_id: str, default: float | None = None) -> float | None:
        if (v := self._setting(entity_id)) is not None:
            try:
                return float(v)
            except ValueError:
                return default
        return _num(self.hass.states.get(entity_id), default)

    def state(self, entity_id: str) -> str | None:
        if (v := self._setting(entity_id)) is not None:
            return v
        s = self.hass.states.get(entity_id)
        return None if s is None else s.state

    def is_state(self, entity_id: str, value: str) -> bool:
        return self.state(entity_id) == value

    def attrs(self, entity_id: str) -> dict:
        s = self.hass.states.get(entity_id)
        return {} if s is None else dict(s.attributes)

    def load_data(self, key: str) -> dict:
        return self.registry.data(key)

    def device(self, key: str) -> Device | None:
        """The device (config sub-entry) of a load key."""
        return next((d for d in self.devices.values() if d.key == key), None)

    def priority(self, key: str) -> float:
        """A load's priority: its device's; the old helper only for a load without a device."""
        if (d := self.device(key)) is not None:
            return d.priority
        return self.num(c.PRIORITY.format(key), c.DEFAULT_PRIORITY) or 0

    def setpoint_offset(self, key: str) -> float:
        """A comfort load's setpoint offset: its device's; the old helper only for a load without a device."""
        if (d := self.device(key)) is not None:
            return d.setpoint_offset
        return self.num(f"input_number.comfort_offset_{key}", 0.0) or 0.0

    @staticmethod
    def now() -> float:
        return dt_util.utcnow().timestamp()

    async def statistics(self, start: datetime, end: datetime, ids: list[str]) -> dict | None:
        """Recorder hourly means {statistic_id: rows}; None when the recorder is not available."""
        try:
            from homeassistant.components.recorder import get_instance  # noqa: PLC0415
            from homeassistant.components.recorder.statistics import statistics_during_period  # noqa: PLC0415

            return await get_instance(self.hass).async_add_executor_job(
                statistics_during_period, self.hass, start, end, set(ids), "hour", None, {"mean"})
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("Statistics unavailable: %s %s", type(e).__name__, e)
            return None

    async def state_changes(self, entity_id: str, start: datetime, end: datetime) -> list[tuple[datetime, str]] | None:
        """[(last_changed, state)] from start (including the state at start); None when the recorder is not available."""
        try:
            from homeassistant.components.recorder import get_instance, history  # noqa: PLC0415

            def fetch() -> list:
                return history.state_changes_during_period(self.hass, start, end, entity_id,
                                                           include_start_time_state=True).get(entity_id, [])

            states = await get_instance(self.hass).async_add_executor_job(fetch)
            return [(s.last_changed, s.state) for s in states]
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("History unavailable: %s %s", type(e).__name__, e)
            return None

    # ---- devices (config sub-entries). Not used for decisions yet: the shadow still follows pyscript's load registry.
    @callback
    def set_devices(self, devices: dict[str, Device]) -> None:
        self.devices = devices
        self.device_errors = validate(devices)
        if self.device_errors:
            text = "; ".join(f"{devices[i].name if i in devices else i}: {e}" for i, e in self.device_errors)
            _LOGGER.warning("House energy devices are inconsistent: %s", text)
            ir.async_create_issue(self.hass, c.DOMAIN, "devices_invalid", is_fixable=False, severity=ir.IssueSeverity.WARNING,
                                  translation_key="devices_invalid", translation_placeholders={"errors": text})
        else:
            ir.async_delete_issue(self.hass, c.DOMAIN, "devices_invalid")
        async_dispatcher_send(self.hass, c.SIGNAL_DEVICES)
        async_dispatcher_send(self.hass, c.SIGNAL_UPDATE)

    # ---- lifecycle
    @callback
    def _emdata_changed(self) -> None:
        async_dispatcher_send(self.hass, c.SIGNAL_UPDATE)

    @callback
    def start(self, entry: ConfigEntry | None = None) -> None:
        if self.emdata is not None and entry is not None:
            self.emdata.start(entry)
        self.registry.start()
        for name, part in (("house", self.house), ("overload protection", self.overload)):
            try:
                part.start()
            except Exception:
                _LOGGER.exception("Starting the %s failed", name)
        now = self.now()
        self.balance.advance(now)
        for key, eid in c.BALANCE_SOURCES.items():
            self.balance.values[key] = self.num(eid)
        self._unsub += [
            async_track_state_change_event(self.hass, list(c.BALANCE_SOURCES.values()), self._source_changed),
            async_track_time_interval(self.hass, self._balance_tick, timedelta(seconds=c.BALANCE_TICK_S)),
            async_track_time_interval(self.hass, self._allocator_tick, timedelta(seconds=c.ALLOCATOR_TICK_S)),
            async_track_time_interval(self.hass, self._nowcast_tick, timedelta(seconds=c.NOWCAST_TICK_S)),
            async_track_time_interval(self.hass, self._controllers_tick, timedelta(seconds=c.CONTROLLER_TICK_S)),
            async_track_state_change_event(self.hass, list(self.controllers), self._pyscript_published),
            async_track_time_change(self.hass, self._correction_compute, hour=23, minute=49, second=30),
            async_track_time_change(self.hass, self._correction_compare, hour=23, minute=52, second=0),
        ]
        self._nowcast_tick()  # first: live, the supply stack uses its estimate
        self._balance_tick()
        self._allocator_tick()
        self.hass.async_create_task(self._controllers_tick())

    @callback
    def stop(self) -> None:
        self.overload.stop()
        self.house.stop()
        self.registry.stop()
        self.settings.stop_sync()
        while self._unsub:
            self._unsub.pop()()

    # ---- energy balance + supply stack (every 15 s and on every source change)
    @callback
    def _source_changed(self, event: Event[EventStateChangedData]) -> None:
        key = next(k for k, e in c.BALANCE_SOURCES.items() if e == event.data["entity_id"])
        self.balance.set_value(key, _num(event.data["new_state"]), self.now())

    def _annotate(self, entry: dict) -> None:
        s = self.hass.states.get(c.GRID_LAST_NET)
        if s is not None and s.attributes.get("interval_start") == entry["interval_start"]:
            v = _num(s)
            if v is not None:
                entry["shelly_grid_net"] = v

    @callback
    def _balance_tick(self, _now: datetime | None = None) -> None:
        try:
            if self.emdata is not None:
                self.emdata.tick(self.now())
            self.balance.advance(self.now(), self._annotate)
            self.stack = self.build_stack(self.now())
            if self.balance.last is not None and not self.live:
                self.shadow.compare_balance(self.balance.last, self.attrs(c.PYSCRIPT_BALANCE_LAST))
        except Exception:
            _LOGGER.exception("Energy balance tick failed")
        async_dispatcher_send(self.hass, c.SIGNAL_UPDATE)

    def stack_inputs(self, now: float) -> StackInputs:
        nstart = (int(now) // INTERVAL + 1) * INTERVAL
        local = dt_util.as_local(dt_util.utc_from_timestamp(nstart))
        return StackInputs(
            pv_dc_wh=self.nowcast.state if self.live else self.num(c.PV_NEXT_INTERVAL),
            consumption_w=consumption_w(self.balance.last, self.balance.current()),
            tou=tou_sign(self.attrs(c.TOU_PERIODS), local),
            soc=self.num(c.SOC),
            eod_soc=self.num(c.EOD_SOC, 5.0) or 0.0,
            capacity_wh=self.num(c.CAPACITY, 0.0) or 0.0,
            max_discharge_w=self.num(c.MAX_DISCHARGE, 0.0) or 0.0,
            round_trip=self.num(c.ROUND_TRIP, 0.9) or 0.9,
            grid_threshold_a=self.num(c.GRID_THRESHOLD, 0.0) or 0.0,
            voltage=self.num(c.VOLTAGE, 230.0) or 230.0,
            price_surplus=self.num(c.PRICE_SURPLUS),
            price_battery=self.num(c.PRICE_BATTERY),
            price_grid=self.num(c.PRICE_GRID_NEXT),
        )

    def build_stack(self, now: float, exclude_wh: float = 0.0) -> tuple[float | None, dict]:
        price, info = build(self.stack_inputs(now), exclude_wh)
        info["interval_start"] = iso((int(now) // INTERVAL + 1) * INTERVAL)
        return price, info

    # ---- allocator (every 5 s: power tracking; decide before each boundary, at start and when a request changes)
    def _is_on(self, d: dict) -> bool:
        links = d.get("links") or {}
        mains = links.get("mains")
        if mains and self.is_state(mains, "off"):
            return False
        s = self.hass.states.get(links.get("control") or "")
        if s is None:
            return False
        if s.domain == "climate":
            return s.state not in ("off", "unavailable", "unknown")
        return s.state == "on"

    def _power_source(self, key: str, d: dict) -> tuple[str | None, str | None]:
        """(tracking source, power entity). A shared meter is tracked per set of members that are on, so its mean is
        never split over members that were not running while it was measured."""
        if key == "battery_grid_charge":
            return BALANCE_SRC, None
        links = d.get("links") or {}
        if links.get("power"):
            return links["power"], links["power"]
        meter = links.get("power_shared")
        if meter:
            on = [k for k in c.LOADS if k != "battery_grid_charge"
                  and ((self.load_data(k).get("links") or {}).get("power_shared") == meter)
                  and self._is_on(self.load_data(k))]
            return group_source(meter, on), meter
        return None, None

    def _sample_power(self, src: str, entity: str | None) -> float | None:
        if src == BALANCE_SRC:
            return (self.balance.current().get("now_w") or {}).get("grid_to_battery")
        return self.num(entity) if entity else None

    def _track(self, now: float, dt: float) -> None:
        powers: dict[str, float | None] = {}
        for key in c.LOADS:
            src, ent = self._power_source(key, self.load_data(key))
            if src is not None and src not in powers:
                powers[src] = self._sample_power(src, ent)
        self.tracker.sample(now, dt, powers)

    def _first_interval(self, d: dict, now: float) -> bool:
        on_at = (d.get("start") or {}).get("on_at")
        if not on_at:
            return True
        try:
            return now - datetime.fromisoformat(on_at).timestamp() < INTERVAL
        except (TypeError, ValueError):
            return True

    def _committed_wh(self, key: str, info: dict, now: float) -> float | None:
        src, ent = self._power_source(key, info[key]["d"])
        if src is None:
            return None
        w = self.tracker.mean_w(src, self._sample_power(src, ent))
        if w is None:
            return None
        if src.startswith("group:"):
            peaks = {k: float((info[k]["d"].get("profile") or {}).get("peak_w") or 0) for k in c.LOADS
                     if info[k]["on"] and self._power_source(k, info[k]["d"])[0] == src}
            w = group_share_w(w, peaks, key)
            if w is None:
                return None
        return w * H

    def decide(self, now: float, for_start: int, why: str) -> dict:
        enforce = self.is_state(c.ENFORCE, "on")
        info = {}
        for key in c.LOADS:
            d = self.load_data(key)
            on = self._is_on(d)
            if key == "battery_grid_charge":  # the switch is a permission (on all day): running = actually charging
                on = on and (self._sample_power(BALANCE_SRC, None) or 0) > c.GRID_CHARGE_ON_W
            info[key] = {"d": d, "req": d.get("request") or {}, "on": on,
                         "manual": on and (d.get("start") or {}).get("by") == "manual"}
        requested = [k for k in c.LOADS if info[k]["req"].get("want")]
        running = [k for k in requested if info[k]["on"] and not info[k]["manual"]]
        needs = {}
        for k in requested:
            peak_w = float((info[k]["d"].get("profile") or {}).get("peak_w") or 0)
            committed = self._committed_wh(k, info, now) if k in running else None
            needs[k] = {"peak_wh": round(peak_w * H, 1), "committed_wh": None if committed is None else round(committed, 1),
                        "need_wh": round(need_wh(peak_w, committed, self._first_interval(info[k]["d"], now)), 1)}
        exclude = sum(needs[k]["committed_wh"] or 0.0 for k in running)
        _, sinfo = self.build_stack(now, exclude)
        reqs = []
        for k in requested:
            ctrl = info[k]["req"].get("controller") or c.LOADS[k]
            ceiling = info[k]["req"].get("ceiling")
            ceiling = self.num(c.CEILING.format(ctrl)) if ceiling is None else float(ceiling)
            reqs.append(Request(
                key=k, controller=ctrl, need_wh=needs[k]["need_wh"],
                priority=self.priority(k), running=k in running,
                manual=info[k]["manual"], enabled=self.is_state(c.CONTROLLER_ENABLED.format(ctrl), "on"), ceiling=ceiling,
                sources=info[k]["req"].get("sources") or ["pv", "battery", "grid"]))
        grants, left = allocate(reqs, sinfo.get("tranches") or [])
        for k, g in grants.items():
            g.update(needs[k], until=iso(for_start + INTERVAL), shadow=not enforce)
        granted = [g for g in grants.values() if g["state"] == "granted"]
        total = sum(g["need_wh"] for g in granted)
        return {
            "interval_start": iso(for_start), "decided_at": iso(now), "why": why, "grants": grants,
            "granted": len(granted), "granted_wh": round(total, 1),
            "marginal_price": granted[0]["marginal_price"] if granted and total > 0 else None,
            "excluded_wh": round(exclude, 1), "stack": sinfo, "enforce_switch": enforce,
            "would_stop": [k for k in c.LOADS if info[k]["on"] and not info[k]["manual"]
                           and (grants.get(k) or {}).get("state") == "denied"],
            "running_unrequested": [k for k in c.LOADS if info[k]["on"] and not info[k]["manual"] and k not in requested],
            "tranches_left": [{"source": t["source"], "price": t["price"], "left_wh": round(t["left"], 1)} for t in left],
        }

    # ---- live: the writes (the same as pyscript's: load_state_set events and the device scripts)
    def write_load_state(self, key: str, patch: dict, who: str, now: float) -> None:
        self.hass.bus.async_fire(c.LOAD_STATE_EVENT, {"key": key, "patch": patch, "nonce": f"{who}-{key}-{now}"})

    def write_request(self, key: str, d: dict, req: dict, now: float) -> None:
        """A controller's request into the load's record, when it changed (fields as pyscript compares them)."""
        old = d.get("request") or {}
        if any(old.get(x) != req.get(x) for x in ("controller", "want", "mode", "setpoint", "ceiling", "sources", "policy")):
            self.write_load_state(key, {"request": dict(req, at=iso(now))}, req.get("controller") or "house_energy", now)

    def write_grants(self, grants: dict[str, dict], now: float) -> None:
        """Grants into the loads' records when their state, end or price changed (a vanished grant is cleared)."""
        for k in c.LOADS:
            new = grants.get(k)
            sig = None if new is None else (new["state"], new["until"], new.get("marginal_price"))
            if sig == self._grants_written.get(k):
                continue
            self.write_load_state(k, {"grant": None if new is None else dict(new, decided_at=iso(now))}, "allocator", now)
            self._grants_written[k] = sig

    def call(self, domain: str, service: str, data: dict) -> None:
        """Fire and forget (the device scripts take up to a minute; their outcome shows in the load's record)."""
        if domain == "script" and service in ACTIONS and self.own_actions:
            self.actions.run(service, data)
            return
        if self.settings.own and service == "set_value" and (s := BY_HELPER.get(data.get("entity_id"))) is not None:
            self.settings.set(s.key, data["value"])  # the setting; the helper follows while it exists
            async_dispatcher_send(self.hass, c.SIGNAL_SETTINGS)
            return
        self.hass.async_create_task(self.hass.services.async_call(domain, service, data, blocking=False))

    def _setting_changed(self, key: str, value: Any) -> None:
        """Owned settings with a device side (formerly YAML automations on the helpers)."""
        if key == "pool_heating" and self.own_actions:
            self.actions.run("pool_heating_switch", {"on": bool(value)})

    def acting(self, controller: str) -> bool:
        """Live, and the controller's main switch and act switch are on."""
        return self.live and self.is_state(c.CONTROLLER_ENABLED.format(controller), "on") \
            and self.is_state(c.ACT.format(controller), "on")

    def _requests_signature(self) -> tuple:
        out = []
        for k in c.LOADS:
            r = self.load_data(k).get("request") or {}
            out.append((k, bool(r.get("want")), r.get("controller"), tuple(r.get("sources") or ()), r.get("ceiling")))
        return tuple(out)

    @callback
    def _allocator_tick(self, _now: datetime | None = None) -> None:
        try:
            now = self.now()
            dt = 5.0 if self._last_tick is None else min(now - self._last_tick, 30.0)
            self._last_tick = now
            self._track(now, dt)
            istart = int(now) // INTERVAL * INTERVAL
            nstart = istart + INTERVAL
            sig = self._requests_signature()
            decided = None
            if self._decided_for is None:
                decided = self.decide(now, istart, "startup")
                self._decided_for = istart
            elif now >= nstart - c.DECISION_LEAD_S and self._decided_for != nstart:
                decided = self.decide(now, nstart, "boundary")
                self._decided_for = nstart
            elif self._requests_sig is not None and sig != self._requests_sig:
                decided = self.decide(now, self._decided_for, "request changed")
            self._requests_sig = sig
            if decided is not None:
                self.allocation = decided
                if self.live:
                    self.write_grants(decided["grants"], now)
            if self.allocation is not None and not self.live:
                self.shadow.compare_grants(self.allocation, self.attrs(c.PYSCRIPT_ALLOCATOR))
        except Exception:
            _LOGGER.exception("Allocator tick failed")
        async_dispatcher_send(self.hass, c.SIGNAL_UPDATE)


    # ---- controllers in shadow (comfort, pool every 30 s; solar every 15 min; PV nowcast every 15 s)
    @callback
    def _nowcast_tick(self, _now: datetime | None = None) -> None:
        try:
            now = self.now()
            self.nowcast.step(now)
            theirs = self.hass.states.get(self.nowcast.pyscript_entity)
            if theirs is not None and not self.live:
                self.nowcast.compare(now, theirs)
        except Exception:
            _LOGGER.exception("PV nowcast tick failed")
        async_dispatcher_send(self.hass, c.SIGNAL_UPDATE)

    async def _refresh(self, now: float) -> None:
        async with self._refresh_lock:
            for name, fn in (("comfort model", self.comfort.refresh_model), ("pool run time", self.pool.refresh_run_time),
                             ("solar profiles", self.solar.refresh_profiles)):
                try:
                    await fn(now)
                except Exception:
                    _LOGGER.exception("Refreshing the %s failed", name)

    async def _run(self, ctrl: Any, now: float, theirs: State | None = None) -> None:
        try:
            ctrl.step(now)
            if self.live:
                ctrl.act(now)
            elif theirs is not None:
                ctrl.compare(now, theirs)
        except Exception:
            _LOGGER.exception("%s controller step failed", ctrl.name)

    async def _controllers_tick(self, _now: datetime | None = None) -> None:
        """Own timer: a controller decides here only while its pyscript version is not publishing."""
        now = self.now()
        await self._refresh(now)
        for ctrl in (self.comfort, self.pool):
            if self.live or not ctrl.pyscript_fresh(now):
                await self._run(ctrl, now)
        if (self.live or not self.solar.pyscript_fresh(now)) and now - (self.solar.last_own or 0) >= c.SOLAR_TICK_S:
            self.solar.last_own = now
            await self._run(self.solar, now)
        async_dispatcher_send(self.hass, c.SIGNAL_UPDATE)

    @callback
    def _pyscript_published(self, event: Event[EventStateChangedData]) -> None:
        new = event.data["new_state"]
        ctrl = self.controllers.get(event.data["entity_id"])
        if new is None or ctrl is None or self.live:
            return

        async def run() -> None:
            now = self.now()
            await self._refresh(now)
            await self._run(ctrl, now, new)
            async_dispatcher_send(self.hass, c.SIGNAL_UPDATE)

        self.hass.async_create_task(run())

    async def _correction_compute(self, _now: datetime) -> None:
        try:
            await self.solar.compute_correction(self.now())
            if self.live:
                self.solar.apply_correction()
        except Exception:
            _LOGGER.exception("Forecast correction (shadow) failed")

    @callback
    def _correction_compare(self, _now: datetime) -> None:
        if self.live:
            return
        self.solar.compare_correction(self.now())
        async_dispatcher_send(self.hass, c.SIGNAL_UPDATE)


class ShadowComparison:
    """Compares this integration's decisions with the running pyscript version, per quarter-hour (last 24 h)."""

    KEEP = 96

    def __init__(self) -> None:
        self.verdicts: dict[str, dict] = {}  # interval_start -> latest comparison of that interval
        self.current: dict[str, Any] = {}
        self.balance: dict | None = None

    def compare_grants(self, ours: dict, theirs: dict) -> None:
        if not theirs or theirs.get("interval_start") != ours["interval_start"]:
            self.current = {"interval_start": ours["interval_start"], "status": "waiting for the pyscript decision"}
            return
        mine, other = ours["grants"], theirs.get("grants") or {}
        diff = {}
        for k in sorted(set(mine) | set(other)):
            a, b = (mine.get(k) or {}).get("state"), (other.get(k) or {}).get("state")
            if a != b:
                diff[k] = {"ours": a, "pyscript": b}
        self.current = {"interval_start": ours["interval_start"], "status": "differ" if diff else "agree",
                        "differences": diff}
        self.verdicts[ours["interval_start"]] = self.current
        for k in sorted(self.verdicts)[:-self.KEEP]:
            del self.verdicts[k]

    @property
    def intervals(self) -> int:
        return len(self.verdicts)

    @property
    def agreeing(self) -> int:
        return sum(1 for v in self.verdicts.values() if v["status"] == "agree")

    @property
    def recent_differences(self) -> list[dict]:
        return [{"interval_start": k, "grants": v["differences"]}
                for k, v in sorted(self.verdicts.items()) if v["status"] == "differ"][-8:]

    def compare_balance(self, ours: dict, theirs: dict) -> None:
        if not theirs or theirs.get("interval_start") != ours["interval_start"]:
            return
        self.balance = {"interval_start": ours["interval_start"],
                        **{p: round(ours[p] - float(theirs.get(p) or 0), 1)
                           for p in ("consumption", "solar_surplus", "grid_to_battery", "pv_dc")}}
