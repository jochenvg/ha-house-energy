"""House energy control logic, free of Home Assistant.

Pure functions and small state classes, first extracted from the pyscript controllers in ``ha/pyscript``. Every value the
pyscript code reads from a Home Assistant state is an explicit argument here; the integration around this package does the
reading and publishing. Nothing in this package may import ``homeassistant``.
"""

INTERVAL = 900  # seconds; the UPAC netting period and the allocator's decision interval
SOURCES = {
    "Solar only": ["pv"],
    "Solar + battery": ["pv", "battery"],
    "Solar + battery + grid": ["pv", "battery", "grid"],
}
