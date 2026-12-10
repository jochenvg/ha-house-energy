"""The engine: reads Home Assistant states through roles and devices, runs the pure logic on timers and publishes results.

It owns the settings, the load states, the house state (prices, cost model, occupancy), the executor, the controllers,
overload protection and the optional EMData ingest. Nothing in here names an entity of any installation.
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
from .battery_planner import SolarController
from .controllers import ComfortController, NowcastController, ScheduleController
from .db import Database
from .emdata import EmDataIngest
from .executor import Executor
from .house import House
from .loads import LoadStore
from .logic import INTERVAL, tou
from .logic.allocation import H, Request, allocate, group_share_w, group_source, need_wh
from .logic.balance import EnergyBalance, iso
from .logic.devices import Device, validate
from .logic.emdata import IntervalAccounting
from .logic.pvmodel import Site, solar_hours
from .logic.stack import StackInputs, build, consumption_w
from .logic.tracker import PowerTracker
from .overload import Overload
from .settings import SettingsStore

_LOGGER = logging.getLogger(__name__)

# the balance's four sources -> the roles that supply them
REGISTERED_S = 120  # a start registered this recently keeps its owner when the load switches on
BALANCE_ROLES = {"grid": "grid_power", "inv_ac": "inverter_power", "pv": "pv_power", "bat": "battery_power"}


def _num(state: State | None, default: float | None = None) -> float | None:
    try:
        return float(state.state)  # type: ignore[union-attr]
    except (AttributeError, TypeError, ValueError):
        return default


def parse_lines(text: str) -> dict[str, str]:
    """'a=b' per line (or comma separated) as a dict."""
    out = {}
    for part in str(text or "").replace(",", "\n").splitlines():
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() and v.strip():
                out[k.strip()] = v.strip()
    return out


class Engine:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        opts = entry.options
        self.roles: dict[str, str] = {k: v for k, v in (opts.get(c.OPT_ROLES) or {}).items() if v}
        self.p = c.Params(opts.get(c.OPT_PARAMS))
        self.dsn = entry.data.get(c.OPT_DSN)
        self.options = dict(opts)
        self.settings = SettingsStore(hass)
        self.loads = LoadStore(hass)
        self.devices: dict[str, Device] = {}
        self.device_errors: list[tuple[str, str]] = []
        self.house = House(self)
        self.executor = Executor(self)
        self.overload = Overload(self)
        self.emdata: EmDataIngest | None = None
        self.balance = EnergyBalance()
        self.tracker = PowerTracker()
        self.stack: tuple[float | None, dict] = (None, {})
        self.allocation: dict[str, Any] | None = None
        self._grants_written: dict[str, tuple | None] = {}
        self._decided_for: int | None = None
        self._requests_sig: tuple | None = None
        self._last_tick: float | None = None
        self._last_interval: str | None = None
        self._unsub: list[Callable[[], None]] = []
        self.comfort = ComfortController(self)
        self.schedule = ScheduleController(self)
        self.nowcast = NowcastController(self)
        self.solar = SolarController(self, self.comfort, self.schedule)
        self.controllers = (self.comfort, self.schedule, self.solar, self.nowcast)
        self._refresh_lock = asyncio.Lock()
        self.settings.on_change.append(self._setting_changed)
        self.house.listeners.append(self._emit)
        self.overload.listeners.append(self._emit)
        self.loads.listen(lambda _k: self._emit())

    @callback
    def _emit(self) -> None:
        async_dispatcher_send(self.hass, c.SIGNAL_UPDATE)

    # ---- configuration accessors
    def role(self, key: str) -> str | None:
        return self.roles.get(key)

    def st(self, entity_id: str | None) -> str | None:
        if not entity_id:
            return None
        s = self.hass.states.get(entity_id)
        return None if s is None else s.state

    def num(self, entity_id: str | None, default: float | None = None) -> float | None:
        return _num(self.hass.states.get(entity_id) if entity_id else None, default)

    def attr(self, entity_id: str | None, name: str) -> Any:
        s = self.hass.states.get(entity_id) if entity_id else None
        return None if s is None else s.attributes.get(name)

    def rstate(self, role: str) -> str | None:
        return self.st(self.role(role))

    def rnum(self, role: str, default: float | None = None) -> float | None:
        return self.num(self.role(role), default)

    def rattrs(self, role: str) -> dict:
        s = self.hass.states.get(self.role(role) or "")
        return {} if s is None else dict(s.attributes)

    def attrs(self, entity_id: str) -> dict:
        s = self.hass.states.get(entity_id)
        return {} if s is None else dict(s.attributes)

    @property
    def ready(self) -> bool:
        """The roles the balance needs are set."""
        return all(self.role(r) for r in BALANCE_ROLES.values())

    @staticmethod
    def now() -> float:
        return dt_util.utcnow().timestamp()

    def local(self, now: float | None = None) -> datetime:
        return dt_util.as_local(dt_util.utc_from_timestamp(self.now() if now is None else now))

    def pv_site(self) -> Site:
        p = self.p
        return Site(lat=self.hass.config.latitude, lon=self.hass.config.longitude, tilt=float(p.pv_tilt),
                    azimuth=float(p.pv_azimuth), k=float(p.pv_array_factor), cap_w=float(p.pv_max_dc_w))

    def battery_capacity_kwh(self) -> float:
        wh = self.rnum("battery_capacity")
        return wh / 1000 if wh else float(self.p.battery_capacity_kwh)

    def solar_hours(self, now: float) -> list[int]:
        """Local hours where a solar-only load lands on the next battery day, best first."""
        tz = dt_util.get_default_time_zone()
        from .logic import comfort as cf  # noqa: PLC0415

        return solar_hours(cf.day_start_ts(self.local(now), tz, int(self.p.day_start_hour)), self.pv_site(), tz)

    def acting(self, controller: str) -> bool:
        """The master `act` setting and the controller's own switch are on."""
        return self.settings.on("act") and self.settings.on(f"{controller}_enabled")

    def is_on(self, d: Device) -> bool:
        for r in d.requires:  # a device behind a switched-off mains does not run
            rd = self.devices.get(r)
            if rd is not None and rd.role == "mains" and self.st(rd.entity) == "off":
                return False
        s = self.hass.states.get(d.entity)
        if s is None or s.state in c.NOT_AVAILABLE:  # its integration is away: its own power reading tells
            return self.draws_power(d)
        if s.domain == "climate":
            return s.state not in c.OFF_STATES
        return s.state == "on"

    def draws_power(self, d: Device) -> bool:
        """The load's own power sensor reads above `running_power_w` (a shared meter says nothing about one load)."""
        w = self.num(d.power_sensor)
        return w is not None and w > float(self.p.running_power_w)

    def unreachable(self, d: Device) -> bool:
        """The device's own entity is unavailable while the mains it needs (if any) is on: the integration behind it is
        restarting or lost: no decision is made for it (a device behind a switched-off mains is simply off)."""
        s = self.st(d.entity)
        if s is not None and s not in c.NOT_AVAILABLE:
            return False
        return all(self.st(self.devices[r].entity) != "off" for r in d.requires
                   if r in self.devices and self.devices[r].role == "mains")

    def device_for(self, key: str) -> Device | None:
        return self.devices.get(key)

    # ---- devices
    @callback
    def set_devices(self, devices: dict[str, Device]) -> None:
        self.device_errors = validate(devices)
        self.devices = dict(devices)
        gc = self.role("battery_grid_charge_switch")
        if gc:
            self.devices[c.GRID_CHARGE_KEY] = Device(id=c.GRID_CHARGE_KEY, key=c.GRID_CHARGE_KEY, name="Battery grid charge",
                                                     role="load", entity=gc, kind=c.GRID_CHARGE_KEY)
        self.settings.set_definitions(d for d in devices.values())
        if self.device_errors:
            text = "; ".join(f"{devices[i].name if i in devices else i}: {e}" for i, e in self.device_errors)
            _LOGGER.warning("House energy devices are inconsistent: %s", text)
            ir.async_create_issue(self.hass, c.DOMAIN, "devices_invalid", is_fixable=False,
                                  severity=ir.IssueSeverity.WARNING, translation_key="devices_invalid",
                                  translation_placeholders={"errors": text})
        else:
            ir.async_delete_issue(self.hass, c.DOMAIN, "devices_invalid")

    def config_problems(self) -> list[str]:
        """Configured entities that do not exist (a role or a device's entities)."""
        out = [f"role {r} = {e}" for r, e in sorted(self.roles.items()) if self.hass.states.get(e) is None]
        for k, d in sorted(self.devices.items()):
            for what, eid in (("entity", d.entity), ("power_sensor", d.power_sensor), ("shared_power_sensor",
                                                                                         d.shared_power_sensor),
                              ("stop_sensor", d.stop_sensor), *[("temperature", t) for t in d.temperature_sensors]):
                if eid and self.hass.states.get(eid) is None:
                    out.append(f"{k}.{what} = {eid}")
        return out

    # ---- recorder helpers
    async def statistics(self, start: datetime, end: datetime, ids: list[str],
                         types: set[str] | None = None) -> dict | None:
        """Recorder hourly statistics {statistic_id: rows} (means by default); None when the recorder is not available."""
        try:
            from homeassistant.components.recorder import get_instance  # noqa: PLC0415
            from homeassistant.components.recorder.statistics import statistics_during_period  # noqa: PLC0415

            return await get_instance(self.hass).async_add_executor_job(
                statistics_during_period, self.hass, start, end, set(ids), "hour", None, types or {"mean"})
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Statistics unavailable: %s %s", type(err).__name__, err)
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
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("History unavailable: %s %s", type(err).__name__, err)
            return None

    # ---- lifecycle
    def build_meter(self) -> None:
        """Build the meter ingest (when configured). Before the platforms load, so that its sensors are created."""
        if self.emdata is not None:
            return
        p = self.p
        channels = parse_lines(p.emdata_channels)
        if not (p.emdata_enabled and p.emdata_host and p.emdata_device_id and channels):
            return
        live = parse_lines(p.emdata_live_power)
        dsn = (self.dsn or "").strip()
        db = Database(dsn) if p.database_logging and dsn else None
        self.emdata = EmDataIngest(self.hass, p.emdata_host, p.emdata_device_id, IntervalAccounting(channels=channels), db,
                                   self._emdata_changed, live_power=live)

    @callback
    def _emdata_changed(self) -> None:
        async_dispatcher_send(self.hass, c.SIGNAL_UPDATE)

    @callback
    def start(self, entry: ConfigEntry | None = None) -> None:
        self.build_meter()
        if self.emdata is not None and entry is not None:
            self.emdata.start(entry)
        self.house.start()
        try:
            self.overload.start()
        except Exception:
            _LOGGER.exception("Starting overload protection failed")
        now = self.now()
        self.balance.advance(now)
        sources = [self.role(r) for r in BALANCE_ROLES.values() if self.role(r)]
        for key, role in BALANCE_ROLES.items():
            self.balance.values[key] = self.rnum(role)
        self._unsub += [
            async_track_time_interval(self.hass, self._balance_tick, timedelta(seconds=c.BALANCE_TICK_S)),
            async_track_time_interval(self.hass, self._allocator_tick, timedelta(seconds=c.ALLOCATOR_TICK_S)),
            async_track_time_interval(self.hass, self._nowcast_tick, timedelta(seconds=c.NOWCAST_TICK_S)),
            async_track_time_interval(self.hass, self._controllers_tick, timedelta(seconds=c.CONTROLLER_TICK_S)),
            async_track_time_change(self.hass, self._correction, hour=23, minute=49, second=30),
        ]
        if sources:
            self._unsub.append(async_track_state_change_event(self.hass, sources, self._source_changed))
        controls = [d.entity for k, d in self.devices.items() if d.role == "load" and k != c.GRID_CHARGE_KEY]
        if controls:
            self._unsub.append(async_track_state_change_event(self.hass, controls, self._control_changed))
        if self.ready:
            self._nowcast_tick()
            self._balance_tick()
            self._allocator_tick()
        self.hass.async_create_task(self._controllers_tick())

    @callback
    def stop(self) -> None:
        self.overload.stop()
        self.house.stop()
        while self._unsub:
            self._unsub.pop()()

    async def async_flush(self) -> None:
        await self.settings.async_flush()
        await self.loads.async_flush()
        await self.house.async_flush()
        if self.emdata is not None:
            await self.emdata.async_close()

    # ---- start classification: who started the load that runs now
    @callback
    def _control_changed(self, event: Event[EventStateChangedData]) -> None:
        """A load switched on or off. On: the start registered by the executor within REGISTERED_S keeps its owner, else
        "automation" when the change carries an automation context, else "manual". Off: the owner is cleared."""
        eid = event.data["entity_id"]
        key = next((k for k, d in self.devices.items() if d.entity == eid and d.role == "load"), None)
        old, new = event.data["old_state"], event.data["new_state"]
        if key is None or old is None or new is None or old.state == new.state:
            return
        if old.state in c.NOT_AVAILABLE or new.state in c.NOT_AVAILABLE:
            return
        was_on, now_on = old.state != "off", new.state != "off"
        if was_on == now_on:
            return
        now = dt_util.now()
        if not now_on:
            self.loads.patch(key, "start", by=None, off_at=now.isoformat())
            return
        start = self.loads.get(key).start
        at = dt_util.parse_datetime(str(start.at or ""))
        registered = start.by not in (None, "", "manual", "automation") and at is not None \
            and (now - at).total_seconds() < REGISTERED_S
        if registered:
            self.loads.patch(key, "start", on_at=now.isoformat())
            return
        auto = new.context.parent_id is not None
        self.loads.patch(key, "start", by="automation" if auto else "manual", at=now.isoformat(), on_at=now.isoformat(),
                         reason="classified: " + ("automation context" if auto else "no registration, no automation context"))
        _LOGGER.info("Load %s switched on: started by %s", key, "automation" if auto else "manual")

    # ---- energy balance + supply stack
    @callback
    def _source_changed(self, event: Event[EventStateChangedData]) -> None:
        eid = event.data["entity_id"]
        for key, role in BALANCE_ROLES.items():
            if self.role(role) == eid:
                self.balance.set_value(key, _num(event.data["new_state"]), self.now())

    def meter_last(self, channel: str) -> tuple[float, dict] | None:
        """The last finished quarter-hour of a meter channel (by its configured name), or None."""
        if self.emdata is None:
            return None
        acc = self.emdata.accounting
        comp = next((k for k, n in acc.channels.items() if n == channel), None)
        return None if comp is None else acc.last(comp)

    def meter_history(self, channel: str) -> list[dict]:
        """The meter channel's finished quarter-hours (newest last), or [] without meter ingest."""
        if self.emdata is None:
            return []
        acc = self.emdata.accounting
        comp = next((k for k, n in acc.channels.items() if n == channel), None)
        return [] if comp is None else list(acc.history[comp])

    def _annotate(self, entry: dict) -> None:
        last = self.meter_last("grid")
        if last is not None and last[1]["interval_start"] == entry["interval_start"]:
            entry["meter_grid_net"] = last[0]

    @callback
    def _balance_tick(self, _now: datetime | None = None) -> None:
        try:
            if self.emdata is not None:
                self.emdata.tick(self.now())
            self.balance.advance(self.now(), self._annotate)
            if self.balance.istart is not None:
                self.house.record_price(iso(self.balance.istart))
            self.house.settle(self.meter_history("grid"), self.balance.history)
            self.house.settle_production(self.balance.history)
            self.stack = self.build_stack(self.now())
            self._interval_closed()
        except Exception:
            _LOGGER.exception("Energy balance tick failed")
        async_dispatcher_send(self.hass, c.SIGNAL_UPDATE)

    def _interval_closed(self) -> None:
        """A quarter-hour finished: the battery cost model takes its grid import (the meter's when ingested)."""
        last = self.balance.last
        if last is None or last["interval_start"] == self._last_interval:
            return
        first = self._last_interval is None
        self._last_interval = last["interval_start"]
        if first or last.get("partial"):
            return
        import_wh = last["import"]
        m = self.meter_last("grid")
        if m is not None and m[1]["interval_start"] == last["interval_start"]:
            import_wh = m[1]["import_wh"]
        self.house.interval_done(last["interval_start"], import_wh / 1000)

    def grid_threshold_a(self) -> float:
        thr = self.overload.thr.get("state")
        if thr is not None:
            return float(thr)
        p = self.p
        return min(float(p.overload_level1_cap_a),
                   (float(p.contracted_power_w) - float(p.overload_reserve_vacant_w))
                   / (float(p.nominal_voltage) * float(p.default_power_factor)))

    def battery_price(self) -> float | None:
        v = self.house.delivered()
        if v is not None:
            return v
        return round(self.settings.num("price_offpeak") / (self.house.rte() ** 0.5), 4)

    def stack_inputs(self, now: float) -> StackInputs:
        p, s = self.p, self.settings
        nstart = (int(now) // INTERVAL + 1) * INTERVAL
        local = dt_util.as_local(dt_util.utc_from_timestamp(nstart))
        period = tou.period(self.rattrs("battery_tou_periods"), local, int(p.day_start_hour), int(p.day_end_hour))
        grid_next = self.house.grid_next()[0] if self.house.has_prices else s.num("price_peak")
        return StackInputs(
            pv_dc_wh=self.nowcast.state, consumption_w=consumption_w(self.balance.last, self.balance.current()),
            tou=period["sign"] or None, soc=self.rnum("battery_soc"),
            eod_soc=self.rnum("battery_end_of_discharge", float(p.battery_end_of_discharge_pct)) or 0.0,
            capacity_wh=self.battery_capacity_kwh() * 1000,
            max_discharge_w=self.rnum("battery_max_discharge_power", float(p.battery_max_discharge_kw) * 1000) or 0.0,
            round_trip=self.house.rte(), grid_threshold_a=self.grid_threshold_a(),
            voltage=self.rnum("grid_voltage", float(p.nominal_voltage)) or float(p.nominal_voltage),
            price_surplus=s.num("price_surplus"), price_battery=self.battery_price(), price_grid=grid_next,
            inverter_eff=float(p.inverter_efficiency), pf_assumed=float(p.assumed_power_factor),
            soc_margin=float(p.battery_reserve_margin_pct))

    def build_stack(self, now: float, exclude_wh: float = 0.0) -> tuple[float | None, dict]:
        price, info = build(self.stack_inputs(now), exclude_wh)
        info["interval_start"] = iso((int(now) // INTERVAL + 1) * INTERVAL)
        return price, info

    # ---- allocator
    def _allocated(self) -> list[Device]:
        return [d for d in self.devices.values() if d.role == "load" and d.kind in ("climate", "timed", "thermal")]

    def _power_source(self, d: Device) -> tuple[str | None, str | None]:
        """(tracking source, power entity). A shared meter is tracked per set of members that are on, so its mean is
        never split over members that were not running while it was measured."""
        if d.power_sensor:
            return d.power_sensor, d.power_sensor
        meter = d.shared_power_sensor
        if meter:
            on = [k for k, x in self.devices.items() if x.role == "load" and x.shared_power_sensor == meter and self.is_on(x)]
            return group_source(meter, on), meter
        return None, None

    def _track(self, now: float, dt: float) -> None:
        powers: dict[str, float | None] = {}
        for d in self._allocated():
            src, ent = self._power_source(d)
            if src is not None and src not in powers:
                powers[src] = self.num(ent)
        self.tracker.sample(now, dt, powers)

    def _first_interval(self, key: str, now: float) -> bool:
        on_at = self.loads.get(key).start.on_at
        if not on_at:
            return True
        try:
            return now - datetime.fromisoformat(on_at).timestamp() < INTERVAL
        except (TypeError, ValueError):
            return True

    def _committed_wh(self, d: Device, info: dict, now: float) -> float | None:
        src, ent = self._power_source(d)
        if src is None:
            return None
        w = self.tracker.mean_w(src, self.num(ent))
        if w is None:
            return None
        if src.startswith("group:"):
            peaks = {k: info[k]["d"].power_w for k in info if info[k]["on"] and self._power_source(info[k]["d"])[0] == src}
            w = group_share_w(w, peaks, d.key)
            if w is None:
                return None
        return w * H

    def decide(self, now: float, for_start: int, why: str) -> dict:
        info = {}
        for d in self._allocated():
            ls = self.loads.get(d.key)
            on = self.is_on(d)
            info[d.key] = {"d": d, "ls": ls, "req": ls.request, "on": on, "manual": on and ls.start.by == "manual"}
        requested = [k for k in info if info[k]["req"].want]
        running = [k for k in requested if info[k]["on"] and not info[k]["manual"]]
        needs = {}
        for k in requested:
            d = info[k]["d"]
            committed = self._committed_wh(d, info, now) if k in running else None
            needs[k] = {"peak_wh": round(d.power_w * H, 1), "committed_wh": None if committed is None else round(committed, 1),
                        "need_wh": round(need_wh(d.power_w, committed, self._first_interval(k, now)), 1)}
        exclude = sum(needs[k]["committed_wh"] or 0.0 for k in running)
        _, sinfo = self.build_stack(now, exclude)
        reqs = []
        for k in requested:
            r = info[k]["req"]
            ctrl = r.controller or "comfort"
            reqs.append(Request(key=k, controller=ctrl, need_wh=needs[k]["need_wh"], priority=self.settings.num(f"{k}.priority"),
                                running=k in running, manual=info[k]["manual"],
                                enabled=self.settings.on(f"{ctrl}_enabled"), ceiling=r.ceiling,
                                sources=list(r.sources or ["pv", "battery", "grid"])))
        grants, left = allocate(reqs, sinfo.get("tranches") or [])
        for k, g in grants.items():
            g.update(needs[k], until=iso(for_start + INTERVAL))
        granted = [g for g in grants.values() if g["state"] == "granted"]
        total = sum(g["need_wh"] for g in granted)
        return {
            "interval_start": iso(for_start), "decided_at": iso(now), "why": why, "grants": grants,
            "granted": len(granted), "granted_wh": round(total, 1),
            "marginal_price": granted[0]["marginal_price"] if granted and total > 0 else None,
            "excluded_wh": round(exclude, 1), "stack": sinfo,
            "would_stop": [k for k in info if info[k]["on"] and not info[k]["manual"]
                           and (grants.get(k) or {}).get("state") == "denied"],
            "running_unrequested": [k for k in info if info[k]["on"] and not info[k]["manual"] and k not in requested],
            "tranches_left": [{"source": t["source"], "price": t["price"], "left_wh": round(t["left"], 1)} for t in left],
        }

    def write_grants(self, grants: dict[str, dict], now: float) -> None:
        """Grants into the loads' states when their state, end or price changed (a vanished grant is cleared)."""
        for d in self._allocated():
            k = d.key
            new = grants.get(k)
            sig = None if new is None else (new["state"], new["until"], new.get("marginal_price"))
            if sig == self._grants_written.get(k):
                continue
            self.loads.set_grant(k, None if new is None else dict(new, decided_at=iso(now)))
            self._grants_written[k] = sig

    def _requests_signature(self) -> tuple:
        out = []
        for d in self._allocated():
            r = self.loads.get(d.key).request
            out.append((d.key, bool(r.want), r.controller, tuple(r.sources or ()), r.ceiling))
        return tuple(out)

    @callback
    def _allocator_tick(self, _now: datetime | None = None) -> None:
        if not self.ready:
            return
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
                self.write_grants(decided["grants"], now)
        except Exception:
            _LOGGER.exception("Allocator tick failed")
        async_dispatcher_send(self.hass, c.SIGNAL_UPDATE)

    # ---- controllers
    @callback
    def _nowcast_tick(self, _now: datetime | None = None) -> None:
        if not self.role("pv_power"):
            return
        try:
            self.nowcast.step(self.now())
        except Exception:
            _LOGGER.exception("PV nowcast tick failed")
        async_dispatcher_send(self.hass, c.SIGNAL_UPDATE)

    async def _refresh(self, now: float) -> None:
        async with self._refresh_lock:
            for name, fn in (("comfort model", self.comfort.refresh_model),
                             ("scheduled run times", self.schedule.refresh_run_time),
                             ("load profiles", self.solar.refresh_profiles)):
                try:
                    await fn(now)
                except Exception:
                    _LOGGER.exception("Refreshing the %s failed", name)

    async def _run(self, ctrl: Any, now: float) -> None:
        try:
            ctrl.step(now)
            ctrl.act(now)
        except Exception:
            _LOGGER.exception("%s controller step failed", ctrl.name)

    async def _controllers_tick(self, _now: datetime | None = None) -> None:
        now = self.now()
        await self._refresh(now)
        for ctrl in (self.comfort, self.schedule):
            await self._run(ctrl, now)
        if self.role("battery_soc") and now - self.solar.last_own >= c.SOLAR_TICK_S:
            self.solar.last_own = now
            await self._run(self.solar, now)
            if self.solar.state is None:  # no plan (an input is missing, e.g. just after a start): try again next tick
                self.solar.last_own = 0.0
        async_dispatcher_send(self.hass, c.SIGNAL_UPDATE)

    async def _correction(self, _now: datetime) -> None:
        try:
            await self.solar.compute_correction(self.now())
            self.solar.apply_correction()
        except Exception:
            _LOGGER.exception("Forecast correction failed")

    # ---- settings with a side effect
    def _setting_changed(self, key: str, value: Any) -> None:
        """A device's `allowed` setting: stop it and cut mains the policy no longer wants, or restore them."""
        if key.endswith(".allowed"):
            self.executor.submit("allowed", key.split(".", 1)[0], on=bool(value))
        async_dispatcher_send(self.hass, c.SIGNAL_SETTINGS)
