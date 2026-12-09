"""House energy control logic, free of Home Assistant.

Pure functions and small state classes. Every value read from a Home Assistant state is an explicit argument here, every
constant is a parameter; the integration around this package does the reading and publishing. Nothing in this
package may import ``homeassistant``.
"""

INTERVAL = 900  # seconds; the UPAC netting period and the allocator's decision interval
SOURCES = {
    "Solar only": ["pv"],
    "Solar + battery": ["pv", "battery"],
    "Solar + battery + grid": ["pv", "battery", "grid"],
}
