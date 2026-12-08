from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

LISBON = ZoneInfo("Europe/Lisbon")


@pytest.fixture
def tz():
    return LISBON


def local(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=LISBON)
