from datetime import datetime
from zoneinfo import ZoneInfo

LISBON = ZoneInfo("Europe/Lisbon")


def local(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=LISBON)
