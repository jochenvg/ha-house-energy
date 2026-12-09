"""The battery planner: sizes the grid charge for the coming battery day and sets the battery's cutoff and charge power.

Needs the battery SOC role and the house load role (for the load profile). It sets `battery_grid_charge_cutoff` /
`battery_grid_charge_power` only when those roles are set. Once a day, shortly before midnight, it learns the forecast
correction (0.7 old + 0.3 actual / forecast).
"""

from __future__ import annotations

import logging
from datetime import timedelta

from homeassistant.util import dt as dt_util

from .controllers import Controller
from .logic import solar
from .logic.balance import iso

_LOGGER = logging.getLogger(__name__)


class SolarController(Controller):
    name = "solar"

    def __init__(self, engine, comfort, schedule_) -> None:  # noqa: ANN001
        super().__init__(engine)
        self.comfort, self.schedule = comfort, schedule_
        self.base: list[float] | None = None
        self.mean: list[float] | None = None
        self.profiles_at = 0.0
        self.correction: dict | None = None
        self.last_own = 0.0
        self.last_set = 0.0
        self.last_power_set = 0.0

    # ---- profiles
    def managed_power_ids(self) -> list[str]:
        """Power sensors of the managed loads, a shared meter once."""
        out: list[str] = []
        for d in self.e.devices.values():
            for x in (d.power_sensor, d.shared_power_sensor):
                if d.role == "load" and x and x not in out:
                    out.append(x)
        return out

    async def refresh_profiles(self, now: float) -> None:
        """Hourly: baseline (house load minus managed loads, median) and mean house load per local hour, last 7 days."""
        total = self.e.role("house_load_power")
        if not total or (self.base is not None and now - self.profiles_at < 3600):
            return
        end = dt_util.utc_from_timestamp(now)
        managed = self.managed_power_ids()
        stats = await self.e.statistics(end - timedelta(days=7), end, [total, *managed])
        if stats is None:
            return
        tz = dt_util.get_default_time_zone()
        self.base = solar.baseline_profile(stats, total, managed, tz)
        self.mean = solar.mean_profile(stats.get(total, []), tz)
        self.profiles_at = now

    # ---- plan
    def plan_inputs(self, now: float, load: list[float]) -> solar.PlanInputs:
        e, s, p = self.e, self.e.settings, self.e.p
        return solar.PlanInputs(
            now=now, tz=dt_util.get_default_time_zone(), load=load, soc=e.rnum("battery_soc"), site=e.pv_site(),
            capacity_kwh=e.battery_capacity_kwh(), eod_soc=e.rnum("battery_end_of_discharge",
                                                                  float(p.battery_end_of_discharge_pct)) or 0.0,
            max_power_kw=(e.rnum("battery_max_discharge_power", float(p.battery_max_discharge_kw) * 1000) or 0.0) / 1000,
            round_trip=s.num("battery_round_trip_efficiency"), price_offpeak=s.num("price_offpeak"),
            price_peak=s.num("price_peak"), price_surplus=s.num("price_surplus"),
            pv_confidence=s.num("solar_pv_confidence"), forecast_correction=s.num("solar_forecast_correction"),
            forecast_today_kwh=e.rnum("forecast_today"), forecast_tomorrow_kwh=e.rnum("forecast_tomorrow"),
            forecast_today_remaining_kwh=e.rnum("forecast_remaining"), min_target=s.num("solar_min_target_soc"),
            max_target=s.num("solar_max_target_soc"), day_start=int(p.day_start_hour), day_end=int(p.day_end_hour),
            inverter_eff=float(p.inverter_efficiency), clear_max=float(p.pv_clear_max),
            reserve_margin=float(p.battery_reserve_margin_pct))

    def step(self, now: float) -> None:
        if self.base is None or self.mean is None:
            return
        e, p = self.e, self.e.p
        local = self.local(now)
        day = solar.battery_day(local, int(p.day_start_hour)).isoformat()
        ann, who = solar.sum_announcements(day, {"comfort": self.comfort.attributes, "schedule": self.schedule.attributes})
        if who:
            load = [self.base[h] + ann[h] for h in range(24)]
            load_src = "baseline + " + ", ".join(who)
        else:
            load, load_src = self.mean, "7-day mean house load (no announcements)"
        pi = self.plan_inputs(now, load)
        target, info = solar.plan(pi)
        hours = range(int(p.day_start_hour), int(p.day_end_hour))
        info.update(load_source=load_src, baseline_day_kwh=round(sum(self.base[h] for h in hours), 1),
                    announced_day_kwh=round(sum(ann[h] for h in hours), 1))
        power = None
        if target is not None:
            power = solar.charge_power_w(local, target, info.get("soc_now") or 0, info.get("soc_expected_22h") or 0,
                                         pi.capacity_kwh, pi.round_trip ** 0.5, e.settings.num("solar_max_charge_power"),
                                         int(p.day_start_hour), int(p.day_end_hour), float(p.grid_charge_min_w))
        self.state = None if target is None else round(target)
        cut, pw = e.role("battery_grid_charge_cutoff"), e.role("battery_grid_charge_power")
        self.attributes = dict(info, charge_power_planned_w=power, cutoff_now=e.num(cut) if cut else None,
                               charge_power_now_w=e.num(pw) if pw else None, updated=iso(now),
                               forecast_correction=self.correction)

    def act(self, now: float) -> None:
        """The grid-charge cutoff (off by >= 1 %) and charge power (>= 50 W), each at most every interval."""
        a, e = self.attributes, self.e
        acting = e.acting(self.name)
        target, power = self.state, a.get("charge_power_planned_w")
        cut_id, pw_id = e.role("battery_grid_charge_cutoff"), e.role("battery_grid_charge_power")
        cut, pw = (e.num(cut_id) if cut_id else None), (e.num(pw_id) if pw_id else None)
        gap = float(e.p.battery_setting_interval_s)
        commanded = power_cmd = None
        if acting and target is not None and cut is not None and abs(cut - target) >= 1 and now - self.last_set >= gap:
            self.last_set = now
            self.hass.async_create_task(self.hass.services.async_call(
                cut_id.split(".")[0], "set_value", {"entity_id": cut_id, "value": target}, blocking=False))
            commanded = target
            _LOGGER.info("Solar: grid charge cutoff %s -> %s %% (%s)", cut, target, a.get("battery_day"))
        if acting and power is not None and pw is not None and abs(pw - power) >= 50 and now - self.last_power_set >= gap:
            self.last_power_set = now
            self.hass.async_create_task(self.hass.services.async_call(
                pw_id.split(".")[0], "set_value", {"entity_id": pw_id, "value": power}, blocking=False))
            power_cmd = power
            _LOGGER.info("Solar: grid charge power %s -> %s W", pw, power)
        if a:
            a.update(act=acting, commanded=commanded, charge_power_commanded=power_cmd)

    # ---- the daily forecast correction
    async def compute_correction(self, now: float) -> None:
        pv = self.e.role("pv_power")
        if not pv:
            return
        local = self.local(now)
        start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        stats = await self.e.statistics(dt_util.as_utc(start), dt_util.utc_from_timestamp(now), [pv])
        if stats is None:
            return
        actual = sum(float(r["mean"]) for r in stats.get(pv, []) if r.get("mean") is not None) / 1000
        old = self.e.settings.num("solar_forecast_correction")
        new = solar.updated_correction(old, actual, self.e.rnum("forecast_today"))
        self.correction = {"day": local.date().isoformat(), "actual_kwh": round(actual, 2), "old": old,
                           "would_set": None if new is None else round(new, 3)}

    def apply_correction(self) -> None:
        new = (self.correction or {}).get("would_set")
        if new is None:
            _LOGGER.info("Solar: forecast correction not updated (%s)", self.correction)
            return
        self.e.settings.set("solar_forecast_correction", new)
        _LOGGER.info("Solar: forecast correction %s -> %s (actual %s kWh)", self.correction["old"], new,
                     self.correction["actual_kwh"])
