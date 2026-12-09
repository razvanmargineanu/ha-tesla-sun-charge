"""Charge mode per car."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import SolarChargerConfigEntry
from .const import CAR_DEFAULTS, SET_MODE, SET_SHARING, SITE_DEFAULTS
from .control import Mode, Sharing
from .coordinator import CarRuntime, SolarChargerCoordinator
from .entity import CarEntity, SiteEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SolarChargerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities([SharingSelect(coordinator)])
    for car in coordinator.cars.values():
        async_add_entities([ModeSelect(coordinator, car)], config_subentry_id=car.subentry_id)


class ModeSelect(CarEntity, SelectEntity, RestoreEntity):
    """Off / Manual / Auto / Max."""

    _attr_options = [m.value for m in Mode]
    _attr_icon = "mdi:ev-station"

    def __init__(self, coordinator: SolarChargerCoordinator, car: CarRuntime) -> None:
        super().__init__(coordinator, car, SET_MODE)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) and last.state in self.options:
            self.coordinator.set_car_setting(self.subentry_id, SET_MODE, last.state)

    @property
    def current_option(self) -> str:
        """The mode is kept by the coordinator, so the buttons can change it too."""
        return str(self.car.settings.get(SET_MODE, CAR_DEFAULTS[SET_MODE]))

    async def async_select_option(self, option: str) -> None:
        self.coordinator.set_car_setting(self.subentry_id, SET_MODE, option)
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()


class SharingSelect(SiteEntity, SelectEntity, RestoreEntity):
    """Priority or take turns, when cars on different chargers share too little sun."""

    _attr_options = [s.value for s in Sharing]
    _attr_icon = "mdi:car-multiple"

    def __init__(self, coordinator: SolarChargerCoordinator) -> None:
        super().__init__(coordinator, SET_SHARING)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) and last.state in self.options:
            self.coordinator.set_site_setting(SET_SHARING, last.state)

    @property
    def current_option(self) -> str:
        return str(self.coordinator.site_settings.get(SET_SHARING, SITE_DEFAULTS[SET_SHARING]))

    async def async_select_option(self, option: str) -> None:
        self.coordinator.set_site_setting(SET_SHARING, option)
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()
