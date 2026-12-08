"""Shelly Pro 3EM EMData: minute records to database rows, gap planning, and the quarter-hour net energy per channel
(pyscript: apps/shelly_ingest.py, modules/emdata/{const,interval}.py).

Why the quarter-hour: electricity is settled on the NET energy of each 15-minute interval (UPAC, aligned to :00/:15/:30/:45):
production offsets consumption inside the interval. The meter's minute records give that net exactly, to the last complete
minute, without the database.

Records are kept by minute timestamp, so a replayed or duplicate record overwrites its slot. Values per minute are Wh
(period 60 s): total_act_energy (consumed/imported), total_act_ret_energy (returned).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from . import INTERVAL

PERIOD = 60
KEEP = 3600  # seconds of minute records kept
FINALIZE_DELAY = 20  # seconds after the interval end before it is closed (the last record arrives about 6 s late)
LATENCY = 30  # seconds a minute may be late before it counts as missing
STALE_AFTER = 150  # seconds without any live record
MAX_ASKS = 2  # replay requests per missing minute
HISTORY = 8

# channel component -> sensor name (sensor.<name>_interval_net_wh / _interval_last_net_wh)
CHANNELS = {"em1data:2": "grid", "em1data:1": "ac", "em1data:0": "inverters"}
# positions in an EMDATA_KEYS["em1data"] value list
I_ACT, I_RET, I_VAVG, I_IMAX = 0, 1, 10, 11

EMDATA_KEYS = {
    "em1data": [
        "total_act_energy", "total_act_ret_energy", "lag_react_energy", "lead_react_energy", "max_act_power",
        "min_act_power", "max_aprt_power", "min_aprt_power", "max_voltage", "min_voltage", "avg_voltage", "max_current",
        "min_current", "avg_current",
    ],
    "emdata": [
        f"{p}_{k}" for p in ("a", "b", "c") for k in (
            "total_act_energy", "fund_act_energy", "total_act_ret_energy", "fund_act_ret_energy", "lag_react_energy",
            "lead_react_energy", "max_act_power", "min_act_power", "max_aprt_power", "min_aprt_power", "max_voltage",
            "min_voltage", "avg_voltage", "max_current", "min_current", "avg_current")
    ] + ["n_max_current", "n_min_current", "n_avg_current"],
}
RPC_DOMAINS = {"em1data": "EM1Data", "emdata": "EMData"}


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).isoformat()


def component_type(component: str) -> str:
    return component.split(":")[0]


def make_rows(device: str, component: str, ts: int, period: int, values: Sequence[Sequence[float]]) -> list[tuple]:
    """Database rows (device, component, ts, *values) for consecutive records starting at ts."""
    columns = EMDATA_KEYS[component_type(component)]
    rows = []
    t = ts
    for v in values:
        if len(v) != len(columns):
            raise ValueError(f"{component}: expected {len(columns)} values, got {len(v)}")
        rows.append((device, component, datetime.fromtimestamp(t, tz=UTC), *[float(x) for x in v]))
        t += period
    return rows


def records_of_event(params: dict) -> list[tuple[str, int, int, list]]:
    """(component, ts, period, values) of each EMData block in a NotifyEvent's params; other events are skipped."""
    out = []
    for ev in params.get("events", []):
        component = ev.get("component", "")
        if ev.get("event") != "data" or component_type(component) not in EMDATA_KEYS:
            continue
        data = ev.get("data") or {}
        out.append((component, int(data["ts"]), int(data["period"]), list(data["values"])))
    return out


def edge_gaps(first: int | None, last: int | None, floor: int, newest: int) -> list[tuple[int, int]]:
    """Gaps before the first and after the last stored minute (the gaps between stored minutes come from the database)."""
    if first is None or last is None:
        return [(floor, newest)]
    gaps = []
    if first - PERIOD >= floor:
        gaps.append((floor, first - PERIOD))
    if last + PERIOD <= newest:
        gaps.append((last + PERIOD, newest))
    return gaps


def chunks(start: int, end: int, size: int) -> list[tuple[int, int]]:
    """Split the minutes [start, end] into chunks of at most `size` seconds (both ends inclusive)."""
    out = []
    cs = start
    while cs <= end:
        ce = min(cs + size - PERIOD, end)
        out.append((cs, ce))
        cs = ce + PERIOD
    return out


def missing_minutes(start: int, end: int, seen: Iterable[int]) -> list[int]:
    s = set(seen)
    return [t for t in range(start, end + 1, PERIOD) if t not in s]


@dataclass
class IntervalAccounting:
    """Net energy per channel of the current and the last finished quarter-hour, from the minute records."""

    channels: dict[str, str] = field(default_factory=lambda: dict(CHANNELS))
    rec: dict[str, dict[int, tuple]] = field(default_factory=dict)
    final: dict[str, set[int]] = field(default_factory=dict)
    history: dict[str, list[dict]] = field(default_factory=dict)
    last_seen: float | None = None
    asked: dict[tuple[str, int], int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for c in self.channels:
            self.rec.setdefault(c, {})
            self.final.setdefault(c, set())
            self.history.setdefault(c, [])

    def on_record(self, component: str, ts: int, period: int, values: Sequence[float], now: float,
                  replay: bool = False) -> bool:
        if component not in self.channels or period != PERIOD:
            return False
        key = int(ts) // PERIOD * PERIOD
        rec = self.rec[component]
        rec[key] = (float(values[I_ACT]), float(values[I_RET]), float(values[I_VAVG]), float(values[I_IMAX]))
        for old in [k for k in rec if k < now - KEEP]:
            del rec[old]
        if not replay:
            self.last_seen = now
        # a record in a finished interval means that interval must be (re)closed with the new data
        self.final[component].discard(key // INTERVAL * INTERVAL)
        return True

    def stats(self, component: str, istart: int, now: float) -> dict:
        """Sums over the minutes of [istart, istart + INTERVAL) that have finished by `now`."""
        rec = self.rec[component]
        act = ret = 0.0
        n = 0
        for key in range(istart, istart + INTERVAL, PERIOD):
            if key + PERIOD > now:
                break
            r = rec.get(key)
            if r is not None:
                act += r[0]
                ret += r[1]
                n += 1
        elapsed = min(max(now - istart, 0), INTERVAL)
        return {"act": act, "ret": ret, "n": n, "expected": int(elapsed // PERIOD), "elapsed": elapsed}

    def current(self, component: str, now: float, live_power: float | None) -> tuple[float, dict]:
        """Net Wh of the current interval: the exact minutes plus a bridge, from the live power, for the minutes not yet
        reported."""
        istart = int(now) // INTERVAL * INTERVAL
        s = self.stats(component, istart, now)
        uncovered = s["elapsed"] - PERIOD * s["n"]
        bridged = live_power * uncovered / 3600 if (live_power is not None and uncovered > 0) else 0.0
        exact = s["act"] - s["ret"]
        last_key = max(self.rec[component], default=None)
        stale = self.last_seen is None or now - self.last_seen > STALE_AFTER
        attrs = {
            "interval_start": iso(istart),
            "interval_end": iso(istart + INTERVAL),
            "exact_wh": round(exact, 2),
            "bridged_wh": round(bridged, 2),
            "import_wh": round(s["act"], 2),
            "export_wh": round(s["ret"], 2),
            "minutes_received": s["n"],
            "minutes_expected": s["expected"],
            "minutes_missing": s["expected"] - s["n"],
            "last_record_minute": iso(last_key) if last_key else None,
            "stale": stale,
            "live_power_w": None if live_power is None else round(live_power, 1),
            "projected_net_wh_if_power_holds": (
                None if live_power is None else round(exact + bridged + live_power * (istart + INTERVAL - now) / 3600, 1)),
        }
        return round(exact + bridged, 1), attrs

    def last(self, component: str) -> tuple[float, dict] | None:
        hist = self.history[component]
        if not hist:
            return None
        latest = hist[-1]
        attrs = {"interval_start": latest["start"], "import_wh": latest["import_wh"], "export_wh": latest["export_wh"],
                 "minutes": latest["minutes"], "complete": latest["complete"], "history": list(hist)}
        return latest["net_wh"], attrs

    def finalize(self, component: str, istart: int) -> None:
        s = self.stats(component, istart, istart + INTERVAL)
        entry = {"start": iso(istart), "net_wh": round(s["act"] - s["ret"], 2), "import_wh": round(s["act"], 2),
                 "export_wh": round(s["ret"], 2), "minutes": s["n"], "complete": s["n"] == INTERVAL // PERIOD}
        hist = [h for h in self.history[component] if h["start"] != entry["start"]] + [entry]
        hist.sort(key=lambda h: h["start"])
        self.history[component] = hist[-HISTORY:]
        self.final[component].add(istart)

    def tick(self, now: float) -> tuple[list[str], bool]:
        """Close finished intervals; return (components whose last interval changed, whether a replay is needed for
        missing minutes in the previous and the current interval)."""
        istart = int(now) // INTERVAL * INTERVAL
        changed: list[str] = []
        need_replay = False
        for component in self.channels:
            rec = self.rec[component]
            for s in sorted({k // INTERVAL * INTERVAL for k in rec if k // INTERVAL * INTERVAL < istart}):
                if s in self.final[component]:
                    continue
                st = self.stats(component, s, s + INTERVAL)
                if st["n"] == INTERVAL // PERIOD or now >= s + INTERVAL + FINALIZE_DELAY:
                    self.finalize(component, s)
                    changed.append(component)
            self.final[component] = {s for s in self.final[component] if s >= istart - 4 * INTERVAL}
            for key in range(istart - INTERVAL, istart + INTERVAL, PERIOD):
                if key + PERIOD + LATENCY > now:
                    break
                if key not in rec and self.asked.get((component, key), 0) < MAX_ASKS:
                    self.asked[(component, key)] = self.asked.get((component, key), 0) + 1
                    need_replay = True
        self.asked = {k: v for k, v in self.asked.items() if k[1] >= now - KEEP}
        return changed, need_replay
