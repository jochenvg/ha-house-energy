"""Generate strings.json and translations/en.json from the tables in const.py (roles, parameters) and the device fields.

Run from the repository root: python3 tools/gen_translations.py
"""

import importlib.util
import json
import sys
from pathlib import Path

root = Path(__file__).resolve().parents[1] / "custom_components" / "house_energy"
# load const.py on its own (it imports nothing from Home Assistant)
spec = importlib.util.spec_from_file_location("house_energy_const", root / "const.py")
c = importlib.util.module_from_spec(spec)
sys.modules["house_energy_const"] = c
spec.loader.exec_module(c)

GROUP_TITLES = {"grid": "Grid meter", "solar": "Solar", "battery": "Battery", "tariff": "Tariff", "house": "House",
                "site": "Site", "overload": "Overload protection", "timing": "Timing", "comfort": "Comfort",
                "thermal": "Thermal loads", "occupancy": "Occupancy", "meter": "Meter ingest (Shelly EMData)"}


def label(key: str) -> str:
    return key.replace("_", " ").capitalize()


options_steps: dict = {"init": {"title": "House energy",
                                "menu_options": {**{f"roles_{g}": f"Entities: {GROUP_TITLES[g]}" for g in c.ROLE_GROUPS},
                                                 **{f"params_{g}": f"Parameters: {GROUP_TITLES[g]}" for g in c.PARAM_GROUPS}}}}
for g in c.ROLE_GROUPS:
    options_steps[f"roles_{g}"] = {
        "title": f"Entities: {GROUP_TITLES[g]}",
        "description": "Choose the entity that plays each role. Leave a role empty when you do not have it.",
        "data": {r.key: label(r.key) for r in c.ROLES if r.group == g},
        "data_description": {r.key: r.description for r in c.ROLES if r.group == g}}
for g in c.PARAM_GROUPS:
    options_steps[f"params_{g}"] = {
        "title": f"Parameters: {GROUP_TITLES[g]}",
        "data": {p.key: label(p.key) + (f" ({p.unit})" if p.unit else "") for p in c.PARAMS if p.group == g},
        "data_description": {p.key: p.description for p in c.PARAMS if p.group == g and p.description}}

device_errors = {"duplicate_entity": "Another device already uses this entity.",
                 "duplicate_key": "A device with this name exists.", "bad_name": "Choose another name.",
                 "bad_role": "Unknown role.", "requires_itself": "A device cannot require itself.",
                 "unknown_requirement": "A required device does not exist.",
                 "follower_needs_leader": "A follower needs a leader.", "unknown_leader": "The leader does not exist.",
                 "leader_is_mains": "A mains switch cannot be a leader.",
                 "only_followers_follow": "Only followers follow a device.",
                 "load_needs_kind": "A load needs a kind.", "mains_needs_policy": "A mains switch needs a policy.",
                 "bad_after_overload": "Unknown after-overload action.", "cycle": "The requirements form a loop."}

strings = {
    "config": {
        "step": {"user": {"title": "House energy",
                          "description": "Creates the integration. Then use Configure to choose your entities and parameters, "
                                         "and add your devices."},
                 "reconfigure": {"title": "Database connection",
                                 "description": "Connection string of the database for the meter records (a secret). "
                                                "Set: {dsn_set}. Leave empty to keep it.",
                                 "data": {"database_dsn": "Connection string"}}},
        "abort": {"single_instance_allowed": "House energy is already set up.",
                  "reconfigure_successful": "Saved.", "reconfigure_unchanged": "Nothing changed."}},
    "options": {"step": options_steps},
    "config_subentries": {"device": {
        "initiate_flow": {"user": "Add device", "reconfigure": "Edit device"},
        "entry_type": "Device",
        "step": {
            "device": {"title": "Device", "description": "A load to manage, a follower of another device, or a mains switch.",
                       "data": {"name": "Name", "role": "Role", "entity": "Entity"}},
            "load": {"title": "Load", "data": {
                "kind": "Kind", "power_w": "Peak power (W)", "typical_w": "Typical power (W, 0 = peak)",
                "power_sensor": "Power sensor", "shared_power_sensor": "Shared power sensor (meter of several loads)",
                "temperature_sensors": "Temperature sensors (averaged)", "shed_step": "Shed step (lowest is shed first)",
                "requires": "Requires (must run / be on first)", "ready_after_s": "Ready after running (s)",
                "start_timeout_s": "Wait for availability (s)", "presets": "Presets (entity: value, set before start)",
                "stop_sensor": "Stop sensor (power)", "stop_below_w": "Stopped below (W)", "stop_timeout_s": "Wait for stop (s)"}},
            "follower": {"title": "Follower", "data": {"follows": "Follows", "requires": "Requires",
                                                       "start_timeout_s": "Wait for availability (s)",
                                                       "stop_timeout_s": "Wait for stop (s)"}},
            "mains": {"title": "Mains switch", "data": {"mains_policy": "Policy", "after_overload": "After an overload",
                                                       "requires": "Requires", "ready_after_s": "Ready after on (s)",
                                                       "start_timeout_s": "Wait for availability (s)"}}},
        "error": device_errors, "abort": {"reconfigure_successful": "Saved."}}},
    "selector": {
        "role": {"options": {"load": "Load", "follower": "Follower", "mains": "Mains switch"}},
        "kind": {"options": {"climate": "Climate (a room)", "timed": "Timed (minimum run time per day)",
                             "thermal": "Thermal (heats to a target)"}},
        "mains_policy": {"options": {"with_dependents": "On only while a dependent runs",
                                     "while_allowed": "On while its dependents are allowed to run",
                                     "keep_on": "Switched on when needed, never cut"}},
        "after_overload": {"options": {"leave_off": "Leave off", "restore": "Restore",
                                       "restore_and_force_off": "Restore, then switch the dependents off if they resume"}}},
    "issues": {"devices_invalid": {"title": "House energy devices are inconsistent",
                                   "description": "Fix the devices: {errors}"}},
}
(root / "strings.json").write_text(json.dumps(strings, indent=2, ensure_ascii=False) + "\n")
(root / "translations").mkdir(exist_ok=True)
(root / "translations" / "en.json").write_text(json.dumps(strings, indent=2, ensure_ascii=False) + "\n")
print("written", len(json.dumps(strings)), "bytes")
