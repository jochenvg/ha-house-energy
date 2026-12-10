# House energy: design (v1.0, generic rewrite)

This document is the architecture of the `house_energy` integration after the generic rewrite. It replaces the
migration-era design (shadow mode next to pyscript, mirrored YAML records, helper ids) described in the 0.x README and the
the author's planning notes. The rewrite starts from the tested pure logic of 0.6.1 and re-shapes everything around it.

## 1. Requirements

1. **Installable by anyone.** The integration must work in a house that is not the author's.
2. **No entity ids or device names in the code.** Every entity the integration reads or commands comes from a config
   entry: the site's *roles* (options) or a *device* (config sub-entry).
3. **No external scripts or helpers.** Everything the old YAML packages did (start/stop sequences, interlocks, owners,
   settings, prices, occupancy, overload protection) is provided by the integration.
4. **No house-specific constants in the code.** Every number that describes a house, an installation or a tariff is a
   *parameter* (options flow) or a *setting* (an entity: number / switch / select). Defaults are neutral and safe.
5. Overload protection is safety-critical: it keeps the behaviour of the signed-off 0.6.1 version.

What stays in the code are algorithms and physics (a clear-sky model, a dispatch rule, a verified command sequence), not
facts about a house.

## 2. Concepts

| Concept | Where it lives | What it is |
|---|---|---|
| **Role** | entry options `roles` | "which entity is my grid power / battery SOC / tariff schedule". One entity id per role. Optional roles switch features off when absent. |
| **Parameter** | entry options `params` | an installation fact or a tuning constant (contracted power, PV tilt, delays). Edited in the options flow; a change reloads the entry. |
| **Device** | config sub-entry | something the integration may switch: a load, a follower, or a mains switch, with its wiring (entity, power sensor, requirements). |
| **Setting** | number / switch / select entities | day-to-day choices (targets, price ceilings, sources, on/off). Stored by the integration (`.storage/house_energy.settings`). |
| **Load state** | store + one sensor per device | what is happening to a device: bars, start, stop, request, grant, overload. Typed, written by direct calls. |

There is no entity id anywhere else. A renamed entity is followed automatically (options and devices are rewritten).

### Roles (entity ids come from the user)

| Group | Role | Needed for |
|---|---|---|
| grid | `grid_power` (+import W) | balance, overload (required) |
| | `grid_current`, `grid_voltage`, `grid_power_factor`, `grid_apparent_power` | overload threshold (current required for overload) |
| solar | `inverter_power` (AC W), `pv_power` (DC W) | balance, nowcast (required) |
| | `forecast_today`, `forecast_tomorrow`, `forecast_remaining` (kWh) | battery planner (optional) |
| battery | `battery_power` (+charge W), `battery_soc` | balance, planner (required for the battery features) |
| | `battery_capacity` (Wh), `battery_energy` (Wh), `battery_end_of_discharge`, `battery_max_discharge_power` | optional; the matching parameter is the fallback |
| | `battery_total_charge`, `battery_total_discharge` (kWh) | battery cost model |
| | `battery_tou_periods` | discharge periods (optional; without it the day window parameters are used) |
| | `battery_grid_charge_switch`, `battery_grid_charge_cutoff`, `battery_grid_charge_power`, `battery_forcible_state`, `battery_stop_charge` | grid charging: the planner sets cutoff and power; the switch is the permission overload protection may remove |
| tariff | `offpeak_schedule` | schedule/binary sensor that is on in the off-peak period |
| house | `house_load_power`, `weather`, `outdoor_temperature` | load profiles, room cooling model |

### Parameters (options flow, grouped)

`site` (contracted power, nominal voltage, power factors, inverter efficiency, day boundaries), `battery` (capacity,
end-of-discharge, max discharge fallbacks, reserve margin), `solar` (tilt, azimuth, array factor, DC limit, clear-sky
maximum), `overload` (enable, level 1 cap, level 2 threshold, reserves, delays, bar duration, SOC margins, shed step of
grid charging), `timing` (grace, retry, battery setting interval, hysteresis), `comfort` (default cooling rate, night
window, planning figures), `thermal` (temperature trust/average/keep times), `occupancy` (label, hold time),
`meter` (optional Shelly EMData ingest: host, device id, channels, live power, database logging). The authoritative list is
`const.PARAMS`; the options UI is generated from it.

### Devices (config sub-entries)

Common fields: `name`, `role` (`load` / `follower` / `mains`), `entity`, `requires` (device keys), `ready_after_s`,
`start_timeout_s`, `presets` (entity → value set just before start), `power_w`, `typical_w`, `power_sensor`,
`shared_power_sensor`, `stop_sensor` / `stop_below_w` / `stop_timeout_s`, `shed_step`.

* **load** has a `kind`: `climate` (a room: comfort controller; `temperature_sensors`), `timed` (must run a minimum
  number of hours per day: a pump), `thermal` (heats to a target from a temperature sensor, e.g. a pool heat pump; it
  *requires* a device that has to run first).
* **follower** runs exactly while its leader runs (`follows`).
* **mains** is a supply switch for other devices: `mains_policy` (`with_dependents`, `while_allowed`, `keep_on`) and
  `after_overload` (`leave_off`, `restore`, `restore_and_force_off`).

The implicit load `grid_charge` exists when the `battery_grid_charge_switch` role is set. It is shed by overload
protection but never requested by a controller.

Device keys are slugs of the name, stable, and are what `requires` / `follows` hold. Per-device tunables are settings
(priority, setpoint offset, minimum run time, heat target, ...), not config.

### Settings (entities)

Global: `act`, `comfort_enabled`, `schedule_enabled`, `solar_enabled`, `house_occupied`, the comfort policies (occupied /
vacant: heating, cooling, targets, price ceiling, sources; banking), the battery planner (confidence, forecast correction,
minimum / maximum target, maximum charge power), `comfort_banking_use_battery` (banking may also use the battery above the
banking minimum; the thermal devices have the same switch), the prices (`price_surplus`, `price_offpeak`, `price_peak`) and the battery
round-trip efficiency.

Per device (by kind): every load has a `priority`, a `min_run_min` and a `min_off_min` (both default 15: a load a
controller started is not stopped before it ran that long, and one it stopped is not started again before it was off that
long; safety stops and overload ignore them; 0 switches them off); `climate`: `setpoint_offset`; `timed`: `minimum_run_h`, `extra_on_solar`,
`sources`, `price_ceiling`; `thermal`: `allowed`, `target`, `banking`, `banking_target`, `banking_min_battery_soc`,
`banking_use_battery`, `sources`, `price_ceiling`. Switching a thermal device's `allowed` off stops it (verified) and cuts the mains its policy no
longer wants.

The PV model uses the Home Assistant home location (latitude / longitude) with the tilt, azimuth, array factor and DC limit
parameters; solar-only loads are planned into the hours where the model gives the most energy.

## 3. Architecture

```
            roles + params (options)           devices (sub-entries)           settings (store)
                    \                                  |                            /
                     +---------------- Engine (coordinator, timers) ---------------+
                      |           |            |           |            |           |
                  balance     allocator    controllers   executor     overload    house
                  + stack     (grants)     comfort       (start/      protection  (prices, cost
                  + nowcast                schedule      stop,                     model,
                                           solar         interlocks)               occupancy)
                                                  \         |         /
                                                   load states (typed store) --> sensors
```

* **`logic/`** is pure Python (no Home Assistant): balance, tracker, stack, allocation, comfort, cooling, schedule, solar,
  nowcast, pv model, overload, tou, prices, devices (dependency graph), emdata accounting. Every value is an argument,
  every constant is a parameter. Unit-tested without Home Assistant.
* **`engine.py`** reads states through roles/devices, runs the pure logic on timers and publishes results. It is the only
  place that knows about the state machine for reads.
* **Running state** (engine `is_on`): the device's own entity says so. While that entity is unavailable (a cloud or Wi-Fi
  link lost, not the load), a load with its own `power_sensor` counts as running when it reads above the parameter
  `running_power_w` (set it above the meter's standby power); the day's run time of a timed load is rebuilt the same way
  from the recorder. A shared meter is never used for this, and the overload protection keeps reading the entity states.
* **Start classification** (engine): a load switching on keeps the owner the executor registered within 2 minutes, else is "automation" (the change has an automation context) or "manual"; switching off clears the owner.
* **`loads.py`** holds one typed `LoadState` per device (bars, start, stop, request, grant, overload, owner). Everything
  writes by direct calls (`loads.set_start(...)`), not through events. `sensor.<device>_load_state` shows the record.
* **`executor.py`** is the one implementation of "start / stop a device safely": gate (bars, manual runs), requirement
  interlocks, power budget, mains on demand, wait for availability, presets, the command, verification (3 × 20 s),
  followers, dependents first on stop, mains policy afterwards, `allowed` switch handling. It uses `logic/devices`
  (start order, stop order). There are no per-device scripts.
* **Controllers** turn settings and states into requests and planned commands: `comfort` (climate devices),
  `schedule` (timed and thermal devices, interlocked through `requires`), `solar` (battery grid-charge sizing),
  `nowcast` (PV expectation).
* **`overload.py`** computes the level 1 threshold and levels from the grid roles, and sheds in the order of `shed_step`
  (automation-started loads before manual ones). Level 2 turns off every device's mains and control at once and removes
  the grid-charge permission; the owners restore mains (`after_overload`) and the grid-charge permission afterwards.
* **Entities** are generated from tables: settings (global and per device), sensors, binary sensors. No entity id is
  fixed; the user can rename them and every consumer follows the registry.

### Data flow of one decision

1. every 15 s the balance integrates grid / inverter / PV / battery power into quarter-hours;
2. the nowcast gives the expected PV of the next quarter-hour; the stack turns surplus, battery and grid headroom into
   priced tranches;
3. controllers write *requests* (want, mode, setpoint, ceiling, sources) for their devices;
4. before each quarter-hour the allocator grants requests by priority against the tranches (grants are stored per device);
5. each controller compares request, grant and the device state and plans `start` / `stop` / `reset` commands, repeated
   at most every `command_retry_s`; the executor carries them out; commands are skipped when the master **act** setting is
   off (dry run: everything is decided and shown, nothing is commanded).

### Master and controller switches

`act` (one switch): off = nothing is commanded, ever (overload protection is not affected: it is safety). Each
controller also has an `enabled` switch (comfort, schedule, solar): off = it requests nothing and stops what it started.

### Billing meters (the 15-minute net)

Electricity is settled on the net energy of each quarter-hour (net > 0 is billed import, net < 0 is credited export). The
Energy dashboard adds up raw import and export counters and so never nets inside an interval. Two sensors give it what is
actually settled (`logic/settlement.py`): **Grid import, billed (15-min net)** and **Grid export, credited (15-min net)**,
in kWh, `state_class: total`. Each finished quarter-hour counts once: the meter's net when its minute records are complete,
else the net derived from the power sensors, else whatever there is, marked incomplete (`incomplete_intervals`); a later
correction (a late meter record) replaces the interval's earlier contribution, which is why the class is `total`, not
`total_increasing`. The totals are persisted in `house_energy.house`. Point the Energy dashboard's grid consumption and
return-to-grid at them.

Two more sensors carry the money: **Grid import cost (15-min net)** and **Grid export compensation (15-min net)**
(`device_class: monetary`, the Home Assistant currency, `state_class: total`). Each quarter-hour is priced at the prices in
force when it *began* (the grid price now and the export price, looked at once at the start of the interval), so a tariff
change inside an hour is exact, unlike the dashboard's own hourly price lookup. Use them as the grid source's cost
(`stat_cost`) and compensation (`stat_compensation`) in the Energy dashboard.

`house_energy.backfill_billing` (with the meter ingest and the database) rebuilds the history from the database: the minute
records are summed per quarter-hour in the database, netted, and written as hourly long-term statistics for the two sensors
(complete hours only; the statistics of the sensors are cleared first) and as the sensors' running totals. Clearing makes
Home Assistant start the sum of the next rows from zero while the sensor's state is the cumulative total, so a few minutes
after the write the sums are compared with the states and adjusted (`recorder` adjust of the sums) where they are short. `dry_run` (the
default) only reports intervals, incomplete intervals, the period and the totals. Given `offpeak_hours` (a weekly
schedule in the shape of a Home Assistant schedule helper, local time) it also prices every interval (off-peak or peak by
that schedule, the current price settings unless `prices` {offpeak, peak, surplus} is given) and writes the cost statistics:
With `reference` (true, or a table layout: `table`, `time_column`, `import_column`, `export_column`, `unit` kW or kWh,
`time_is` end or start; the default is the `eredes` table of the e-redes download: the end of each interval, the net kW) the
utility's own quarter-hourly readings replace the meter's figure for every interval that has one, and the meter fills the
rest (the readings come days after the fact: run the backfill again when new ones are added). The meter reads a few percent
low against the utility's, so the utility's readings are the ones to bill on. The recorder keeps the tariff schedule's own history only for a few days, and the past prices are assumed unchanged. Quarter-hours the integration missed while
it was down are not counted live; run the backfill again to recount them.

### PV production

The Energy dashboard's solar source must be what the panels produce. On a system with a battery the inverters' AC output
is not that: it carries the battery's discharge and lacks the PV energy that charged the battery, so using it double counts
the discharge next to the battery source. **PV production (DC, before the battery)** (`logic/production.py`) adds up the
energy balance's `pv_dc` (the PV input power integrated per quarter-hour) of each finished quarter-hour once, in kWh
(`state_class: total`); use it as the solar source, with the role `pv_power` as its power. `house_energy.backfill_production`
rebuilds the history from the hourly statistics of that PV power (mean W x 1 h = Wh, complete hours only, hours the recorder
has no value for count as zero and are reported) and sets the running total; the sensor counts live from the end of the
backfilled hours. The sums are aligned afterwards as for the billing sensors.

## 4. Persistence

| Store | Content |
|---|---|
| `house_energy.settings` | setting values (`<key>` global, `<device>.<key>` per device) |
| `house_energy.loads` | load states per device key |
| `house_energy.house` | battery cost model, last activity, billing totals |

The database DSN (optional EMData logging) is in the entry **data**, never in options, never in the repository.

## 5. What was removed from 0.6.1

Shadow mode and all comparison code, the mirror registry, helper sync / import / takeover, the `load_state_set` event
protocol, the YAML-script action names, `links` / `profile` copies, the `allocator_enforce` flag, seven migration options,
the entity-id constants (`const.py` 0.6), the house seed list and every pool or air-conditioner specific number.

## 6. Migrating an existing 0.6.x installation

A one-time procedure, outside the component (`docs/MIGRATION.md`): remove the old entry, add the new one, apply a JSON
configuration (`house_energy.import_config`, roles + parameters + devices), then seed the learned state
(`house_energy.house_seed`). An example installation is kept as data in `examples/example-house.json`, not as code.

## 7. Services

| Service | Purpose |
|---|---|
| `start_load`, `stop_load` | start / stop a device through the gate and the verified sequences (for the user's own automations) |
| `adopt_load` | hand a load that is running now to a controller (or mark it manual): used when taking over a running house |
| `clear_bar` | remove a bar from a load |
| `house_seed` | set the battery cost model and the last activity explicitly |
| `export_config`, `import_config` | the whole configuration (roles, parameters, devices) as JSON |
| `backfill_production` | rebuild the PV production sensor's history from the statistics of the PV power |
| `backfill_billing` | rebuild the billing sensors' history from the meter minute records in the database (`dry_run` first) |

## 8. Testing

* `tests/logic`: pure functions (no Home Assistant).
* `tests/component`: the integration against the Home Assistant test harness: config flow, import/export, executor
  sequences with fake entities, controller decisions, allocator grants, overload computation and shedding (against fake
  entities; never against a real grid), prices, cost model, occupancy.
* Live testing on a real installation never provokes an overload.
