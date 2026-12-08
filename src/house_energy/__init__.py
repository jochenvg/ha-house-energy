"""House energy control logic, free of Home Assistant.

Pure functions extracted from the pyscript controllers in ``ha/pyscript`` (the code that runs today). Every value the
pyscript code reads from a Home Assistant state is an explicit argument here, so the logic can be unit tested and later
reused unchanged by a custom component.
"""

INTERVAL = 900  # seconds; the UPAC netting period and the allocator's decision interval
SOURCES = {
    "Solar only": ["pv"],
    "Solar + battery": ["pv", "battery"],
    "Solar + battery + grid": ["pv", "battery", "grid"],
}
