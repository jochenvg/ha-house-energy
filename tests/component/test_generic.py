"""The requirements: nothing of an installation in the code; everything from the config entry."""

import ast
import re
from pathlib import Path

from custom_components.house_energy import const as c
from custom_components.house_energy import replace_entity

SRC = Path(__file__).resolve().parents[2] / "custom_components" / "house_energy"
DOMAINS = ("sensor|binary_sensor|switch|climate|number|select|input_boolean|input_number|input_select|button|weather|"
           "schedule|script|automation|fan|water_heater")
ENTITY_ID = re.compile(rf"^({DOMAINS})\.[a-z0-9_]+$")


def strings_of(path: Path):
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.lineno, node.value


def test_no_entity_id_is_written_in_the_code():
    found = [f"{p.name}:{n}: {s}" for p in SRC.rglob("*.py") for n, s in strings_of(p) if ENTITY_ID.match(s)]
    assert found == []


def test_no_script_or_pyscript_reference():
    bad = []
    for p in SRC.rglob("*.py"):
        for n, s in strings_of(p):
            if re.search(r"\b(pyscript|packages/|script\.[a-z_]+)", s) and "docstring" not in s and len(s) < 120:
                bad.append(f"{p.name}:{n}: {s}")
    assert bad == []


def test_roles_and_params_tables_are_consistent():
    assert len({r.key for r in c.ROLES}) == len(c.ROLES)
    assert len({p.key for p in c.PARAMS}) == len(c.PARAMS)
    assert {r.group for r in c.ROLES} <= set(c.ROLE_GROUPS)
    assert {p.group for p in c.PARAMS} <= set(c.PARAM_GROUPS)
    for p in c.PARAMS:
        if p.kind == "number":
            assert p.lo <= p.default <= p.hi, p.key
    assert c.Params().contracted_power_w == c.PARAM_BY_KEY["contracted_power_w"].default
    assert c.Params({"contracted_power_w": 9999}).contracted_power_w == 9999


def test_replace_entity_everywhere():
    cfg = {"a": "sensor.x", "b": ["sensor.x", "sensor.y"], "presets": {"sensor.x": 1}, "n": 3}
    assert replace_entity(cfg, "sensor.x", "sensor.z") == {"a": "sensor.z", "b": ["sensor.z", "sensor.y"],
                                                          "presets": {"sensor.z": 1}, "n": 3}
