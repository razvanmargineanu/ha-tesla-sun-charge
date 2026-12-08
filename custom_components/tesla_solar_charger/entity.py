"""Base entities."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import CarRuntime, CarSnapshot, SolarChargerCoordinator


class SiteEntity(CoordinatorEntity[SolarChargerCoordinator]):
    """An entity of the site (the whole installation)."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: SolarChargerCoordinator, key: str) -> None:
        super().__init__(coordinator)
        entry_id = coordinator.config_entry.entry_id
        self._attr_unique_id = f"{entry_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry_id)},
            name="Solar Charger",
            manufacturer="Tesla Solar Charger",
            entry_type=DeviceEntryType.SERVICE,
        )


class CarEntity(CoordinatorEntity[SolarChargerCoordinator]):
    """An entity of one car."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: SolarChargerCoordinator, car: CarRuntime, key: str) -> None:
        super().__init__(coordinator)
        self.subentry_id = car.subentry_id
        self._attr_unique_id = f"{car.subentry_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, car.subentry_id)},
            name=f"{car.title} Solar Charging",
            manufacturer="Tesla Solar Charger",
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def car(self) -> CarRuntime:
        return self.coordinator.cars[self.subentry_id]

    @property
    def snapshot(self) -> CarSnapshot | None:
        data = self.coordinator.data
        return data.cars.get(self.subentry_id) if data else None
