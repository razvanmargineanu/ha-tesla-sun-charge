"""Numeric settings for the site and each car."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntityDescription,
    NumberMode,
    RestoreNumber,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfPower, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import SolarChargerConfigEntry
from .const import (
    CAR_DEFAULTS,
    SET_BATTERY_MAX_DISCHARGE,
    SET_BATTERY_MIN_SOC,
    SET_BATTERY_RESERVE,
    SET_BUFFER,
    SET_GRID_TOP_UP,
    SET_MAX_SOC,
    SET_MIN_SOC,
    SET_START_DELAY,
    SET_STOP_DELAY,
    SET_TURN_LENGTH,
    SITE_DEFAULTS,
)
from .coordinator import CarRuntime, SolarChargerCoordinator
from .entity import CarEntity, SiteEntity


@dataclass(frozen=True, kw_only=True)
class SettingDescription(NumberEntityDescription):
    """A number setting with its default."""

    default: float


def _power(key: str, lo: float, hi: float, icon: str) -> SettingDescription:
    return SettingDescription(
        key=key,
        native_min_value=lo,
        native_max_value=hi,
        native_step=50,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=NumberDeviceClass.POWER,
        mode=NumberMode.BOX,
        icon=icon,
        entity_category=EntityCategory.CONFIG,
        default=float(SITE_DEFAULTS[key]),
    )


def _percent(key: str, default: float, icon: str, config: bool = True) -> SettingDescription:
    return SettingDescription(
        key=key,
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        mode=NumberMode.SLIDER,
        icon=icon,
        entity_category=EntityCategory.CONFIG if config else None,
        default=default,
    )


def _minutes(key: str, lo: float = 1, hi: float = 60) -> SettingDescription:
    return SettingDescription(
        key=key,
        native_min_value=lo,
        native_max_value=hi,
        native_step=1,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        mode=NumberMode.BOX,
        icon="mdi:timer-outline",
        entity_category=EntityCategory.CONFIG,
        default=float(SITE_DEFAULTS[key]),
    )


SITE_NUMBERS = (
    _power(SET_BUFFER, 0, 5000, "mdi:transmission-tower"),
    _power(SET_GRID_TOP_UP, 0, 10000, "mdi:transmission-tower-import"),
    _percent(SET_BATTERY_MIN_SOC, float(SITE_DEFAULTS[SET_BATTERY_MIN_SOC]), "mdi:home-battery-outline"),
    _power(SET_BATTERY_RESERVE, 0, 30000, "mdi:battery-arrow-up"),
    _power(SET_BATTERY_MAX_DISCHARGE, 0, 30000, "mdi:battery-arrow-down"),
    _minutes(SET_START_DELAY),
    _minutes(SET_STOP_DELAY),
    _minutes(SET_TURN_LENGTH, 10, 240),
)

CAR_NUMBERS = (
    _percent(SET_MIN_SOC, float(CAR_DEFAULTS[SET_MIN_SOC]), "mdi:battery-low", config=False),
    _percent(SET_MAX_SOC, float(CAR_DEFAULTS[SET_MAX_SOC]), "mdi:battery-high", config=False),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SolarChargerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(SiteNumber(coordinator, d) for d in SITE_NUMBERS)
    for car in coordinator.cars.values():
        async_add_entities(
            [CarNumber(coordinator, car, d) for d in CAR_NUMBERS],
            config_subentry_id=car.subentry_id,
        )


class _SettingMixin(RestoreNumber):
    entity_description: SettingDescription

    def _store(self, value: float) -> None:
        raise NotImplementedError

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        value = self.entity_description.default
        if (last := await self.async_get_last_number_data()) and last.native_value is not None:
            # Keep restored values inside the current range (the buffer used to allow negatives).
            d = self.entity_description
            value = min(max(last.native_value, d.native_min_value), d.native_max_value)
        self._attr_native_value = value
        self._store(value)

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self._store(value)
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()


class SiteNumber(SiteEntity, _SettingMixin):
    """A site-wide number setting."""

    def __init__(self, coordinator: SolarChargerCoordinator, description: SettingDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description
        self._attr_native_value = description.default

    def _store(self, value: float) -> None:
        self.coordinator.set_site_setting(self.entity_description.key, value)


class CarNumber(CarEntity, _SettingMixin):
    """A per-car number setting."""

    def __init__(self, coordinator: SolarChargerCoordinator, car: CarRuntime, description: SettingDescription) -> None:
        super().__init__(coordinator, car, description.key)
        self.entity_description = description
        self._attr_native_value = description.default

    def _store(self, value: float) -> None:
        self.coordinator.set_car_setting(self.subentry_id, self.entity_description.key, value)
