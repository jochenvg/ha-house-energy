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
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .logic import INTERVAL
from .logic import production as prod
from .logic import settlement as stl

if TYPE_CHECKING:
    from .engine import Engine

_LOGGER = logging.getLogger(__name__)
# sensor key -> position of its cumulative value in an hour row (start, import kWh, export kWh, cost, compensation)
SENSORS = {"billed_import": 1, "credited_export": 2}
COST_SENSORS = {"billed_import_cost": 3, "credited_export_compensation": 4}
SAFETY_LAG = 120  # seconds: the newest interval needs its last records
REALIGN_DELAY = 420  # seconds: after the next 5-minute statistics run has built the first rows
REALIGN_TOLERANCE = 0.005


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


async def async_realign(hass: HomeAssistant, units: dict[str, str], since: float) -> list[str]:
    """The statistics of a sensor that counts from zero have a sum equal to its state. After the statistics were cleared,
    Home Assistant starts the sum of the new rows from zero (the first state is its baseline): adjust the sums from the hour
    of the backfill by what is missing. Returns the statistic ids adjusted."""
    from homeassistant.components.recorder import get_instance  # noqa: PLC0415
    from homeassistant.components.recorder.statistics import get_last_short_term_statistics  # noqa: PLC0415

    instance = get_instance(hass)
    start = datetime.fromtimestamp(since // 3600 * 3600, tz=UTC)
    adjusted = []
    for statistic_id, unit in units.items():
        rows = await instance.async_add_executor_job(
            lambda sid=statistic_id: get_last_short_term_statistics(hass, 1, sid, False, {"state", "sum"}))
        row = next(iter(rows.get(statistic_id) or []), None)
        if row is None or row.get("state") is None or row.get("sum") is None:
            continue
        missing = float(row["state"]) - float(row["sum"])
        if abs(missing) > REALIGN_TOLERANCE:
            instance.async_adjust_statistics(statistic_id, start, missing, unit)
            adjusted.append(statistic_id)
            _LOGGER.warning("Billing backfill: the sum of %s was short by %s %s: adjusted from %s", statistic_id,
                            round(missing, 3), unit, start.isoformat())
    return adjusted


# the utility's readings as one installation stores them: a table with the end of each interval and the net kW
REFERENCE_DEFAULT = {"table": "eredes", "time_column": "time", "import_column": "consumed", "export_column": "returned",
                     "unit": "kW", "time_is": "end"}
UNIT_FACTOR = {"kw": 0.25, "kwh": 1.0}  # kWh per quarter-hour per stored unit


def reference_options(reference: Any) -> dict | None:
    """The reference table options: False/None is none, True the default layout, a dict overrides the default."""
    if not reference:
        return None
    opts = {**REFERENCE_DEFAULT, **(reference if isinstance(reference, dict) else {})}
    if str(opts["unit"]).lower() not in UNIT_FACTOR or opts["time_is"] not in ("end", "start"):
        raise ServiceValidationError("reference: unit must be kW or kWh, time_is must be end or start")
    return opts


async def async_backfill(hass: HomeAssistant, engine: Engine, since: datetime | None, dry_run: bool,
                         offpeak_hours: dict | None = None, prices: dict | None = None,
                         reference: Any = None) -> dict:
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
    ref_info = None
    if (opts := reference_options(reference)) is not None:
        try:
            ref_rows = await em.db.interval_reference(
                opts["table"], opts["time_column"], opts["import_column"], opts["export_column"],
                factor=UNIT_FACTOR[str(opts["unit"]).lower()], time_is_end=opts["time_is"] == "end",
                since=None if since is None else int(since.timestamp()), until=until)
        except Exception as err:  # noqa: BLE001
            raise ServiceValidationError(f"Reading the reference table failed: {type(err).__name__}: {err}") from err
        rows, ref_info = stl.merge_reference(rows, ref_rows)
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
    if ref_info is not None:
        result.update(reference_table=opts["table"], **ref_info)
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
    units = {ids[key]: "kWh" if key in SENSORS else hass.config.currency for key in sensors}
    t0 = dt_util.utcnow().timestamp()

    async def realign(_now: Any) -> None:
        try:
            await async_realign(hass, units, t0)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Billing backfill: aligning the sums failed")
    async_call_later(hass, REALIGN_DELAY, realign)
    result["written"] = True
    _LOGGER.warning("Billing backfill: %s intervals, %s hours; billed %s kWh, credited %s kWh", result["intervals"],
                    result["hours"], result["billed_import_kwh"], result["credited_export_kwh"])
    return result


async def async_backfill_production(hass: HomeAssistant, engine: Engine, since: datetime | None, dry_run: bool) -> dict:
    """Rebuild the PV production sensor's history from the hourly statistics of the PV power (mean W x 1 h = Wh)."""
    pv = engine.role("pv_power")
    if not pv:
        raise ServiceValidationError("The PV production needs the role pv_power (the PV input power of the inverters).")
    until = int(dt_util.utcnow().timestamp() // 3600 * 3600)  # complete hours only
    start = since or datetime(2000, 1, 1, tzinfo=UTC)
    stats = await engine.statistics(start, datetime.fromtimestamp(until, tz=UTC), [pv])
    if stats is None:
        raise ServiceValidationError("The recorder is not available.")
    total, cumulative, summary = prod.cumulate(stats.get(pv) or [], until)
    iso = lambda t: None if t is None else datetime.fromtimestamp(t, tz=UTC).isoformat()  # noqa: E731
    result = {"dry_run": dry_run, "source": pv, "hours": summary["hours"], "missing_hours": summary["missing_hours"],
              "first_hour": iso(summary["first"]), "last_hour": iso(summary["last"]), "production_kwh": summary["kwh"],
              "written": False}
    if dry_run or not cumulative:
        return result
    sensor_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{engine.entry.entry_id}_pv_production")
    if not sensor_id:
        raise ServiceValidationError("The PV production sensor is not registered yet; try again after the next restart.")
    from homeassistant.components.recorder import get_instance  # noqa: PLC0415
    from homeassistant.components.recorder.models import StatisticData  # noqa: PLC0415
    from homeassistant.components.recorder.statistics import async_import_statistics  # noqa: PLC0415

    done = asyncio.Event()
    get_instance(hass).async_clear_statistics([sensor_id], on_done=done.set)
    await asyncio.wait_for(done.wait(), 60)
    stats_rows = [StatisticData(start=datetime.fromtimestamp(h, tz=UTC), state=round(k, 3), sum=round(k, 3))
                  for h, k in cumulative]
    async_import_statistics(hass, _metadata(sensor_id), stats_rows)
    engine.house.set_production(prod.Production(total_kwh=total, floor=iso(until)))
    t0 = dt_util.utcnow().timestamp()

    async def realign(_now: Any) -> None:
        try:
            await async_realign(hass, {sensor_id: "kWh"}, t0)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("PV production backfill: aligning the sums failed")
    async_call_later(hass, REALIGN_DELAY, realign)
    result["written"] = True
    _LOGGER.warning("PV production backfill: %s hours from %s, %s kWh", result["hours"], pv, result["production_kwh"])
    return result
