"""Diagnostics download (Settings → Devices & services → … → Download diagnostics)."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import SolarChargerConfigEntry
from .const import CONF_PACKWATCH_TOKEN, CONF_VIN

TO_REDACT = {CONF_VIN, CONF_PACKWATCH_TOKEN, "vin", "car_id", "authorization"}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: SolarChargerConfigEntry) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    data = coordinator.data
    cars = {}
    for car in coordinator.cars.values():
        snap = data.cars.get(car.subentry_id) if data else None
        cars[car.title] = {
            "mapping": {str(k): v for k, v in car.mapping.items()},
            "settings": car.settings,
            "last_error": car.last_error,
            "state": async_redact_data(asdict(snap.state), TO_REDACT) if snap else None,
            "decision": async_redact_data(asdict(snap.decision), TO_REDACT) if snap else None,
            "requested_amps": snap.requested_amps if snap else None,
            "packwatch": {
                "configured": car.packwatch.configured,
                "url": car.packwatch.url,
                "status": car.packwatch.status_text(),
                "last_push": car.packwatch.last_push.isoformat() if car.packwatch.last_push else None,
                "last_test": car.packwatch.last_test.isoformat() if car.packwatch.last_test else None,
                "last_http_status": car.packwatch.last_http_status,
                "last_error": car.packwatch.last_error,
                "consecutive_failures": car.packwatch.consecutive_failures,
                "control": {
                    "enabled": car.packwatch_control.enabled,
                    "connected": car.packwatch_control.connected,
                    "last_sync": car.packwatch_control.last_sync.isoformat()
                    if car.packwatch_control.last_sync
                    else None,
                    "last_error": car.packwatch_control.last_error,
                    "last_request": car.packwatch_control.last_request,
                    "consecutive_failures": car.packwatch_control.consecutive_failures,
                },
            },
        }
    return {
        "config": async_redact_data(coordinator.config, TO_REDACT),
        "site_settings": coordinator.site_settings,
        "available_w": data.available_w if data else None,
        "split": asdict(data.split) if data and data.split else None,
        "energy_kwh": coordinator.energy_kwh,
        "cars": cars,
    }
