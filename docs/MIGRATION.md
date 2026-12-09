# Migrating from 0.6.x to 1.0

1.0 is a rewrite: the options (seven migration switches), the helper-id settings, the `load_state_set` event protocol and the
`links` / `profile` fields of the load records are gone. The configuration is new, so the move is a procedure, not an
automatic migration. The author's installation as data is `examples/portugal-house.json`.

## Procedure

1. **Back up** what is learned and not derivable: the battery cost model (`sensor.battery_stored_energy_cost`: state and
   attributes) and the last activity (`binary_sensor.house_occupancy`), and the current setting values (targets, ceilings,
   sources, priorities, setpoint offsets).
2. **Stop the old entry's control**: set its `live` option off (or remove the entry). Remove it before adding the new one: the
   integration allows a single entry.
3. **Install 1.0**, add the integration, then import the configuration:
   `house_energy.import_config` with the content of the example file (roles, parameters, devices). Check the result, then the
   *Configuration problem* binary sensor: it lists every configured entity that does not exist.
4. **Set the database connection string** (only if meter logging is on) through *Reconfigure*; it is a secret and is never in a
   file.
5. **Restore the learned state**: `house_energy.house_seed` with the cost model and the last activity; set the settings back
   (numbers, switches and selects) from the backup.
6. **Adopt what is running**: loads that run at the time of the move have no owner; `house_energy.adopt_load` (key, by = the controller name `comfort` / `schedule`) hands each to its controller, so it is stopped again when its grant ends. Otherwise it counts as unknown and is left alone.
7. **Rename the new entities** to the ids the dashboards use (or update the dashboards): the integration never refers to its
   own entity ids.
8. **Watch**: with the master *Command devices* setting off, everything is decided and shown but nothing is commanded. Switch
   it on when the grants and requests look right. Overload protection is a parameter (`overload_enabled`); it never acts
   while it is off.
9. **Fallback**: reinstall 0.6.1 from git (`a9e0c94`), restore the YAML packages from `ea20da2`, and the old entry.
