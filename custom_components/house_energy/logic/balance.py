"""Quarter-hour energy balance per source (pyscript: apps/energy_balance.py).

The battery hides the solar surplus from the grid meter, so the parts are integrated per source. The battery is DC-coupled:
  pv      PV DC input of both inverters
  inv_ac  inverters AC output = PV + discharge - charge - losses (negative when grid-charging)
  bat     + charge / - discharge (DC)
  grid    + import / - export
  consumption = grid + inverters AC
Per sample: pv_to_battery = min(charge, PV); grid_to_battery = charge - pv_to_battery;
  solar surplus = export + pv_to_battery (what a new load could take at the surplus price).
Time-weighted, left-hold integration split exactly at the quarter-hour boundaries. Not persisted: after a restart the first
interval is `partial`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime

from . import INTERVAL

KEYS = ("grid", "inv_ac", "pv", "bat")
PARTS = ("grid_net", "import", "export", "inverters_ac", "consumption", "pv_dc", "battery_charge", "battery_discharge",
         "pv_to_battery", "grid_to_battery", "solar_surplus")
HISTORY = 8


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).isoformat()


def rates(v: Mapping[str, float | None]) -> dict[str, float] | None:
    """Instantaneous W per part from the four source values (None if any is missing)."""
    if any(v.get(k) is None for k in KEYS):
        return None
    grid, inv, pv, bat = v["grid"], v["inv_ac"], max(v["pv"], 0.0), v["bat"]
    charge, discharge = max(bat, 0.0), max(-bat, 0.0)
    pv_to_bat = min(charge, pv)
    export = max(-grid, 0.0)
    return {
        "grid_net": grid, "import": max(grid, 0.0), "export": export, "inverters_ac": inv, "consumption": grid + inv,
        "pv_dc": pv, "battery_charge": charge, "battery_discharge": discharge, "pv_to_battery": pv_to_bat,
        "grid_to_battery": charge - pv_to_bat, "solar_surplus": export + pv_to_bat,
    }


class EnergyBalance:
    def __init__(self) -> None:
        self.values: dict[str, float | None] = {}
        self.t: float | None = None
        self.istart: int | None = None
        self.acc: dict[str, float] = {}
        self.covered = 0.0
        self.partial = True
        self.history: list[dict] = []
        self.last: dict | None = None  # last finished interval

    def _new_interval(self, istart: int, partial: bool) -> None:
        self.istart, self.partial, self.covered = istart, partial, 0.0
        self.acc = {p: 0.0 for p in PARTS}

    def advance(self, now: float, annotate: Callable[[dict], None] | None = None) -> None:
        """Integrate the held values up to now, closing intervals at their boundaries. `annotate` may add fields to a
        finished interval before it is stored (e.g. the meter's own net for comparison)."""
        if self.t is None or self.istart is None:
            self._new_interval(int(now) // INTERVAL * INTERVAL, True)
            self.t = now
            return
        r = rates(self.values)  # values are held until the next state change
        t = self.t
        while t < now:
            end = min(now, self.istart + INTERVAL)
            dt = end - t
            if r is not None and dt > 0:
                for p in PARTS:
                    self.acc[p] += r[p] * dt / 3600
                self.covered += dt
            t = end
            if t >= self.istart + INTERVAL:
                entry = self.snapshot(finished=True)
                if annotate is not None:
                    annotate(entry)
                self.history = [h for h in self.history if h["interval_start"] != entry["interval_start"]] + [entry]
                self.history = self.history[-HISTORY:]
                self.last = entry
                self._new_interval(self.istart + INTERVAL, False)
        self.t = now

    def set_value(self, key: str, value: float | None, now: float) -> None:
        """A source changed: integrate the old value up to now, then hold the new one."""
        self.advance(now)
        self.values[key] = value

    def snapshot(self, finished: bool = False) -> dict:
        d: dict = {p: round(self.acc.get(p, 0.0), 1) for p in PARTS}
        d["interval_start"] = iso(self.istart or 0)
        d["covered_s"] = round(self.covered)
        # partial = started after the interval began (restart), or for a finished interval: time not covered
        d["partial"] = self.partial or (finished and self.covered < INTERVAL - 30)
        return d

    def current(self) -> dict:
        """The current interval so far, with its end and the instantaneous W per part."""
        d = self.snapshot()
        r = rates(self.values)
        d["interval_end"] = iso((self.istart or 0) + INTERVAL)
        d["now_w"] = None if r is None else {p: round(r[p]) for p in PARTS}
        return d
