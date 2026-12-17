"""House-level state: energy prices, the battery cost model and occupancy.

Prices: the grid price now and for the next quarter-hour come from the tariff schedule role (on = off-peak) and the two
price settings. The battery cost model (logic.prices) runs once per finished quarter-hour from the battery's charge and
discharge counters and the grid import of that interval.

Occupancy: occupied while the "House occupied" setting is on, or any entity labelled with the occupancy label had a real
state change (not from or to unavailable/unknown) within the hold time.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import timedelta
from typing import TYPE_CHECKING

from homeassistant.core import Event, EventStateChangedData, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, NOT_AVAILABLE
from .logic import prices as pr
from .logic import production as prod
from .logic import settlement as stl

if TYPE_CHECKING:
    from .engine import Engine

_LOGGER = logging.getLogger(__name__)
PRICE_PERIOD = {True: "offpeak", False: "peak"}
WEEK_REFRESH = timedelta(hours=1)  # how often the tariff schedule's weekly blocks are read again


class House:
    def __init__(self, engine: Engine) -> None:
        self.e = engine
        self.hass = engine.hass
        self.cost: dict = {}  # the battery cost model's state
        self.activity: dict = {}  # {"last_activity": iso, "last_activity_entity": eid}
        self.settlement = stl.Settlement()  # what the grid bills: the net of each quarter-hour
        self.production = prod.Production()  # PV production (DC), before the battery
        self.price_log: dict[str, tuple[float, float]] = {}  # interval start -> (import price, export price) when it began
        self.sources: list[str] = []
        self.week: dict | None = None  # the tariff schedule's weekly blocks (a schedule helper only)
        self._store: Store = Store(self.hass, 1, f"{DOMAIN}.house")
        self._unsub: list[Callable[[], None]] = []
        self._sources_unsub: Callable[[], None] | None = None
        self.listeners: list[Callable[[], None]] = []

    # ---- persistence
    async def async_load(self) -> None:
        stored = await self._store.async_load() or {}
        self.cost = dict(stored.get("cost") or {})
        self.activity = dict(stored.get("activity") or {})
        self.settlement = stl.Settlement.from_dict(stored.get("settlement"))
        self.production = prod.Production.from_dict(stored.get("production"))

    def _payload(self) -> dict:
        return {"cost": self.cost, "activity": self.activity, "settlement": self.settlement.to_dict(),
                "production": self.production.to_dict()}

    def _save(self) -> None:
        self._store.async_delay_save(self._payload, 10)

    async def async_flush(self) -> None:
        await self._store.async_save(self._payload())

    def _changed(self) -> None:
        for f in self.listeners:
            f()

    @callback
    def start(self) -> None:
        self._watch_sources()
        self._unsub.append(self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_updated))
        self._unsub.append(async_track_time_interval(self.hass, self._minute, timedelta(minutes=1)))
        self._unsub.append(async_track_time_interval(self.hass, self._refresh_week, WEEK_REFRESH))
        self.hass.async_create_task(self.async_refresh_week())
        if not self.activity.get("last_activity"):  # first start: assume occupied for the hold time
            self.activity = {"last_activity": dt_util.now().isoformat(), "last_activity_entity": ""}
            self._save()

    @callback
    def stop(self) -> None:
        while self._unsub:
            self._unsub.pop()()
        if self._sources_unsub is not None:
            self._sources_unsub()
            self._sources_unsub = None

    @callback
    def _minute(self, _now: object = None) -> None:
        self._changed()

    @callback
    def _refresh_week(self, _now: object = None) -> None:
        self.hass.async_create_task(self.async_refresh_week())

    async def async_refresh_week(self) -> None:
        """Read the tariff schedule's weekly blocks (schedule.get_schedule). Next interval's price comes from them: the
        schedule's next_event cannot tell a block that ends where the next one begins (22:00-24:00, 00:00-08:00) from a
        change of tariff. Kept as it was when the call fails; unset when the role is not a schedule helper."""
        eid = self.e.role("offpeak_schedule")
        if not eid or not eid.startswith("schedule."):
            self.week = None
            return
        try:
            resp = await self.hass.services.async_call("schedule", "get_schedule", {"entity_id": eid}, blocking=True,
                                                       return_response=True)
        except (HomeAssistantError, ValueError) as err:
            _LOGGER.debug("Prices: the weekly blocks of %s could not be read (%s)", eid, err)
            return
        week = (resp or {}).get(eid)
        if isinstance(week, dict) and week:
            self.week = {d: [{"from": str(b["from"]), "to": str(b["to"])} for b in blocks] for d, blocks in week.items()}

    # ---- prices
    @property
    def has_prices(self) -> bool:
        return self.e.role("offpeak_schedule") is not None

    @property
    def has_cost_model(self) -> bool:
        return all(self.e.role(r) for r in ("battery_total_charge", "battery_total_discharge", "battery_energy"))

    def rte(self) -> float:
        return self.e.settings.num("battery_round_trip_efficiency") or 0.9

    def _price(self, offpeak: bool) -> float:
        return self.e.settings.num("price_offpeak" if offpeak else "price_peak")

    def offpeak_now(self) -> bool:
        return self.e.rstate("offpeak_schedule") == "on"

    def grid_now(self) -> tuple[float, str]:
        v = self.offpeak_now()
        return self._price(v), PRICE_PERIOD[v]

    def grid_next(self) -> tuple[float, str, str]:
        now = dt_util.now()
        ev = dt_util.parse_datetime(str(self.e.rattrs("offpeak_schedule").get("next_event") or ""))
        v = pr.offpeak_next(now, self.offpeak_now(), ev, self.week)
        return self._price(v), PRICE_PERIOD[v], pr.next_interval_start(now).isoformat()

    def delivered(self) -> float | None:
        return pr.delivered_price(self.cost.get("avg_cost"), self.rte())

    # ---- battery cost model
    def seed(self, cost: dict | None = None, activity: dict | None = None) -> None:
        """Set the cost model and/or the last activity explicitly (service house_seed)."""
        if cost:
            self.cost = {k: v for k, v in cost.items() if k not in ("friendly_name", "unit_of_measurement")}
            _LOGGER.warning("Prices: battery cost model seeded (avg %s)", self.cost.get("avg_cost"))
        if activity and activity.get("last_activity"):
            self.activity = {"last_activity": str(activity["last_activity"]),
                             "last_activity_entity": str(activity.get("last_activity_entity") or "")}
            _LOGGER.warning("Occupancy: last activity seeded (%s)", self.activity["last_activity"])
        self._save()
        self._changed()

    # ---- billing: the net of each quarter-hour
    def record_price(self, interval_start: str) -> None:
        """The prices in force when a quarter-hour began (the first look at it): it is billed at those."""
        if interval_start not in self.price_log:
            self.price_log[interval_start] = (self.grid_now()[0], self.e.settings.num("price_surplus"))
            for old in sorted(self.price_log)[:-stl.KEEP]:
                del self.price_log[old]

    def _price_of(self, interval_start: str) -> tuple[float, float]:
        return self.price_log.get(interval_start) or (self.grid_now()[0], self.e.settings.num("price_surplus"))

    def settle(self, meter: list[dict], derived: list[dict]) -> None:
        """Count the finished quarter-hours (the meter's when complete, else derived from the power sensors)."""
        if self.settlement.apply_all(stl.choose(meter, derived), self._price_of):
            self._save()
            self._changed()

    def settle_production(self, derived: list[dict]) -> None:
        if self.production.apply_all(derived):
            self._save()
            self._changed()

    def set_production(self, production: prod.Production) -> None:
        self.production = production
        self.settle_production(self.e.balance.history)  # the quarter-hours since the backfill's floor
        self._save()
        self._changed()

    def set_settlement(self, settlement: stl.Settlement) -> None:
        self.settlement = settlement
        self._save()
        self._changed()

    def interval_done(self, interval: str | None, import_kwh: float) -> None:
        if not self.has_cost_model:
            return
        try:
            self.update_cost(interval, import_kwh)
        except Exception:
            _LOGGER.exception("Battery cost update failed")

    def update_cost(self, interval: str | None, import_kwh: float) -> dict:
        e_wh = self.e.rnum("battery_energy")
        offpeak_price = self._price(True)
        self.cost = pr.battery_cost_update(
            self.cost, now=dt_util.now(), rte=self.rte(), p_surplus=self.e.settings.num("price_surplus"),
            p_seed=offpeak_price or 0.1, p_now=self.grid_now()[0],
            total_charge=self.e.rnum("battery_total_charge"), total_discharge=self.e.rnum("battery_total_discharge"),
            energy_kwh=None if e_wh is None else e_wh / 1000, import_kwh=import_kwh, interval=interval)
        self._save()
        self._changed()
        return self.cost

    # ---- occupancy
    def manual(self) -> bool:
        return self.e.settings.on("house_occupied")

    def occupied(self) -> bool:
        last = dt_util.parse_datetime(str(self.activity.get("last_activity") or ""))
        recent = last is not None and (dt_util.now() - last).total_seconds() < self.e.p.occupied_hold_h * 3600
        return self.manual() or recent

    def _labelled(self) -> list[str]:
        label = str(self.e.p.occupancy_label or "").strip().lower()
        if not label:
            return []
        ids = {x.label_id for x in lr.async_get(self.hass).async_list_labels()
               if x.label_id.lower() == label or x.name.lower() == label}
        reg = er.async_get(self.hass)
        return sorted(e.entity_id for e in reg.entities.values() if ids & set(e.labels))

    def _watch_sources(self) -> None:
        sources = self._labelled()
        if sources == self.sources and self._sources_unsub is not None:
            return
        if self._sources_unsub is not None:
            self._sources_unsub()
        self.sources = sources
        self._sources_unsub = async_track_state_change_event(self.hass, sources, self._activity) if sources else None
        _LOGGER.debug("Occupancy: %s sources", len(sources))

    @callback
    def _registry_updated(self, _event: Event) -> None:
        self._watch_sources()

    @callback
    def _activity(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        if old is None or new is None or old.state in NOT_AVAILABLE or new.state in NOT_AVAILABLE \
                or old.state == new.state:
            return
        self.activity = {"last_activity": dt_util.now().isoformat(), "last_activity_entity": event.data["entity_id"]}
        self._save()
        self._changed()
