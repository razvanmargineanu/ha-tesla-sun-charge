"""Turn a decision into a sentence the user can read.

Pure logic: no Home Assistant imports.
"""

from __future__ import annotations

from datetime import datetime
import math

from .control import (
    CHARGE_LIMIT_HYSTERESIS,
    DAYTIME_DISCHARGE_START_MARGIN,
    Action,
    CarState,
    Decision,
    Mode,
    Reason,
    Settings,
    SiteState,
)

MAX_LENGTH = 255  # Home Assistant's limit for a state


def fmt_power(watts: float) -> str:
    """1234 -> '1.2 kW', 800 -> '800 W'."""
    if abs(watts) >= 1000:
        return f"{watts / 1000:.1f} kW"
    return f"{round(watts)} W"


def fmt_wait(now: datetime, until: datetime | None) -> str:
    if until is None:
        return "soon"
    seconds = (until - now).total_seconds()
    if seconds < 60:
        return "in under a minute"
    minutes = math.ceil(seconds / 60)
    return f"in {minutes} min"


def _amps(value: float | None) -> str:
    return "?" if value is None else f"{round(value)} A"


def _pct(value: float | None) -> str:
    return "?" if value is None else f"{round(value)}%"


def _surplus(avail: float | None) -> str:
    if avail is None:
        return "unknown"
    if avail < 0:
        return f"none (short by {fmt_power(-avail)})"
    return fmt_power(avail)


def explain(
    decision: Decision,
    car: CarState,
    now: datetime,
    *,
    control_enabled: bool,
    main_fuse_a: float | None = None,
    turn_name: str | None = None,
) -> str:
    """Why the car is (not) charging, with the numbers behind it."""
    r = decision.reason
    avail = decision.available_w
    needed = fmt_power(decision.needed_w) if decision.needed_w is not None else "?"
    kw = fmt_power(decision.amps * car.watts_per_amp)

    if r == Reason.MODE_OFF:
        text = "Mode is Off." + (" Stopping charging." if decision.action == Action.STOP else "")
    elif r == Reason.MODE_MANUAL:
        text = "Mode is Manual: the integration leaves this car alone. Choose Auto (solar) or Max, or press Charge now."
    elif r == Reason.NOT_HOME:
        text = "The car is not at home."
    elif r == Reason.NOT_PLUGGED_IN:
        text = "The car is not plugged in."
    elif r == Reason.CHARGE_LIMIT_REACHED:
        if car.soc is not None and car.charge_limit is not None and car.soc < car.charge_limit:
            text = (
                f"The car is at {_pct(car.soc)}, within {CHARGE_LIMIT_HYSTERESIS}% of its {_pct(car.charge_limit)} "
                "charge limit: too little to start a charge for. Raise the car's charge limit to charge more."
            )
        else:
            text = (
                f"The car is at {_pct(car.soc)} and its charge limit is {_pct(car.charge_limit)}. "
                "Raise the car's charge limit to charge more."
            )
    elif r == Reason.MAX_MODE:
        text = (
            f"Max mode: charging at {decision.amps} A ({kw}) up to the car's charge limit ({_pct(car.charge_limit)})."
        )
    elif r == Reason.BELOW_MIN_SOC:
        text = (
            f"The car is at {_pct(car.soc)}, below the minimum {_pct(car.min_soc)}: "
            f"charging at {decision.amps} A ({kw}) whatever the solar."
        )
    elif r == Reason.MAX_SOC_REACHED:
        text = f"The car is at {_pct(car.soc)}, which reaches the solar maximum of {_pct(car.max_soc)}."
    elif r == Reason.SOLAR:
        text = f"Charging from surplus solar at {decision.amps} A ({kw})."
    elif r == Reason.HOLDING_MINIMUM:
        text = (
            f"Surplus {_surplus(avail)} is a bit under {car.min_amps} A; "
            f"holding the minimum {car.min_amps} A ({kw}) while it covers {needed}."
        )
    elif r == Reason.GRID_TOP_UP:
        gap = max(car.min_amps * car.watts_per_amp - (avail or 0), 0)
        text = (
            f"Surplus {_surplus(avail)} is under the car's minimum, so charging at {car.min_amps} A ({kw}) "
            f"and taking about {fmt_power(gap)} from the grid instead of exporting the sun."
        )
    elif r == Reason.WAITING_TO_STOP:
        text = (
            f"Surplus {_surplus(avail)} is under the {needed} needed. "
            f"Stopping {fmt_wait(now, decision.until)} unless it recovers."
        )
    elif r == Reason.WAITING_TO_START:
        wait = fmt_wait(now, decision.until)
        text = f"Surplus {_surplus(avail)} is enough ({needed} needed). Starting {wait} if it lasts."
    elif r == Reason.NOT_ENOUGH_SOLAR:
        if decision.action == Action.STOP:
            text = f"Stopping: surplus {_surplus(avail)} stayed under {needed} for the stop delay."
        else:
            text = f"Not enough solar: surplus {_surplus(avail)}, needs {needed} to start at {car.min_amps} A."
    elif r == Reason.GRID_DATA_UNAVAILABLE:
        text = "The grid power reading is missing or older than 2 minutes, so solar charging is paused."
    elif r == Reason.WAITING_FOR_TURN:
        text = (
            f"Waiting for its turn: {turn_name or 'another car'} is charging on the sun "
            f"and there isn't enough for both. Its turn comes {fmt_wait(now, decision.until)}."
        )
    elif r == Reason.FUSE_LIMIT:
        free = max(math.floor(decision.fuse_free_a or 0), 0)
        text = (
            f"Paused to protect your {_amps(main_fuse_a)} main fuse: the house is using most of it. "
            f"Only {free} A is left and the car needs {car.min_amps} A."
        )
    else:
        text = str(r)
    if decision.fuse_capped:
        text += f" Capped at {decision.amps} A by your {_amps(main_fuse_a)} main fuse (the house uses the rest)."

    acts = decision.action == Action.STOP or (decision.action == Action.CHARGE and not car.charging)
    if not control_enabled and acts and car.mode != Mode.MANUAL:
        text += " Dry run: nothing sent (turn on Control cars)."
    return text[:MAX_LENGTH]


# Home battery ---------------------------------------------------------------

BATTERY_IDLE_W = 50  # below this either way, the battery is idle
BATTERY_COLD_C = 5.0  # lithium batteries charge slowly or not at all below this

BATTERY_STATES = ("offline", "charging", "discharging", "idle", "unknown")


def explain_battery(site: SiteState, settings: Settings, discharge_active: bool) -> tuple[str, str]:
    """The home battery's state and a sentence on what it means for the cars."""
    temp = site.battery_temp_c
    cold = temp is not None and temp < BATTERY_COLD_C
    cold_text = f" It's {temp:.1f} °C; batteries often protect themselves near 0 °C." if cold else ""
    if site.battery_offline:
        text = (
            "Offline: the inverter sees 0 V from the battery, so it can't charge or discharge. "
            "Nothing is held back for it or expected from it." + cold_text
        )
        return "offline", text[:MAX_LENGTH]
    if site.battery_w is None:
        return "unknown", "No reading from the home battery."
    w = site.battery_w
    soc = site.battery_soc
    at = "" if soc is None else f" at {round(soc)}%"
    below = soc is not None and soc < settings.battery_min_soc
    minimum = f"{round(settings.battery_min_soc)}%"
    if w > BATTERY_IDLE_W:
        text = f"Charging {fmt_power(w)}{at}."
        kept = min(settings.battery_reserve_w, w)
        if below and kept > 0:
            text += (
                f" It's under its {minimum} minimum, so {fmt_power(kept)} stays with it; the cars may take the rest."
            )
        else:
            text += " The cars may take this power instead."
        state = "charging"
    elif w < -BATTERY_IDLE_W:
        text = f"Supplying {fmt_power(-w)}{at}."
        state = "discharging"
    else:
        text = f"Idle{at}."
        if below:
            why = f"probably too cold ({temp:.1f} °C)" if cold else "the inverter isn't charging it"
            text += f" Under its {minimum} minimum but not charging ({why}), so nothing is held back for it."
            cold_text = ""
        state = "idle"
    if discharge_active:
        start = round(settings.battery_min_soc + DAYTIME_DISCHARGE_START_MARGIN)
        text += (
            f" Up to {fmt_power(settings.battery_max_discharge_w)} of it is counted for the cars "
            f"(daytime, started above {start}%, stops at {minimum})."
        )
    return state, (text + cold_text)[:MAX_LENGTH]


# Settings check -----------------------------------------------------------------

LOW_BATTERY_MIN_SOC = 10  # below this, daytime discharge may drain the home battery


def settings_issues(
    settings: Settings,
    cars: list[tuple[str, CarState]],
    *,
    has_battery: bool,
) -> list[str]:
    """Settings that contradict each other or do nothing, in plain words."""
    issues: list[str] = []
    if has_battery:
        if settings.battery_reserve_w > 0 and settings.battery_min_soc <= 0:
            issues.append(
                f"Home battery charging reserve ({fmt_power(settings.battery_reserve_w)}) never applies: "
                "Home battery minimum SoC is 0%."
            )
        if settings.battery_discharge_to_cars and settings.battery_max_discharge_w <= 0:
            issues.append("Battery to car during the day is on, but max discharge to cars is 0 W, so it does nothing.")
        if settings.battery_discharge_to_cars and settings.battery_min_soc < LOW_BATTERY_MIN_SOC:
            issues.append(
                f"Battery to car during the day may use the home battery down to {round(settings.battery_min_soc)}%. "
                "Set Home battery minimum SoC to your inverter's own minimum (often 10 to 20%)."
            )
    for name, car in cars:
        if car.min_soc > car.max_soc:
            issues.append(f"{name}: Minimum SoC ({_pct(car.min_soc)}) is above Maximum SoC ({_pct(car.max_soc)}).")
        if car.charge_limit is not None and car.max_soc > car.charge_limit and car.mode == Mode.AUTO:
            issues.append(
                f"{name}: Maximum SoC {_pct(car.max_soc)} is above the car's own charge limit "
                f"{_pct(car.charge_limit)}, so the car stops at {_pct(car.charge_limit)}."
            )
        minimum_w = car.min_amps * car.watts_per_amp
        if settings.grid_top_up_w >= minimum_w:
            issues.append(
                f"{name}: Grid top-up ({fmt_power(settings.grid_top_up_w)}) covers the whole minimum "
                f"({fmt_power(minimum_w)}), so Auto mode charges from the grid even without sun."
            )
    return issues
