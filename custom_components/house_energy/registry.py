"""The load registry: one record per managed load (links, bars, start, stop, request, grant, ...), formerly the template
sensors of packages/load_state.yaml.

Writes stay what they were: the event load_state_set {key, patch, nonce}; the patch is deep-merged into the record's data
(Jinja's combine(recursive=True): dicts merge, anything else replaces, null sets null), last_nonce lets a writer verify that
its write landed. The record is published as sensor.load_state_<key> (state = time of the last write; attributes key,
last_nonce, data), so the YAML that still reads it (overload, load_start, the climate scripts) keeps working.

Two modes (option "registry"):
- mirror: the YAML template sensors are the registry. This one applies every event to its own copy and checks it against
  theirs on each change (on a difference it takes theirs and counts it).
- owner: the template sensors are gone and this integration publishes sensor.load_state_<key> itself (unique id
  load_state_<key>, the same entity ids), from its own store. A key whose entity id still belongs to another integration
  stays mirrored (repairs issue).

Owner, it also does what packages/load_start.yaml and load_state.yaml did around the records:
- start classifier: when a load's control entity goes off -> on, start.by becomes the automation that registered the
  start within the last 2 minutes, else "automation" when the change carries an automation context (parent_id), else
  "manual"; on -> off clears start.by (records off_at). Battery grid charging is not classified.
- relink: when an entity is renamed, every link pointing at the old entity id is pointed at the new one.
"""

from __future__ import annotations

import copy
import logging
from collections import deque
from collections.abc import Callable
from typing import Any

from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import const as c

_LOGGER = logging.getLogger(__name__)
SAVE_DELAY_S = 10
REGISTERED_S = 120  # a start registered this recently keeps its owner when the load switches on
UNCLASSIFIED = ("battery_grid_charge",)  # automation-started by definition

NAMES = {"bedroom_1_ac": "Bedroom 1 AC", "bedroom_2_ac": "Bedroom 2 AC", "bedroom_3_ac": "Bedroom 3 AC",
         "bedroom_4_ac": "Bedroom 4 AC", "lounge_1_ac": "Lounge 1 AC", "pool_heat_pump": "Pool Heat Pump",
         "pool_pump": "Pool Pump", "battery_grid_charge": "Battery Grid Charge"}


def merge(old: Any, patch: Any) -> Any:
    """Jinja's combine(recursive=True): dicts merge key by key, anything else replaces."""
    if not isinstance(old, dict) or not isinstance(patch, dict):
        return copy.deepcopy(patch)
    out = dict(old)
    for k, v in patch.items():
        out[k] = merge(old[k], v) if isinstance(v, dict) and isinstance(old.get(k), dict) else copy.deepcopy(v)
    return out


def diff(a: dict, b: dict) -> list[str]:
    """The top-level fields that differ."""
    return sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))


class LoadRegistry:
    def __init__(self, hass: HomeAssistant, own: bool, keys: list[str] | None = None) -> None:
        self.hass = hass
        self.want_own = own
        self.keys = list(keys or c.LOADS)
        self.records: dict[str, dict] = {}  # key -> {"data", "last_nonce", "updated"}
        self.owned: set[str] = set()
        self.foreign: list[str] = []  # entity ids still held by another integration (owner mode refused for those keys)
        self.applied = 0
        self.checks = 0
        self.mismatches = 0
        self.last_mismatch: dict | None = None
        self._store: Store = Store(hass, 1, f"{c.DOMAIN}.loads")
        self._listeners: dict[str, Callable[[], None]] = {}
        self._history: dict[str, deque] = {}  # key -> the last writes (nonce, patch, data after): the YAML lags behind
        self._unsub: list[Callable[[], None]] = []
        self._controls: dict[str, str] | None = None  # control entity id -> key (owned keys), rebuilt after writes

    # ---- lifecycle
    async def async_load(self) -> None:
        stored = await self._store.async_load() or {}
        self.records = {k: v for k, v in (stored.get("records") or {}).items() if isinstance(v, dict)}
        reg = er.async_get(self.hass)
        self.owned, self.foreign = set(), []
        for k in self.keys:
            eid = reg.async_get_entity_id("sensor", "template", f"load_state_{k}")
            if eid is not None:
                if self.want_own:
                    self.foreign.append(eid)
                continue
            if self.want_own:
                self.owned.add(k)
        if self.foreign:
            _LOGGER.error("Load registry: these entity ids still belong to the YAML template sensors, so they stay mirrored "
                          "(remove the template blocks and their entity registry entries): %s", ", ".join(self.foreign))
            ir.async_create_issue(self.hass, c.DOMAIN, "registry_foreign", is_fixable=False,
                                  severity=ir.IssueSeverity.WARNING, translation_key="registry_foreign",
                                  translation_placeholders={"entities": ", ".join(self.foreign)})
        else:
            ir.async_delete_issue(self.hass, c.DOMAIN, "registry_foreign")
        self._unsub.append(self.hass.bus.async_listen(c.LOAD_STATE_EVENT, self._event))
        if self.owned:
            self._unsub.append(self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._control_changed))
            self._unsub.append(self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._renamed))

    @callback
    def start(self) -> None:
        """Once Home Assistant runs (the YAML sensors have their states): take their records, start the mirror check."""
        for k in self.keys:
            if k in self.owned and k in self.records:
                continue
            s = self.hass.states.get(c.LOAD_STATE.format(k))
            if s is not None and isinstance(s.attributes.get("data"), dict):
                self.records[k] = {"data": copy.deepcopy(dict(s.attributes["data"])),
                                   "last_nonce": s.attributes.get("last_nonce") or "", "updated": s.state}
        mirrored = [c.LOAD_STATE.format(k) for k in self.keys if k not in self.owned]
        if mirrored:
            self._unsub.append(async_track_state_change_event(self.hass, mirrored, self._theirs_changed))
        self._save()

    @callback
    def stop(self) -> None:
        while self._unsub:
            self._unsub.pop()()

    async def async_flush(self) -> None:
        await self._store.async_save(self._payload())

    def _payload(self) -> dict:
        return {"records": self.records}

    @callback
    def _save(self) -> None:
        self._store.async_delay_save(self._payload, SAVE_DELAY_S)

    # ---- reads
    @property
    def mode(self) -> str:
        if not self.owned:
            return "mirror"
        return "owner" if len(self.owned) == len(self.keys) else "partly owner"

    def data(self, key: str) -> dict:
        return dict((self.records.get(key) or {}).get("data") or {})

    def record(self, key: str) -> dict:
        return self.records.get(key) or {}

    def listen(self, key: str, update: Callable[[], None]) -> Callable[[], None]:
        """The sensor of an owned key: called after each write."""
        self._listeners[key] = update

        def remove() -> None:
            self._listeners.pop(key, None)
        return remove

    # ---- writes
    @callback
    def _event(self, event: Event) -> None:
        key = event.data.get("key")
        patch = event.data.get("patch")
        if key not in self.keys:
            if key is not None and key not in self.records:
                _LOGGER.debug("Load registry: event for an unknown key %s", key)
            return
        if not isinstance(patch, dict):
            _LOGGER.warning("Load registry: %s patch is not an object: %r", key, patch)
            patch = {}
        rec = self.records.get(key) or {"data": {}}
        nonce = str(event.data.get("nonce") or "")
        data = merge(rec.get("data") or {}, patch)
        self.records[key] = {"data": data, "last_nonce": nonce, "updated": dt_util.utcnow().isoformat()}
        if key not in self.owned:
            self._history.setdefault(key, deque(maxlen=20)).append((nonce, copy.deepcopy(patch), copy.deepcopy(data)))
        self.applied += 1
        self._controls = None
        self._save()
        if (update := self._listeners.get(key)) is not None:
            update()

    @callback
    def _theirs_changed(self, event: Event[EventStateChangedData]) -> None:
        """Mirror check: the YAML sensor changed; it must hold what this registry holds."""
        new = event.data["new_state"]
        if new is None or not isinstance(new.attributes.get("data"), dict):
            return
        key = new.attributes.get("key") or event.data["entity_id"].removeprefix("sensor.load_state_")
        if key not in self.keys or key in self.owned:
            return
        theirs = dict(new.attributes["data"])
        nonce = new.attributes.get("last_nonce") or ""
        hist = list(self._history.get(key) or [])
        # the YAML applies the events later than this registry: compare with what this one held after the same write
        i = next((n for n in range(len(hist) - 1, -1, -1) if nonce and hist[n][0] == nonce), None)
        expected = hist[i][2] if i is not None else self.data(key)
        self.checks += 1
        if theirs == expected:
            return
        self.mismatches += 1
        fields = diff(expected, theirs)
        self.last_mismatch = {"key": key, "fields": fields, "nonce": nonce, "at": dt_util.utcnow().isoformat()}
        _LOGGER.warning("Load registry mirror: %s differs from the YAML sensor in %s; taking theirs", key, fields)
        data = copy.deepcopy(theirs)
        later = hist[i + 1:] if i is not None else []
        for _n, patch, _d in later:  # the writes the YAML has not applied yet
            data = merge(data, patch)
        self.records[key] = {"data": data, "last_nonce": later[-1][0] if later else nonce, "updated": new.state}
        self._save()

    # ---- owner: the start classifier and the relink
    def _write(self, key: str, patch: dict, who: str) -> None:
        self.hass.bus.async_fire(c.LOAD_STATE_EVENT, {"key": key, "patch": patch,
                                                      "nonce": f"{who}-{key}-{dt_util.utcnow().timestamp()}"})

    def key_of_control(self, entity_id: str) -> str | None:
        if self._controls is None:
            self._controls = {}
            for k in sorted(self.owned):
                ctrl = (self.data(k).get("links") or {}).get("control")
                if k not in UNCLASSIFIED and ctrl:
                    self._controls[ctrl] = k
        return self._controls.get(entity_id)

    @callback
    def _control_changed(self, event: Event[EventStateChangedData]) -> None:
        if self.key_of_control(event.data["entity_id"]) is None:
            return
        old, new = event.data["old_state"], event.data["new_state"]
        if old is None or new is None or old.state == new.state:
            return
        bad = ("unavailable", "unknown")
        if old.state in bad or new.state in bad:
            return
        was_on, now_on = old.state != "off", new.state != "off"
        if was_on == now_on:
            return
        key = self.key_of_control(event.data["entity_id"])
        if key is None:
            return
        now = dt_util.now()
        if not now_on:
            self._write(key, {"start": {"by": None, "off_at": now.isoformat()}}, "classifier")
            return
        start = self.data(key).get("start") or {}
        at = dt_util.parse_datetime(str(start.get("at") or ""))
        registered = start.get("by") not in (None, "", "manual", "automation") and at is not None \
            and (now - at).total_seconds() < REGISTERED_S
        if registered:
            patch = {"start": {"by": start.get("by"), "on_at": now.isoformat()}}
        else:
            auto = new.context.parent_id is not None
            patch = {"start": {"by": "automation" if auto else "manual", "at": now.isoformat(), "on_at": now.isoformat(),
                               "reason": "classified: " + ("automation context" if auto
                                                           else "no registration, no automation context")}}
        _LOGGER.info("Load %s switched on: started by %s", key, patch["start"]["by"])
        self._write(key, patch, "classifier")

    @callback
    def _renamed(self, event: Event) -> None:
        old, new = event.data.get("old_entity_id"), event.data.get("entity_id")
        if event.data.get("action") != "update" or not old or old == new:
            return
        for k in self.owned:
            links = self.data(k).get("links") or {}
            moved = {role: new for role, eid in links.items() if eid == old}
            if moved:
                _LOGGER.info("Load %s: links %s renamed %s -> %s", k, sorted(moved), old, new)
                self._write(k, {"links": moved}, "relink")
