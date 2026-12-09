"""Clear-sky PV model of the plant .

Meinel DNI + 12 % diffuse on a tilted plane, K W per W/m2 of plane-of-array irradiance, capped at the inverters' DC input.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime


@dataclass(frozen=True)
class Site:
    lat: float
    lon: float
    tilt: float  # degrees from horizontal
    azimuth: float  # degrees from south, positive towards west (0 = south)
    k: float  # W of DC power per W/m2 of plane-of-array irradiance (array size x efficiency)
    cap_w: float  # DC limit of the inverters


def sun(epoch: float, site: Site) -> tuple[float, float, float, float]:
    """Return (cos zenith, zenith, hour angle, declination) at a UTC epoch."""
    d = datetime.fromtimestamp(epoch, tz=UTC)
    n = d.timetuple().tm_yday
    minute = d.hour * 60 + d.minute + d.second / 60
    g = 2 * math.pi / 365 * (n - 1 + (minute / 60 - 12) / 24)
    eot = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g) - 0.014615 * math.cos(2 * g)
                    - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    tst = minute + eot + 4 * site.lon
    ha = math.radians(tst / 4 - 180)
    lat = math.radians(site.lat)
    cosz = math.sin(lat) * math.sin(decl) + math.cos(lat) * math.cos(decl) * math.cos(ha)
    return cosz, math.acos(max(-1.0, min(1.0, cosz))), ha, decl


def clearsky_w(epoch: float, site: Site) -> float:
    """Clear-sky DC power of the plant at a UTC epoch."""
    cosz, z, ha, decl = sun(epoch, site)
    if cosz <= 0.05:
        return 0.0
    am = 1 / cosz
    dni = 1353 * 0.7 ** (am ** 0.678)
    dhi = 0.12 * dni
    ghi = dni * cosz + dhi
    lat = math.radians(site.lat)
    s_az = math.atan2(math.sin(ha), math.cos(ha) * math.sin(lat) - math.tan(decl) * math.cos(lat))
    b = math.radians(site.tilt)
    a = math.radians(site.azimuth)
    cos_aoi = cosz * math.cos(b) + math.sin(z) * math.sin(b) * math.cos(s_az - a)
    poa = dni * max(cos_aoi, 0.0) + dhi * (1 + math.cos(b)) / 2 + ghi * 0.2 * (1 - math.cos(b)) / 2
    return min(site.k * poa, site.cap_w)


def expected_wh(t0: float, t1: float, clearness: float, site: Site) -> float:
    """Energy in Wh over [t0, t1) from clearness x clear-sky power (one-minute midpoint steps)."""
    total = 0.0
    t = t0
    while t < t1:
        step = min(60.0, t1 - t)
        total += min(max(clearness * clearsky_w(t + step / 2, site), 0.0), site.cap_w) * step / 3600
        t += step
    return total


def solar_hours(day_start_epoch: float, site: Site, tz, share: float = 0.4) -> list[int]:
    """Local hours 0-23 of the day (starting at the epoch) in which the clear-sky energy is at least `share` of the best
    hour's, best first: where a solar-only load lands."""
    from datetime import datetime  # noqa: PLC0415

    t0 = datetime.fromtimestamp(day_start_epoch, tz=tz).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    e = [expected_wh(t0 + h * 3600, t0 + (h + 1) * 3600, 1.0, site) for h in range(24)]
    best = max(e) if e else 0.0
    if best <= 0:
        return []
    return sorted((h for h in range(24) if e[h] >= share * best), key=lambda h: -e[h])
