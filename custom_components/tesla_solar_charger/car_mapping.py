"""Find a car's entities from its Home Assistant device.

Pure logic: no Home Assistant imports. Entities are matched by their
domain and translation key, which stay stable when users rename entities.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum


class Role(StrEnum):
    """What an entity is used for."""

    PLUGGED_IN = "plugged_in"
    ONLINE = "online"
    LOCATION = "location"
    SOC = "soc"
    CHARGE_LIMIT = "charge_limit"
    CHARGING_STATE = "charging_state"
    ACTUAL_CURRENT = "actual_current"
    VOLTAGE = "voltage"
    CHARGER_POWER = "charger_power"
    CHARGE_SWITCH = "charge_switch"
    CHARGE_CURRENT = "charge_current"


REQUIRED_ROLES = frozenset({Role.PLUGGED_IN, Role.SOC, Role.CHARGING_STATE, Role.CHARGE_SWITCH, Role.CHARGE_CURRENT})

TESLA_FLEET = "tesla_fleet"
SUPPORTED_PLATFORMS = (TESLA_FLEET,)

# (domain, translation_key) per role, per integration.
_KEYS: dict[str, dict[Role, tuple[str, str]]] = {
    TESLA_FLEET: {
        Role.PLUGGED_IN: ("binary_sensor", "charge_state_conn_charge_cable"),
        Role.ONLINE: ("binary_sensor", "state"),
        Role.LOCATION: ("device_tracker", "location"),
        Role.SOC: ("sensor", "charge_state_battery_level"),
        Role.CHARGE_LIMIT: ("number", "charge_state_charge_limit_soc"),
        Role.CHARGING_STATE: ("sensor", "charge_state_charging_state"),
        Role.ACTUAL_CURRENT: ("sensor", "charge_state_charger_actual_current"),
        Role.VOLTAGE: ("sensor", "charge_state_charger_voltage"),
        Role.CHARGER_POWER: ("sensor", "charge_state_charger_power"),
        Role.CHARGE_SWITCH: ("switch", "charge_state_charging_state"),
        Role.CHARGE_CURRENT: ("number", "charge_state_charge_current_request"),
    }
}

# Charging states (as exposed by the Tesla Fleet sensor) meaning "drawing power".
CHARGING_STATES = frozenset({"charging", "starting"})


@dataclass(frozen=True)
class RegistryEntry:
    """The parts of an entity registry entry we need."""

    entity_id: str
    platform: str
    translation_key: str | None
    disabled: bool = False


def map_entities(platform: str, entries: Iterable[RegistryEntry]) -> dict[Role, str]:
    """Map roles to entity IDs for one device. Disabled entities are skipped."""
    wanted = _KEYS.get(platform, {})
    lookup = {
        (e.entity_id.split(".", 1)[0], e.translation_key): e.entity_id
        for e in entries
        if e.platform == platform and not e.disabled and e.translation_key
    }
    return {role: lookup[key] for role, key in wanted.items() if key in lookup}


def missing_roles(mapping: dict[Role, str]) -> list[Role]:
    """Required roles that could not be mapped, sorted."""
    return sorted(REQUIRED_ROLES - mapping.keys())


def vin_from_identifiers(identifiers: Iterable[tuple[str, str]], platform: str) -> str | None:
    """Return the VIN from a device's identifiers, if it looks like one."""
    for domain, ident in identifiers:
        if domain == platform and is_vin(ident):
            return ident
    return None


def is_vin(value: str | None) -> bool:
    """True if value looks like a 17-character VIN."""
    return value is not None and len(value) == 17 and value.isalnum() and not any(ch in value.upper() for ch in "IOQ")
