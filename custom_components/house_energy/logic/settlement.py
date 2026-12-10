"""What the grid is billed for: the NET energy of each quarter-hour.

Electricity is settled per 15-minute interval (aligned to :00/:15/:30/:45): inside an interval, production offsets
consumption, and only the net is paid for (net > 0: billed import) or credited (net < 0: credited export). Home Assistant's
Energy dashboard adds up the raw import and export counters instead, which never nets inside an interval.

`Settlement` keeps four running totals that the Energy dashboard can use (billed import and credited export in kWh, and
their cost and compensation in the currency, each interval at the price in force when it started). Each
interval is counted once; an interval that is closed again with better data (a late meter record) replaces its earlier
contribution, so the totals follow the corrected figure (a total, not a strictly increasing counter).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from . import INTERVAL

KEEP = 12  # intervals whose contribution is remembered, so that a later correction can replace it
SOURCE_METER = "meter"
SOURCE_DERIVED = "derived"
SOURCE_REFERENCE = "reference"  # the utility's own quarter-hourly readings


def split(net_wh: float) -> tuple[float, float]:
    """(billed import kWh, credited export kWh) of a quarter-hour's net Wh. One of them is zero."""
    return round(max(net_wh, 0.0) / 1000, 6), round(max(-net_wh, 0.0) / 1000, 6)


def choose(meter: Sequence[Mapping], derived: Sequence[Mapping]) -> list[tuple[str, float, str, bool]]:
    """[(interval start, net Wh, source, complete)] from the meter's finished intervals and the ones derived from the
    power sensors (the energy balance). A complete meter interval wins; else a complete derived one; else whatever there
    is, marked incomplete (a later correction replaces it)."""
    m = {h["start"]: h for h in meter}
    d = {h["interval_start"]: h for h in derived}
    out = []
    for start in sorted(set(m) | set(d)):
        mi, di = m.get(start), d.get(start)
        if mi is not None and mi.get("complete"):
            out.append((start, float(mi["net_wh"]), SOURCE_METER, True))
        elif di is not None and not di.get("partial"):
            out.append((start, float(di["grid_net"]), SOURCE_DERIVED, True))
        elif mi is not None:
            out.append((start, float(mi["net_wh"]), SOURCE_METER, False))
        elif di is not None:
            out.append((start, float(di["grid_net"]), SOURCE_DERIVED, False))
    return out


@dataclass
class Settlement:
    import_kwh: float = 0.0
    export_kwh: float = 0.0
    cost: float = 0.0  # currency: billed import x the price in force
    compensation: float = 0.0  # currency: credited export x the export price
    last_start: str | None = None  # the newest interval counted
    last_source: str | None = None
    incomplete: int = 0  # intervals in the window that are still counted from incomplete data
    # start -> [import kWh, export kWh, source, complete, cost, compensation]
    contrib: dict[str, list] = field(default_factory=dict)

    def apply(self, start: str, net_wh: float, source: str, complete: bool = True,
              prices: tuple[float, float] | None = None) -> bool:
        """Count (or recount) one interval at (import price, export price). True when the totals changed."""
        imp, exp = split(net_wh)
        p_in, p_out = prices or (0.0, 0.0)
        cost, comp = round(imp * p_in, 6), round(exp * p_out, 6)
        prev = self.contrib.get(start)
        if prev is not None and prev[:2] == [imp, exp] and prev[3] == complete and prev[4:6] == [cost, comp]:
            return False
        self.import_kwh = round(self.import_kwh - (prev[0] if prev else 0.0) + imp, 6)  # rounded: no float drift
        self.export_kwh = round(self.export_kwh - (prev[1] if prev else 0.0) + exp, 6)
        self.cost = round(self.cost - (prev[4] if prev else 0.0) + cost, 6)
        self.compensation = round(self.compensation - (prev[5] if prev else 0.0) + comp, 6)
        self.contrib[start] = [imp, exp, source, complete, cost, comp]
        for old in sorted(self.contrib)[:-KEEP]:
            del self.contrib[old]
        if self.last_start is None or start >= self.last_start:
            self.last_start, self.last_source = start, source
        self.incomplete = sum(1 for v in self.contrib.values() if not v[3])
        return True

    def apply_all(self, chosen: Iterable[tuple[str, float, str, bool]],
                  price_of: Callable[[str], tuple[float, float] | None] | None = None) -> bool:
        changed = False
        for start, net, source, complete in chosen:
            changed = self.apply(start, net, source, complete, price_of(start) if price_of else None) or changed
        return changed

    def to_dict(self) -> dict:
        return {"import_kwh": round(self.import_kwh, 6), "export_kwh": round(self.export_kwh, 6),
                "cost": round(self.cost, 6), "compensation": round(self.compensation, 6), "last_start": self.last_start,
                "last_source": self.last_source, "contrib": self.contrib}

    @classmethod
    def from_dict(cls, data: Mapping | None) -> Settlement:
        data = data or {}
        contrib = {k: (list(v) + [0.0, 0.0])[:6] if len(v) < 6 else list(v) for k, v in (data.get("contrib") or {}).items()}
        s = cls(float(data.get("import_kwh") or 0.0), float(data.get("export_kwh") or 0.0),
                float(data.get("cost") or 0.0), float(data.get("compensation") or 0.0), data.get("last_start"),
                data.get("last_source"), contrib=contrib)
        s.incomplete = sum(1 for v in s.contrib.values() if not v[3])
        return s


def merge_reference(meter: Iterable[tuple[int, float, float, int]], reference: Iterable[tuple[int, float, float]],
                    ) -> tuple[list[tuple[int, float, float, int, str]], dict]:
    """Combine the meter's quarter-hours (start epoch, import Wh, export Wh, minutes) with the utility's own readings
    (start epoch, import kWh, export kWh, the net of the interval). The utility's reading wins for an interval that has one;
    the meter fills the others. Returns the rows (start, import Wh, export Wh, minutes, source) in time order and the
    counts per source."""
    ref = {int(s): (float(i) * 1000, float(e) * 1000) for s, i, e in reference}
    rows: dict[int, tuple[int, float, float, int, str]] = {}
    replaced = 0
    for start, act, ret, minutes in meter:
        if start in ref:
            replaced += 1
            continue
        rows[start] = (start, act, ret, minutes, SOURCE_METER)
    for start, (imp, exp) in ref.items():
        rows[start] = (start, imp, exp, INTERVAL // 60, SOURCE_REFERENCE)
    out = [rows[k] for k in sorted(rows)]
    return out, {"from_reference": len(ref), "from_meter": len(out) - len(ref), "meter_intervals_replaced": replaced}


def from_intervals(rows: Iterable[tuple],
                   price_of: Callable[[int], tuple[float, float]] | None = None,
                   ) -> tuple[Settlement, list[tuple[int, float, float, float, float]], dict]:
    """The settlement of a history of quarter-hours: rows are (interval start epoch, import Wh, export Wh, minutes) as the
    meter's minute records sum up, optionally followed by the source; `price_of(start epoch)` gives (import price, export
    price). Returns the settlement
    (with the last intervals as its window), the cumulative (billed kWh, credited kWh, cost, compensation) at the end of
    each hour that has intervals [(hour start epoch, import, export, cost, compensation)], and a summary."""
    s = Settlement()
    hours: dict[int, tuple[float, float, float, float]] = {}
    n = incomplete = 0
    first = last = None
    for start, act, ret, minutes, *rest in sorted(rows, key=lambda r: r[0]):
        complete = minutes >= INTERVAL // 60
        iso = datetime.fromtimestamp(start, tz=UTC).isoformat()
        s.apply(iso, act - ret, rest[0] if rest else SOURCE_METER, complete, price_of(start) if price_of else None)
        hours[start // 3600 * 3600] = (s.import_kwh, s.export_kwh, s.cost, s.compensation)
        n += 1
        incomplete += 0 if complete else 1
        first = start if first is None else first
        last = start
    summary = {"intervals": n, "incomplete": incomplete, "first": first, "last": last,
               "import_kwh": round(s.import_kwh, 3), "export_kwh": round(s.export_kwh, 3),
               "cost": round(s.cost, 2), "compensation": round(s.compensation, 2)}
    return s, [(h, *v) for h, v in sorted(hours.items())], summary
