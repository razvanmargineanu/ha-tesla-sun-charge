"""Turn a decision into a sentence the user can read.

Pure logic: no Home Assistant imports.
"""

from __future__ import annotations

from datetime import datetime
import math

from .control import CHARGE_LIMIT_HYSTERESIS, Action, CarState, Decision, Mode, Reason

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


def _pct(value: float | None) -> str:
    return "?" if value is None else f"{round(value)}%"


def _surplus(avail: float | None) -> str:
    if avail is None:
        return "unknown"
    if avail < 0:
        return f"none (short by {fmt_power(-avail)})"
    return fmt_power(avail)


def explain(decision: Decision, car: CarState, now: datetime, *, control_enabled: bool) -> str:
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
    else:
        text = str(r)

    acts = decision.action == Action.STOP or (decision.action == Action.CHARGE and not car.charging)
    if not control_enabled and acts and car.mode != Mode.MANUAL:
        text += " Dry run: nothing sent (turn on Control cars)."
    return text[:MAX_LENGTH]
