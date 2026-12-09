"""The load registry: deep merge, mirror of the YAML template sensors (with their lag), owner mode."""

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.house_energy.const import DOMAIN, SIGNAL_UPDATE
from custom_components.house_energy.registry import merge

PUMP = {"links": {"control": "switch.pump", "power": "sensor.pump_power"}, "bars": {"overload": None},
        "request": {"want": True, "sources": ["pv"]}}


def test_merge_is_jinja_combine_recursive() -> None:
    out = merge(PUMP, {"links": {"power": "sensor.p2"}, "bars": {"overload": {"at": "t"}}, "request": None, "new": [1]})
    assert out == {"links": {"control": "switch.pump", "power": "sensor.p2"}, "bars": {"overload": {"at": "t"}},
                   "request": None, "new": [1]}
    assert PUMP["links"]["power"] == "sensor.pump_power"  # the input is not changed
    assert merge({"a": {"b": 1}}, {"a": {"b": {"c": 2}}}) == {"a": {"b": {"c": 2}}}
    assert merge({"a": None}, {"a": {"b": 1}}) == {"a": {"b": 1}}


async def start(hass: HomeAssistant, **options) -> MockConfigEntry:
    await hass.config.async_set_time_zone("Europe/Lisbon")
    entry = MockConfigEntry(domain=DOMAIN, title="House energy", options=options)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def yaml_registry(hass: HomeAssistant, lag: list | None = None) -> None:
    """The template sensors: apply each event (later, when lag is given: the test releases them)."""

    @callback
    def apply(event: Event) -> None:
        if lag is not None:
            lag.append(event)
            return
        release(hass, event)

    hass.bus.async_listen("load_state_set", apply)


def release(hass: HomeAssistant, event: Event) -> None:
    eid = f"sensor.load_state_{event.data['key']}"
    st = hass.states.get(eid)
    data = merge(dict((st.attributes.get("data") if st else None) or {}), event.data["patch"])
    hass.states.async_set(eid, "t", {"key": event.data["key"], "last_nonce": event.data["nonce"], "data": data})


async def test_mirror_imports_and_agrees_even_when_the_yaml_lags(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.load_state_pool_pump", "t", {"key": "pool_pump", "last_nonce": "", "data": PUMP})
    lag: list = []
    yaml_registry(hass, lag)
    entry = await start(hass)
    reg = entry.runtime_data.registry
    assert reg.mode == "mirror" and reg.data("pool_pump") == PUMP

    hass.bus.async_fire("load_state_set", {"key": "pool_pump", "patch": {"bars": {"overload": {"at": "1"}}}, "nonce": "n1"})
    hass.bus.async_fire("load_state_set", {"key": "pool_pump", "patch": {"request": {"want": False}}, "nonce": "n2"})
    await hass.async_block_till_done()
    assert reg.data("pool_pump")["request"] == {"want": False, "sources": ["pv"]}
    for ev in lag:  # the YAML catches up one write at a time: no mismatch
        release(hass, ev)
        await hass.async_block_till_done()
    assert (reg.checks, reg.mismatches) == (2, 0)
    async_dispatcher_send(hass, SIGNAL_UPDATE)  # the engine's 15 s tick
    a = hass.states.get("sensor.house_energy_load_registry")
    assert a.state == "mirror" and a.attributes["writes"] == 2

    # a change made outside the events (someone edits the YAML sensor): theirs is taken, counted
    hass.states.async_set("sensor.load_state_pool_pump", "t", {"key": "pool_pump", "last_nonce": "x", "data": {"links": {}}})
    await hass.async_block_till_done()
    assert reg.mismatches == 1 and reg.last_mismatch["fields"] == ["bars", "links", "request"]
    assert reg.data("pool_pump") == {"links": {}}


async def test_owner_publishes_the_records_and_keeps_them(hass: HomeAssistant, hass_storage) -> None:
    hass_storage["house_energy.loads"] = {"version": 1, "key": "house_energy.loads", "data": {"records": {
        "pool_pump": {"data": PUMP, "last_nonce": "old", "updated": "2026-12-09T00:00:00+00:00"}}}}
    entry = await start(hass, registry=True)
    reg = entry.runtime_data.registry
    assert reg.mode == "owner"
    s = hass.states.get("sensor.load_state_pool_pump")
    assert s.attributes["data"] == PUMP and s.attributes["key"] == "pool_pump" and s.attributes["last_nonce"] == "old"
    assert er.async_get(hass).async_get("sensor.load_state_pool_pump").unique_id == "load_state_pool_pump"
    assert hass.states.get("sensor.load_state_bedroom_3_ac") is not None  # every load has its sensor

    hass.bus.async_fire("load_state_set", {"key": "pool_pump", "patch": {"start": {"by": "pool"}}, "nonce": "n9"})
    await hass.async_block_till_done()
    s = hass.states.get("sensor.load_state_pool_pump")
    assert s.attributes["last_nonce"] == "n9" and s.attributes["data"]["start"] == {"by": "pool"}
    assert entry.runtime_data.load_data("pool_pump")["start"] == {"by": "pool"}

    await hass.config_entries.async_unload(entry.entry_id)  # flushed to the store
    assert hass_storage["house_energy.loads"]["data"]["records"]["pool_pump"]["data"]["start"] == {"by": "pool"}


async def test_owner_refused_while_the_template_entity_exists(hass: HomeAssistant) -> None:
    er.async_get(hass).async_get_or_create("sensor", "template", "load_state_pool_pump",
                                           suggested_object_id="load_state_pool_pump")
    entry = await start(hass, registry=True)
    reg = entry.runtime_data.registry
    assert reg.mode == "partly owner" and "pool_pump" not in reg.owned
    assert reg.foreign == ["sensor.load_state_pool_pump"]
    assert hass.states.get("sensor.house_energy_load_registry").attributes["foreign"] == ["sensor.load_state_pool_pump"]


async def test_owner_classifies_starts_and_relinks(hass: HomeAssistant, hass_storage) -> None:
    from datetime import timedelta

    from homeassistant.core import Context
    from homeassistant.util import dt as dt_util
    recent = (dt_util.now() - timedelta(seconds=30)).isoformat()
    hass_storage["house_energy.loads"] = {"version": 1, "key": "house_energy.loads", "data": {"records": {
        "pool_pump": {"data": {**PUMP, "start": {"by": "pool", "at": recent}}, "last_nonce": "", "updated": "x"},
        "bedroom_1_ac": {"data": {"links": {"control": "climate.b1"}, "start": {"by": None}}, "last_nonce": "",
                         "updated": "x"}}}}
    hass.states.async_set("switch.pump", "off")
    hass.states.async_set("climate.b1", "off")
    entry = await start(hass, registry=True)
    reg = entry.runtime_data.registry
    hass.states.async_set("switch.pump", "on")  # registered 30 s ago by pool: stays pool
    hass.states.async_set("climate.b1", "heat")  # no registration, no automation context: manual
    await hass.async_block_till_done()
    assert reg.data("pool_pump")["start"]["by"] == "pool" and "on_at" in reg.data("pool_pump")["start"]
    assert reg.data("bedroom_1_ac")["start"]["by"] == "manual"
    hass.states.async_set("climate.b1", "off")
    await hass.async_block_till_done()
    assert reg.data("bedroom_1_ac")["start"]["by"] is None and "off_at" in reg.data("bedroom_1_ac")["start"]
    hass.states.async_set("climate.b1", "cool", context=Context(parent_id="auto"))
    await hass.async_block_till_done()
    assert reg.data("bedroom_1_ac")["start"]["by"] == "automation"
    hass.states.async_set("climate.b1", "heat")  # on -> on: nothing
    await hass.async_block_till_done()
    assert reg.data("bedroom_1_ac")["start"]["by"] == "automation"

    hass.bus.async_fire(er.EVENT_ENTITY_REGISTRY_UPDATED, {"action": "update", "entity_id": "sensor.pump_p2",
                                                           "old_entity_id": "sensor.pump_power"})
    await hass.async_block_till_done()
    assert reg.data("pool_pump")["links"] == {"control": "switch.pump", "power": "sensor.pump_p2"}
