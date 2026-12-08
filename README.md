# ha-house-energy

Energy allocation and load control for the Portugal house Home Assistant: an allocator that grants energy per
quarter-hour by price and priority, and the controllers that ask it for energy:

- **Climate (comfort):** the room ACs, with an occupancy policy, solar banking and an overnight cooling model.
- **Pool:** the circulation pump and the heat pump, with their interlock.
- **Solar:** overnight battery grid-charge sizing.

## Layout

| Path | What it is |
|---|---|
| `ha/pyscript/` | The pyscript apps and modules **as deployed today** (the running system). |
| `ha/packages/` | The Home Assistant packages they depend on: settings helpers, load state, device scripts with the pool interlock, overload protection, prices, occupancy. |
| `src/house_energy/` | The control logic as a plain Python library with no Home Assistant imports. Each value pyscript reads from a state is an explicit argument. |
| `tests/` | Unit tests for the library. They pin the decisions agreed so far (hysteresis, merit order, must-run, interlock, charge sizing). |

## Status

**Step 1 (this commit):** version control, plus the logic extracted and tested.

- The deployed system still runs the pyscript code in `ha/`, which was deployed by hand.
- The library is a faithful copy of that logic and is **not yet used** by it. Until the custom component replaces
  pyscript, a change to a controller has to be made in both places.

### Next steps

1. **One custom component, `house_energy`.**
   - The allocator, energy balance and supply stack form its core; each controller (Climate, Pool, Solar) is a
     config sub-entry.
   - It provides real entities (sensors, switches, numbers, selects) with unique ids and a device per controller.
   - Settings move into options flows.
   - Requests and grants are passed in-process instead of through `sensor.load_state_*` attributes.
2. **Migrate one controller at a time, in shadow mode.**
   - The component publishes its decisions next to the pyscript ones without acting; the two are compared for a day,
     then swapped.
   - Order: allocator and energy balance, Solar, Pool, Climate.
3. **The YAML device scripts stay for now** (`load_start_climate`, `pool_*_start/stop` with the interlock), so that
   manual use stays safe whoever calls them.

## Not in this repository

- **`pyscript/config.yaml`**: it holds credentials.
- **The owner's other pyscript apps** (blinds, lights, UPS, Shelly ingest into the database, `emdata`): not part of
  energy control.

## Development

```sh
python -m venv .venv && .venv/bin/pip install -e '.[test]'
.venv/bin/pytest
.venv/bin/ruff check .
```
