"""Turning raw entity states into clean numbers.

Pure logic: no Home Assistant imports. The HA layer passes the state string,
unit and age of an entity; these functions return a number in the canonical
unit (W, A, V, %, kWh) with sign correction and overrides applied, or None.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum

UNAVAILABLE_STATES = frozenset({"unavailable", "unknown", "none", ""})


class Kind(StrEnum):
    """What a value measures; decides the canonical unit."""

    POWER = "power"  # W
    CURRENT = "current"  # A
    VOLTAGE = "voltage"  # V
    PERCENT = "percent"  # %
    ENERGY = "energy"  # kWh


# Factor to convert the given unit to the canonical unit of its kind.
_UNIT_FACTORS: dict[Kind, dict[str, float]] = {
    Kind.POWER: {"w": 1.0, "kw": 1000.0, "mw": 1_000_000.0},
    Kind.CURRENT: {"a": 1.0, "ma": 0.001},
    Kind.VOLTAGE: {"v": 1.0, "kv": 1000.0, "mv": 0.001},
    Kind.PERCENT: {"%": 1.0},
    Kind.ENERGY: {"kwh": 1.0, "wh": 0.001, "mwh": 1000.0},
}


@dataclass(frozen=True)
class ValueSource:
    """Where a value comes from and how to correct it.

    Corrections are applied in this order: unit conversion, invert, factor,
    offset. If `override` is set, it replaces the reading entirely.
    """

    entity_id: str | None = None
    invert: bool = False
    factor: float = 1.0
    offset: float = 0.0
    override: float | None = None

    @property
    def configured(self) -> bool:
        """True if the source can produce a value."""
        return self.override is not None or bool(self.entity_id)


def parse_number(state: str | None) -> float | None:
    """Parse a state string to a float; None if unavailable or not a number."""
    if state is None or state.strip().lower() in UNAVAILABLE_STATES:
        return None
    try:
        value = float(state)
    except ValueError:
        return None
    if value != value or value in (float("inf"), float("-inf")):  # NaN / inf
        return None
    return value


def to_canonical(value: float, unit: str | None, kind: Kind) -> float | None:
    """Convert a value to the canonical unit; None for an unknown unit.

    A missing unit is taken as already canonical.
    """
    if not unit:
        return value
    factor = _UNIT_FACTORS[kind].get(unit.strip().lower())
    if factor is None:
        return None
    return value * factor


def resolve(
    source: ValueSource,
    kind: Kind,
    state: str | None,
    unit: str | None,
    age: timedelta | None = None,
    max_age: timedelta | None = None,
) -> float | None:
    """Return the corrected value of a source, or None if unusable."""
    if source.override is not None:
        return source.override
    if max_age is not None and age is not None and age > max_age:
        return None
    raw = parse_number(state)
    if raw is None:
        return None
    value = to_canonical(raw, unit, kind)
    if value is None:
        return None
    if source.invert:
        value = -value
    return value * source.factor + source.offset


def parse_bool(state: str | None) -> bool | None:
    """Parse an on/off style state; None if unknown."""
    if state is None:
        return None
    s = state.strip().lower()
    if s in ("on", "true", "home", "1", "open", "connected"):
        return True
    if s in ("off", "false", "not_home", "0", "closed", "disconnected"):
        return False
    return None
