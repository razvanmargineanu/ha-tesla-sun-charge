"""Suggest entities for the setup assistant.

`suggest` is pure and tested on its own; `async_collect_candidates` gathers
the inputs from Home Assistant's registries and Energy dashboard settings.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
import logging
import re

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .const import (
    CONF_BATTERY_POWER,
    CONF_BATTERY_SOC,
    CONF_BATTERY_TEMPERATURE,
    CONF_BATTERY_VOLTAGE,
    CONF_CHARGER_POWER,
    CONF_CHARGER_VIN,
    CONF_GRID_POWER,
    CONF_GRID_VOLTAGE,
    CONF_PHASE_POWER,
    CONF_PV_POWER,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class Candidate:
    """A sensor that might be one of the site inputs."""

    entity_id: str
    device_id: str | None
    device_class: str | None
    unit: str | None
    platform: str
    translation_key: str | None = None


@dataclass(frozen=True)
class EnergyAnchors:
    """Devices used by the Energy dashboard, per role."""

    grid: frozenset[str] = field(default_factory=frozenset)
    solar: frozenset[str] = field(default_factory=frozenset)
    battery: frozenset[str] = field(default_factory=frozenset)


_POWER_UNITS = {"w", "kw", "mw"}

# Role -> (keywords that add points, keywords that disqualify)
_RULES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    CONF_GRID_POWER: (
        ("grid", "meter", "active_power", "import", "export"),
        ("pv", "solar", "battery", "load", "house", "limit", "max", "peak", "scheduling", "_l1", "_l2", "_l3"),
    ),
    CONF_PV_POWER: (
        ("pv", "solar", "total", "generation"),
        ("battery", "grid", "meter", "_1", "_2", "_3", "limit", "max"),
    ),
    CONF_BATTERY_POWER: (
        ("battery_power", "battery"),
        ("limit", "max", "target", "pv", "grid", "charge_power", "discharge_power"),
    ),
    CONF_BATTERY_SOC: (
        ("battery_soc", "soc", "battery_level", "state_of_charge"),
        ("min", "max", "cutoff", "limit", "soh", "reset", "protection", "car", "vehicle", "phone"),
    ),
    CONF_BATTERY_VOLTAGE: (
        ("battery_voltage",),
        ("cell", "max", "min", "limit", "pv", "grid", "car", "vehicle"),
    ),
    CONF_BATTERY_TEMPERATURE: (
        ("battery_temperature", "battery_temp", "bms_temp"),
        ("cell", "max", "min", "limit", "car", "vehicle", "phone"),
    ),
}


def _words(entity_id: str) -> str:
    return entity_id.split(".", 1)[-1].lower()


def _score(entity_id: str, role: str) -> int | None:
    plus, minus = _RULES[role]
    name = _words(entity_id)
    if any(re.search(re.escape(m), name) for m in minus):
        return None
    return sum(10 for p in plus if p in name)


def suggest(candidates: Iterable[Candidate], anchors: EnergyAnchors) -> dict[str, str]:
    """Pick the most likely entity for each site input."""
    cands = list(candidates)
    result: dict[str, str] = {}

    def best(role: str, filt, anchor: frozenset[str], pool: list[Candidate]) -> None:
        scored = []
        for c in pool:
            if not filt(c):
                continue
            s = _score(c.entity_id, role)
            if s is None:
                continue
            if c.device_id and c.device_id in anchor:
                s += 25
            if s > 0:
                scored.append((s, c.entity_id))
        if scored:
            scored.sort(key=lambda x: (-x[0], x[1]))
            result[role] = scored[0][1]

    def is_power(c: Candidate) -> bool:
        return c.device_class == "power" or (c.unit or "").lower() in _POWER_UNITS

    def is_soc(c: Candidate) -> bool:
        return c.device_class == "battery" or (c.unit == "%" and c.device_class in (None, "battery"))

    # Car and wallbox sensors are never site inputs.
    site = [c for c in cands if c.platform not in ("tesla_fleet", "tesla_wall_connector")]
    best(CONF_GRID_POWER, is_power, anchors.grid, site)
    best(CONF_PV_POWER, is_power, anchors.solar, site)
    best(CONF_BATTERY_POWER, is_power, anchors.battery, site)
    best(CONF_BATTERY_SOC, is_soc, anchors.battery, site)
    best(CONF_BATTERY_VOLTAGE, lambda c: c.device_class == "voltage" or c.unit == "V", anchors.battery, site)
    best(
        CONF_BATTERY_TEMPERATURE,
        lambda c: c.device_class == "temperature" or (c.unit or "").endswith(("°C", "°F")),
        anchors.battery,
        site,
    )

    # Charger: Wall Connector power (local integration first) and Fleet's VIN sensor.
    for c in cands:
        if c.platform == "tesla_wall_connector" and c.translation_key == "total_power_w":
            result[CONF_CHARGER_POWER] = c.entity_id
            break
    else:
        for c in cands:
            if c.platform == "tesla_fleet" and c.translation_key == "wall_connector_power":
                result[CONF_CHARGER_POWER] = c.entity_id
                break
    # Per-phase grid power: the grid sensor's own _l1/_l2/_l3 siblings.
    if grid := result.get(CONF_GRID_POWER):
        ids = {c.entity_id for c in cands}
        siblings = [f"{grid}_{p}" for p in ("l1", "l2", "l3")]
        if all(s in ids for s in siblings):
            result.update(zip(CONF_PHASE_POWER, siblings, strict=True))

    # One phase's voltage: the Wall Connector measures it.
    for c in cands:
        if c.platform == "tesla_wall_connector" and "grid_voltage" in c.entity_id:
            result[CONF_GRID_VOLTAGE] = c.entity_id
            break
    for c in cands:
        if c.platform == "tesla_fleet" and c.translation_key == "vin":
            result[CONF_CHARGER_VIN] = c.entity_id
            break
    return result


async def async_collect_candidates(hass: HomeAssistant) -> tuple[list[Candidate], EnergyAnchors]:
    """Gather sensor candidates and Energy dashboard anchor devices."""
    ent_reg = er.async_get(hass)
    candidates: list[Candidate] = []
    for entry in ent_reg.entities.values():
        if entry.domain != "sensor" or entry.disabled:
            continue
        state = hass.states.get(entry.entity_id)
        attrs = state.attributes if state else {}
        candidates.append(
            Candidate(
                entity_id=entry.entity_id,
                device_id=entry.device_id,
                device_class=entry.device_class or entry.original_device_class or attrs.get("device_class"),
                unit=entry.unit_of_measurement or attrs.get("unit_of_measurement"),
                platform=entry.platform,
                translation_key=entry.translation_key,
            )
        )

    anchors = EnergyAnchors()
    try:
        from homeassistant.components.energy.data import async_get_manager

        manager = await async_get_manager(hass)
        prefs = manager.data or {}

        def devices(*stat_ids: str | None) -> frozenset[str]:
            out = set()
            for sid in stat_ids:
                if sid and (e := ent_reg.async_get(sid)) and e.device_id:
                    out.add(e.device_id)
            return frozenset(out)

        grid, solar, battery = set(), set(), set()
        for src in prefs.get("energy_sources", []):
            kind = src.get("type")
            if kind == "grid":
                grid |= devices(src.get("stat_energy_from"), src.get("stat_energy_to"))
                for flow in src.get("flow_from", []) + src.get("flow_to", []):
                    grid |= devices(flow.get("stat_energy_from"), flow.get("stat_energy_to"))
            elif kind == "solar":
                solar |= devices(src.get("stat_energy_from"))
            elif kind == "battery":
                battery |= devices(src.get("stat_energy_from"), src.get("stat_energy_to"))
        anchors = EnergyAnchors(frozenset(grid), frozenset(solar), frozenset(battery))
    except Exception:
        _LOGGER.debug("Energy dashboard preferences not available", exc_info=True)
    return candidates, anchors


async def async_suggest(hass: HomeAssistant) -> dict[str, str]:
    """Suggested entity per site input."""
    candidates, anchors = await async_collect_candidates(hass)
    return suggest(candidates, anchors)
