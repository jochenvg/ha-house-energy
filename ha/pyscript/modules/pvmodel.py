# %% Clear-sky PV model of the plant (shared copy of the model in apps/pv_nowcast.py; PLAN.md "PV orientation ESTIMATE").
# Meinel DNI + 12 % diffuse on a 22 deg south plane, K = 6.14 W per W/m2, capped at 9 kW (DC input of both inverters).

# %% Imports
import math
from datetime import datetime, timezone

# %% Constants
LAT, LON = 37.1278, -8.5211
TILT, AZIMUTH, K = 22.0, 0.0, 6.14
CAP_W = 9000.0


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
