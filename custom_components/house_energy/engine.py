"""The integration's engine: reads Home Assistant states, runs the logic, keeps the results for the sensors.

SHADOW ONLY: this version never writes anything (no load_state_set events, no service calls). It decides exactly what the
pyscript allocator decides, publishes it under its own sensors and compares the two (ShadowComparison).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.util import dt as dt_util

from . import const as c
from .db import Database
from .emdata import EmDataIngest
from .logic import INTERVAL
from .logic.allocation import H, Request, allocate, group_share_w, group_source, need_wh
from .logic.balance import EnergyBalance, iso
from .logic.emdata import IntervalAccounting
from .logic.stack import StackInputs, build, consumption_w, tou_sign
from .logic.tracker import PowerTracker

_LOGGER = logging.getLogger(__name__)
BALANCE_SRC = "balance:grid_to_battery"


def _num(state: State | None, default: float | None = None) -> float | None:
    try:
        return float(state.state)  # type: ignore[union-attr]
    except (AttributeError, TypeError, ValueError):
        return default


class Engine:
    def __init__(self, hass: HomeAssistant, options: dict | None = None) -> None:
        self.hass = hass
        options = options or {}
        self.emdata: EmDataIngest | None = None
        if options.get(c.OPT_EMDATA):
            dsn = (options.get(c.OPT_DSN) or "").strip()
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

    # ---- helpers
    def num(self, entity_id: str, default: float | None = None) -> float | None:
        return _num(self.hass.states.get(entity_id), default)

    def is_state(self, entity_id: str, value: str) -> bool:
        s = self.hass.states.get(entity_id)
        return s is not None and s.state == value

    def attrs(self, entity_id: str) -> dict:
        s = self.hass.states.get(entity_id)
        return {} if s is None else dict(s.attributes)

    def load_data(self, key: str) -> dict:
        return dict(self.attrs(c.LOAD_STATE.format(key)).get("data") or {})

    @staticmethod
    def now() -> float:
        return dt_util.utcnow().timestamp()

    # ---- lifecycle
    @callback
    def _emdata_changed(self) -> None:
        async_dispatcher_send(self.hass, c.SIGNAL_UPDATE)

    @callback
    def start(self, entry: ConfigEntry | None = None) -> None:
        if self.emdata is not None and entry is not None:
            self.emdata.start(entry)
        now = self.now()
        self.balance.advance(now)
        for key, eid in c.BALANCE_SOURCES.items():
            self.balance.values[key] = self.num(eid)
        self._unsub += [
            async_track_state_change_event(self.hass, list(c.BALANCE_SOURCES.values()), self._source_changed),
            async_track_time_interval(self.hass, self._balance_tick, timedelta(seconds=c.BALANCE_TICK_S)),
            async_track_time_interval(self.hass, self._allocator_tick, timedelta(seconds=c.ALLOCATOR_TICK_S)),
        ]
        self._balance_tick()
        self._allocator_tick()

    @callback
    def stop(self) -> None:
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
            if self.balance.last is not None:
                self.shadow.compare_balance(self.balance.last, self.attrs(c.PYSCRIPT_BALANCE_LAST))
        except Exception:
            _LOGGER.exception("Energy balance tick failed")
        async_dispatcher_send(self.hass, c.SIGNAL_UPDATE)

    def stack_inputs(self, now: float) -> StackInputs:
        nstart = (int(now) // INTERVAL + 1) * INTERVAL
        local = dt_util.as_local(dt_util.utc_from_timestamp(nstart))
        return StackInputs(
            pv_dc_wh=self.num(c.PV_NEXT_INTERVAL),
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
                priority=self.num(c.PRIORITY.format(k), c.DEFAULT_PRIORITY) or 0, running=k in running,
                manual=info[k]["manual"], enabled=self.is_state(c.CONTROLLER_ENABLED.format(ctrl), "on"), ceiling=ceiling,
                sources=info[k]["req"].get("sources") or ["pv", "battery", "grid"]))
        grants, left = allocate(reqs, sinfo.get("tranches") or [])
        for k, g in grants.items():
            g.update(needs[k], until=iso(for_start + INTERVAL), shadow=True)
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
            if self.allocation is not None:
                self.shadow.compare_grants(self.allocation, self.attrs(c.PYSCRIPT_ALLOCATOR))
        except Exception:
            _LOGGER.exception("Allocator tick failed")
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
