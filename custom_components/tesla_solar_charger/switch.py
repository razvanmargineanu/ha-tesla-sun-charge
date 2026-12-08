"""On/off settings: control enabled, battery discharge to cars."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import SolarChargerConfigEntry
from .const import SET_BATTERY_DISCHARGE, SET_CONTROL_ENABLED, SITE_DEFAULTS
from .coordinator import SolarChargerCoordinator
from .entity import SiteEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SolarChargerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        [
            SettingSwitch(coordinator, SET_CONTROL_ENABLED, "mdi:robot", None),
            SettingSwitch(coordinator, SET_BATTERY_DISCHARGE, "mdi:home-battery", EntityCategory.CONFIG),
        ]
    )


class SettingSwitch(SiteEntity, SwitchEntity, RestoreEntity):
    """A site-wide on/off setting that survives restarts."""

    def __init__(
        self,
        coordinator: SolarChargerCoordinator,
        key: str,
        icon: str,
        category: EntityCategory | None,
    ) -> None:
        super().__init__(coordinator, key)
        self._key = key
        self._attr_icon = icon
        self._attr_entity_category = category
        self._attr_is_on = bool(SITE_DEFAULTS[key])

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) and last.state in ("on", "off"):
            self._attr_is_on = last.state == "on"
        self.coordinator.set_site_setting(self._key, self._attr_is_on)

    async def _set(self, value: bool) -> None:
        self._attr_is_on = value
        self.coordinator.set_site_setting(self._key, value)
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)
