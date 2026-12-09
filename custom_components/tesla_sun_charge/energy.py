"""Where the car's charging power comes from.

Pure logic: no Home Assistant imports.

The house (without the car) is served first by solar, then by the home
battery, then by the grid. The car gets what is left, in the same order.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta


@dataclass(frozen=True)
class PowerSplit:
    """Car charging power by source, in W."""

    house_w: float  # house consumption without the car
    car_w: float
    solar_w: float
    battery_w: float
    grid_w: float


def split_car_power(
    pv_w: float | None,
    grid_w: float | None,
    battery_w: float | None,
    car_w: float,
) -> PowerSplit | None:
    """Split the car's power by source.

    Signs: grid_w positive = import; battery_w positive = charging.
    Returns None if the grid reading is missing.
    """
    if grid_w is None:
        return None
    pv = max(pv_w or 0.0, 0.0)
    battery = battery_w or 0.0
    car = max(car_w, 0.0)

    # Energy balance: pv + import + discharge = house + car + export + charge
    house_total = pv + grid_w - battery
    house = max(house_total - car, 0.0)

    solar_left = max(pv - house, 0.0)
    solar = min(solar_left, car)
    rest = car - solar

    discharge = max(-battery, 0.0)
    house_from_battery = min(max(house - pv, 0.0), discharge)
    battery_to_car = min(max(discharge - house_from_battery, 0.0), rest)
    grid = rest - battery_to_car

    return PowerSplit(house_w=house, car_w=car, solar_w=solar, battery_w=battery_to_car, grid_w=grid)


def energy_kwh(power_w: float, elapsed: timedelta, max_elapsed: timedelta) -> float:
    """Energy for power held over elapsed time; gaps longer than max_elapsed count as zero."""
    seconds = elapsed.total_seconds()
    if seconds <= 0 or elapsed > max_elapsed:
        return 0.0
    return max(power_w, 0.0) * seconds / 3_600_000
