"""EMData ingest in a test Home Assistant, with a fake meter and a fake database; the options flow; the allocator fixes."""

import asyncio
from datetime import datetime, timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.house_energy import const as c
from custom_components.house_energy.db import Database
from custom_components.house_energy.emdata import EmDataIngest
from custom_components.house_energy.logic.emdata import EMDATA_KEYS
from tests.component.test_integration import seed, tick

T0 = datetime(2026, 12, 8, 21, 0, 0, tzinfo=dt_util.UTC)
N = len(EMDATA_KEYS["em1data"])
DSN = "postgres://user:secret@db.example:5432/x"


def rec(act: float, ret: float = 0.0) -> list[float]:
    v = [0.0] * N
    v[0], v[1] = act, ret
    return v


class FakeDevice:
    def __init__(self, on_update, history: dict[str, dict[int, list]]):
        self.on_update = on_update
        self.history = history  # component -> {ts: values}
        self.event = None
        self.calls: list[tuple[str, dict]] = []
        self.closed = False

    def push(self, component: str, ts: int, values: list) -> None:
        self.event = {"events": [{"component": component, "event": "data",
                                  "data": {"ts": ts, "period": 60, "values": [values]}}]}
        self.on_update(self, type("T", (), {"name": "EVENT"})())

    async def call_rpc(self, method, params, timeout):
        self.calls.append((method, params))
        comp = f"em1data:{params['id']}"
        have = sorted(t for t in self.history.get(comp, {}) if params["ts"] <= t < params["end_ts"])
        return {"data": [{"ts": t, "period": 60, "values": [self.history[comp][t]]} for t in have]}

    async def shutdown(self):
        self.closed = True


class FakeDb:
    def __init__(self):
        self.rows: dict[str, list] = {}
        self.missing: list = []
        self.gaps: dict[str, list] = {}
        self.closed = False

    async def insert_rows(self, type_, rows):
        self.rows.setdefault(type_, []).extend(rows)

    async def ensure_missing_table(self):
        pass

    async def mark_missing(self, device, component, minutes):
        self.missing += [(component, m) for m in minutes]

    async def find_gaps(self, device, component, floor, newest):
        return self.gaps.get(component, [])

    async def close(self):
        self.closed = True


@pytest.fixture
def fakes(monkeypatch):
    state: dict = {"history": {}, "device": None, "db": FakeDb(), "dsn": None}

    async def factory(self, on_update):
        state["device"] = FakeDevice(on_update, state["history"])
        return state["device"]

    def db_init(self, dsn):
        state["dsn"] = dsn

    monkeypatch.setattr(EmDataIngest, "_aioshelly_device", factory)
    monkeypatch.setattr(Database, "__init__", db_init)
    for name in ("insert_rows", "ensure_missing_table", "mark_missing", "find_gaps", "close"):
        monkeypatch.setattr(Database, name, lambda self, *a, _n=name: getattr(state["db"], _n)(*a))
    return state


async def setup(hass: HomeAssistant, options: dict, dsn: str | None = None, minor_version: int = 2) -> MockConfigEntry:
    await hass.config.async_set_time_zone("Europe/Lisbon")
    entry = MockConfigEntry(domain=c.DOMAIN, title="House energy", options=options, data={c.OPT_DSN: dsn} if dsn else {},
                            version=1, minor_version=minor_version)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def open_meter(hass: HomeAssistant, entry):
    r = await hass.config_entries.options.async_init(entry.entry_id)
    assert r["type"] is FlowResultType.MENU and r["menu_options"] == ["house", "meter"]
    return await hass.config_entries.options.async_configure(r["flow_id"], {"next_step_id": "meter"})


async def test_dsn_is_entry_data_set_by_reconfigure_and_never_shown(hass: HomeAssistant) -> None:
    entry = await setup(hass, {})
    # logging cannot be turned on before a connection string is stored
    r = await open_meter(hass, entry)
    assert r["type"] is FlowResultType.FORM and r["description_placeholders"]["dsn_set"] == "no"
    assert c.OPT_DSN not in str(r["data_schema"].schema)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {
        c.OPT_EMDATA: False, c.OPT_HOST: "10.0.0.9", c.OPT_DEVICE_ID: "dev", c.OPT_LOGGING: True})
    assert r["type"] is FlowResultType.FORM and r["errors"] == {c.OPT_LOGGING: "dsn_required"}
    # Reconfigure stores it in the entry data, not the options
    r = await entry.start_reconfigure_flow(hass)
    assert r["type"] is FlowResultType.FORM and r["description_placeholders"]["dsn_set"] == "no"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {c.OPT_DSN: DSN})
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.data[c.OPT_DSN] == DSN and c.OPT_DSN not in entry.options
    assert entry.runtime_data.dsn == DSN  # reloaded with it
    # the form never shows it; an empty answer keeps it
    r = await entry.start_reconfigure_flow(hass)
    assert r["description_placeholders"]["dsn_set"] == "yes" and DSN not in str(r)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["reason"] == "reconfigure_unchanged" and entry.data[c.OPT_DSN] == DSN
    r = await open_meter(hass, entry)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {
        c.OPT_EMDATA: False, c.OPT_HOST: "10.0.0.9", c.OPT_DEVICE_ID: "dev", c.OPT_LOGGING: True})
    assert r["type"] is FlowResultType.CREATE_ENTRY and c.OPT_DSN not in entry.options


async def test_migration_moves_the_dsn_out_of_the_options(hass: HomeAssistant) -> None:
    entry = await setup(hass, {c.OPT_EMDATA: False, c.OPT_LOGGING: True, c.OPT_DSN: DSN}, minor_version=1)
    assert entry.minor_version == 2
    assert c.OPT_DSN not in entry.options and entry.options[c.OPT_LOGGING] is True
    assert entry.data[c.OPT_DSN] == DSN and entry.runtime_data.dsn == DSN


async def test_disabled_emdata_makes_no_connection_and_no_sensors(hass: HomeAssistant, fakes) -> None:
    await setup(hass, {c.OPT_EMDATA: False})
    assert fakes["device"] is None
    assert hass.states.get("sensor.grid_interval_net_wh") is None
    assert hass.states.get("sensor.house_energy_meter_connection") is None


async def test_live_records_replay_logging_and_interval_close(hass: HomeAssistant, freezer, fakes) -> None:
    freezer.move_to(T0 + timedelta(seconds=125))
    t0 = int(T0.timestamp())
    seed(hass)
    hass.states.async_set("sensor.grid_shelly_energy_meter_power", "600")
    # the device holds minute 0 for the grid: the session-start replay must pick it up
    fakes["history"]["em1data:2"] = {t0: rec(8)}
    entry = await setup(hass, {c.OPT_EMDATA: True, c.OPT_LOGGING: True, c.OPT_HOST: "10.0.0.9"}, dsn=DSN)
    for _ in range(100):  # the replay is a background task
        await asyncio.sleep(0)
        if not entry.runtime_data.emdata._replaying:
            break
    await hass.async_block_till_done()
    dev = fakes["device"]
    assert dev is not None and fakes["dsn"] == DSN
    assert hass.states.get("sensor.house_energy_meter_connection").state == "connected"
    assert any(m == "em1data.GetData" for m, _ in dev.calls)  # replay

    dev.push("em1data:2", t0 + 60, rec(12, 2))  # live minute 1
    await hass.async_block_till_done()
    s = hass.states.get("sensor.grid_interval_net_wh")
    assert s.attributes["exact_wh"] == 18 and s.attributes["minutes_received"] == 2
    assert s.attributes["bridged_wh"] == pytest.approx(600 * 5 / 3600, abs=0.01)  # 5 s not yet reported
    assert len(fakes["db"].rows["em1data"]) == 1  # live rows are logged (the replay only feeds the accounting)

    # the rest of the interval arrives live; after the boundary the last-interval sensor carries import/export
    for m in range(2, 15):
        dev.push("em1data:2", t0 + m * 60, rec(10))
    await hass.async_block_till_done()
    freezer.move_to(T0 + timedelta(seconds=920))
    await tick(hass, freezer, 15, step=15)
    last = hass.states.get("sensor.grid_interval_last_net_wh")
    assert last is not None and float(last.state) == pytest.approx(18 + 130)
    assert last.attributes["interval_start"] == T0.isoformat() and last.attributes["import_wh"] == 150
    assert last.attributes["export_wh"] == 2 and last.attributes["complete"] is True

    # nothing was sent to the device except reads
    assert {m for m, _ in dev.calls} == {"em1data.GetData"}


async def test_gapfill_stores_found_rows_and_marks_the_rest_missing(hass: HomeAssistant, freezer, fakes) -> None:
    freezer.move_to(T0)
    t0 = int(T0.timestamp())
    fakes["history"]["em1data:0"] = {t0 - 600: rec(1), t0 - 540: rec(2)}
    fakes["db"].gaps["em1data:0"] = [(t0 - 600, t0 - 420)]
    entry = await setup(hass, {c.OPT_EMDATA: True, c.OPT_LOGGING: True}, dsn=DSN)
    ingest = entry.runtime_data.emdata
    ingest._pause = 0
    await ingest.gapfill_once()
    assert [r[2].timestamp() for r in fakes["db"].rows["em1data"]] == [t0 - 600, t0 - 540]
    assert fakes["db"].missing == [("em1data:0", t0 - 480), ("em1data:0", t0 - 420)]
    assert ingest.status["gapfill"]["state"] == "done" and ingest.status["gapfill"]["stored"] == 2
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert fakes["db"].closed and fakes["device"].closed


async def test_without_logging_nothing_goes_to_the_database(hass: HomeAssistant, freezer, fakes) -> None:
    freezer.move_to(T0 + timedelta(seconds=70))
    await setup(hass, {c.OPT_EMDATA: True, c.OPT_LOGGING: False})
    fakes["device"].push("em1data:2", int(T0.timestamp()), rec(5))
    await hass.async_block_till_done()
    assert fakes["dsn"] is None and fakes["db"].rows == {}
    assert hass.states.get("sensor.grid_interval_net_wh").attributes["exact_wh"] == 5


# ---- allocator fixes

AC_METER = "sensor.air_conditioner_shelly_energy_meter_power"


def ac(hass, key: str, on: bool, on_at: str, want: bool = True, sources=("grid",)) -> None:
    hass.states.async_set(f"climate.{key}", "heat" if on else "off")
    hass.states.async_set(f"sensor.load_state_{key}", "x", {"key": key, "data": {
        "links": {"control": f"climate.{key}", "power_shared": AC_METER}, "profile": {"peak_w": 1400},
        "start": {"by": "comfort", "on_at": on_at},
        "request": {"controller": "comfort", "want": want, "sources": list(sources), "ceiling": 0.5}}})


async def test_shared_meter_is_not_split_over_members_that_stopped(hass: HomeAssistant, freezer) -> None:
    start = datetime(2026, 12, 8, 19, 0, 5, tzinfo=dt_util.UTC)
    freezer.move_to(start)
    seed(hass)
    hass.states.async_set("sensor.load_state_pool_pump", "x", {"key": "pool_pump", "data": {}})
    on_at = (start - timedelta(hours=1)).isoformat()
    ac(hass, "bedroom_1_ac", True, on_at)
    ac(hass, "bedroom_2_ac", True, on_at)
    hass.states.async_set(AC_METER, "2800")
    await setup(hass, {})
    await tick(hass, freezer, 900)  # a full interval with both on
    g = hass.states.get("sensor.house_energy_allocator").attributes["grants"]
    assert g["bedroom_2_ac"]["need_wh"] == pytest.approx(1400 / 4, abs=1)  # half of the 2800 W group
    # bedroom 1 stops: bedroom 2 alone now draws 1300 W; its share must not be the old 2800 W group mean
    ac(hass, "bedroom_1_ac", False, on_at, want=False)
    hass.states.async_set(AC_METER, "1300")
    await tick(hass, freezer, 900)
    g = hass.states.get("sensor.house_energy_allocator").attributes["grants"]
    assert g["bedroom_2_ac"]["need_wh"] == pytest.approx(1300 / 4, abs=1)


async def test_changing_sources_triggers_a_new_decision(hass: HomeAssistant, freezer) -> None:
    start = datetime(2026, 12, 8, 19, 0, 5, tzinfo=dt_util.UTC)
    freezer.move_to(start)
    seed(hass)
    ac(hass, "bedroom_1_ac", False, "", sources=("pv", "battery"))
    await setup(hass, {})
    await tick(hass, freezer, 10)
    ac(hass, "bedroom_1_ac", False, "", sources=("pv", "battery", "grid"))
    await tick(hass, freezer, 5)
    a = hass.states.get("sensor.house_energy_allocator").attributes
    assert a["why"] == "request changed" and a["interval_start"] == "2026-12-08T19:00:00+00:00"
