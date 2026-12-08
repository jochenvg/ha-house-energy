# %% Energy allocator (PLAN.md, "DECIDED ALLOCATOR", "GRANTS RESERVE EXPECTED USE", "PRICING = MARGINAL PRICE").
#
# SHADOW MODE unless input_boolean.energy_allocator_enforce is on: it decides and publishes grants but never stops a load
# (enforcement is not implemented yet; the loads it WOULD stop are listed in `would_stop`).
#
# Requests: a controller writes `request: {controller, want: true|false, reason}` into the load's load_state
#   (script.load_state_set). Standing until withdrawn (want false). Manual runs are never granted or revoked.
# Decision: 10 s before each boundary (for the next interval), at startup and when a request changes (for the current one):
#   1. running ALLOCATED loads (requested, on, not manual) are taken out of the persisted consumption (their committed energy)
#      and the supply stack is rebuilt (module energystack);
#   2. requests are ordered by priority (input_number.load_priority_<key>, high first), running first on a tie, then key;
#   3. each request needs: committed energy (measured, see below) when running past its first interval, else peak x 15 min;
#      it is granted when the not yet assigned tranches priced within its controller's ceiling
#      (input_number.<controller>_price_ceiling; controller switch input_boolean.<controller>_controller_enabled) hold that
#      need (a request may carry its own `ceiling` and allowed `sources` [pv, battery, grid], overriding the helper:
#      a ceiling alone cannot say "solar and battery only" because the battery can cost more than vazio grid).
#      It takes the MOST EXPENSIVE acceptable energy first, so cheaper energy stays for lower ceilings (the bill only
#      depends on the total; this only decides who fits). Its `fit_price` = the highest tranche price it was given (an
#      attribution for the fit check, not its cost); the real cost at the margin of the whole granted set is `marginal_price`
#      in sensor.energy_allocator (total need filled cheapest first).
#   4. grants are written into each load's load_state (`grant`) when they change, and summarised in sensor.energy_allocator.
# Committed energy (expected use next interval) = max(mean power of the last finished interval, mean of the current one once
#   5 min are covered) x 15 min, from the load's own power link; loads on the shared AC meter get the group's committed
#   energy split by the peaks of the members that are on; battery_grid_charge uses grid_to_battery of the energy balance.
# Not yet: mid-interval grants use the next-interval stack as an approximation of the rest of the current one; no detection of
#   a compressor returning from an off cycle (peak only in the first interval after a start).

# %% Imports
import time
from datetime import datetime, timezone

from energystack import build

from logger import getLogger

# %% Constants
LOGGER = getLogger(pyscript.get_global_ctx())
INTERVAL = 900
LEAD = 10
MIN_COVER_S = 300
H = INTERVAL / 3600
LOADS = {
    "bedroom_1_ac": "comfort", "bedroom_2_ac": "comfort", "bedroom_3_ac": "comfort", "bedroom_4_ac": "comfort",
    "lounge_1_ac": "comfort", "pool_pump": "pool", "pool_heat_pump": "pool", "battery_grid_charge": "solar",
}
DEFAULT_PRIORITY = 5
STATE = {"istart": None, "pw": {}, "pw_last": {}, "decided_for": None, "requests": None, "grants": {}}


# %% Helpers
@pyscript_compile
def iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


@pyscript_compile
def num(entity, default=None):
    st = hass.states.get(entity)
    if st is None:
        return default
    try:
        return float(st.state)
    except (TypeError, ValueError):
        return default


@pyscript_compile
def data_of(key):
    st = hass.states.get(f"sensor.load_state_{key}")
    return {} if st is None else dict(st.attributes.get("data") or {})


@pyscript_compile
def is_on(d):
    links = d.get("links") or {}
    mains = links.get("mains")
    if mains and hass.states.get(mains) is not None and hass.states.get(mains).state == "off":
        return False
    st = hass.states.get(links.get("control") or "")
    if st is None:
        return False
    if st.domain == "climate":
        return st.state not in ("off", "unavailable", "unknown")
    return st.state == "on"


@pyscript_compile
def power_source(key, d):
    """Return (source id, entity or None): own power entity, the shared group, or the energy balance for grid charging."""
    if key == "battery_grid_charge":
        return "balance:grid_to_battery", None
    links = d.get("links") or {}
    if links.get("power"):
        return links["power"], links["power"]
    meter = links.get("power_shared")
    if meter:
        # one tracking source per set of members that are on: the meter's mean is never split over members that were
        # not running while it was measured (house_energy logic.allocation.group_source)
        on = sorted(k for k in LOADS if k != "battery_grid_charge"
                    and (data_of(k).get("links") or {}).get("power_shared") == meter and is_on(data_of(k)))
        return "group:" + meter + "|" + ",".join(on), meter
    return None, None


@pyscript_compile
def sample_power(src, entity):
    if src == "balance:grid_to_battery":
        st = hass.states.get("sensor.energy_balance_interval")
        nw = (st.attributes.get("now_w") or {}) if st is not None else {}
        return nw.get("grid_to_battery")
    return num(entity)


# %% Power tracking (mean power per source per interval)
@pyscript_compile
def track(now, dt):
    istart = int(now) // INTERVAL * INTERVAL
    if STATE["istart"] != istart:
        STATE["pw_last"] = {s: v[0] / v[1] for s, v in STATE["pw"].items() if v[1] >= INTERVAL - 60}
        STATE["pw"] = {}
        STATE["istart"] = istart
    seen = set()
    for key in LOADS:
        src, ent = power_source(key, data_of(key))
        if src is None or src in seen:
            continue
        seen.add(src)
        p = sample_power(src, ent)
        if p is None:
            continue
        acc = STATE["pw"].setdefault(src, [0.0, 0.0])
        acc[0] += max(float(p), 0.0) * dt
        acc[1] += dt


@pyscript_compile
def mean_w(src, entity):
    cand = []
    if src in STATE["pw_last"]:
        cand.append(STATE["pw_last"][src])
    acc = STATE["pw"].get(src)
    if acc and acc[1] >= MIN_COVER_S:
        cand.append(acc[0] / acc[1])
    if not cand:
        p = sample_power(src, entity)
        if p is not None:
            cand.append(max(float(p), 0.0))
    return max(cand) if cand else None


# %% Decision
@pyscript_compile
def first_interval(d, now):
    on_at = (d.get("start") or {}).get("on_at")
    if not on_at:
        return True
    try:
        return now - datetime.fromisoformat(on_at).timestamp() < INTERVAL
    except (TypeError, ValueError):
        return True


@pyscript_compile
def committed_wh(key, d, info, now):
    """Expected energy next interval for a running load (None = unknown -> peak is used)."""
    src, ent = power_source(key, d)
    if src is None:
        return None
    w = mean_w(src, ent)
    if w is None:
        return None
    if src.startswith("group:"):
        members = [k for k in LOADS if info[k]["on"] and power_source(k, info[k]["d"])[0] == src]
        peaks = {k: float((info[k]["d"].get("profile") or {}).get("peak_w") or 0) for k in members}
        total = sum(peaks.values())
        if total <= 0 or key not in peaks:
            return None
        w = w * peaks[key] / total
    return w * H


@pyscript_compile
def decide(now, for_start):
    enforce = (hass.states.get("input_boolean.energy_allocator_enforce") or type("x", (), {"state": "off"})).state == "on"
    info = {}
    for key in LOADS:
        d = data_of(key)
        req = d.get("request") or {}
        # grid charging is "on" only while it actually charges from the grid (the switch is a permission, on all day)
        on = is_on(d) and (key != "battery_grid_charge" or (sample_power("balance:grid_to_battery", None) or 0) > 50)
        manual = on and (d.get("start") or {}).get("by") == "manual"
        info[key] = {"d": d, "req": req, "on": on, "manual": manual}
    requested = [k for k in LOADS if info[k]["req"].get("want")]
    running = [k for k in requested if info[k]["on"] and not info[k]["manual"]]
    need = {}
    for k in requested:
        peak = float((info[k]["d"].get("profile") or {}).get("peak_w") or 0) * H
        c = committed_wh(k, info[k]["d"], info, now) if k in running else None
        need[k] = {"peak_wh": round(peak, 1), "committed_wh": None if c is None else round(c, 1),
                   "need_wh": round(c if (c is not None and not first_interval(info[k]["d"], now)) else peak, 1)}
    exclude = sum(need[k]["committed_wh"] or 0.0 for k in running)
    price0, sinfo = build(now, exclude_wh=exclude)
    tranches = [dict(x, left=x["wh"]) for x in (sinfo.get("tranches") or [])]
    order = sorted(requested, key=lambda k: (-num(f"input_number.load_priority_{k}", DEFAULT_PRIORITY), k not in running, k))
    grants = {}
    for k in order:
        ctrl = info[k]["req"].get("controller") or LOADS[k]
        g = {"priority": num(f"input_number.load_priority_{k}", DEFAULT_PRIORITY), "controller": ctrl,
             "until": iso(for_start + INTERVAL), "shadow": not enforce}
        g.update(need[k])
        if info[k]["manual"]:
            g.update(state="manual", reason="manual run: not allocated")
            grants[k] = g
            continue
        # the request may carry its own policy (e.g. comfort: occupied vs vacant); else the controller's ceiling helper
        ceiling = info[k]["req"].get("ceiling")
        ceiling = num(f"input_number.{ctrl}_price_ceiling") if ceiling is None else float(ceiling)
        sources = info[k]["req"].get("sources") or ["pv", "battery", "grid"]
        g["sources"] = sources
        enabled = (hass.states.get(f"input_boolean.{ctrl}_controller_enabled") or type("x", (), {"state": "off"})).state == "on"
        g["ceiling"] = ceiling
        if not enabled or ceiling is None:
            g.update(state="denied", reason=f"controller {ctrl} disabled or no ceiling")
            grants[k] = g
            continue
        ok = sorted([t for t in tranches if t["price"] <= ceiling and t["left"] > 0 and t["source"] in sources],
                    key=lambda t: -t["price"])
        if sum(t["left"] for t in ok) + 1e-6 < g["need_wh"]:
            g.update(state="denied", reason=f"not enough energy from {'+'.join(sources)} at or below {ceiling} EUR/kWh")
            grants[k] = g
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
        grants[k] = g
    would_stop = [k for k in LOADS if info[k]["on"] and not info[k]["manual"] and (grants.get(k) or {}).get("state") == "denied"]
    # running by an automation that has not filed a request (pre-allocator automations): counted as consumption only
    unrequested = [k for k in LOADS if info[k]["on"] and not info[k]["manual"] and k not in requested]
    # what the granted set as a whole costs at the margin: fill its total need cheapest first
    total = sum(g["need_wh"] for g in grants.values() if g["state"] == "granted")
    marginal, cum = None, 0.0
    for t in sorted(tranches, key=lambda x: x["price"]):
        if cum >= total:
            break
        cum += t["wh"]
        marginal = t["price"]
    for g in grants.values():
        if g["state"] == "granted":
            g["marginal_price"] = marginal
    return grants, {"stack": sinfo, "granted_wh": round(total, 1), "marginal_price": marginal if total > 0 else None, "excluded_wh": round(exclude, 1), "would_stop": would_stop, "running_unrequested": unrequested, "enforce": enforce,
                    "tranches_left": [{"source": t["source"], "price": t["price"], "left_wh": round(t["left"], 1)} for t in tranches]}


@pyscript_compile
def write_grants(grants, now):
    for k in LOADS:
        new = grants.get(k)
        old = STATE["grants"].get(k)
        sig = None if new is None else (new["state"], new["until"], new.get("marginal_price"))
        if sig == (None if old is None else (old["state"], old["until"], old.get("marginal_price"))):
            continue
        patch = {"grant": None if new is None else dict(new, decided_at=iso(now))}
        if new is None and old is None:
            continue
        hass.bus.async_fire("load_state_set", {"key": k, "patch": patch, "nonce": f"allocator-{k}-{now}"})
    STATE["grants"] = grants


@pyscript_compile
def run(now, for_start, why):
    grants, extra = decide(now, for_start)
    write_grants(grants, now)
    n = sum(1 for g in grants.values() if g["state"] == "granted")
    attrs = dict(extra, interval_start=iso(for_start), decided_at=iso(now), why=why,
                 grants={k: {x: g.get(x) for x in ("state", "marginal_price", "fit_price", "need_wh", "priority", "ceiling", "reason")}
                         for k, g in grants.items()},
                 friendly_name="Energy allocator (granted loads)")
    hass.states.async_set("sensor.energy_allocator", n, attrs)


@pyscript_compile
def request_signature():
    out = []
    for k in LOADS:
        r = data_of(k).get("request") or {}
        out.append((k, bool(r.get("want")), r.get("controller"), tuple(r.get("sources") or ()), r.get("ceiling")))
    return tuple(out)


@pyscript_compile
def tick(now, dt):
    track(now, dt)
    istart = int(now) // INTERVAL * INTERVAL
    nstart = istart + INTERVAL
    sig = request_signature()
    if STATE["decided_for"] is None:
        run(now, istart, "startup")
        STATE["decided_for"] = istart
    elif now >= nstart - LEAD and STATE["decided_for"] != nstart:
        run(now, nstart, "boundary")
        STATE["decided_for"] = nstart
    elif STATE["requests"] is not None and sig != STATE["requests"]:
        run(now, STATE["decided_for"], "request changed")
    STATE["requests"] = sig


# %% Trigger
@time_trigger("startup", "period(now, 5s)")
@task_unique("allocator_tick", kill_me=True)
def allocator_tick():
    try:
        now = time.time()
        last = STATE.get("last_tick")
        STATE["last_tick"] = now
        tick(now, 5.0 if last is None else min(now - last, 30.0))
    except Exception as e:
        LOGGER.error(f"Allocator tick failed: {type(e).__name__} {e}")
