"""Backfill of the billing sensors from the database of meter minute records.

The Energy dashboard reads long-term statistics. This rebuilds them for the two billing sensors from the Shelly's minute
records in the database (net of each quarter-hour, as the utility settles): hourly statistics from the first stored interval
up to the last complete hour, and the running totals the sensors continue from. `dry_run` only computes and reports.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .logic import INTERVAL
from .logic import settlement as stl

if TYPE_CHECKING:
    from .engine import Engine

_LOGGER = logging.getLogger(__name__)
# sensor key -> position of its cumulative value in an hour row (start, import kWh, export kWh, cost, compensation)
SENSORS = {"billed_import": 1, "credited_export": 2}
COST_SENSORS = {"billed_import_cost": 3, "credited_export_compensation": 4}
SAFETY_LAG = 120  # seconds: the newest interval needs its last records


def _metadata(statistic_id: str, unit: str = "kWh") -> dict[str, Any]:
    from homeassistant.components.recorder.models import StatisticMetaData  # noqa: PLC0415

    meta: dict[str, Any] = {"has_sum": True, "name": None, "source": "recorder", "statistic_id": statistic_id,
                            "unit_of_measurement": unit}
    keys = getattr(StatisticMetaData, "__annotations__", {})
    if "has_mean" in keys:
        meta["has_mean"] = False
    if "mean_type" in keys:
        from homeassistant.components.recorder.models import StatisticMeanType  # noqa: PLC0415

        meta["mean_type"] = StatisticMeanType.NONE
    if "unit_class" in keys:
        meta["unit_class"] = "energy" if unit == "kWh" else None
    return meta


def _price_of(hass: HomeAssistant, engine: Engine, offpeak_hours: dict, prices: dict | None):
    """(import price, export price) of a quarter-hour by its start: off-peak by the weekly schedule given (local time),
    the prices given or, by default, the current price settings."""
    from .logic.prices import offpeak_at  # noqa: PLC0415

    s = engine.settings
    p = {"offpeak": s.num("price_offpeak"), "peak": s.num("price_peak"), "surplus": s.num("price_surplus"), **(prices or {})}
    tz = dt_util.get_default_time_zone()

    def price_of(start: int) -> tuple[float, float]:
        off = offpeak_at(offpeak_hours, datetime.fromtimestamp(start, tz=tz))
        return float(p["offpeak"] if off else p["peak"]), float(p["surplus"])
    return price_of, p


async def async_backfill(hass: HomeAssistant, engine: Engine, since: datetime | None, dry_run: bool,
                         offpeak_hours: dict | None = None, prices: dict | None = None) -> dict:
    em = engine.emdata
    if em is None or em.db is None:
        raise ServiceValidationError("The backfill needs the meter ingest with database logging (parameters emdata_*, "
                                     "database_logging and the database connection string).")
    comp = next((k for k, n in em.accounting.channels.items() if n == "grid"), None)
    if comp is None:
        raise ServiceValidationError("The meter ingest has no channel named 'grid'.")
    until = int((dt_util.utcnow().timestamp() - SAFETY_LAG) // INTERVAL * INTERVAL)
    try:
        rows = await em.db.interval_sums(em.device_id, comp, None if since is None else int(since.timestamp()), until)
    except Exception as err:  # noqa: BLE001
        raise ServiceValidationError(f"Reading the database failed: {type(err).__name__}: {err}") from err
    price_of = used = None
    if offpeak_hours:
        price_of, used = _price_of(hass, engine, offpeak_hours, prices)
    settlement, hours, summary = stl.from_intervals(rows, price_of)
    if price_of is None:  # no prices given: the cost totals the sensors already have stay as they are
        old = engine.house.settlement
        settlement.cost, settlement.compensation = old.cost, old.compensation
    hours = [h for h in hours if h[0] + 3600 <= until]  # complete hours only; the hour in progress stays with the live sensor
    result = {
        "dry_run": dry_run, "channel": comp, "intervals": summary["intervals"], "incomplete_intervals": summary["incomplete"],
        "first_interval": None if summary["first"] is None else datetime.fromtimestamp(summary["first"], tz=UTC).isoformat(),
        "last_interval": None if summary["last"] is None else datetime.fromtimestamp(summary["last"], tz=UTC).isoformat(),
        "billed_import_kwh": summary["import_kwh"], "credited_export_kwh": summary["export_kwh"],
        "hours": len(hours), "written": False}
    if price_of is not None:
        result.update(cost=summary["cost"], compensation=summary["compensation"], prices_used=used)
    if dry_run or not rows:
        return result
    reg = er.async_get(hass)
    sensors = {**SENSORS, **(COST_SENSORS if price_of is not None else {})}
    ids = {key: reg.async_get_entity_id("sensor", DOMAIN, f"{engine.entry.entry_id}_{key}") for key in sensors}
    if not all(ids.values()):
        raise ServiceValidationError("The billing sensors are not registered yet; try again after the next restart.")
    from homeassistant.components.recorder import get_instance  # noqa: PLC0415
    from homeassistant.components.recorder.models import StatisticData  # noqa: PLC0415
    from homeassistant.components.recorder.statistics import async_import_statistics  # noqa: PLC0415

    done = asyncio.Event()
    get_instance(hass).async_clear_statistics(list(ids.values()), on_done=done.set)  # the live rows would clash
    await asyncio.wait_for(done.wait(), 60)
    for key, i in sensors.items():
        digits = 3 if key in SENSORS else 2
        stats = [StatisticData(start=datetime.fromtimestamp(h[0], tz=UTC), state=round(h[i], digits), sum=round(h[i], digits))
                 for h in hours]
        async_import_statistics(hass, _metadata(ids[key], "kWh" if key in SENSORS else hass.config.currency), stats)
    engine.house.set_settlement(settlement)
    result["written"] = True
    _LOGGER.warning("Billing backfill: %s intervals, %s hours; billed %s kWh, credited %s kWh", result["intervals"],
                    result["hours"], result["billed_import_kwh"], result["credited_export_kwh"])
    return result
