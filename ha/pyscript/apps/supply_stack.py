# %% Supply stack for the NEXT quarter-hour (PLAN.md, "pricing = marginal price from a merit-order stack").
#
# Observation only: publishes what energy is expected to be available for NEW grants in the next interval, per source and
# price, cheapest first. It commands nothing; the allocator stacks grants on the same computation (module energystack).
#
# Next interval, from existing sensors:
#   PV (AC)       = sensor.pv_expected_next_interval_wh (DC) x INVERTER_EFF
#   consumption   = persistence of the house consumption (energy balance): the higher of the last finished interval and the
#                   current interval so far (once 5 minutes are covered); already includes running managed loads at their
#                   measured draw
#   surplus       = max(PV - consumption, 0)   -> tranche "pv" at the surplus price (exported or stored otherwise)
#   deficit       = max(consumption - PV, 0)   -> covered by the battery first when the TOU period lets it discharge, then grid
#   battery       = only in a TOU discharge period ('-'), room = min(max discharge power x 15 min - its share of the deficit,
#                   energy above (end-of-discharge SOC + 5 %) x eta - its share of the deficit), at the delivered battery price
#   grid          = room under the level-1 threshold: threshold A x voltage x PF_ASSUMED x 15 min - the grid share of the
#                   deficit, at the grid price of the next interval
# Tranches are sorted by price (the battery can cost more than vazio grid).
#   sensor.supply_stack_next_interval   state = marginal price (EUR/kWh) of the first available Wh; attributes: tranches
#                                       (source, wh, price, cumulative_wh), inputs

# %% Imports
from energystack import build

from logger import getLogger

# %% Constants
LOGGER = getLogger(pyscript.get_global_ctx())


# %% Publication
@pyscript_compile
def publish(now=None):
    price, info = build(now)
    a = dict(info, unit_of_measurement="EUR/kWh", friendly_name="Supply stack, next quarter-hour (marginal price of the first Wh)")
    hass.states.async_set("sensor.supply_stack_next_interval", "unavailable" if price is None else price, a)


# %% Trigger
@time_trigger("startup", "period(now, 15s)")
@task_unique("supply_stack_tick", kill_me=True)
def supply_stack_tick():
    try:
        publish()
    except Exception as e:
        LOGGER.error(f"Supply stack failed: {type(e).__name__} {e}")
