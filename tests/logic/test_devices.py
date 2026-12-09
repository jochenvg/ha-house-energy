from logic.devices import Device, blocked, cycle, dependents, describe, extra_power_w, requirements, start_order, stop_order, validate


def pool() -> dict[str, Device]:
    ds = [
        Device("pump_mains", "Pump mains", "pump_mains", "mains", "switch.pm", mains_policy="keep_on"),
        Device("pump", "Pump", "pump", "load", "switch.p", controller="pool", power_w=790, requires=("pump_mains",),
               ready_after_s=120),
        Device("ph", "pH/ORP", "ph", "follower", "switch.ph", follows="pump", power_w=10),
        Device("hp_mains", "HP mains", "hp_mains", "mains", "switch.hm", mains_policy="while_allowed"),
        Device("hp", "Heat pump", "hp", "load", "climate.hp", controller="pool", power_w=1800, requires=("pump", "hp_mains")),
    ]
    return {d.id: d for d in ds}


def test_the_pool_is_consistent():
    assert validate(pool()) == []


def test_start_order_requirements_first_then_followers():
    d = pool()
    assert start_order(d, "pump") == ["pump_mains", "pump", "ph"]
    assert start_order(d, "hp") == ["pump_mains", "pump", "hp_mains", "hp"]
    assert requirements(d, "hp") == ["pump_mains", "pump", "hp_mains"]


def test_stop_order_dependents_first():
    d = pool()
    assert dependents(d, "pump") == {"ph", "hp"}
    assert stop_order(d, "pump") == ["hp", "ph", "pump"]
    assert stop_order(d, "pump_mains") == ["hp", "ph", "pump", "pump_mains"]
    assert stop_order(d, "hp") == ["hp"]


def test_watchdog_and_power():
    d = pool()
    assert blocked(d, "hp", ["hp_mains"]) == ["pump"]
    assert blocked(d, "ph", ["pump"]) == []
    # the heat pump alone adds 1800 W when the pump runs, 2590 W when the pump must start for it
    assert extra_power_w(d, "hp", ["pump_mains", "pump", "ph", "hp_mains"]) == 1800
    assert extra_power_w(d, "hp", ["pump_mains", "hp_mains"]) == 2590


def test_validation_errors():
    d = pool()
    d["pump_mains"] = Device("pump_mains", "Pump mains", "pump_mains", "mains", "switch.pm", mains_policy="keep_on",
                             requires=("hp",))
    assert set(cycle(d)) == {"hp", "pump", "pump_mains"}
    assert any(e == "cycle" for _, e in validate(d))
    d = pool()
    d["ph"] = Device("ph", "pH/ORP", "ph", "follower", "switch.ph")
    assert ("ph", "follower_needs_leader") in validate(d)
    d["ph"] = Device("ph", "pH/ORP", "ph", "follower", "switch.ph", follows="hp_mains")
    assert ("ph", "leader_is_mains") in validate(d)
    d = pool()
    d["x"] = Device("x", "X", "x", "load", "switch.p", controller="pool", requires=("gone",))
    errs = validate(d)
    assert ("x", "duplicate_entity") in errs and ("x", "unknown_requirement") in errs
    d = pool()
    d["m"] = Device("m", "M", "m", "mains", "switch.m")
    d["l"] = Device("l", "L", "l", "load", "switch.l")
    assert {("m", "mains_needs_policy"), ("l", "load_needs_controller")} <= set(validate(d))


def test_from_data_normalises():
    d = Device.from_data("abc", {"key": "pump", "name": "Pump", "role": "load", "entity": "switch.p", "priority": 7.0,
                                 "requires": ["m"], "power_sensor": "", "presets": None, "unknown": 1})
    assert d.priority == 7 and d.requires == ("m",) and d.power_sensor is None and d.presets == {}


def test_describe_names_the_graph():
    ds = pool()
    g = describe(ds)
    assert g["Heat pump"]["requires"] == ["Pump", "HP mains"]
    assert g["Pump"]["required_by"] == ["Heat pump"] and g["Pump"]["followers"] == ["pH/ORP"]
    assert g["pH/ORP"]["follows"] == "Pump"
    assert g["Heat pump"]["start_order"] == ["Pump mains", "Pump", "HP mains", "Heat pump"]
    assert g["Pump mains"]["policy"] == "keep_on" and g["Pump mains"]["required_by"] == ["Pump"]
    # with errors the orders are left out
    g = describe(ds, [("hp", "cycle")])
    assert "start_order" not in g["Heat pump"]
