"""House-level sensors formerly in YAML: energy prices and the battery cost model (packages/energy_prices.yaml), house
occupancy (packages/occupancy.yaml) and the load records' links health check (packages/load_state.yaml).

Prices (option "own_prices"): off = the YAML template sensors publish; this keeps a copy of the battery cost model's state
(sensor.battery_stored_energy_cost) so it can take over without a jump. On = this publishes the same entity ids and runs
the model at each finished quarter-hour.

Occupancy (option "own_occupancy"): off = the YAML template publishes binary_sensor.house_occupancy; this keeps a copy of
its last activity. On = this publishes it: on while the "House occupied" setting is on or any entity labelled
`occupancy_source` had a real state change (not from or to unavailable/unknown) in the last 24 hours. The label is the
source list (the YAML kept a copy and a drift check).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import timedelta
from typing import TYPE_CHECKING

from homeassistant.core import Event, EventStateChangedData, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import const as c
from .logic import prices as pr

if TYPE_CHECKING:
    from .engine import Engine

_LOGGER = logging.getLogger(__name__)

TARIFF = "schedule.tariff_vazio"
PRICE_VAZIO = "input_number.price_vazio_eur_kwh"
PRICE_FORA = "input_number.price_fora_vazio_eur_kwh"
PRICE_SURPLUS = "input_number.price_surplus_eur_kwh"
RTE = "input_number.battery_round_trip_efficiency"
TOTAL_CHARGE = "sensor.batteries_total_charge"
TOTAL_DISCHARGE = "sensor.batteries_total_discharge"
BATT_ENERGY = "sensor.batteries_energy"
COST = "sensor.battery_stored_energy_cost"
OCCUPANCY = "binary_sensor.house_occupancy"
MANUAL = "input_boolean.house_occupied"
LABEL = "occupancy_source"
OCCUPIED_S = 86400
BAD = ("unavailable", "unknown")


class House:
    def __init__(self, engine: Engine, own_prices: bool, own_occupancy: bool) -> None:
        self.e = engine
        self.hass = engine.hass
        self.own_prices = own_prices
        self.own_occupancy = own_occupancy
        self.cost: dict = {}  # the battery cost model's state
        self.activity: dict = {}  # {"last_activity": iso, "last_activity_entity": eid}
        self.sources: list[str] = []
        self._store: Store = Store(hass=self.hass, version=1, key=f"{c.DOMAIN}.house")
        self._unsub: list[Callable[[], None]] = []
        self._sources_unsub: Callable[[], None] | None = None
        self.listeners: list[Callable[[], None]] = []

    async def async_load(self) -> None:
        stored = await self._store.async_load() or {}
        self.cost = dict(stored.get("cost") or {})
        self.activity = dict(stored.get("activity") or {})

    def _save(self) -> None:
        self._store.async_delay_save(lambda: {"cost": self.cost, "activity": self.activity}, 10)

    async def async_flush(self) -> None:
        await self._store.async_save({"cost": self.cost, "activity": self.activity})

    def _changed(self) -> None:
        for f in self.listeners:
            f()

    @callback
    def start(self) -> None:
        if self.own_prices:
            self._unsub.append(async_track_state_change_event(self.hass, [c.GRID_LAST_NET], self._interval_done))
        else:
            self._copy_cost()
            self._unsub.append(async_track_state_change_event(self.hass, [COST], self._copy_cost))
        if self.own_occupancy:
            self._watch_sources()
            self._unsub.append(self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_updated))
            self._unsub.append(async_track_time_interval(self.hass, self._minute, timedelta(minutes=1)))
            if not self.activity.get("last_activity"):  # first creation: assume occupied for the first 24 h
                self.activity = {"last_activity": dt_util.now().isoformat(), "last_activity_entity": ""}
                self._save()
        else:
            self._copy_activity()
            self._unsub.append(async_track_state_change_event(self.hass, [OCCUPANCY], self._copy_activity))

    @callback
    def stop(self) -> None:
        while self._unsub:
            self._unsub.pop()()
        if self._sources_unsub is not None:
            self._sources_unsub()
            self._sources_unsub = None

    # ---- prices
    def rte(self) -> float:
        return self.e.num(RTE, 0.9) or 0.9

    def vazio_now(self) -> bool:
        return self.e.is_state(TARIFF, "on")

    def grid_now(self) -> tuple[float, str]:
        v = self.vazio_now()
        return (self.e.num(PRICE_VAZIO, 0.0) or 0.0) if v else (self.e.num(PRICE_FORA, 0.0) or 0.0), \
            "vazio" if v else "fora_vazio"

    def grid_next(self) -> tuple[float, str, str]:
        now = dt_util.now()
        ev = dt_util.parse_datetime(str(self.e.attrs(TARIFF).get("next_event") or ""))
        v = pr.vazio_next(now, self.vazio_now(), ev)
        price = (self.e.num(PRICE_VAZIO, 0.0) or 0.0) if v else (self.e.num(PRICE_FORA, 0.0) or 0.0)
        return price, "vazio" if v else "fora_vazio", pr.next_interval_start(now).isoformat()

    def delivered(self) -> float | None:
        return pr.delivered_price(self.cost.get("avg_cost"), self.rte())

    @callback
    def _minute(self, _now: object = None) -> None:
        self._changed()

    @callback
    def _copy_cost(self, _event: object = None) -> None:
        s = self.hass.states.get(COST)
        if s is None or s.state in BAD:
            return
        attrs = {k: v for k, v in s.attributes.items() if k not in ("friendly_name", "unit_of_measurement")}
        if attrs.get("updated_at") and attrs != self.cost:
            self.cost = attrs
            self._save()

    def seed(self, cost: dict | None = None, activity: dict | None = None) -> None:
        """Set the cost model and/or the last activity explicitly (service house_energy.house_seed)."""
        if cost:
            self.cost = {k: v for k, v in cost.items() if k not in ("friendly_name", "unit_of_measurement")}
            _LOGGER.warning("Prices: battery cost model seeded (avg %s)", self.cost.get("avg_cost"))
        if activity and activity.get("last_activity"):
            self.activity = {"last_activity": str(activity["last_activity"]),
                             "last_activity_entity": str(activity.get("last_activity_entity") or "")}
            _LOGGER.warning("Occupancy: last activity seeded (%s)", self.activity["last_activity"])
        self._save()
        self._changed()

    def seed_cost(self, attrs: dict) -> None:
        """The restored state of sensor.battery_stored_energy_cost (the YAML's, same entity id) when nothing is stored."""
        if not self.cost and attrs.get("updated_at"):
            self.cost = {k: v for k, v in attrs.items() if k not in ("friendly_name", "unit_of_measurement")}
            _LOGGER.info("Prices: battery cost model taken from the restored sensor (avg %s)", self.cost.get("avg_cost"))
            self._save()

    @callback
    def _interval_done(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        if new is None:
            return
        start = new.attributes.get("interval_start")
        if start is None or (old is not None and old.attributes.get("interval_start") == start):
            return
        try:
            self.update_cost(start, (pr._f(new.attributes.get("import_wh"), 0.0) or 0.0) / 1000)
        except Exception:
            _LOGGER.exception("Battery cost update failed")

    def update_cost(self, interval: str | None, import_kwh: float) -> dict:
        e_wh = self.e.num(BATT_ENERGY)
        self.cost = pr.battery_cost_update(
            self.cost, now=dt_util.now(), rte=self.rte(), p_surplus=self.e.num(PRICE_SURPLUS, 0.0) or 0.0,
            p_seed=self.e.num(PRICE_VAZIO, 0.11) or 0.11, p_now=self.grid_now()[0],
            total_charge=self.e.num(TOTAL_CHARGE), total_discharge=self.e.num(TOTAL_DISCHARGE),
            energy_kwh=None if e_wh is None else e_wh / 1000, import_kwh=import_kwh, interval=interval)
        self._save()
        self._changed()
        return self.cost

    # ---- occupancy
    def manual(self) -> bool:
        return self.e.is_state(MANUAL, "on")

    def occupied(self) -> bool:
        last = dt_util.parse_datetime(str(self.activity.get("last_activity") or ""))
        recent = last is not None and (dt_util.now() - last).total_seconds() < OCCUPIED_S
        return self.manual() or recent

    def _labelled(self) -> list[str]:
        reg = er.async_get(self.hass)
        return sorted(e.entity_id for e in reg.entities.values() if LABEL in e.labels)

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
        if old is None or new is None or old.state in BAD or new.state in BAD or old.state == new.state:
            return
        self.activity = {"last_activity": dt_util.now().isoformat(), "last_activity_entity": event.data["entity_id"]}
        self._save()
        self._changed()

    @callback
    def _copy_activity(self, _event: object = None) -> None:
        s = self.hass.states.get(OCCUPANCY)
        if s is None or not s.attributes.get("last_activity"):
            return
        a = {"last_activity": s.attributes.get("last_activity"),
             "last_activity_entity": s.attributes.get("last_activity_entity") or ""}
        if a != self.activity:
            self.activity = a
            self._save()

    # ---- links health (load records)
    def broken_links(self) -> list[str]:
        out = []
        for k in sorted(self.e.registry.owned):
            for role, eid in ((self.e.registry.data(k).get("links") or {}).items()):
                if eid and self.hass.states.get(eid) is None:
                    out.append(f"{k}.{role} = {eid}")
        return out
