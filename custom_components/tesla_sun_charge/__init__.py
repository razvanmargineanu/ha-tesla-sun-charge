"""Tesla Sun Charge: charge Teslas from solar surplus."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .coordinator import SolarChargerCoordinator

PLATFORMS = [Platform.BUTTON, Platform.NUMBER, Platform.SELECT, Platform.SENSOR, Platform.SWITCH]

type SolarChargerConfigEntry = ConfigEntry[SolarChargerCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: SolarChargerConfigEntry) -> bool:
    """Set up from a config entry."""
    coordinator = SolarChargerCoordinator(hass, entry)
    entry.runtime_data = coordinator
    # Entities restore their settings first; the loop starts afterwards.
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await coordinator.async_config_entry_first_refresh()
    entry.async_on_unload(coordinator.async_watch_entities())
    entry.async_on_unload(coordinator.async_start_packwatch_control())
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SolarChargerConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_reload(hass: HomeAssistant, entry: SolarChargerConfigEntry) -> None:
    """Reload when cars are added/removed or options change."""
    await hass.config_entries.async_reload(entry.entry_id)
