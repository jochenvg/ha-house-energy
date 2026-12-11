"""TimescaleDB storage of the Shelly EMData minute records.

Tables recorder_em1data / recorder_emdata (shelly, key, ts, <EMDATA_KEYS>) exist already; shelly_missing marks minutes the
device confirmed it does not have, so the gap fill does not ask for them again.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import Any

from .logic import INTERVAL
from .logic.emdata import EMDATA_KEYS, PERIOD, edge_gaps

_LOGGER = logging.getLogger(__name__)
MISSING = "shelly_missing"


class Database:
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._pool: Any = None

    async def _get_pool(self) -> Any:
        if self._pool is None:
            import asyncpg  # noqa: PLC0415  (installed through the manifest requirements; not needed without logging)

            self._pool = await asyncpg.create_pool(self._dsn, ssl="disable", min_size=1, max_size=4, command_timeout=30)
        return self._pool

    async def reset(self) -> None:
        pool, self._pool = self._pool, None
        if pool is not None:
            pool.terminate()

    async def close(self) -> None:
        pool, self._pool = self._pool, None
        if pool is not None:
            await pool.close()

    async def insert_rows(self, type_: str, rows: list[tuple]) -> None:
        table = f"recorder_{type_}"
        columns = ["shelly", "key", "ts", *EMDATA_KEYS[type_]]
        placeholders = ", ".join(f"${i + 1}" for i in range(len(columns)))
        query = (f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders}) "
                 f"ON CONFLICT ON CONSTRAINT {table}_pkey DO NOTHING")
        for attempt in (1, 2):
            try:
                pool = await self._get_pool()
                await pool.executemany(query, rows)
                return
            except Exception as e:  # noqa: BLE001
                _LOGGER.error("Insert into %s failed on attempt %s: %s", table, attempt, e)
                await self.reset()
        raise RuntimeError(f"Insert into {table} failed after retry")

    async def interval_sums(self, device: str, component: str, since: int | None, until: int) -> list[tuple[int, float, float, int]]:
        """(interval start epoch, imported Wh, returned Wh, minutes stored) per quarter-hour of a channel's minute records,
        for the minutes in [since, until). Done in the database: a year is about 35 000 rows."""
        type_ = component.split(":")[0]
        if type_ != "em1data":
            raise ValueError(f"only em1data channels hold the per-minute import and return energy, not {type_}")
        pool = await self._get_pool()
        rows = await pool.fetch(f"""
            SELECT (floor(EXTRACT(EPOCH FROM ts) / {INTERVAL}) * {INTERVAL})::bigint AS q,
                   sum(total_act_energy) AS act, sum(total_act_ret_energy) AS ret, count(*) AS n
            FROM recorder_{type_}
            WHERE shelly = $1 AND key = $2 AND ts < $3 AND ts >= $4
            GROUP BY q ORDER BY q
        """, device, component, datetime.fromtimestamp(until, tz=UTC),
            datetime.fromtimestamp(since or 0, tz=UTC))
        return [(int(r["q"]), float(r["act"] or 0.0), float(r["ret"] or 0.0), int(r["n"])) for r in rows]

    async def interval_reference(self, table: str, time_column: str, import_column: str, export_column: str, *,
                                 factor: float, time_is_end: bool, since: int | None, until: int,
                                 ) -> list[tuple[int, float, float]]:
        """The utility's own readings: (interval start epoch, import kWh, export kWh) of the rows of a table for the
        quarter-hours starting in [since, until). Rows with an empty value are left out. `factor` turns the stored unit
        into kWh per interval (0.25 for kW); the names are checked, they are put into the query."""
        names = [table, time_column, import_column, export_column]
        if not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", n) for n in names):
            raise ValueError("table and column names may only hold letters, digits and underscores")
        shift = INTERVAL if time_is_end else 0
        pool = await self._get_pool()
        rows = await pool.fetch(f"""
            SELECT (floor(EXTRACT(EPOCH FROM "{time_column}") / {INTERVAL}) * {INTERVAL})::bigint - {shift} AS q,
                   "{import_column}" AS imp, "{export_column}" AS exp
            FROM "{table}"
            WHERE "{time_column}" >= $1 AND "{time_column}" < $2
              AND "{import_column}" IS NOT NULL AND "{export_column}" IS NOT NULL
            ORDER BY 1
        """, datetime.fromtimestamp((since or 0) + shift, tz=UTC), datetime.fromtimestamp(until + shift, tz=UTC))
        return [(int(r["q"]), float(r["imp"]) * factor, float(r["exp"]) * factor) for r in rows]

    async def ensure_missing_table(self) -> None:
        pool = await self._get_pool()
        await pool.execute(f"""CREATE TABLE IF NOT EXISTS {MISSING} (
            shelly TEXT NOT NULL, key TEXT NOT NULL, ts TIMESTAMPTZ NOT NULL, PRIMARY KEY (shelly, key, ts))""")

    async def mark_missing(self, device: str, component: str, minutes: list[int]) -> None:
        if not minutes:
            return
        pool = await self._get_pool()
        await pool.executemany(f"INSERT INTO {MISSING} (shelly, key, ts) VALUES ($1, $2, $3) ON CONFLICT DO NOTHING",
                               [(device, component, datetime.fromtimestamp(t, tz=UTC)) for t in minutes])

    async def find_gaps(self, device: str, component: str, floor: int, newest: int) -> list[tuple[int, int]]:
        """(start, end) epoch pairs of minutes after `floor` that are neither stored nor marked missing."""
        table = f"recorder_{component.split(':')[0]}"
        pool = await self._get_pool()
        present = f"""
            WITH present AS (
                SELECT ts FROM {table} WHERE shelly = $1 AND key = $2 AND ts >= $3
                UNION
                SELECT ts FROM {MISSING} WHERE shelly = $1 AND key = $2 AND ts >= $3
            )
        """
        args = (device, component, datetime.fromtimestamp(floor, tz=UTC))
        rows = await pool.fetch(present + """
            SELECT EXTRACT(EPOCH FROM ts)::bigint AS a, EXTRACT(EPOCH FROM nxt)::bigint AS b
            FROM (SELECT ts, LEAD(ts) OVER (ORDER BY ts) AS nxt FROM present) w
            WHERE nxt IS NOT NULL AND nxt - ts > INTERVAL '1 minute'
            ORDER BY ts
        """, *args)
        gaps = [(r["a"] + PERIOD, r["b"] - PERIOD) for r in rows]
        bounds = await pool.fetchrow(present + "SELECT min(ts) AS first, max(ts) AS last FROM present", *args)
        first = None if bounds["first"] is None else int(bounds["first"].timestamp())
        last = None if bounds["last"] is None else int(bounds["last"].timestamp())
        gaps += edge_gaps(first, last, floor, newest)
        return sorted((s, e) for s, e in gaps if s <= e)
