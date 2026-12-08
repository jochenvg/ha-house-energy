"""PV nowcast for the current and the next quarter-hour (pyscript: apps/pv_nowcast.py; PLAN.md "Energy budget").

Persistence of the current CLEARNESS, not of the raw power: clearness = measured PV power (5-minute window of the DC input
of both inverters) / modelled clear-sky plant power over the same samples. The expected energy of an interval is the
integral of clearness x clear-sky power, so the morning ramp and the evening fall follow the sun; clouds stay as they are.
Clearness is 0 until the first valid value of the day (nothing is promised before the output is seen).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import INTERVAL
from .pvmodel import PLANT, Site, clearsky_w, expected_wh

SMOOTH_S = 300
VALID_CLEARSKY_W = 800.0  # clearness is only measured when the model says the sun is high enough
CLEARNESS_MAX = 1.3
CLEARNESS_KEEP_S = 3 * 3600


@dataclass
class Nowcast:
    site: Site = PLANT
    samples: list[tuple[float, float, float]] = field(default_factory=list)  # (t, measured W, clear-sky W)
    clearness: float | None = None
    clearness_at: float | None = None

    def update(self, t: float, power: float | None) -> dict:
        cs = clearsky_w(t, self.site)
        if power is not None:
            self.samples.append((t, power, cs))
        self.samples = s = [x for x in self.samples if x[0] >= t - SMOOTH_S]
        smoothed = sum(x[1] for x in s) / len(s) if s else None
        # measured / clear-sky over the SAME samples, so a ramp does not bias it
        sum_cs = sum(x[2] for x in s)
        valid = bool(s) and sum_cs / len(s) >= VALID_CLEARSKY_W
        if valid:
            self.clearness = min(sum(x[1] for x in s) / sum_cs, CLEARNESS_MAX)
            self.clearness_at = t
        if self.clearness_at is not None and t - self.clearness_at > CLEARNESS_KEEP_S:
            self.clearness = self.clearness_at = None
        clearness = self.clearness or 0.0
        istart = int(t) // INTERVAL * INTERVAL
        return {
            "smoothed_w": None if smoothed is None else round(smoothed),
            "clearsky_w": round(cs),
            "clearness": round(clearness, 3),
            "valid_now": valid,
            "last_valid": self.clearness_at,
            "samples": len(s),
            "current_remaining_wh": round(expected_wh(t, istart + INTERVAL, clearness, self.site), 1),
            "next_interval_wh": round(expected_wh(istart + INTERVAL, istart + 2 * INTERVAL, clearness, self.site), 1),
            "interval_start": istart + INTERVAL,
        }
