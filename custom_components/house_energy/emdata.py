"""Shelly Pro 3EM EMData over the device's WebSocket.

- Live NotifyEvent minute records -> the quarter-hour accounting (logic.emdata.IntervalAccounting) and, with logging on,
  the database.
- Replay: the last two quarter-hours are asked from the device at session start and when minutes are missing, so the
  accounting is exact after a restart or a reconnect (no database involved).
- Gap fill (logging on): asks the device only for minutes missing in the database, oldest first, in chunks.
- All device requests go through one queue: one request in flight at a time.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .db import Database
from .logic import INTERVAL
from .logic.emdata import (
    PERIOD,
    IntervalAccounting,
    chunks,
    component_type,
    make_rows,
    missing_minutes,
    records_of_event,
)

_LOGGER = logging.getLogger(__name__)

RPC_TIMEOUT = 60
GAPFILL_LOOKBACK = 90 * 86400
GAPFILL_INTERVAL = 3600
GAPFILL_FIRST_DELAY = 30
MAX_PAGES = 200
CHUNK = 3600  # seconds of history per GetData request
PAUSE = 5  # seconds between device requests during the gap fill
REPLAY_MIN_GAP = 60  # seconds between replays asked for missing minutes

type DeviceFactory = Callable[[Callable[[Any, Any], None]], Awaitable[Any]]


def _is_connection_error(e: BaseException) -> bool:
    return isinstance(e, (ConnectionError, TimeoutError)) or type(e).__name__ in ("DeviceConnectionError",
                                                                                  "ConnectionClosed")


class EmDataIngest:
    def __init__(self, hass: HomeAssistant, host: str, device_id: str, accounting: IntervalAccounting,
                 db: Database | None, on_change: Callable[[], None], device_factory: DeviceFactory | None = None,
                 gapfill_first_delay: float = GAPFILL_FIRST_DELAY, pause: float = PAUSE,
                 live_power: dict[str, str] | None = None) -> None:
        self.hass = hass
        self.host = host
        self.device_id = device_id
        self.accounting = accounting
        self.db = db
        self.live_power = live_power or {}  # channel name -> power sensor that bridges the current minute
        self._on_change = on_change
        self._factory = device_factory or self._aioshelly_device
        self._gapfill_first_delay = gapfill_first_delay
        self._pause = pause
        self._events: asyncio.Queue = asyncio.Queue()
        self._requests: asyncio.Queue | None = None
        self._disconnected: asyncio.Event | None = None
        self._replaying = False
        self._last_replay_request = 0.0
        self.connected = False
        self.status: dict[str, Any] = {"connected": False, "records": 0, "rows_stored": 0, "rows_dropped": 0,
                                       "gapfill": None, "last_error": None}

    # ---- lifecycle
    def start(self, entry: ConfigEntry) -> None:
        entry.async_create_background_task(self.hass, self._ingest_loop(), "house_energy emdata ingest")
        entry.async_create_background_task(self.hass, self._main(), "house_energy emdata session")

    async def async_close(self) -> None:
        if self.db is not None:
            await self.db.close()

    # ---- device
    def _credentials(self) -> tuple[str | None, str | None]:
        for entry in self.hass.config_entries.async_entries("shelly"):
            if entry.data.get("host") == self.host:
                return entry.data.get("username"), entry.data.get("password")
        return None, None

    async def _aioshelly_device(self, on_update: Callable[[Any, Any], None]) -> Any:
        from aioshelly.common import ConnectionOptions  # noqa: PLC0415  (shelly's requirement; imported when enabled)
        from aioshelly.rpc_device import RpcDevice  # noqa: PLC0415

        username, password = self._credentials()
        options = ConnectionOptions(ip_address=self.host, username=username, password=password)
        device = await RpcDevice.create(async_get_clientsession(self.hass), None, options)
        device.subscribe_updates(on_update)
        await device.initialize()
        return device

    @callback
    def _on_update(self, device: Any, update_type: Any) -> None:
        kind = getattr(update_type, "name", str(update_type))
        if kind == "EVENT":
            ev = device.event
            if ev:
                self._events.put_nowait(dict(ev))
        elif kind == "DISCONNECTED" and self._disconnected is not None:
            self._disconnected.set()

    async def _main(self) -> None:
        backoff = 5
        while True:
            try:
                await self._run_session()
                backoff = 5
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.status["last_error"] = f"{type(e).__name__} {e}"
                _LOGGER.warning("EMData session with %s ended: %s %s", self.host, type(e).__name__, e)
            self._set_connected(False)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    def _set_connected(self, on: bool) -> None:
        self.connected = on
        self.status["connected"] = on
        self._on_change()

    async def _run_session(self) -> None:
        self._requests = asyncio.Queue()
        self._disconnected = asyncio.Event()
        device = await self._factory(self._on_update)
        _LOGGER.info("EMData: connected to %s", self.host)
        self._set_connected(True)
        tasks = [asyncio.create_task(self._request_worker(device))]
        if self.db is not None:
            tasks.append(asyncio.create_task(self._gapfill_loop()))
        self.request_replay("session start")
        try:
            await self._disconnected.wait()
            _LOGGER.warning("EMData: %s disconnected, reconnecting", self.host)
        finally:
            for t in tasks:
                t.cancel()
            self._requests = None
            try:
                await device.shutdown()
            except Exception as e:  # noqa: BLE001
                _LOGGER.debug("EMData shutdown after disconnect: %s %s", type(e).__name__, e)

    async def rpc(self, method: str, params: dict) -> dict:
        if self._requests is None:
            raise ConnectionError("no device session")
        fut = asyncio.get_running_loop().create_future()
        self._requests.put_nowait((method, params, fut))
        return await fut

    async def _request_worker(self, device: Any) -> None:
        assert self._requests is not None
        queue = self._requests
        while True:
            method, params, fut = await queue.get()
            try:
                result = await device.call_rpc(method, params, RPC_TIMEOUT)
                if not fut.done():
                    fut.set_result(result)
            except Exception as e:  # noqa: BLE001
                if not fut.done():
                    fut.set_exception(e)
            finally:
                queue.task_done()

    # ---- live records
    async def _ingest_loop(self) -> None:
        while True:
            params = await self._events.get()
            try:
                await self.process_params(params)
            except Exception:
                _LOGGER.exception("EMData ingest failed")

    async def process_params(self, params: dict) -> None:
        rows_by_type: dict[str, list[tuple]] = {}
        now = time.time()
        for component, ts, period, values in records_of_event(params):
            for i, v in enumerate(values):
                if self.accounting.on_record(component, ts + i * period, period, v, now):
                    self.status["records"] += 1
            rows_by_type.setdefault(component_type(component), []).extend(
                make_rows(self.device_id, component, ts, period, values))
        self._on_change()
        if self.db is None:
            return
        for type_, rows in rows_by_type.items():
            try:
                await self.db.insert_rows(type_, rows)
                self.status["rows_stored"] += len(rows)
            except Exception as e:  # noqa: BLE001
                self.status["rows_dropped"] += len(rows)
                _LOGGER.error("EMData: dropped %s %s rows: %s", len(rows), type_, e)

    # ---- accounting tick (every 15 s, from the engine)
    @callback
    def tick(self, now: float) -> list[str]:
        changed, need_replay = self.accounting.tick(now)
        if need_replay and now - self._last_replay_request > REPLAY_MIN_GAP:
            self._last_replay_request = now
            self.request_replay("missing minutes")
        return changed

    # ---- replay of the last two quarter-hours
    @callback
    def request_replay(self, reason: str) -> None:
        if self._replaying or self._requests is None:
            return
        self._replaying = True
        self.hass.async_create_background_task(self._replay(reason), "house_energy emdata replay")

    async def _replay(self, reason: str) -> None:
        try:
            now = int(time.time())
            start = (now // INTERVAL - 1) * INTERVAL
            end = now // PERIOD * PERIOD  # exclusive: only complete minutes
            n = 0
            for component in self.accounting.channels:
                type_, idx = component.split(":")
                cursor = start
                for _ in range(5):
                    res = await self.rpc(f"{type_}.GetData", {"id": int(idx), "ts": cursor, "end_ts": end,
                                                              "add_keys": False})
                    for d in res.get("data", []):
                        for i, v in enumerate(d["values"]):
                            self.accounting.on_record(component, d["ts"] + i * d["period"], d["period"], v,
                                                      time.time(), replay=True)
                            n += 1
                    nxt = res.get("next_record_ts")
                    if not nxt or nxt <= cursor or nxt >= end:
                        break
                    cursor = nxt
            _LOGGER.debug("EMData replay (%s): %s records", reason, n)
            self._on_change()
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning("EMData replay (%s) failed: %s %s", reason, type(e).__name__, e)
        finally:
            self._replaying = False

    # ---- gap fill (database)
    async def _gapfill_loop(self) -> None:
        await asyncio.sleep(self._gapfill_first_delay)
        while True:
            await self.gapfill_once()
            await asyncio.sleep(GAPFILL_INTERVAL)

    async def gapfill_once(self) -> None:
        """Backfill all components' gaps, oldest first, so the device's oldest records are fetched before it overwrites
        them."""
        assert self.db is not None
        now = int(time.time())
        queue = []
        for component in self.accounting.channels:
            try:
                await self.db.ensure_missing_table()
                for start, end in await self.db.find_gaps(self.device_id, component, now - GAPFILL_LOOKBACK,
                                                          now - 2 * PERIOD):
                    queue.append((start, end, component))
            except Exception as e:  # noqa: BLE001
                _LOGGER.error("EMData gap scan %s failed: %s %s", component, type(e).__name__, e)
        queue.sort()
        stored = marked = 0
        self.status["gapfill"] = {"started": now, "gaps": len(queue), "stored": 0, "marked_missing": 0, "state": "running"}
        for start, end, component in queue:
            try:
                for cs, ce in chunks(start, end, CHUNK):
                    s_rows, s_missing = await self._fill_chunk(component, cs, ce)
                    stored += s_rows
                    marked += s_missing
                    self.status["gapfill"].update(stored=stored, marked_missing=marked)
                    await asyncio.sleep(self._pause)
            except Exception as e:  # noqa: BLE001
                if _is_connection_error(e):
                    _LOGGER.warning("EMData gap fill paused, device unreachable: %s", e)
                    self.status["gapfill"]["state"] = "paused"
                    return
                _LOGGER.error("EMData gap fill %s %s-%s failed: %s %s", component, start, end, type(e).__name__, e)
        self.status["gapfill"]["state"] = "done"
        if stored or marked:
            _LOGGER.info("EMData gap fill: %s gaps, %s rows stored, %s minutes marked missing", len(queue), stored, marked)

    async def _fill_chunk(self, component: str, cs: int, ce: int) -> tuple[int, int]:
        """GetData for [cs, ce]. Minutes are marked missing only after a complete, successful reply."""
        assert self.db is not None
        type_, idx = component.split(":")
        cursor = cs
        seen: set[int] = set()
        rows: list[tuple] = []
        complete = False
        for _ in range(MAX_PAGES):
            # the device treats end_ts as exclusive: ask one minute past the chunk to include ce
            res = await self.rpc(f"{type_}.GetData", {"id": int(idx), "ts": cursor, "end_ts": ce + PERIOD,
                                                      "add_keys": False})
            for d in res.get("data", []):
                rows.extend(make_rows(self.device_id, component, d["ts"], d["period"], d["values"]))
                seen.update(d["ts"] + i * d["period"] for i in range(len(d["values"])))
            nxt = res.get("next_record_ts")
            if not nxt or nxt <= cursor or nxt >= ce + PERIOD:
                complete = True
                break
            cursor = nxt
        if rows:
            await self.db.insert_rows(type_, rows)
        if not complete:
            return len(rows), 0
        missing = missing_minutes(cs, ce, seen)
        await self.db.mark_missing(self.device_id, component, missing)
        return len(rows), len(missing)
