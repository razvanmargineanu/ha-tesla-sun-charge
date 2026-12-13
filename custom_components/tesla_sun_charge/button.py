"""Per-car buttons: charge now, stop charging, test Packwatch connection."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import SolarChargerConfigEntry
from .coordinator import CarRuntime, SolarChargerCoordinator
from .entity import CarEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SolarChargerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    for car in coordinator.cars.values():
        async_add_entities(
            [
                CarButton(coordinator, car, "charge_now", "mdi:ev-plug-type2", coordinator.async_charge_now),
                CarButton(
                    coordinator, car, "stop_charging", "mdi:stop-circle-outline", coordinator.async_stop_charging
                ),
                CarButton(
                    coordinator,
                    car,
                    "test_packwatch",
                    "mdi:cloud-check-outline",
                    coordinator.async_test_packwatch,
                    entity_category=EntityCategory.DIAGNOSTIC,
                ),
            ],
            config_subentry_id=car.subentry_id,
        )


class CarButton(CarEntity, ButtonEntity):
    """Sends a command to the car when pressed."""

    def __init__(
        self,
        coordinator: SolarChargerCoordinator,
        car: CarRuntime,
        key: str,
        icon: str,
        action: Callable[[str], Coroutine[Any, Any, None]],
        *,
        entity_category: EntityCategory | None = None,
    ) -> None:
        super().__init__(coordinator, car, key)
        self._attr_icon = icon
        self._attr_entity_category = entity_category
        self._action = action

    async def async_press(self) -> None:
        await self._action(self.subentry_id)
