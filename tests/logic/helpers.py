from datetime import datetime
from zoneinfo import ZoneInfo

LISBON = ZoneInfo("Europe/Lisbon")


def local(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=LISBON)


def site():
    from logic.pvmodel import Site

    return Site(lat=37.1278, lon=-8.5211, tilt=22.0, azimuth=0.0, k=6.14, cap_w=9000.0)
