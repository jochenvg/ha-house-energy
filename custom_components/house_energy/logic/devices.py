"""The house's devices and the dependencies between them (config sub-entries), free of Home Assistant.

Roles:
- ``load``: a managed load. A controller asks the allocator for energy for it. Its ``kind`` says which controller:
  ``climate`` (a room kept between a heat and a cool target), ``timed`` (must run a minimum time per day, e.g. a pump),
  ``thermal`` (heats to a target from a temperature sensor, e.g. a heat pump). The kind ``grid_charge`` is the implicit
  load of the battery's grid-charge permission.
- ``follower``: runs exactly while its leader runs. It has exactly one leader.
- ``mains``: a supply switch for other devices.

A device ``requires`` other devices: they must be on before it starts, and it must stop when one of them goes off. A
requirement counts as ready once it has run for its ``ready_after_s`` (a pump: so the flow is established
before a heat pump starts) and the device itself is available (a pump behind a mains comes online after the mains
switches on: ``start_timeout_s``).

Start order: requirements first (recursively), then the device, then its followers. Stop order: the reverse: everything
that depends on the device (followers and devices that require it, recursively) first, then the device.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

ROLES = ("load", "follower", "mains")
KINDS = ("climate", "timed", "thermal")  # the kinds a user can configure
GRID_CHARGE = "grid_charge"  # the implicit load of the battery's grid-charge permission
# mains policies: on only while a dependent runs | on while its dependents are allowed to run (it powers more than the
# load, e.g. a sensor) | switched on when needed, never cut by us
MAINS_POLICIES = ("with_dependents", "while_allowed", "keep_on")
# after an overload release: leave a cut mains off | restore it | restore it and switch the dependents off if they resume
AFTER_OVERLOAD = ("leave_off", "restore", "restore_and_force_off")


@dataclass(frozen=True)
class Device:
    id: str
    name: str
    key: str  # stable slug of the name; what `requires` and `follows` hold
    role: str
    entity: str
    kind: str | None = None  # loads: climate | timed | thermal (grid_charge for the implicit load)
    power_w: float = 0.0  # peak draw, for the allocator and the power budget
    typical_w: float = 0.0  # typical running draw, for planning the day (0: use power_w)
    power_sensor: str | None = None  # its own power reading
    shared_power_sensor: str | None = None  # a meter it shares with other devices (the AC Shelly)
    temperature_sensors: tuple[str, ...] = ()  # climate / thermal loads: the temperature (averaged)
    shed_step: int = 5  # overload protection sheds the lowest step first; loads with the same step are shed together
    requires: tuple[str, ...] = ()
    follows: str | None = None  # followers: the leader
    ready_after_s: int = 0  # dependents may start once this device has run this long
    start_timeout_s: int = 60  # wait this long for the device to become available after its requirements are on
    presets: dict[str, Any] = field(default_factory=dict)  # entity -> value, set just before start
    stop_sensor: str | None = None  # stop is verified when this power sensor drops below stop_below_w
    stop_below_w: float = 1.0
    stop_timeout_s: int = 30
    mains_policy: str | None = None  # mains only
    after_overload: str = "leave_off"  # mains only

    @property
    def peak_w(self) -> float:
        return self.power_w

    @property
    def run_w(self) -> float:
        return self.typical_w or self.power_w

    @classmethod
    def from_data(cls, device_id: str, data: Mapping[str, Any]) -> Device:
        names = cls.__dataclass_fields__
        kw = {k: v for k, v in data.items() if k in names and k != "id"}
        kw["key"] = device_id
        kw.setdefault("name", kw["key"])
        for k in ("requires", "temperature_sensors"):
            if k in kw:
                kw[k] = tuple(kw[k] or ())
        for k in ("kind", "follows", "power_sensor", "shared_power_sensor", "stop_sensor", "mains_policy"):
            if k in kw and not kw[k]:
                kw[k] = None
        for k in ("shed_step", "ready_after_s", "start_timeout_s", "stop_timeout_s"):
            if k in kw and kw[k] is not None:
                kw[k] = int(kw[k])
        for k in ("power_w", "typical_w", "stop_below_w"):
            if k in kw and kw[k] is not None:
                kw[k] = float(kw[k])
        kw["presets"] = dict(kw.get("presets") or {})
        return cls(id=device_id, **kw)

    def edges(self) -> tuple[str, ...]:
        """The devices this one depends on: its requirements and its leader."""
        return self.requires + ((self.follows,) if self.follows else ())


def validate(devices: Mapping[str, Device]) -> list[tuple[str, str]]:
    """Errors as (device id, error key). Empty when the set is consistent."""
    errors: list[tuple[str, str]] = []
    entities: dict[str, str] = {}
    for d in devices.values():
        if d.role not in ROLES:
            errors.append((d.id, "bad_role"))
        if d.entity in entities:
            errors.append((d.id, "duplicate_entity"))
        entities.setdefault(d.entity, d.id)
        if d.id in d.requires:
            errors.append((d.id, "requires_itself"))
        if any(r not in devices for r in d.requires):
            errors.append((d.id, "unknown_requirement"))
        if d.role == "follower":
            if not d.follows:
                errors.append((d.id, "follower_needs_leader"))
            elif d.follows not in devices:
                errors.append((d.id, "unknown_leader"))
            elif devices[d.follows].role == "mains":
                errors.append((d.id, "leader_is_mains"))
        elif d.follows:
            errors.append((d.id, "only_followers_follow"))
        if d.role == "load" and d.kind not in KINDS and d.kind != GRID_CHARGE:
            errors.append((d.id, "load_needs_kind"))
        if d.role == "mains" and d.mains_policy not in MAINS_POLICIES:
            errors.append((d.id, "mains_needs_policy"))
        if d.role == "mains" and d.after_overload not in AFTER_OVERLOAD:
            errors.append((d.id, "bad_after_overload"))
    cyc = cycle(devices)
    if cyc:
        errors.append((cyc[0], "cycle"))
    return errors


def cycle(devices: Mapping[str, Device]) -> list[str]:
    """A dependency loop as the list of device ids on it, or [] when there is none."""
    WHITE, GREY, BLACK = 0, 1, 2
    colour = dict.fromkeys(devices, WHITE)
    stack: list[str] = []

    def visit(i: str) -> list[str]:
        colour[i] = GREY
        stack.append(i)
        for j in devices[i].edges():
            if j not in devices:
                continue
            if colour[j] == GREY:
                return stack[stack.index(j):]
            if colour[j] == WHITE:
                found = visit(j)
                if found:
                    return found
        stack.pop()
        colour[i] = BLACK
        return []

    for i in sorted(devices):
        if colour[i] == WHITE:
            found = visit(i)
            if found:
                return found
    return []


def followers(devices: Mapping[str, Device], device_id: str) -> list[str]:
    return sorted(d.id for d in devices.values() if d.follows == device_id)


def dependents(devices: Mapping[str, Device], device_id: str) -> set[str]:
    """Everything that must stop when this device stops: followers and devices that require it, recursively."""
    out: set[str] = set()
    todo = [device_id]
    while todo:
        i = todo.pop()
        for d in devices.values():
            if d.id not in out and (i in d.requires or d.follows == i):
                out.add(d.id)
                todo.append(d.id)
    return out


def requirements(devices: Mapping[str, Device], device_id: str) -> list[str]:
    """Everything that must be on before this device starts, requirements of requirements first."""
    order: list[str] = []

    def visit(i: str) -> None:
        for r in devices[i].requires:
            if r in devices and r not in order:
                visit(r)
                order.append(r)

    visit(device_id)
    return order


def start_order(devices: Mapping[str, Device], device_id: str) -> list[str]:
    """Requirements (deepest first), the device, then its followers (each with its own requirements first)."""
    order = requirements(devices, device_id) + [device_id]
    for f in followers(devices, device_id):
        order += [r for r in requirements(devices, f) if r not in order] + [f]
    return order


def stop_order(devices: Mapping[str, Device], device_id: str) -> list[str]:
    """Dependents first, those furthest from the device first, then the device itself."""
    deps = dependents(devices, device_id)

    def depth(i: str) -> int:  # longest chain from device_id to i
        d = devices[i]
        ups = [u for u in d.edges() if u == device_id or u in deps]
        return 1 + max((0 if u == device_id else depth(u)) for u in ups)

    return sorted(deps, key=lambda i: (-depth(i), i)) + [device_id]


def blocked(devices: Mapping[str, Device], device_id: str, on: Iterable[str]) -> list[str]:
    """The requirements (and leader) of a device that are not on: the watchdog stops a running device with any."""
    running = set(on)
    return [r for r in devices[device_id].edges() if r not in running]


def extra_power_w(devices: Mapping[str, Device], device_id: str, on: Iterable[str]) -> float:
    """What starting this device adds: its own power plus that of requirements and followers not running yet."""
    running = set(on)
    return sum(devices[i].power_w for i in start_order(devices, device_id) if i not in running)


def describe(devices: Mapping[str, Device], errors: Sequence[tuple[str, str]] = ()) -> dict[str, dict[str, Any]]:
    """The dependency graph by device name, for people: what each device needs, what needs it, and the order in which it
    is started and stopped (left out while the set has errors)."""
    name = {i: d.name for i, d in devices.items()}

    def names(ids: Iterable[str]) -> list[str]:
        return [name.get(i, f"(unknown {i})") for i in ids]

    ok = not errors
    out: dict[str, dict[str, Any]] = {}
    for i, d in sorted(devices.items(), key=lambda x: x[1].name):
        entry: dict[str, Any] = {"role": d.role, "entity": d.entity}
        if d.role == "load":
            entry["kind"] = d.kind
        if d.role == "mains":
            entry["policy"] = d.mains_policy
        if d.requires:
            entry["requires"] = names(d.requires)
        if d.follows:
            entry["follows"] = name.get(d.follows, f"(unknown {d.follows})")
        needed_by = sorted(x.name for x in devices.values() if i in x.requires)
        if needed_by:
            entry["required_by"] = needed_by
        fs = followers(devices, i)
        if fs:
            entry["followers"] = names(fs)
        if ok and (d.requires or fs or needed_by):
            entry["start_order"] = names(start_order(devices, i))
            entry["stop_order"] = names(stop_order(devices, i))
        out[d.name] = entry
    return out
