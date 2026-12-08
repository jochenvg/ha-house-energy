# ha-house-energy

Energy allocation and load control for the Portugal house Home Assistant: an allocator that grants energy per
quarter-hour by price and priority, and the controllers that ask it for energy:

- **Climate (comfort):** the room ACs, with an occupancy policy, solar banking and an overnight cooling model.
- **Pool:** the circulation pump and the heat pump, with their interlock.
- **Solar:** overnight battery grid-charge sizing.

## Layout

| Path | What it is |
|---|---|
| `custom_components/house_energy/` | The Home Assistant integration `house_energy` (being built; see Status). |
| `custom_components/house_energy/logic/` | All control logic as plain Python with no Home Assistant imports. Each value is passed in as an argument. The integration and the tests both use this one copy. |
| `ha/pyscript/` | The pyscript apps and modules **as deployed today** (the running system). |
| `ha/packages/` | The Home Assistant packages they depend on: settings helpers, load state, device scripts with the pool interlock, overload protection, prices, occupancy. |
| `tests/logic/` | Unit tests for the logic. They pin the decisions agreed so far (hysteresis, merit order, must-run, interlock, charge sizing). |
| `tests/component/` | The integration running in a test Home Assistant. |

## Status

| Part | Running in HA | Integration |
|---|---|---|
| Energy balance, supply stack, allocator | pyscript | **shadow**: decides next to pyscript and compares, never acts |
| Solar controller | pyscript | not yet (library only) |
| Pool controller | pyscript | not yet (library only) |
| Climate controller | pyscript | not yet (library only) |

### Shadow mode (version 0.1)

The integration reads the same inputs as the pyscript allocator and decides the same way. It publishes its decisions
under its own sensors and **writes nothing**: no `load_state_set` events and no service calls. A test checks this.

| Sensor | State | Attributes |
|---|---|---|
| `sensor.house_energy_balance_interval` | Solar surplus Wh so far in the current quarter-hour | All parts of the balance, `now_w` |
| `sensor.house_energy_balance_last_interval` | Solar surplus Wh of the last finished quarter-hour | All parts of the balance, `history` |
| `sensor.house_energy_supply_stack` | Price of the first available Wh next quarter-hour | `tranches` |
| `sensor.house_energy_allocator` | Number of granted loads | `grants`, `marginal_price`, `would_stop` |
| `sensor.house_energy_shadow_agreement` | `agree` / `differ` / `waiting` against `sensor.energy_allocator` | Per-load differences; intervals compared and agreeing (last 24 h); balance difference against `sensor.energy_balance_last_interval` |

Two inputs still come from pyscript: the PV forecast for the next quarter-hour (`sensor.pv_expected_next_interval_wh`)
and the load state sensors.

After a restart, the integration's energy balance starts with a partial quarter-hour, and so does pyscript's. A
difference in the first interval after a restart is expected.

### Next steps

1. **Run in shadow for about a day.** When `intervals_agreeing` equals `intervals_compared` (apart from restarts), the
   integration takes over: it writes the grants and the pyscript allocator, balance and supply stack are switched off.
2. **The controllers follow one at a time, each in shadow first:** Solar, then Pool, then Climate.
   - Each becomes a config sub-entry with real entities (switches, numbers, selects) and an options flow.
   - Requests and grants are then passed in-process instead of through `sensor.load_state_*` attributes.
3. **The YAML device scripts stay for now** (`load_start_climate`, `pool_*_start/stop` with the interlock), so that
   manual use stays safe whoever calls them.

## Not in this repository

- **`pyscript/config.yaml`**: it holds credentials.
- **The owner's other pyscript apps** (blinds, lights, UPS, Shelly ingest into the database, `emdata`): not part of
  energy control.

## Development

Python 3.14, as in the deployed Home Assistant. The test harness `pytest-homeassistant-custom-component` pins a
Home Assistant release that can lag the deployed one by a release or two.

```sh
python3.14 -m venv .venv && .venv/bin/pip install -r requirements_test.txt
.venv/bin/pytest
.venv/bin/ruff check .
```
