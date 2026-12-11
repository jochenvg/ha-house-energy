# ha-house-energy

A Home Assistant integration that manages the energy of a house with **solar, a battery and controllable loads**: it
decides, every quarter-hour, which loads may run on which energy (solar, battery, grid) at which price, and starts and
stops them safely. It can also protect the grid connection from overload.

It is generic: everything about an installation (which entity is the grid power, the battery state of charge, the loads and
how they depend on each other, contracted power, PV array, tariffs) comes from the config entry. Nothing is hard-coded. See
[docs/DESIGN.md](docs/DESIGN.md).

## What it does

| Part | Function |
|---|---|
| Energy balance, supply stack, PV nowcast | integrates grid / inverter / PV / battery power per quarter-hour; prices the energy that is available for new loads (PV surplus, battery, grid headroom) |
| Allocator | grants requests by priority against the stack, within each request's price ceiling and allowed sources |
| Comfort | keeps rooms (climate entities) between a heat and a cool target; occupied / vacant policies, solar banking, a learned room cooling model |
| Scheduled loads | *timed* loads (a pump: minimum run time per day) and *thermal* loads (a heat pump: heat to a target), interlocked through `requires` |
| Battery planner | sizes the overnight grid charge for the coming day from the forecast and the load profile; sets the battery's cutoff and charge power |
| Device executor | the one safe start / stop sequence for every device: gate, interlocks, power budget, mains on demand, presets, verified commands, followers, dependents first on stop, mains policy |
| Overload protection | sheds loads in a configured order when the grid current is too high; emergency stop; restores what it cut |
| Prices, battery cost model, occupancy | grid price from a tariff schedule; cost of the energy stored in the battery; presence from labelled entities |
| Meter ingest (optional) | Shelly Pro 3EM EMData over WebSocket, quarter-hour net energy, optional database logging |

## Install

**HACS / Marketplace:** add `jochenvg/ha-house-energy` as a custom repository (category *Integration*), download it,
restart Home Assistant, then *Settings → Devices & services → Add integration → House energy*.

**Manually:** copy `custom_components/house_energy` into the Home Assistant configuration and restart.

Home Assistant 2026.10 or newer.

## Configure

1. **Configure** (the integration's gear): choose the **entities** for the roles you have (grid, solar, battery, tariff,
   house) and set the **parameters** (contracted power, PV array, battery fallbacks, overload limits, delays, ...). Roles you
   do not have stay empty and switch the matching feature off.
2. **Add device** (sub-entries): every load, follower and mains switch the integration may switch, with its wiring: entity,
   power sensor, requirements, presets, shed step.
3. Use the **settings** entities (targets, price ceilings, energy sources, on/off) for day-to-day tuning.
4. Switch overload protection on only after checking the limits (`overload_enabled` parameter).

The whole configuration can be exported and imported as JSON (`house_energy.export_config`, `house_energy.import_config`);
[examples/example-house.json](examples/example-house.json) is one installation as data (a house with an inverter and
battery, air conditioners behind shared and separate meters, and a pool pump with a heat pump).

The master **Command devices** setting turns the integration into a dry run: everything is decided and shown, nothing is
commanded (overload protection excepted: it is safety).

## Services

`start_load`, `stop_load` (through the safety gate, for your own automations), `clear_bar`, `house_seed`, `export_config`,
`import_config`, `backfill_billing`, `backfill_production`.

## Energy dashboard: what you are billed

Portugal settles on the net energy of each 15-minute interval. The two sensors **Grid import, billed (15-min net)** and
**Grid export, credited (15-min net)** add that up (kWh): use them as the grid consumption and the return to grid in the
Energy dashboard. With the Shelly meter ingest and database logging, `house_energy.backfill_billing` fills their history from
the stored minute records (run it with `dry_run: true` first and compare the totals with a bill). With the
**Grid import cost** and **Grid export compensation** sensors the dashboard shows what each quarter-hour cost or paid
(use them as the grid source's cost and compensation); `backfill_billing` can price the history too when given the
`offpeak_hours` of your tariff (a weekly schedule, as a schedule helper stores it). If you keep the utility's own
quarter-hourly readings in the database (a table with the end of each interval and the net kW), `reference: true` makes the
backfill bill on those where they exist and use the meter for the rest.

**PV production (DC, before the battery)** is the solar source to use in the Energy dashboard on a system with a battery
(the inverters' AC output also carries the battery's discharge). `house_energy.backfill_production` rebuilds its history from
the statistics of the `pv_power` role.

## Develop

```
python3 -m venv .venv314 && .venv314/bin/pip install -r requirements_test.txt
.venv314/bin/pytest -q -p no:cacheprovider      # 150+ tests: pure logic and the integration
ruff check .
python3 tools/gen_translations.py              # strings.json / translations from the role and parameter tables
```

| Path | What it is |
|---|---|
| `custom_components/house_energy/logic/` | the pure logic (no Home Assistant): balance, stack, allocation, comfort, schedule, solar, overload, ... |
| `custom_components/house_energy/*.py` | the integration: engine, executor, controllers, overload, house, load and settings stores, entities, config flow |
| `docs/DESIGN.md` | the architecture and the requirements it answers |
| `docs/MIGRATION.md` | moving a 0.6.x installation to 1.0 |
| `examples/` | installations as configuration data |
| `tests/` | `logic/` (pure) and `component/` (against the Home Assistant test harness) |

## License

MIT, see [LICENSE](LICENSE).
