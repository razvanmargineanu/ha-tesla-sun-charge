"""Tests for the pure control logic."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
import math

import pytest

from custom_components.tesla_sun_charge.control import (
    Action,
    CarState,
    Controller,
    Mode,
    Reason,
    Settings,
    SiteState,
    available_power,
    solar_controlled,
)

T0 = datetime(2026, 6, 1, 12, 0, 0)
MIN = timedelta(minutes=1)
WPA = 690.0  # 230 V x 3 phases


def car(car_id: str = "a", **kw) -> CarState:
    """An at-home, plugged-in, idle 3-phase car in Auto mode at 50 % SoC."""
    base = CarState(
        car_id=car_id,
        mode=Mode.AUTO,
        at_home=True,
        plugged_in=True,
        soc=50,
        charge_limit=80,
    )
    return replace(base, **kw)


def charging(c: CarState, amps: float) -> CarState:
    return replace(c, charging=True, actual_amps=amps)


SETTINGS = Settings(start_delay=2 * MIN, stop_delay=5 * MIN)
NO_DELAY = Settings(start_delay=timedelta(0), stop_delay=timedelta(0))


def one(ctl: Controller, now, site, c, s=SETTINGS):
    return ctl.decide(now, site, [c], s).decisions[0]


# ---------------------------------------------------------------- available power


@pytest.mark.parametrize(
    ("site", "cars", "settings", "expected"),
    [
        (SiteState(grid_w=-3000), [], Settings(), 3000),
        (SiteState(grid_w=500), [], Settings(), -500),
        (SiteState(grid_w=-3000), [], Settings(buffer_w=200), 2800),
        (SiteState(grid_w=-3000), [], Settings(buffer_w=-200), 3200),
        (SiteState(grid_w=-1000), [charging(car(), 6)], Settings(), 1000 + 6 * WPA),
        # Max-mode car's power is not handed back to the solar pool.
        (SiteState(grid_w=1000), [charging(car(mode=Mode.MAX), 16)], Settings(), -1000),
        # Auto car below min SoC charges from grid, not counted.
        (SiteState(grid_w=0), [charging(car(min_soc=60), 16)], Settings(), 0),
        # Battery charging is redirected to the car.
        (SiteState(grid_w=-500, battery_w=2000, battery_soc=80), [], Settings(), 2500),
        # Battery discharging is subtracted.
        (SiteState(grid_w=0, battery_w=-1500, battery_soc=80), [], Settings(), -1500),
        # Below min SoC: reserve for the battery.
        (
            SiteState(grid_w=-500, battery_w=2000, battery_soc=10),
            [],
            Settings(battery_min_soc=20, battery_reserve_w=1500),
            1000,
        ),
        # Below min SoC but the battery takes less than the reserve: keep only that.
        (
            SiteState(grid_w=-3000, battery_w=300, battery_soc=10),
            [],
            Settings(battery_min_soc=20, battery_reserve_w=1500),
            3000,
        ),
        # Below min SoC but the battery takes nothing (cold, offline): no reserve.
        (
            SiteState(grid_w=-3000, battery_w=0, battery_soc=10),
            [],
            Settings(battery_min_soc=20, battery_reserve_w=1500),
            3000,
        ),
        # SoC unknown: no reserve.
        (
            SiteState(grid_w=-500, battery_w=2000),
            [],
            Settings(battery_min_soc=20, battery_reserve_w=1500),
            2500,
        ),
    ],
)
def test_available_power(site, cars, settings, expected) -> None:
    assert available_power(site, cars, settings) == pytest.approx(expected)


def test_available_power_unknown_grid() -> None:
    assert available_power(SiteState(grid_w=None), [], Settings()) is None


def test_available_power_with_daytime_discharge() -> None:
    site = SiteState(grid_w=0, battery_w=-3000, battery_soc=60)
    s = Settings(battery_max_discharge_w=3000)
    assert available_power(site, [], s, battery_discharge_active=True) == 0


def test_solar_controlled() -> None:
    assert solar_controlled(car())
    assert not solar_controlled(car(mode=Mode.MAX))
    assert not solar_controlled(car(min_soc=60))
    assert solar_controlled(car(soc=None, min_soc=60))


# ---------------------------------------------------------------- start / stop


def test_start_requires_delay() -> None:
    ctl = Controller()
    site = SiteState(grid_w=-5000)  # 7.2 A worth
    assert one(ctl, T0, site, car()).reason == Reason.WAITING_TO_START
    assert one(ctl, T0 + MIN, site, car()).action == Action.NONE
    d = one(ctl, T0 + 2 * MIN, site, car())
    assert (d.action, d.amps, d.reason) == (Action.CHARGE, 7, Reason.SOLAR)


def test_start_timer_resets_on_dip() -> None:
    ctl = Controller()
    one(ctl, T0, SiteState(grid_w=-5000), car())
    assert one(ctl, T0 + MIN, SiteState(grid_w=-1000), car()).reason == Reason.NOT_ENOUGH_SOLAR
    assert one(ctl, T0 + 2 * MIN, SiteState(grid_w=-5000), car()).action == Action.NONE
    assert one(ctl, T0 + 4 * MIN, SiteState(grid_w=-5000), car()).action == Action.CHARGE


def test_switch_on_current_above_minimum() -> None:
    ctl = Controller()
    c = car(switch_on_amps=8)
    # 7 A of surplus is above min (6) but below switch-on (8).
    assert one(ctl, T0, SiteState(grid_w=-7 * WPA), c, NO_DELAY).reason == Reason.NOT_ENOUGH_SOLAR
    d = one(ctl, T0, SiteState(grid_w=-8 * WPA), c, NO_DELAY)
    assert (d.action, d.amps) == (Action.CHARGE, 8)


@pytest.mark.parametrize(
    ("grid_w", "amps", "expected"),
    [
        (-1380, 8, 10),  # more surplus raises
        (690, 10, 9),  # import lowers
        (-20000, 16, 16),  # capped at max
        (0, 6, 6),  # exactly min
        (-689, 6, 6),  # floors, never rounds up
    ],
)
def test_charging_adjusts_amps(grid_w, amps, expected) -> None:
    d = one(Controller(), T0, SiteState(grid_w=grid_w), charging(car(), amps))
    assert (d.action, d.amps, d.reason) == (Action.CHARGE, expected, Reason.SOLAR)


def test_stop_after_delay_holds_minimum_meanwhile() -> None:
    ctl = Controller()
    c = charging(car(), 6)
    site = SiteState(grid_w=2000)  # 4140 - 2000 = 2140 W -> 3 A
    d = one(ctl, T0, site, c)
    assert (d.action, d.amps, d.reason) == (Action.CHARGE, 6, Reason.WAITING_TO_STOP)
    assert one(ctl, T0 + 4 * MIN, site, c).action == Action.CHARGE
    d = one(ctl, T0 + 5 * MIN, site, c)
    assert (d.action, d.reason) == (Action.STOP, Reason.NOT_ENOUGH_SOLAR)


def test_stop_timer_resets_when_surplus_returns() -> None:
    ctl = Controller()
    c = charging(car(), 6)
    one(ctl, T0, SiteState(grid_w=2000), c)
    one(ctl, T0 + 4 * MIN, SiteState(grid_w=0), c)
    assert one(ctl, T0 + 6 * MIN, SiteState(grid_w=2000), c).action == Action.CHARGE


def test_switch_off_below_minimum_holds_minimum() -> None:
    ctl = Controller()
    c = charging(car(switch_off_amps=3), 6)
    # 4 A worth available (below min 6, above switch-off 3).
    site = SiteState(grid_w=6 * WPA - 4 * WPA)
    d = one(ctl, T0 + 10 * MIN, site, c)
    assert (d.action, d.amps, d.reason) == (Action.CHARGE, 6, Reason.HOLDING_MINIMUM)


def test_grid_unavailable() -> None:
    ctl = Controller()
    assert one(ctl, T0, SiteState(grid_w=None), car()).reason == Reason.GRID_DATA_UNAVAILABLE
    c = charging(car(), 10)
    d = one(ctl, T0, SiteState(grid_w=None), c)
    assert (d.action, d.amps) == (Action.CHARGE, 6)  # drop to minimum
    d = one(ctl, T0 + 5 * MIN, SiteState(grid_w=None), c)
    assert (d.action, d.reason) == (Action.STOP, Reason.GRID_DATA_UNAVAILABLE)


def test_measured_voltage_used() -> None:
    c = charging(car(voltage=240), 6)  # 720 W per amp
    d = one(Controller(), T0, SiteState(grid_w=-720), c)
    assert d.amps == 7


def test_implausible_voltage_ignored() -> None:
    assert car(voltage=1).watts_per_amp == WPA
    assert car(voltage=None).watts_per_amp == WPA


# ---------------------------------------------------------------- modes & eligibility


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"mode": Mode.MANUAL}, Reason.MODE_MANUAL),
        ({"at_home": False}, Reason.NOT_HOME),
        ({"plugged_in": False}, Reason.NOT_PLUGGED_IN),
        ({"soc": 78, "charge_limit": 80}, Reason.CHARGE_LIMIT_REACHED),
    ],
)
def test_ineligible(changes, reason) -> None:
    d = one(Controller(), T0, SiteState(grid_w=-10000), car(**changes))
    assert (d.action, d.reason) == (Action.NONE, reason)


def test_charge_limit_hysteresis_boundary() -> None:
    # 77 = 80 - 3 -> allowed to start
    d = one(Controller(), T0, SiteState(grid_w=-10000), car(soc=77), NO_DELAY)
    assert d.action == Action.CHARGE


def test_charge_limit_does_not_stop_running_charge() -> None:
    d = one(Controller(), T0, SiteState(grid_w=-10000), charging(car(soc=79), 10))
    assert d.action == Action.CHARGE


def test_mode_off_stops_charging() -> None:
    ctl = Controller()
    assert one(ctl, T0, SiteState(grid_w=0), charging(car(mode=Mode.OFF), 10)).action == Action.STOP
    assert one(ctl, T0, SiteState(grid_w=0), car(mode=Mode.OFF)).action == Action.NONE


def test_max_mode() -> None:
    d = one(Controller(), T0, SiteState(grid_w=3000), car(mode=Mode.MAX))
    assert (d.action, d.amps, d.reason) == (Action.CHARGE, 16, Reason.MAX_MODE)


def test_max_mode_works_without_grid_data() -> None:
    d = one(Controller(), T0, SiteState(grid_w=None), car(mode=Mode.MAX))
    assert d.action == Action.CHARGE


def test_min_soc_charges_full_speed() -> None:
    d = one(Controller(), T0, SiteState(grid_w=3000), car(min_soc=60, soc=40))
    assert (d.action, d.amps, d.reason) == (Action.CHARGE, 16, Reason.BELOW_MIN_SOC)


def test_max_soc_stops() -> None:
    ctl = Controller()
    d = one(ctl, T0, SiteState(grid_w=-10000), charging(car(max_soc=50), 10))
    assert (d.action, d.reason) == (Action.STOP, Reason.MAX_SOC_REACHED)
    d = one(ctl, T0, SiteState(grid_w=-10000), car(max_soc=50))
    assert (d.action, d.reason) == (Action.NONE, Reason.MAX_SOC_REACHED)


# ---------------------------------------------------------------- several cars


def test_priority_allocation_and_order() -> None:
    a = car("a", priority=2)
    b = car("b", priority=1)
    res = Controller().decide(T0, SiteState(grid_w=-10 * WPA), [a, b], NO_DELAY)
    assert [d.car_id for d in res.decisions] == ["a", "b"]  # input order kept
    assert (res.decisions[1].action, res.decisions[1].amps) == (Action.CHARGE, 10)
    assert res.decisions[0].action == Action.NONE


def test_surplus_split() -> None:
    a = car("a", priority=1)
    b = car("b", priority=2)
    res = Controller().decide(T0, SiteState(grid_w=-22 * WPA), [a, b], NO_DELAY)
    assert [d.amps for d in res.decisions] == [16, 6]


def test_pending_start_reserves_power() -> None:
    a = car("a", priority=1)
    b = car("b", priority=2, min_amps=1)
    res = Controller().decide(T0, SiteState(grid_w=-5000), [a, b], SETTINGS)
    assert res.decisions[0].reason == Reason.WAITING_TO_START
    # a reserved 6 A; 1.2 A left for b, which must also wait.
    assert res.decisions[1].reason == Reason.WAITING_TO_START


def test_removed_car_timers_forgotten() -> None:
    ctl = Controller()
    ctl.decide(T0, SiteState(grid_w=-5000), [car("a")], SETTINGS)
    ctl.decide(T0 + MIN, SiteState(grid_w=-5000), [car("b")], SETTINGS)
    # "a" returns: its start timer starts over.
    res = ctl.decide(T0 + 2 * MIN, SiteState(grid_w=-5000), [car("a")], SETTINGS)
    assert res.decisions[0].reason == Reason.WAITING_TO_START


# ---------------------------------------------------------------- daytime battery discharge


def test_daytime_discharge_hysteresis() -> None:
    ctl = Controller()
    s = Settings(battery_min_soc=20, battery_discharge_to_cars=True, battery_max_discharge_w=3000)

    def run(soc, day=True):
        site = SiteState(grid_w=0, battery_w=0, battery_soc=soc, is_daytime=day)
        return ctl.decide(T0, site, [], s).battery_discharge_active

    assert not run(25)  # not 10 points above min yet
    assert run(31)  # starts
    assert run(25)  # keeps going above min
    assert not run(20)  # stops at min
    assert not run(25)  # needs > 30 again
    assert run(35)
    assert not run(35, day=False)  # never at night


def test_daytime_discharge_disabled() -> None:
    s = Settings(battery_min_soc=20, battery_discharge_to_cars=False, battery_max_discharge_w=3000)
    site = SiteState(grid_w=0, battery_w=0, battery_soc=90, is_daytime=True)
    res = Controller().decide(T0, site, [], s)
    assert not res.battery_discharge_active
    assert res.available_w == 0


def test_daytime_discharge_starts_car() -> None:
    s = Settings(
        battery_min_soc=20,
        battery_discharge_to_cars=True,
        battery_max_discharge_w=6 * WPA,
        start_delay=timedelta(0),
    )
    site = SiteState(grid_w=0, battery_w=0, battery_soc=80, is_daytime=True)
    d = Controller().decide(T0, site, [car()], s).decisions[0]
    assert (d.action, d.amps) == (Action.CHARGE, 6)


def test_power_breakdown_adds_up() -> None:
    from custom_components.tesla_sun_charge.control import power_breakdown

    s = Settings(
        buffer_w=300,
        battery_min_soc=20,
        battery_reserve_w=1000,
        battery_discharge_to_cars=False,
        battery_max_discharge_w=0,
        start_delay=timedelta(minutes=5),
        stop_delay=timedelta(minutes=5),
    )
    site = SiteState(grid_w=1012, battery_w=2000, battery_soc=19)
    parts = power_breakdown(site, [], s)
    assert parts == {
        "grid_export": -1012,
        "solar_cars_charging": 0,
        "battery_charging": 2000,
        "battery_reserve": -1000,
        "buffer": -300,
    }
    assert sum(parts.values()) == -312


def test_offline_battery_is_neither_reserved_nor_discharged() -> None:
    from custom_components.tesla_sun_charge.control import power_breakdown

    s = Settings(
        battery_min_soc=0,
        battery_reserve_w=500,
        battery_discharge_to_cars=True,
        battery_max_discharge_w=1500,
    )
    site = SiteState(grid_w=-3000, battery_w=0, battery_soc=19, is_daytime=True, battery_offline=True)
    result = Controller().decide(T0, site, [], s)
    assert result.battery_discharge_active is False
    assert power_breakdown(site, [], s) == {"grid_export": 3000, "solar_cars_charging": 0, "buffer": 0}
    # Same battery online: its 1.5 kW is counted.
    online = SiteState(grid_w=-3000, battery_w=0, battery_soc=19, is_daytime=True)
    assert Controller().decide(T0, online, [], s).available_w == 4500


FUSE = Settings(main_fuse_a=25, house_phases=3)


def test_fuse_headroom_even_spread() -> None:
    from custom_components.tesla_sun_charge.control import fuse_headroom

    # Importing 6.9 kW on 3 x 230 V = 10 A per phase; 25 - 2 margin - 10 = 13 A.
    assert fuse_headroom(SiteState(grid_w=6900), [], FUSE) == pytest.approx(13)
    # Exporting: the full fuse minus margin.
    assert fuse_headroom(SiteState(grid_w=-3000), [], FUSE) == pytest.approx(23)
    # A charging car's own draw is not counted as house load.
    c = charging(car(), 10)
    assert fuse_headroom(SiteState(grid_w=6900 + c.power_w), [c], FUSE) == pytest.approx(13)
    # No fuse set: no limit.
    assert fuse_headroom(SiteState(grid_w=6900), [], Settings()) is None
    # Grid unknown: only the fuse itself.
    assert fuse_headroom(SiteState(grid_w=None), [], FUSE) == pytest.approx(23)


def test_fuse_headroom_uses_worst_phase() -> None:
    from custom_components.tesla_sun_charge.control import fuse_headroom

    # L1 carries 4.6 kW (20 A) while the others export: L1 decides.
    site = SiteState(grid_w=2000, phase_w=(4600, -1300, -1300))
    assert fuse_headroom(site, [], FUSE) == pytest.approx(3)
    # The car charging at 8 A is on that phase: its own current is given back.
    c = charging(car(phases=1), 8)
    assert fuse_headroom(site, [c], FUSE) == pytest.approx(11)


def test_fuse_caps_and_pauses() -> None:
    max_car = car(mode=Mode.MAX, max_amps=16)
    # House import 9.2 kW = 13.3 A per phase: 25 - 2 - 13.3 = 9.7 A left -> 9 A.
    d = Controller().decide(T0, SiteState(grid_w=9200), [max_car], FUSE).decisions[0]
    assert (d.action, d.amps, d.fuse_capped) == (Action.CHARGE, 9, True)
    # 13.8 kW import = 20 A per phase: 3 A left, under the 6 A minimum -> stop.
    charging_car = charging(car(mode=Mode.MAX, max_amps=16), 6)
    site = SiteState(grid_w=13800 + charging_car.power_w)
    d = Controller().decide(T0, site, [charging_car], FUSE).decisions[0]
    assert (d.action, d.reason) == (Action.STOP, Reason.FUSE_LIMIT)


def test_two_phase_and_split_phase_power() -> None:
    assert car(phases=2).watts_per_amp == pytest.approx(460)
    # North America: one "phase" at 240 V across two legs.
    assert car(phases=1, default_voltage=240).watts_per_amp == pytest.approx(240)


def test_grid_top_up_starts_and_holds_minimum() -> None:
    # 3-phase car: minimum 6 A = 4140 W. Surplus 2.6 kW, top-up 2 kW: starts at 6 A.
    s = Settings(grid_top_up_w=2000, start_delay=timedelta(0), stop_delay=timedelta(minutes=5))
    ctrl = Controller()
    d = ctrl.decide(T0, SiteState(grid_w=-2600), [car()], s).decisions[0]
    assert (d.action, d.reason, d.amps) == (Action.CHARGE, Reason.GRID_TOP_UP, 6)
    # Surplus 2 kW is more than 2 kW short of the minimum: no start.
    d = ctrl.decide(T0, SiteState(grid_w=-2000), [car("b")], s).decisions[0]
    assert (d.action, d.reason) == (Action.NONE, Reason.NOT_ENOUGH_SOLAR)
    assert d.needed_w == pytest.approx(4140 - 2000)
    # Charging at 6 A, the house takes more: grid import of 1.5 kW is within the top-up.
    c = charging(car(), 6)
    d = ctrl.decide(T0, SiteState(grid_w=1500), [c], s).decisions[0]
    assert (d.action, d.reason, d.amps) == (Action.CHARGE, Reason.GRID_TOP_UP, 6)
    # Plenty of sun: follows the surplus exactly, no extra import.
    d = ctrl.decide(T0, SiteState(grid_w=-3000), [c], s).decisions[0]
    assert (d.reason, d.amps) == (Reason.SOLAR, math.floor((3000 + c.power_w) / c.watts_per_amp))


def test_no_top_up_by_default() -> None:
    d = Controller().decide(T0, SiteState(grid_w=-2600), [car()], Settings(start_delay=timedelta(0))).decisions[0]
    assert d.reason == Reason.NOT_ENOUGH_SOLAR


def test_cars_take_turns() -> None:
    from custom_components.tesla_sun_charge.control import Sharing

    # 5 kW of sun: enough for one car at 6-7 A, not for two.
    s = Settings(
        sharing=Sharing.TURNS,
        turn_length=timedelta(minutes=60),
        start_delay=timedelta(0),
        stop_delay=timedelta(0),
    )
    ctrl = Controller()
    a, b = car("a"), car("b")
    r = ctrl.decide(T0, SiteState(grid_w=-5000), [a, b], s)
    da, db = r.decisions
    assert da.action == Action.CHARGE and da.turn_car_id == "a"
    assert (db.action, db.reason) == (Action.NONE, Reason.WAITING_FOR_TURN)
    assert db.until == T0 + timedelta(minutes=60)

    # 61 minutes later it's b's turn: b starts, a (charging) is stopped.
    t = T0 + timedelta(minutes=61)
    a_on = charging(car("a"), 7)
    r = ctrl.decide(t, SiteState(grid_w=-5000 + a_on.power_w), [a_on, b], s)
    da, db = r.decisions
    assert db.action == Action.CHARGE and db.turn_car_id == "b"
    assert da.action == Action.STOP

    # Plenty of sun (b takes its 16 A = 11 kW, 9 kW left): both charge at once.
    r = ctrl.decide(t, SiteState(grid_w=-20000), [a, b], s)
    assert [d.action for d in r.decisions] == [Action.CHARGE, Action.CHARGE]


def test_turns_only_between_cars_that_want_sun() -> None:
    from custom_components.tesla_sun_charge.control import Sharing

    s = Settings(sharing=Sharing.TURNS, start_delay=timedelta(0))
    full = car("b", soc=85, max_soc=80)  # reached its solar maximum: not waiting
    r = Controller().decide(T0, SiteState(grid_w=-5000), [car("a"), full], s)
    assert r.decisions[0].turn_car_id is None  # only one car wants sun: no turns
