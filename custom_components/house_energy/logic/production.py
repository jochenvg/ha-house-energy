"""PV production: the energy the PV panels delivered, before the battery.

The Energy dashboard's solar source must be what the panels produce (DC input of the inverters). The inverters' AC output
is not that on a system with a battery: it also carries the battery's discharge and lacks the PV energy that charged the
battery. The energy balance already integrates the PV input power per quarter-hour (`pv_dc`, Wh); `Production` adds the
finished quarter-hours up (each once) into a running total in kWh. `floor` is the start of what is counted live: older
quarter-hours belong to a backfill from the statistics of the PV power.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

KEEP = 12


@dataclass
class Production:
    total_kwh: float = 0.0
    floor: str | None = None  # intervals starting before this are not counted (a backfill covers them)
    last_start: str | None = None
    contrib: dict[str, float] = field(default_factory=dict)  # interval start -> kWh

    def apply(self, start: str, wh: float) -> bool:
        if self.floor is not None and start < self.floor:
            return False
        kwh = round(max(wh, 0.0) / 1000, 6)
        prev = self.contrib.get(start)
        if prev == kwh:
            return False
        self.total_kwh = round(self.total_kwh - (prev or 0.0) + kwh, 6)
        self.contrib[start] = kwh
        for old in sorted(self.contrib)[:-KEEP]:
            del self.contrib[old]
        if self.last_start is None or start >= self.last_start:
            self.last_start = start
        return True

    def apply_all(self, derived: Iterable[Mapping]) -> bool:
        """Count the finished quarter-hours of the energy balance (`interval_start`, `pv_dc` in Wh)."""
        changed = False
        for h in derived:
            if h.get("pv_dc") is not None:
                changed = self.apply(h["interval_start"], float(h["pv_dc"])) or changed
        return changed

    def to_dict(self) -> dict:
        return {"total_kwh": round(self.total_kwh, 6), "floor": self.floor, "last_start": self.last_start,
                "contrib": self.contrib}

    @classmethod
    def from_dict(cls, data: Mapping | None) -> Production:
        data = data or {}
        return cls(float(data.get("total_kwh") or 0.0), data.get("floor"), data.get("last_start"),
                   {k: float(v) for k, v in (data.get("contrib") or {}).items()})


STALE_W = 50.0  # a reading above this that never moved during a whole hour is a stuck sensor, not production


def cumulate(rows: Sequence[Mapping], until: int) -> tuple[float, list[tuple[int, float]], dict]:
    """The energy of hourly statistics rows of the PV power (`start` epoch, `mean` W, and `min` / `max` when given): each row
    is the mean over its hour, so mean W x 1 h = Wh. Only complete hours (start + 1 h <= until). An hour whose minimum and
    maximum are equal and above STALE_W is a stuck reading (the sensor kept its last value while it was not updating) and is
    left out. Returns the total kWh, the cumulative kWh at the end of each hour [(hour start epoch, kWh)] and a summary
    (hours, missing hours between the first and the last, stale hours left out)."""
    hours: dict[int, float] = {}
    stale = 0
    for r in rows:
        st = r.get("start")
        st = int(st if isinstance(st, (int, float)) else st.timestamp())
        if r.get("mean") is None or st + 3600 > until:
            continue
        mean = float(r["mean"])
        if r.get("min") is not None and r.get("max") is not None and r["min"] == r["max"] and mean > STALE_W:
            stale += 1
            continue
        hours[st // 3600 * 3600] = max(mean, 0.0)
    total, out = 0.0, []
    for h in sorted(hours):
        total += hours[h] / 1000
        out.append((h, round(total, 6)))
    first, last = (min(hours), max(hours)) if hours else (None, None)
    missing = 0 if first is None else (last - first) // 3600 + 1 - len(hours)
    return round(total, 6), out, {"hours": len(hours), "missing_hours": missing, "stale_hours": stale, "first": first,
                                  "last": last, "kwh": round(total, 3)}
