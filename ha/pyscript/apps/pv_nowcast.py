# %% PV nowcast for the next 15-minute interval (PLAN.md, "Energy budget").
#
# Persistence of the current CLEARNESS, not of the raw power: clearness = measured PV power (5-minute window of the DC input of both
# inverters) / modelled clear-sky plant power over the same samples. The expected energy of an interval is the integral of clearness x clear-sky power over
# that interval, so the morning ramp and the evening fall are anticipated from the sun's path; clouds are assumed to stay as they are.
# Backtest on five clear days: mean error 234 W vs 316 W for plain persistence (bias +-260 W -> -72/+43 W).
#
# Clear-sky model: Meinel direct normal irradiance + 12 % diffuse, isotropic transposition on a plane (tilt 22, azimuth south), scaled
# by K W per W/m2 (fitted to the plant's own output on clear days; see PLAN.md). Capped at the combined inverter rating.
#
# Published (not persisted, rebuilt within minutes after a reload):
#   sensor.pv_power_smoothed_w                     5-minute mean of sensor.inverters_input_power
#   sensor.pv_clearsky_w                           modelled clear-sky plant power now
#   sensor.pv_clearness                            smoothed / clear-sky while the sun is high enough, last valid value kept up to 3 h
#   sensor.pv_expected_current_interval_remaining_wh   expected energy from now to the end of the current quarter-hour
#   sensor.pv_expected_next_interval_wh            expected energy of the next quarter-hour
# Clearness is 0 until the first valid value of the day (conservative: nothing is promised before the output is seen).

# %% Imports
import math
import time
from datetime import datetime, timezone

from logger import getLogger

# %% Constants
LOGGER = getLogger(pyscript.get_global_ctx())
PV_ENTITY = "sensor.inverters_input_power"
LAT, LON = 37.1278, -8.5211
TILT, AZIMUTH, K = 22.0, 0.0, 6.14  # panel tilt, azimuth from south (+ west), plant W per W/m2 of plane irradiance
CAP_W = 9000.0
SMOOTH_S = 300
VALID_CLEARSKY_W = 800.0  # clearness is only measured when the model says the sun is high enough
CLEARNESS_MAX = 1.3
CLEARNESS_KEEP_S = 3 * 3600
INTERVAL = 900
STATE = {"samples": [], "clearness": None, "clearness_at": None}


# %% Model
@pyscript_compile
def sun(epoch):
    """Return (cos zenith, zenith, hour angle, declination) for lat/lon at a UTC epoch."""
    d = datetime.fromtimestamp(epoch, tz=timezone.utc)
    n = d.timetuple().tm_yday
    minute = d.hour * 60 + d.minute + d.second / 60
    g = 2 * math.pi / 365 * (n - 1 + (minute / 60 - 12) / 24)
    eot = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g) - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    tst = minute + eot + 4 * LON
    ha = math.radians(tst / 4 - 180)
    lat = math.radians(LAT)
    cosz = math.sin(lat) * math.sin(decl) + math.cos(lat) * math.cos(decl) * math.cos(ha)
    return cosz, math.acos(max(-1.0, min(1.0, cosz))), ha, decl


@pyscript_compile
def clearsky_w(epoch):
    cosz, z, ha, decl = sun(epoch)
    if cosz <= 0.05:
        return 0.0
    am = 1 / cosz
    dni = 1353 * 0.7 ** (am ** 0.678)
    dhi = 0.12 * dni
    ghi = dni * cosz + dhi
    lat = math.radians(LAT)
    s_az = math.atan2(math.sin(ha), math.cos(ha) * math.sin(lat) - math.tan(decl) * math.cos(lat))
    b = math.radians(TILT)
    a = math.radians(AZIMUTH)
    cos_aoi = cosz * math.cos(b) + math.sin(z) * math.sin(b) * math.cos(s_az - a)
    poa = dni * max(cos_aoi, 0.0) + dhi * (1 + math.cos(b)) / 2 + ghi * 0.2 * (1 - math.cos(b)) / 2
    return min(K * poa, CAP_W)


@pyscript_compile
def expected_wh(t0, t1, clearness):
    """Energy in Wh over [t0, t1) from clearness x clear-sky power (one-minute midpoint steps)."""
    total = 0.0
    t = t0
    while t < t1:
        step = min(60.0, t1 - t)
        total += min(max(clearness * clearsky_w(t + step / 2), 0.0), CAP_W) * step / 3600
        t += step
    return total


# %% Update
@pyscript_compile
def read_pv():
    st = hass.states.get(PV_ENTITY)
    if st is None:
        return None
    try:
        return float(st.state)
    except (TypeError, ValueError):
        return None


@pyscript_compile
def put(entity, value, unit, name, attrs=None):
    a = {"friendly_name": name}
    if unit:
        a["unit_of_measurement"] = unit
    if attrs:
        a.update(attrs)
    hass.states.async_set(entity, "unavailable" if value is None else value, a)


@pyscript_compile
def update(now=None, power=None):
    t = time.time() if now is None else now
    p = read_pv() if power is None else power
    cs = clearsky_w(t)
    s = STATE["samples"]
    if p is not None:
        s.append((t, p, cs))
    STATE["samples"] = s = [x for x in s if x[0] >= t - SMOOTH_S]
    smoothed = sum(x[1] for x in s) / len(s) if s else None
    # clearness = measured / clear-sky over the SAME samples, so a ramp does not bias it (a plain mean of power lags the sun)
    sum_cs = sum(x[2] for x in s)
    if s and sum_cs / len(s) >= VALID_CLEARSKY_W:
        STATE["clearness"] = min(sum(x[1] for x in s) / sum_cs, CLEARNESS_MAX)
        STATE["clearness_at"] = t
    if STATE["clearness_at"] is not None and t - STATE["clearness_at"] > CLEARNESS_KEEP_S:
        STATE["clearness"] = None
        STATE["clearness_at"] = None
    clearness = STATE["clearness"] or 0.0
    istart = int(t) // INTERVAL * INTERVAL
    rem = expected_wh(t, istart + INTERVAL, clearness)
    nxt = expected_wh(istart + INTERVAL, istart + 2 * INTERVAL, clearness)
    attrs = {"clearness": round(clearness, 3), "samples": len(s)}
    put("sensor.pv_power_smoothed_w", None if smoothed is None else round(smoothed), "W", "PV power (5 min mean)", {"device_class": "power"})
    put("sensor.pv_clearsky_w", round(cs), "W", "PV clear-sky power (model)", {"device_class": "power"})
    put("sensor.pv_clearness", round(clearness, 3), None, "PV clearness", {
        "valid_now": bool(s and sum_cs / len(s) >= VALID_CLEARSKY_W),
        "last_valid": None if STATE["clearness_at"] is None else datetime.fromtimestamp(STATE["clearness_at"], tz=timezone.utc).isoformat(),
    })
    put("sensor.pv_expected_current_interval_remaining_wh", round(rem, 1), "Wh", "PV expected, rest of this quarter-hour",
        dict(attrs, device_class="energy", until=datetime.fromtimestamp(istart + INTERVAL, tz=timezone.utc).isoformat()))
    put("sensor.pv_expected_next_interval_wh", round(nxt, 1), "Wh", "PV expected, next quarter-hour",
        dict(attrs, device_class="energy", interval_start=datetime.fromtimestamp(istart + INTERVAL, tz=timezone.utc).isoformat()))


# %% Triggers
@time_trigger("startup", "period(now, 15s)")
@task_unique("pv_nowcast", kill_me=True)
def pv_nowcast_tick():
    try:
        update()
    except Exception as e:
        LOGGER.error(f"PV nowcast failed: {type(e).__name__} {e}")
