"""Mean power per measurement source per quarter-hour (pyscript: apps/allocator.py, power tracking).

The allocator's committed energy for a running load = max(mean of the last finished interval, mean of the current one once
5 min are covered) x 15 min; the instantaneous value when neither exists.
"""

from __future__ import annotations

from collections.abc import Mapping

from . import INTERVAL

MIN_COVER_S = 300


class PowerTracker:
    def __init__(self) -> None:
        self.istart: int | None = None
        self.acc: dict[str, list[float]] = {}  # source -> [W x s, s]
        self.last: dict[str, float] = {}  # source -> mean W of the last finished interval

    def sample(self, now: float, dt: float, powers: Mapping[str, float | None]) -> None:
        """Add one sample per source (W, held for dt seconds)."""
        istart = int(now) // INTERVAL * INTERVAL
        if self.istart != istart:
            self.last = {s: v[0] / v[1] for s, v in self.acc.items() if v[1] >= INTERVAL - 60}
            self.acc = {}
            self.istart = istart
        for src, p in powers.items():
            if p is None:
                continue
            a = self.acc.setdefault(src, [0.0, 0.0])
            a[0] += max(float(p), 0.0) * dt
            a[1] += dt

    def mean_w(self, src: str, instant: float | None = None) -> float | None:
        cand = []
        if src in self.last:
            cand.append(self.last[src])
        a = self.acc.get(src)
        if a and a[1] >= MIN_COVER_S:
            cand.append(a[0] / a[1])
        if not cand and instant is not None:
            cand.append(max(float(instant), 0.0))
        return max(cand) if cand else None
