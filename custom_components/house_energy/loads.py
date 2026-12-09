"""Load states: one typed record per managed device (bars, start, stop, request, grant, overload, owner).

Everything writes by direct calls (`loads.set_start(key, by="comfort", ...)`); a call changes only the fields it names. The
record is shown by a sensor per device and persisted in `.storage/house_energy.loads`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
SAVE_DELAY_S = 10


@dataclass
class Bar:
    since: str | None = None
    until: str | None = None
    reason: str = ""


@dataclass
class Start:
    by: str | None = None  # who started the load that runs now: a controller name, "automation" or "manual"
    at: str | None = None  # when a start was registered
    on_at: str | None = None  # when the load switched on
    off_at: str | None = None
    reason: str = ""
    settings: dict[str, Any] = field(default_factory=dict)  # what the start set (mode, temperature, fan)
    settings_at: str | None = None
    settings_ok: bool | None = None


@dataclass
class Stop:
    by: str | None = None
    at: str | None = None
    reason: str = ""
    verified: bool | None = None
    forced_manual: bool = False


@dataclass
class Request:
    controller: str | None = None
    want: bool = False
    mode: str | None = None
    setpoint: float | None = None
    ceiling: float | None = None
    sources: list[str] | None = None
    policy: str | None = None
    reason: str = ""
    at: str | None = None


@dataclass
class Grant:
    state: str = "denied"  # granted | denied | manual
    reason: str = ""
    priority: float | None = None
    controller: str | None = None
    need_wh: float = 0.0
    peak_wh: float | None = None
    committed_wh: float | None = None
    sources: list[str] | None = None
    ceiling: float | None = None
    fit_price: float | None = None
    marginal_price: float | None = None
    until: str | None = None
    decided_at: str | None = None


@dataclass
class OverloadRec:
    state: str | None = None  # shed | shed_failed | released
    level: str | int | None = None
    step: int | None = None
    at: str | None = None
    method: str | None = None
    verified_at: str | None = None
    released_at: str | None = None
    mains_was_on: bool | None = None


@dataclass
class OwnerRec:
    restored_at: str | None = None
    rule: str | None = None
    switch_on: bool | None = None
    mains_on: bool | None = None
    resumed_and_forced_off: bool | None = None


SECTIONS: dict[str, type] = {"start": Start, "stop": Stop, "request": Request, "overload": OverloadRec, "owner": OwnerRec}


def _rec(cls: type, d: dict | None) -> Any:
    known = {f.name for f in fields(cls)}
    return cls(**{k: v for k, v in (d or {}).items() if k in known})


@dataclass
class LoadState:
    key: str
    bars: dict[str, Bar] = field(default_factory=dict)
    start: Start = field(default_factory=Start)
    stop: Stop = field(default_factory=Stop)
    request: Request = field(default_factory=Request)
    grant: Grant | None = None
    overload: OverloadRec = field(default_factory=OverloadRec)
    owner: OwnerRec = field(default_factory=OwnerRec)
    updated: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, key: str, d: dict) -> LoadState:
        return cls(key=key, bars={n: _rec(Bar, b) for n, b in (d.get("bars") or {}).items() if b},
                   start=_rec(Start, d.get("start")), stop=_rec(Stop, d.get("stop")),
                   request=_rec(Request, d.get("request")), grant=_rec(Grant, d["grant"]) if d.get("grant") else None,
                   overload=_rec(OverloadRec, d.get("overload")), owner=_rec(OwnerRec, d.get("owner")),
                   updated=d.get("updated"))

    @property
    def active_bars(self) -> list[str]:
        return [n for n, b in self.bars.items() if b is not None]


class LoadStore:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.states: dict[str, LoadState] = {}
        self._store: Store = Store(hass, 1, f"{DOMAIN}.loads")
        self._listeners: list[Callable[[str], None]] = []

    async def async_load(self, keys: list[str]) -> None:
        stored = (await self._store.async_load() or {}).get("loads") or {}
        self.states = {k: LoadState.from_dict(k, stored.get(k) or {}) for k in keys}

    async def async_flush(self) -> None:
        await self._store.async_save(self._payload())

    def _payload(self) -> dict:
        return {"loads": {k: s.to_dict() for k, s in self.states.items()}}

    def listen(self, cb: Callable[[str], None]) -> Callable[[], None]:
        self._listeners.append(cb)
        return lambda: self._listeners.remove(cb)

    def get(self, key: str) -> LoadState:
        if key not in self.states:
            self.states[key] = LoadState(key)
        return self.states[key]

    def _changed(self, key: str, now_iso: str | None = None) -> None:
        from homeassistant.util import dt as dt_util  # noqa: PLC0415

        self.get(key).updated = now_iso or dt_util.utcnow().isoformat()
        self._store.async_delay_save(self._payload, SAVE_DELAY_S)
        for cb in list(self._listeners):
            try:
                cb(key)
            except Exception:
                _LOGGER.exception("Load state listener failed")

    def patch(self, key: str, section: str, **kw: Any) -> None:
        """Change the named fields of a section (start, stop, request, overload, owner)."""
        rec = getattr(self.get(key), section)
        for k, v in kw.items():
            setattr(rec, k, v)
        self._changed(key)

    def set_request(self, key: str, **kw: Any) -> bool:
        """The controller's request; True when it changed (the fields that matter, not the time)."""
        rec = self.get(key).request
        keys = ("controller", "want", "mode", "setpoint", "ceiling", "sources", "policy")
        changed = any(getattr(rec, k) != kw.get(k) for k in keys)
        if changed:
            self.get(key).request = _rec(Request, kw)
            self._changed(key)
        return changed

    def set_grant(self, key: str, grant: dict | None) -> None:
        self.get(key).grant = None if grant is None else _rec(Grant, grant)
        self._changed(key)

    def set_bar(self, key: str, name: str, bar: Bar | None) -> None:
        if bar is None:
            self.get(key).bars.pop(name, None)
        else:
            self.get(key).bars[name] = bar
        self._changed(key)

    def reset(self, key: str, section: str) -> None:
        setattr(self.get(key), section, SECTIONS[section]())
        self._changed(key)
