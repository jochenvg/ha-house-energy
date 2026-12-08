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
| Grid meter EMData (Shelly Pro 3EM): quarter-hour net per channel, database logging, gap fill | integration (from 0.2) | **live**: replaces pyscript `shelly_ingest` |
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

### Allocator fixes in 0.2 (also made in the pyscript allocator, so the shadow comparison stays like for like)

- A change of a request's sources or ceiling triggers a new decision (before: only `want` and the controller did).
- A shared power meter (bedroom 1 + 2 + lounge ACs) is tracked per set of members that are on. Before, when members
  stopped, a remaining member was given the whole group's mean of the last interval (found in the load test of
  2026-12-08: bedroom 2 was counted at 933 Wh instead of about 350 Wh and denied).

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
