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
SENSORS = {"billed_import": 0, "credited_export": 1}  # key -> position in the (import, export) pair
SAFETY_LAG = 120  # seconds: the newest interval needs its last records


def _metadata(statistic_id: str) -> dict[str, Any]:
    from homeassistant.components.recorder.models import StatisticMetaData  # noqa: PLC0415

    meta: dict[str, Any] = {"has_sum": True, "name": None, "source": "recorder", "statistic_id": statistic_id,
                            "unit_of_measurement": "kWh"}
    keys = getattr(StatisticMetaData, "__annotations__", {})
    if "has_mean" in keys:
        meta["has_mean"] = False
    if "mean_type" in keys:
        from homeassistant.components.recorder.models import StatisticMeanType  # noqa: PLC0415

        meta["mean_type"] = StatisticMeanType.NONE
    if "unit_class" in keys:
        meta["unit_class"] = "energy"
    return meta


async def async_backfill(hass: HomeAssistant, engine: Engine, since: datetime | None, dry_run: bool) -> dict:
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
    settlement, hours, summary = stl.from_intervals(rows)
    hours = [h for h in hours if h[0] + 3600 <= until]  # complete hours only; the hour in progress stays with the live sensor
    result = {
        "dry_run": dry_run, "channel": comp, "intervals": summary["intervals"], "incomplete_intervals": summary["incomplete"],
        "first_interval": None if summary["first"] is None else datetime.fromtimestamp(summary["first"], tz=UTC).isoformat(),
        "last_interval": None if summary["last"] is None else datetime.fromtimestamp(summary["last"], tz=UTC).isoformat(),
        "billed_import_kwh": summary["import_kwh"], "credited_export_kwh": summary["export_kwh"],
        "hours": len(hours), "written": False}
    if dry_run or not rows:
        return result
    reg = er.async_get(hass)
    ids = {key: reg.async_get_entity_id("sensor", DOMAIN, f"{engine.entry.entry_id}_{key}") for key in SENSORS}
    if not all(ids.values()):
        raise ServiceValidationError("The billing sensors are not registered yet; try again after the next restart.")
    from homeassistant.components.recorder import get_instance  # noqa: PLC0415
    from homeassistant.components.recorder.models import StatisticData  # noqa: PLC0415
    from homeassistant.components.recorder.statistics import async_import_statistics  # noqa: PLC0415

    done = asyncio.Event()
    get_instance(hass).async_clear_statistics(list(ids.values()), on_done=done.set)  # the live rows would clash
    await asyncio.wait_for(done.wait(), 60)
    for key, i in SENSORS.items():
        stats = [StatisticData(start=datetime.fromtimestamp(h[0], tz=UTC), state=round(h[1 + i], 3), sum=round(h[1 + i], 3))
                 for h in hours]
        async_import_statistics(hass, _metadata(ids[key]), stats)
    engine.house.set_settlement(settlement)
    result["written"] = True
    _LOGGER.warning("Billing backfill: %s intervals, %s hours; billed %s kWh, credited %s kWh", result["intervals"],
                    result["hours"], result["billed_import_kwh"], result["credited_export_kwh"])
    return result
