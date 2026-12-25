"""Constants for Tesla Sun Charge."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

DOMAIN: Final = "tesla_sun_charge"

UPDATE_INTERVAL: Final = timedelta(seconds=30)
GRID_MAX_AGE: Final = timedelta(minutes=2)
SWITCH_COMMAND_INTERVAL: Final = timedelta(minutes=1)
# Fleet data can lag minutes behind a start command; don't repeat it sooner.
START_RETRY_INTERVAL: Final = timedelta(minutes=5)
SETTLE_TIME: Final = timedelta(seconds=25)
SERVICE_TIMEOUT: Final = 60  # seconds; Tesla Fleet may need to wake the car
# How often, at most, a car that allows it reports to Packwatch and asks for changes made there.
PACKWATCH_CONTROL_INTERVAL: Final = timedelta(seconds=15)
# How long Packwatch may hold that request until a change is asked for (long-poll; seconds).
PACKWATCH_CONTROL_WAIT: Final = 25

SUBENTRY_CAR: Final = "car"

# Site configuration (config entry data / options)
CONF_GRID_POWER: Final = "grid_power"
CONF_GRID_EXPORT_POSITIVE: Final = "grid_export_positive"
CONF_PV_POWER: Final = "pv_power"
CONF_BATTERY_POWER: Final = "battery_power"
CONF_BATTERY_CHARGING_POSITIVE: Final = "battery_charging_positive"
CONF_BATTERY_SOC: Final = "battery_soc"
CONF_BATTERY_CAPACITY: Final = "battery_capacity"
CONF_BATTERY_VOLTAGE: Final = "battery_voltage"
CONF_BATTERY_TEMPERATURE: Final = "battery_temperature"
CONF_CHARGER_POWER: Final = "charger_power"
CONF_CHARGER_VIN: Final = "charger_vin"
CONF_HOUSE_PHASES: Final = "house_phases"
CONF_MAIN_FUSE: Final = "main_fuse"
CONF_GRID_VOLTAGE: Final = "grid_voltage"
CONF_PHASE_POWER: Final = ("phase_power_l1", "phase_power_l2", "phase_power_l3")

# Car configuration (subentry data)
CONF_DEVICE_ID: Final = "device_id"
CONF_PLATFORM: Final = "platform"
CONF_VIN: Final = "vin"
CONF_PRIORITY: Final = "priority"
CONF_CAR_CHARGER: Final = "charger"
CHARGER_WALL: Final = "wall_connector"  # the charger configured on the site (power + VIN sensors)
CHARGER_OTHER: Final = "other"  # any other charger or socket: the car's own data only
CONF_MIN_AMPS: Final = "min_amps"
CONF_MAX_AMPS: Final = "max_amps"
CONF_PHASES: Final = "phases"
CONF_CAR_BATTERY_CAPACITY: Final = "car_battery_capacity"
CONF_PACKWATCH_URL: Final = "packwatch_url"
CONF_PACKWATCH_TOKEN: Final = "packwatch_token"  # noqa: S105
CONF_PACKWATCH_CONTROL: Final = "packwatch_control"

DEFAULT_MIN_AMPS: Final = 6
DEFAULT_MAX_AMPS: Final = 16
DEFAULT_PHASES: Final = 3
MAX_AMPS_LIMIT: Final = 48

# Site settings (entities)
SET_CONTROL_ENABLED: Final = "control_enabled"
SET_BUFFER: Final = "power_buffer"
SET_BATTERY_MIN_SOC: Final = "battery_min_soc"
SET_BATTERY_RESERVE: Final = "battery_reserve_power"
SET_BATTERY_DISCHARGE: Final = "battery_discharge_to_cars"
SET_BATTERY_MAX_DISCHARGE: Final = "battery_max_discharge_power"
SET_START_DELAY: Final = "start_delay"
SET_STOP_DELAY: Final = "stop_delay"
SET_GRID_TOP_UP: Final = "grid_top_up_power"
SET_SHARING: Final = "sharing"
SET_TURN_LENGTH: Final = "turn_length"

# Car settings (entities)
SET_MODE: Final = "mode"
SET_MIN_SOC: Final = "min_soc"
SET_MAX_SOC: Final = "max_soc"

SITE_DEFAULTS: Final[dict[str, float | bool | str]] = {
    SET_CONTROL_ENABLED: False,
    SET_BUFFER: 0.0,
    SET_BATTERY_MIN_SOC: 20.0,
    SET_BATTERY_RESERVE: 0.0,
    SET_BATTERY_DISCHARGE: False,
    SET_BATTERY_MAX_DISCHARGE: 0.0,
    SET_START_DELAY: 5.0,
    SET_STOP_DELAY: 5.0,
    SET_GRID_TOP_UP: 0.0,
    SET_SHARING: "priority",
    SET_TURN_LENGTH: 60.0,
}

CAR_DEFAULTS: Final[dict[str, float | str]] = {
    SET_MODE: "manual",
    SET_MIN_SOC: 0.0,
    SET_MAX_SOC: 100.0,
}


# Supply standards. Phase (or leg) voltage, and the voltage a car charges with.
# North America and others: 120 V per leg, cars charge at 240 V across two legs.
SPLIT_PHASE_COUNTRIES: Final = frozenset({"US", "CA", "MX", "TW", "PH", "CO", "VE", "PR", "GU"})
LOW_VOLTAGE_COUNTRIES: Final = {"JP": 100.0}
EUROPEAN_VOLTAGE: Final = 230.0
SPLIT_PHASE_LEG_VOLTAGE: Final = 120.0


def supply_standard(country: str | None) -> tuple[float, float, int]:
    """(phase voltage, car voltage, usual house phases) for a country code."""
    if country in SPLIT_PHASE_COUNTRIES:
        return SPLIT_PHASE_LEG_VOLTAGE, 2 * SPLIT_PHASE_LEG_VOLTAGE, 2
    if country in LOW_VOLTAGE_COUNTRIES:
        v = LOW_VOLTAGE_COUNTRIES[country]
        return v, 2 * v, 2
    return EUROPEAN_VOLTAGE, EUROPEAN_VOLTAGE, 3


def car_charger(car_data: dict, site_config: dict) -> str:
    """Which charger a car uses; older cars default to the site's charger if there is one."""
    if charger := car_data.get(CONF_CAR_CHARGER):
        return charger
    return CHARGER_WALL if site_config.get(CONF_CHARGER_POWER) or site_config.get(CONF_CHARGER_VIN) else CHARGER_OTHER


def needs_priority(charger: str, other_chargers: list[str]) -> bool:
    """Priority only matters when this car can charge at the same time as another one.

    Cars on the one Wall Connector never do: only one can be plugged in.
    """
    return any(not (charger == CHARGER_WALL and other == CHARGER_WALL) for other in other_chargers)
