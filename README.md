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
| `ha/packages/` | Empty since 0.6.1: every package (settings helpers, load state, device scripts, overload protection, prices, occupancy) moved into the integration. The history keeps the YAML. |
| `tests/logic/` | Unit tests for the logic. They pin the decisions agreed so far (hysteresis, merit order, must-run, interlock, charge sizing). |
| `tests/component/` | The integration running in a test Home Assistant. |

## Status

| Part | Running in HA | Integration |
|---|---|---|
| Energy balance, supply stack, allocator | pyscript | **shadow**: decides next to pyscript and compares, never acts |
| Grid meter EMData (Shelly Pro 3EM): quarter-hour net per channel, database logging, gap fill | integration (from 0.2) | **live**: replaces pyscript `shelly_ingest` |
| Solar controller | pyscript | **shadow** (from 0.3) |
| Pool controller | pyscript | **shadow** (from 0.3) |
| Climate (comfort) controller | pyscript | **shadow** (from 0.3) |
| PV nowcast | pyscript | **shadow** (from 0.3) |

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

### Grid meter EMData (version 0.2)

The integration owns the WebSocket connection to the Shelly Pro 3EM (one connection; HA's Shelly integration keeps its own,
so the meter has two). It replaces the pyscript app `shelly_ingest` and its module `emdata`, which must be **off** first
(commented out under `apps:` in `pyscript/config.yaml`, then a restart: a pyscript reload does not stop its tasks).

Set up under **Settings → Devices & services → House energy → Configure**: connect to the meter, its address and device id,
database logging and the database connection string. The connection string is a password field: it is stored in the config
entry, never shown back, and an empty answer keeps the stored one.

- **Live minute records** feed the quarter-hour accounting and, with logging on, the TimescaleDB tables `recorder_em1data`.
- **Replay:** the last two quarter-hours are read back from the meter at each connection and when minutes are missing, so
  the quarter-hour figures are exact after a restart.
- **Gap fill** (logging on): every hour, minutes missing in the database (90 days back) are fetched from the meter, oldest
  first, one request at a time; minutes the meter does not have are marked in `shelly_missing`.

| Sensor | State | Attributes |
|---|---|---|
| `sensor.{grid,ac,inverters}_interval_net_wh` | Net Wh so far this quarter-hour (+ import, − export); minutes not yet reported are bridged with the live power | exact/bridged Wh, import/export, minutes received/missing, stale |
| `sensor.{grid,ac,inverters}_interval_last_net_wh` | Net Wh of the last finished quarter-hour | import/export Wh, minutes, complete, history |
| `sensor.house_energy_meter_connection` | connected / disconnected | records, rows stored/dropped, gap fill progress |

The entity ids and attributes are those of the pyscript version, so the battery cost automation and the energy balance
read them unchanged.

### Controllers in shadow (version 0.3)

Comfort, pool, solar and the PV nowcast run in the integration next to their pyscript versions, from the same states and
the same logic (`logic/`). They **write nothing**; the only service call is `weather.get_forecasts` (a read, for the cooling
model). When a pyscript controller publishes its sensor, the integration decides at that moment and compares; a difference
that lasts is one episode (field, both values, from/to). Without a fresh pyscript sensor a controller runs on its own timer
(comfort and pool 30 s, solar 15 min, nowcast 15 s), so the sensors keep working once pyscript is off.

| Sensor | State | Compared with pyscript |
|---|---|---|
| `sensor.house_energy_comfort_controller` | Rooms wanting heat/cool | per room: want, mode, setpoint, action; announced kWh |
| `sensor.house_energy_pool_controller` | off / circulating / heating | pump and heat requests, actions, must-run, run hours, announced kWh |
| `sensor.house_energy_solar_controller` | Planned grid-charge cutoff % | target SOC, charge power, baseline and announced kWh; the 23:50 forecast correction |
| `sensor.house_energy_pv_nowcast` | Expected PV Wh next quarter-hour | expected Wh (5 % / 10 Wh), clearness (0.03) |

Each has `shadow_status`, `shadow_checks`, `shadow_agreeing` (recorded) and `shadow` (differences and recent episodes);
`sensor.house_energy_shadow_agreement` lists all of them under `controllers`. The recorder (hourly statistics, the pool
pump's history) is read as pyscript reads it. The allocator and the supply stack still use pyscript's PV nowcast and the
pyscript controllers' requests until the switch-over.

### Allocator fixes in 0.2 (also made in the pyscript allocator, so the shadow comparison stays like for like)

- A change of a request's sources or ceiling triggers a new decision (before: only `want` and the controller did).
- A shared power meter (bedroom 1 + 2 + lounge ACs) is tracked per set of members that are on. Before, when members
  stopped, a remaining member was given the whole group's mean of the last interval (found in the load test of
  2026-12-08: bedroom 2 was counted at 933 Wh instead of about 350 Wh and denied).

### No YAML left (version 0.6.1)

Options under **Configure → House**:

| Option | On |
|---|---|
| `own_prices` | `sensor.energy_price_grid_now`, `_grid_next_interval`, `_battery_delivered` and the battery cost model `sensor.battery_stored_energy_cost` (updated at each finished quarter-hour) |
| `own_occupancy` | `binary_sensor.house_occupancy`: on while *House occupied (manual)* is on or an entity labelled `occupancy_source` changed in the last 24 h |
| `overload` | `off` (YAML) / `shadow` (compares with the YAML, acts on nothing) / `live`: levels 1 and 2, blind, bar lifting, the grid-charge and Bedroom 4 mains owners; `sensor.overload_*`, `binary_sensor.overload_*`, status in `sensor.house_energy_overload` |

The taken-over entities keep their entity ids; each is created only once its old template entry is removed from the
entity registry. The YAML scripts became services: `house_energy.load_state_set`, `load_start`, `load_start_climate`,
`load_stop_climate`, `pool_pump_start/stop`, `pool_heat_start/stop`. `house_energy.house_seed` sets the battery cost model
and the last activity (the YAML template sensors were not restore entities, so a takeover has to be seeded).

### Next steps

1. **Run in shadow for about a day.** When `intervals_agreeing` equals `intervals_compared` (apart from restarts), the
   integration takes over: it writes the grants and the pyscript allocator, balance and supply stack are switched off.
2. **The controllers run in shadow (0.3) for a day**, then go live with the owner's approval (all at once or one by one).
   - Later each can become a config sub-entry with real entities (switches, numbers, selects) and an options flow.
   - Requests and grants are then passed in-process instead of through `sensor.load_state_*` attributes.
3. The YAML device scripts are gone (0.6.1); the same sequences, interlock included, are the services above.

## Not in this repository

- **`pyscript/config.yaml`**: it holds credentials.
- **The owner's other pyscript apps** (blinds, lights, UPS, `timescaledb`): not part of energy control.
- **The retired `shelly_ingest` app and `emdata` module** stay on the HA host (off) until the integration has run for a
  while; their logic is in `custom_components/house_energy/{emdata,db}.py` and `logic/emdata.py`.

## Development

Python 3.14, as in the deployed Home Assistant. The test harness `pytest-homeassistant-custom-component` pins a
Home Assistant release that can lag the deployed one by a release or two.

```sh
python3.14 -m venv .venv && .venv/bin/pip install -r requirements_test.txt
.venv/bin/pytest
.venv/bin/ruff check .
```
