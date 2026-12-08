"""Energy allocation for one quarter-hour (pyscript: apps/allocator.py; PLAN.md "DECIDED ALLOCATOR",
"GRANTS RESERVE EXPECTED USE", "PRICING = MARGINAL PRICE").

Requests are served by priority (high first; running first on a tie, then key). Each takes the MOST EXPENSIVE acceptable
energy first (within its ceiling and allowed sources) so cheaper energy stays for requests with lower ceilings; the bill
only depends on the total. The marginal price of the whole granted set fills its total need cheapest first.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from . import INTERVAL

H = INTERVAL / 3600
ALL_SOURCES = ["pv", "battery", "grid"]


@dataclass
class Request:
    key: str
    controller: str
    need_wh: float
    priority: float = 5
    running: bool = False  # on, requested and not manual
    manual: bool = False
    enabled: bool = True  # the controller's main switch
    ceiling: float | None = None  # EUR/kWh; None = no ceiling configured -> denied
    sources: list[str] = field(default_factory=lambda: list(ALL_SOURCES))


def need_wh(peak_w: float, committed_wh: float | None, first_interval: bool) -> float:
    """Expected use next interval: the measured committed energy once past the first interval, else the peak."""
    if committed_wh is not None and not first_interval:
        return committed_wh
    return peak_w * H


def group_source(meter: str, members_on: Iterable[str]) -> str:
    """Tracking source of a shared meter: one per set of members that are on. When a member starts or stops, the meter's
    history belongs to another set, so the split falls back to the current measurement until it has 5 min of its own."""
    return f"group:{meter}|{','.join(sorted(members_on))}"


def group_share_w(group_mean_w: float, peaks_on: Mapping[str, float], key: str) -> float | None:
    """A shared meter's mean power split over the members that are on, by their peaks (None if not computable)."""
    total = sum(peaks_on.values())
    if total <= 0 or key not in peaks_on:
        return None
    return group_mean_w * peaks_on[key] / total


def order(requests: Iterable[Request]) -> list[Request]:
    return sorted(requests, key=lambda r: (-r.priority, not r.running, r.key))


def allocate(requests: Iterable[Request], tranches: Iterable[Mapping]) -> tuple[dict[str, dict], list[dict]]:
    """Return (grants per key, tranches with `left` Wh). A grant: state granted | denied | manual, reason, ceiling,
    sources, fit_price (highest tranche price it was given) and, for granted ones, marginal_price."""
    left = [dict(t, left=t["wh"]) for t in tranches]
    grants: dict[str, dict] = {}
    for r in order(requests):
        g: dict = {"priority": r.priority, "controller": r.controller, "need_wh": round(r.need_wh, 1)}
        if r.manual:
            g.update(state="manual", reason="manual run: not allocated")
            grants[r.key] = g
            continue
        g.update(sources=r.sources, ceiling=r.ceiling)
        if not r.enabled or r.ceiling is None:
            g.update(state="denied", reason=f"controller {r.controller} disabled or no ceiling")
            grants[r.key] = g
            continue
        ok = sorted([t for t in left if t["price"] <= r.ceiling and t["left"] > 0 and t["source"] in r.sources],
                    key=lambda t: -t["price"])
        if sum(t["left"] for t in ok) + 1e-6 < g["need_wh"]:
            g.update(state="denied",
                     reason=f"not enough energy from {'+'.join(r.sources)} at or below {r.ceiling} EUR/kWh")
            grants[r.key] = g
            continue
        rest, top = g["need_wh"], None
        for t in ok:
            if rest <= 0:
                break
            take = min(t["left"], rest)
            if take > 0:
                t["left"] -= take
                rest -= take
                top = t["price"] if top is None else max(top, t["price"])
        g.update(state="granted", fit_price=top, reason="within ceiling")
        grants[r.key] = g
    total = sum(g["need_wh"] for g in grants.values() if g["state"] == "granted")
    marginal = marginal_price(left, total)
    for g in grants.values():
        if g["state"] == "granted":
            g["marginal_price"] = marginal
    return grants, left


def marginal_price(tranches: Iterable[Mapping], total_wh: float) -> float | None:
    """Price of the last Wh when total_wh is filled from the tranches cheapest first (None for nothing)."""
    marginal, cum = None, 0.0
    if total_wh <= 0:
        return None
    for t in sorted(tranches, key=lambda x: x["price"]):
        if cum >= total_wh:
            break
        cum += t["wh"]
        marginal = t["price"]
    return marginal
