# %% Quarter-hour energy balance per source (PLAN.md, "pricing = marginal price from a merit-order stack").
#
# Why: the battery hides the solar surplus from the grid meter (in self-consumption it absorbs the surplus, so the grid net is
# about 0 whether 3 kW or nothing is spare). The allocator needs the quantities per source: PV, battery charge (from PV / from
# grid), battery discharge, grid import/export, house consumption.
#
# Topology (verified 2026-12-08): the battery is DC-coupled to the inverters.
#   sensor.inverters_input_power            PV DC input of both inverters (0 at night)
#   sensor.inverters_active_power           inverters AC output = PV + discharge - charge - losses (negative when grid-charging)
#   sensor.batteries_charge_discharge_power + charge / - discharge (DC)
#   sensor.grid_shelly_energy_meter_power   grid, + import / - export
#   consumption = grid + inverters AC (same as the template sensor.house_load)
# Per sample: pv_to_battery = min(charge, PV); grid_to_battery = charge - pv_to_battery;
#   solar surplus = export + pv_to_battery (solar that is exported or stored, i.e. what a new load could take at the surplus price).
#
# Integration: time-weighted (left-hold) over every state change of the four sensors plus a 15 s tick, split exactly at the
# quarter-hour boundaries. Published (not persisted; restarts begin a partial interval, flagged with `partial`):
#   sensor.energy_balance_interval        current quarter-hour, state = solar surplus Wh so far; all parts in attributes
#   sensor.energy_balance_last_interval   last finished quarter-hour, same attributes + history of 8 + the Shelly exact grid net
#                                         for comparison

# %% Imports
import time
from datetime import datetime, timezone

from logger import getLogger

# %% Constants
LOGGER = getLogger(pyscript.get_global_ctx())
INTERVAL = 900
SOURCES = {
    "grid": "sensor.grid_shelly_energy_meter_power",
    "inv_ac": "sensor.inverters_active_power",
    "pv": "sensor.inverters_input_power",
    "bat": "sensor.batteries_charge_discharge_power",
}
PARTS = ["grid_net", "import", "export", "inverters_ac", "consumption", "pv_dc", "battery_charge", "battery_discharge",
         "pv_to_battery", "grid_to_battery", "solar_surplus"]
STATE = {"values": {}, "t": None, "istart": None, "acc": None, "covered": 0.0, "partial": True, "history": []}


# %% Helpers
@pyscript_compile
def iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


@pyscript_compile
def read(entity):
    st = hass.states.get(entity)
    if st is None:
        return None
    try:
        return float(st.state)
    except (TypeError, ValueError):
        return None


@pyscript_compile
def rates(v):
    """Instantaneous W per part from the four source values (None if any is missing)."""
    if any(v.get(k) is None for k in SOURCES):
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


@pyscript_compile
def new_interval(istart, partial):
    STATE["istart"] = istart
    STATE["acc"] = {p: 0.0 for p in PARTS}
    STATE["covered"] = 0.0
    STATE["partial"] = partial


# %% Integration
@pyscript_compile
def advance(now):
    """Integrate the held values from STATE['t'] to now, closing intervals at their boundaries."""
    t = STATE["t"]
    if t is None or STATE["istart"] is None:
        new_interval(int(now) // INTERVAL * INTERVAL, True)
        STATE["t"] = now
        return
    r = rates(STATE["values"])  # values are held until the next state change (a sensor that does not change fires nothing)
    while t < now:
        end = min(now, STATE["istart"] + INTERVAL)
        dt = end - t
        if r is not None and dt > 0:
            for p in PARTS:
                STATE["acc"][p] += r[p] * dt / 3600
            STATE["covered"] += dt
        t = end
        if t >= STATE["istart"] + INTERVAL:
            close(STATE["istart"])
            new_interval(STATE["istart"] + INTERVAL, False)
    STATE["t"] = now


@pyscript_compile
def snapshot(finished=False):
    a = STATE["acc"]
    d = {p: round(a[p], 1) for p in PARTS}
    d["interval_start"] = iso(STATE["istart"])
    d["covered_s"] = round(STATE["covered"])
    # partial = started after the interval began (restart) or, for a finished interval, time not covered (a source unavailable)
    d["partial"] = STATE["partial"] or (finished and STATE["covered"] < INTERVAL - 30)
    return d


@pyscript_compile
def close(istart):
    entry = snapshot(finished=True)
    st = hass.states.get("sensor.grid_interval_last_net_wh")
    if st is not None and st.attributes.get("interval_start") == entry["interval_start"]:
        try:
            entry["shelly_grid_net"] = float(st.state)
        except (TypeError, ValueError):
            pass
    hist = [h for h in STATE["history"] if h["interval_start"] != entry["interval_start"]] + [entry]
    STATE["history"] = hist[-8:]
    attrs = dict(entry, unit_of_measurement="Wh", device_class="energy",
                 friendly_name="Energy balance (last finished quarter-hour)", history=STATE["history"])
    hass.states.async_set("sensor.energy_balance_last_interval", entry["solar_surplus"], attrs)


@pyscript_compile
def publish(now):
    d = snapshot()
    r = rates(STATE["values"])
    d["interval_end"] = iso(STATE["istart"] + INTERVAL)
    d["now_w"] = None if r is None else {p: round(r[p]) for p in PARTS}
    attrs = dict(d, unit_of_measurement="Wh", device_class="energy", friendly_name="Energy balance (current quarter-hour)")
    hass.states.async_set("sensor.energy_balance_interval", d["solar_surplus"], attrs)


@pyscript_compile
def step(now, refresh_all=False):
    advance(now)
    for k, e in SOURCES.items():
        if refresh_all or STATE["values"].get(k) is None:
            STATE["values"][k] = read(e)
    publish(now)


# %% Triggers
@state_trigger("sensor.grid_shelly_energy_meter_power", "sensor.inverters_active_power", "sensor.inverters_input_power",
               "sensor.batteries_charge_discharge_power")
def energy_balance_change(var_name=None, value=None):
    try:
        now = time.time()
        advance(now)
        key = [k for k, e in SOURCES.items() if e == var_name][0]
        try:
            STATE["values"][key] = float(value)
        except (TypeError, ValueError):
            STATE["values"][key] = None
    except Exception as e:
        LOGGER.error(f"Energy balance update failed: {type(e).__name__} {e}")


@time_trigger("startup", "period(now, 15s)")
@task_unique("energy_balance_tick", kill_me=True)
def energy_balance_tick():
    try:
        step(time.time(), refresh_all=STATE["t"] is None)
    except Exception as e:
        LOGGER.error(f"Energy balance tick failed: {type(e).__name__} {e}")
