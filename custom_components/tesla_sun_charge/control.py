"""Real-time charging decisions.

Pure logic: no Home Assistant imports, no I/O, no clock. The caller passes the
current time, the site readings, the settings and every car's state, and gets
back what each car should do. Keeping it pure makes it fully unit-testable.

Sign conventions used here (the HA layer converts to these):
- grid_w: positive = importing from the grid, negative = exporting.
- battery_w: positive = home battery charging, negative = discharging.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
import math

DEFAULT_VOLTAGE = 230.0
MIN_PLAUSIBLE_VOLTAGE = 70.0
CHARGE_LIMIT_HYSTERESIS = 3  # percentage points below the car's own limit
DAYTIME_DISCHARGE_START_MARGIN = 10  # SoC points above min SoC to start
FUSE_MARGIN_A = 2.0  # stay this far under the main fuse


class Sharing(StrEnum):
    """How cars on different chargers share a surplus too small for all of them."""

    PRIORITY = "priority"  # the car with the lowest priority number first
    TURNS = "turns"  # take turns, each for the turn length


class Mode(StrEnum):
    """Charging mode of a car."""

    OFF = "off"  # never charge; stop if charging
    MANUAL = "manual"  # hands off
    AUTO = "auto"  # solar surplus + min/max SoC
    MAX = "max"  # maximum current now


class Action(StrEnum):
    """What the caller should do with a car."""

    NONE = "none"  # leave as is
    CHARGE = "charge"  # charge with Decision.amps
    STOP = "stop"  # stop charging


class Reason(StrEnum):
    """Why a decision was made (shown to the user)."""

    MODE_OFF = "mode_off"
    MODE_MANUAL = "mode_manual"
    NOT_HOME = "not_home"
    NOT_PLUGGED_IN = "not_plugged_in"
    CHARGE_LIMIT_REACHED = "charge_limit_reached"
    MAX_MODE = "max_mode"
    BELOW_MIN_SOC = "below_min_soc"
    MAX_SOC_REACHED = "max_soc_reached"
    SOLAR = "solar"
    HOLDING_MINIMUM = "holding_minimum"
    GRID_TOP_UP = "grid_top_up"
    WAITING_TO_STOP = "waiting_to_stop"
    WAITING_TO_START = "waiting_to_start"
    NOT_ENOUGH_SOLAR = "not_enough_solar"
    GRID_DATA_UNAVAILABLE = "grid_data_unavailable"
    FUSE_LIMIT = "fuse_limit"
    WAITING_FOR_TURN = "waiting_for_turn"


@dataclass(frozen=True)
class SiteState:
    """Household readings. None means unknown or stale."""

    grid_w: float | None
    battery_w: float | None = None
    battery_soc: float | None = None
    is_daytime: bool = False
    # The inverter sees no battery (0 V): it can neither charge nor discharge.
    battery_offline: bool = False
    battery_temp_c: float | None = None
    # Grid power per phase (same sign as grid_w), if the meter reports it.
    phase_w: tuple[float, ...] | None = None


@dataclass(frozen=True)
class Settings:
    """Site-wide tuning values."""

    buffer_w: float = 0.0
    battery_min_soc: float = 0.0
    battery_reserve_w: float = 0.0
    battery_discharge_to_cars: bool = False
    battery_max_discharge_w: float = 0.0
    start_delay: timedelta = timedelta(minutes=5)
    stop_delay: timedelta = timedelta(minutes=5)
    # Grid power allowed to fill the gap up to a car's minimum current, so
    # surplus that is too small for the car isn't exported.
    grid_top_up_w: float = 0.0
    sharing: Sharing = Sharing.PRIORITY
    turn_length: timedelta = timedelta(minutes=60)
    # The grid connection: the most current per phase the house may draw.
    main_fuse_a: float | None = None
    house_phases: int = 3
    voltage: float = DEFAULT_VOLTAGE


@dataclass(frozen=True)
class CarState:
    """The controller's view of one car."""

    car_id: str
    mode: Mode = Mode.MANUAL
    priority: int = 1  # lower number = served first
    min_soc: float = 0.0
    max_soc: float = 100.0
    min_amps: int = 6
    max_amps: int = 16
    phases: int = 3
    switch_on_amps: int | None = None  # default: min_amps
    switch_off_amps: int | None = None  # default: min_amps

    at_home: bool = False
    plugged_in: bool = False
    charging: bool = False
    soc: float | None = None
    charge_limit: float | None = None
    actual_amps: float = 0.0
    voltage: float | None = None  # measured; implausible values are ignored
    default_voltage: float = DEFAULT_VOLTAGE  # used when there is no plausible measurement

    @property
    def effective_voltage(self) -> float:
        """Measured voltage if plausible, otherwise the default."""
        if self.voltage is not None and self.voltage > MIN_PLAUSIBLE_VOLTAGE:
            return self.voltage
        return self.default_voltage

    @property
    def watts_per_amp(self) -> float:
        """Charging power for one amp."""
        return self.effective_voltage * max(self.phases, 1)

    @property
    def power_w(self) -> float:
        """Approximate power the car draws now."""
        return self.actual_amps * self.watts_per_amp if self.charging else 0.0


@dataclass(frozen=True)
class Decision:
    """Desired state for one car."""

    car_id: str
    action: Action
    reason: Reason
    amps: int = 0
    # Context for explaining the decision to the user.
    available_w: float | None = None  # power this car could use (after higher priorities)
    needed_w: float | None = None  # power needed to start or keep charging
    until: datetime | None = None  # when a pending start or stop happens
    fuse_free_a: float | None = None  # current the main fuse still allows for this car
    fuse_capped: bool = False  # amps were lowered to stay under the main fuse
    turn_car_id: str | None = None  # whose turn it is, when cars take turns


@dataclass
class _Timers:
    enough_since: datetime | None = None
    too_little_since: datetime | None = None


@dataclass
class Result:
    """Output of one control cycle."""

    available_w: float | None
    decisions: list[Decision]
    battery_discharge_active: bool
    breakdown: dict[str, float] | None = None
    fuse_free_a: float | None = None  # current the main fuse allows for all cars together


def wants_solar(car: CarState) -> bool:
    """True if the car would charge from the surplus if it got enough of it."""
    if not (car.at_home and car.plugged_in and solar_controlled(car)):
        return False
    if car.soc is not None and car.soc >= car.max_soc:
        return False
    return not (
        not car.charging
        and car.soc is not None
        and car.charge_limit is not None
        and car.soc > car.charge_limit - CHARGE_LIMIT_HYSTERESIS
    )


def solar_controlled(car: CarState) -> bool:
    """True if the car's current follows the solar surplus."""
    if car.mode != Mode.AUTO:
        return False
    return car.soc is None or car.soc >= car.min_soc


def power_breakdown(
    site: SiteState,
    cars: list[CarState],
    settings: Settings,
    battery_discharge_active: bool = False,
) -> dict[str, float] | None:
    """The parts that add up to the available power, or None if unknown."""
    if site.grid_w is None:
        return None
    parts = {
        "grid_export": -site.grid_w,
        "solar_cars_charging": sum(c.power_w for c in cars if c.charging and solar_controlled(c)),
    }
    if site.battery_w is not None and not site.battery_offline:
        # Power going into the battery may go to the car instead; power
        # coming out of it must not be counted for the car.
        parts["battery_charging"] = site.battery_w
        if site.battery_soc is not None and site.battery_soc < settings.battery_min_soc:
            # Keep the reserve only for what the battery is really taking. A
            # cold, full-current-limited or offline battery takes nothing, and
            # holding power back for it would just export it.
            parts["battery_reserve"] = -min(settings.battery_reserve_w, max(site.battery_w, 0.0)) or 0.0
        if battery_discharge_active:
            parts["battery_discharge_to_cars"] = settings.battery_max_discharge_w
    parts["buffer"] = -settings.buffer_w
    return parts


def available_power(
    site: SiteState,
    cars: list[CarState],
    settings: Settings,
    battery_discharge_active: bool = False,
) -> float | None:
    """Power that may be handed to solar-controlled cars, or None if unknown."""
    parts = power_breakdown(site, cars, settings, battery_discharge_active)
    return None if parts is None else sum(parts.values())


def fuse_headroom(site: SiteState, cars: list[CarState], settings: Settings) -> float | None:
    """Current (A per phase) the cars may draw in total without tripping the main fuse.

    None if no main fuse is set. Without grid data only the fuse itself counts.
    With per-phase readings the most loaded phase decides; that is safe whatever
    phase a car is on, assuming the cars charge on the same phases. Otherwise the
    house's import (without the cars) is assumed to be spread evenly.
    """
    if not settings.main_fuse_a:
        return None
    limit = settings.main_fuse_a - FUSE_MARGIN_A
    if site.grid_w is None:
        return max(limit, 0.0)
    car_a = sum(c.actual_amps for c in cars if c.charging)
    if site.phase_w:
        worst = max(site.phase_w) / settings.voltage
        return max(limit - worst + car_a, 0.0)
    car_w = sum(c.power_w for c in cars)
    house_a = max(site.grid_w - car_w, 0.0) / (settings.voltage * max(settings.house_phases, 1))
    return max(limit - house_a, 0.0)


class Controller:
    """Keeps the hysteresis state between cycles."""

    def __init__(self) -> None:
        self._timers: dict[str, _Timers] = {}
        self._battery_discharge_active = False
        self._turn: str | None = None  # car whose turn it is
        self._turn_since: datetime | None = None
        self._last_turn: dict[str, datetime] = {}  # when each car's last turn ended

    def _update_turn(self, now: datetime, cars: list[CarState], settings: Settings) -> str | None:
        """Whose turn it is, or None when cars don't take turns right now."""
        waiting = sorted(c.car_id for c in cars if wants_solar(c))
        if settings.sharing != Sharing.TURNS or len(waiting) < 2:
            self._turn = self._turn_since = None
            return None

        def longest_waiting(ids: list[str]) -> str:
            return min(ids, key=lambda i: (self._last_turn.get(i, datetime.min), i))

        if self._turn not in waiting or self._turn_since is None:
            self._turn, self._turn_since = longest_waiting(waiting), now
        elif now - self._turn_since >= settings.turn_length:
            self._last_turn[self._turn] = now
            self._turn = longest_waiting([i for i in waiting if i != self._turn])
            self._turn_since = now
        return self._turn

    def _update_battery_discharge(self, site: SiteState, settings: Settings) -> bool:
        """Daytime discharge: on above min+10, off at min SoC, never at night."""
        if (
            not settings.battery_discharge_to_cars
            or not site.is_daytime
            or site.battery_soc is None
            or site.battery_offline
            or settings.battery_max_discharge_w <= 0
        ) or site.battery_soc <= settings.battery_min_soc:
            self._battery_discharge_active = False
        elif site.battery_soc > settings.battery_min_soc + DAYTIME_DISCHARGE_START_MARGIN:
            self._battery_discharge_active = True
        return self._battery_discharge_active

    def decide(
        self,
        now: datetime,
        site: SiteState,
        cars: list[CarState],
        settings: Settings,
    ) -> Result:
        """Compute the desired state of every car."""
        discharge = self._update_battery_discharge(site, settings)
        breakdown = power_breakdown(site, cars, settings, discharge)
        avail = None if breakdown is None else sum(breakdown.values())

        fuse = fuse_headroom(site, cars, settings)
        turn = self._update_turn(now, cars, settings)
        if turn is None:
            order = sorted(cars, key=lambda c: (c.priority, not c.charging, c.car_id))
        else:
            # The car whose turn it is first, then the others by how long they have waited.
            order = sorted(
                cars,
                key=lambda c: (c.car_id != turn, self._last_turn.get(c.car_id, datetime.min), c.car_id),
            )
        by_id: dict[str, Decision] = {}
        remaining = avail
        fuse_left = fuse
        for car in order:
            timers = self._timers.setdefault(car.car_id, _Timers())
            decision, used = self._decide_car(now, car, remaining, settings, timers)
            decision = replace(decision, available_w=remaining, turn_car_id=turn)
            if (
                turn is not None
                and car.car_id != turn
                and wants_solar(car)
                and decision.action != Action.CHARGE
                and decision.reason == Reason.NOT_ENOUGH_SOLAR
            ):
                until = self._turn_since + settings.turn_length if self._turn_since else None
                decision = replace(decision, reason=Reason.WAITING_FOR_TURN, until=until)
            if fuse_left is not None:
                decision = _cap_to_fuse(decision, car, fuse_left)
                if decision.action == Action.CHARGE:
                    fuse_left -= decision.amps
                    used = min(used, decision.amps * car.watts_per_amp)
            if remaining is not None:
                remaining -= used
            by_id[car.car_id] = decision

        # Forget timers of cars that no longer exist.
        for car_id in list(self._timers):
            if car_id not in by_id:
                del self._timers[car_id]
        for car_id in list(self._last_turn):
            if car_id not in by_id:
                del self._last_turn[car_id]

        return Result(
            available_w=avail,
            decisions=[by_id[c.car_id] for c in cars],
            battery_discharge_active=discharge,
            breakdown=breakdown,
            fuse_free_a=fuse,
        )

    def _decide_car(
        self,
        now: datetime,
        car: CarState,
        avail: float | None,
        settings: Settings,
        timers: _Timers,
    ) -> tuple[Decision, float]:
        """Decide one car. Returns the decision and the power it claims."""

        def done(action: Action, reason: Reason, amps: int = 0) -> tuple[Decision, float]:
            if action != Action.CHARGE or not solar_controlled(car):
                timers.enough_since = None
                timers.too_little_since = None
            return Decision(car.car_id, action, reason, amps), 0.0

        if car.mode == Mode.MANUAL:
            return done(Action.NONE, Reason.MODE_MANUAL)
        if car.mode == Mode.OFF:
            action = Action.STOP if car.charging else Action.NONE
            return done(action, Reason.MODE_OFF)
        if not car.at_home:
            return done(Action.NONE, Reason.NOT_HOME)
        if not car.plugged_in:
            return done(Action.NONE, Reason.NOT_PLUGGED_IN)
        if (
            not car.charging
            and car.soc is not None
            and car.charge_limit is not None
            and car.soc > car.charge_limit - CHARGE_LIMIT_HYSTERESIS
        ):
            return done(Action.NONE, Reason.CHARGE_LIMIT_REACHED)

        if car.mode == Mode.MAX:
            return done(Action.CHARGE, Reason.MAX_MODE, car.max_amps)

        # Mode.AUTO
        if car.soc is not None and car.soc < car.min_soc:
            return done(Action.CHARGE, Reason.BELOW_MIN_SOC, car.max_amps)
        if car.soc is not None and car.soc >= car.max_soc:
            action = Action.STOP if car.charging else Action.NONE
            return done(action, Reason.MAX_SOC_REACHED)
        return self._decide_solar(now, car, avail, settings, timers)

    def _decide_solar(
        self,
        now: datetime,
        car: CarState,
        avail: float | None,
        settings: Settings,
        timers: _Timers,
    ) -> tuple[Decision, float]:
        wpa = car.watts_per_amp
        top_up = max(settings.grid_top_up_w, 0.0)
        # The grid top-up lowers the surplus needed to start or keep the minimum.
        on_w = max((car.switch_on_amps or car.min_amps) * wpa - top_up, 0.0)
        off_w = max((car.switch_off_amps or car.min_amps) * wpa - top_up, 0.0)
        min_w = car.min_amps * wpa

        if car.charging:
            timers.enough_since = None
            if avail is not None:
                amps = min(math.floor(avail / wpa), car.max_amps)
                if amps >= car.min_amps:
                    timers.too_little_since = None
                    return Decision(car.car_id, Action.CHARGE, Reason.SOLAR, amps), amps * wpa
                if avail >= off_w:
                    # Switch-off current below minimum, or the grid top-up
                    # covers the gap: keep the minimum.
                    timers.too_little_since = None
                    reason = Reason.GRID_TOP_UP if top_up > 0 else Reason.HOLDING_MINIMUM
                    return (
                        Decision(car.car_id, Action.CHARGE, reason, car.min_amps, needed_w=off_w),
                        min_w,
                    )
            if timers.too_little_since is None:
                timers.too_little_since = now
            if now - timers.too_little_since >= settings.stop_delay:
                timers.too_little_since = None
                reason = Reason.GRID_DATA_UNAVAILABLE if avail is None else Reason.NOT_ENOUGH_SOLAR
                return Decision(car.car_id, Action.STOP, reason, needed_w=off_w), 0.0
            until = timers.too_little_since + settings.stop_delay
            return (
                Decision(car.car_id, Action.CHARGE, Reason.WAITING_TO_STOP, car.min_amps, needed_w=off_w, until=until),
                min_w,
            )

        timers.too_little_since = None
        if avail is None:
            timers.enough_since = None
            return Decision(car.car_id, Action.NONE, Reason.GRID_DATA_UNAVAILABLE), 0.0
        start_w = max(on_w, min_w - top_up)
        if avail < start_w:
            timers.enough_since = None
            return Decision(car.car_id, Action.NONE, Reason.NOT_ENOUGH_SOLAR, needed_w=start_w), 0.0
        if timers.enough_since is None:
            timers.enough_since = now
        if now - timers.enough_since < settings.start_delay:
            # Reserve the power so lower-priority cars don't take it meanwhile.
            until = timers.enough_since + settings.start_delay
            decision = Decision(car.car_id, Action.NONE, Reason.WAITING_TO_START, needed_w=start_w, until=until)
            return decision, min_w
        timers.enough_since = None
        amps = min(math.floor(avail / wpa), car.max_amps)
        if amps < car.min_amps:
            return Decision(car.car_id, Action.CHARGE, Reason.GRID_TOP_UP, car.min_amps, needed_w=start_w), min_w
        return Decision(car.car_id, Action.CHARGE, Reason.SOLAR, amps), amps * wpa


def _cap_to_fuse(decision: Decision, car: CarState, free_a: float) -> Decision:
    """Lower the current to what the main fuse allows; stop below the car's minimum."""
    decision = replace(decision, fuse_free_a=free_a)
    if decision.action != Action.CHARGE or decision.amps <= free_a:
        return decision
    allowed = math.floor(free_a)
    if allowed >= car.min_amps:
        return replace(decision, amps=allowed, fuse_capped=True)
    action = Action.STOP if car.charging else Action.NONE
    return replace(decision, action=action, reason=Reason.FUSE_LIMIT, amps=0, until=None)


__all__ = [
    "Action",
    "CarState",
    "Controller",
    "Decision",
    "Mode",
    "Reason",
    "Result",
    "Settings",
    "Sharing",
    "SiteState",
    "available_power",
    "fuse_headroom",
    "power_breakdown",
    "solar_controlled",
]
