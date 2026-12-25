"""Status and power sensors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfElectricCurrent, UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import SolarChargerConfigEntry
from .const import SET_CONTROL_ENABLED
from .control import Action, Reason
from .coordinator import ENERGY_SOURCES, CarRuntime, Snapshot, SolarChargerCoordinator
from .entity import CarEntity, SiteEntity
from .explain import BATTERY_STATES, MAX_LENGTH, explain, explain_battery, settings_issues


@dataclass(frozen=True, kw_only=True)
class SitePowerDescription(SensorEntityDescription):
    """A site power sensor."""

    value_fn: Callable[[Snapshot], float | None]


def _w(key: str, fn: Callable[[Snapshot], float | None], icon: str) -> SitePowerDescription:
    return SitePowerDescription(
        key=key,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
        icon=icon,
        value_fn=fn,
    )


SITE_POWER = (
    _w("available_power", lambda s: s.available_w, "mdi:solar-power-variant"),
    _w("house_power", lambda s: s.split.house_w if s.split else None, "mdi:home-lightning-bolt"),
    _w("car_power", lambda s: s.split.car_w if s.split else None, "mdi:car-electric"),
    _w("car_power_solar", lambda s: s.split.solar_w if s.split else None, "mdi:solar-power"),
    _w("car_power_battery", lambda s: s.split.battery_w if s.split else None, "mdi:home-battery"),
    _w("car_power_grid", lambda s: s.split.grid_w if s.split else None, "mdi:transmission-tower"),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SolarChargerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        [
            *(SitePowerSensor(coordinator, d) for d in SITE_POWER),
            *(CarEnergySensor(coordinator, src) for src in ENERGY_SOURCES),
            BatteryStatusSensor(coordinator),
            SettingsCheckSensor(coordinator),
            BatteryReasonSensor(coordinator),
        ]
    )
    for car in coordinator.cars.values():
        async_add_entities(
            [
                CarStatusSensor(coordinator, car),
                CarReasonSensor(coordinator, car),
                CarTargetCurrentSensor(coordinator, car),
                CarPackwatchStatusSensor(coordinator, car),
            ],
            config_subentry_id=car.subentry_id,
        )


class SitePowerSensor(SiteEntity, SensorEntity):
    """Live power figure for the site."""

    entity_description: SitePowerDescription

    def __init__(self, coordinator: SolarChargerCoordinator, description: SitePowerDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> float | None:
        data = self.coordinator.data
        return self.entity_description.value_fn(data) if data else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """How the available power adds up (W), so the number can be checked."""
        data = self.coordinator.data
        if self.entity_description.key != "available_power" or data is None or data.breakdown is None:
            return None
        return {k: round(v) for k, v in data.breakdown.items()}


def _battery(data: Snapshot | None) -> tuple[str, str] | None:
    if data is None or data.site is None or data.settings is None:
        return None
    return explain_battery(data.site, data.settings, data.battery_discharge_active)


class BatteryStatusSensor(SiteEntity, SensorEntity):
    """Home battery: charging, discharging, idle or offline."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(BATTERY_STATES)
    _attr_icon = "mdi:home-battery-outline"

    def __init__(self, coordinator: SolarChargerCoordinator) -> None:
        super().__init__(coordinator, "home_battery_state")

    @property
    def native_value(self) -> str | None:
        battery = _battery(self.coordinator.data)
        return battery[0] if battery else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        data = self.coordinator.data
        if data is None or data.site is None:
            return None
        return {
            "power_w": data.site.battery_w,
            "soc": data.site.battery_soc,
            "voltage": data.battery_voltage,
            "temperature_c": None if data.site.battery_temp_c is None else round(data.site.battery_temp_c, 1),
            "offline": data.site.battery_offline,
            "discharge_to_cars": data.battery_discharge_active,
        }


class BatteryReasonSensor(SiteEntity, SensorEntity):
    """What the home battery is doing and what it means for the cars."""

    _attr_icon = "mdi:comment-question-outline"

    def __init__(self, coordinator: SolarChargerCoordinator) -> None:
        super().__init__(coordinator, "home_battery_explanation")

    @property
    def native_value(self) -> str | None:
        battery = _battery(self.coordinator.data)
        return battery[1] if battery else None


class SettingsCheckSensor(SiteEntity, SensorEntity):
    """Settings that contradict each other or do nothing."""

    _attr_icon = "mdi:clipboard-check-outline"

    def __init__(self, coordinator: SolarChargerCoordinator) -> None:
        super().__init__(coordinator, "settings_check")

    def _issues(self) -> list[str] | None:
        data = self.coordinator.data
        if data is None or data.settings is None:
            return None
        cars = [
            (car.title, data.cars[car.subentry_id].state)
            for car in self.coordinator.cars.values()
            if car.subentry_id in data.cars
        ]
        has_battery = data.site is not None and data.site.battery_w is not None
        return settings_issues(data.settings, cars, has_battery=has_battery)

    @property
    def native_value(self) -> str | None:
        issues = self._issues()
        if issues is None:
            return None
        return "OK" if not issues else f"{len(issues)} to review"

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        issues = self._issues()
        return None if issues is None else {"issues": issues}


class CarEnergySensor(SiteEntity, RestoreSensor):
    """Energy charged into cars from one source (solar / battery / grid)."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: SolarChargerCoordinator, source: str) -> None:
        super().__init__(coordinator, f"car_energy_{source}")
        self._source = source
        self._attr_icon = {
            "solar": "mdi:solar-power",
            "battery": "mdi:home-battery",
            "grid": "mdi:transmission-tower",
        }[source]

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and isinstance(last.native_value, int | float):
            self.coordinator.energy_kwh[self._source] = max(
                float(last.native_value), self.coordinator.energy_kwh[self._source]
            )

    @property
    def native_value(self) -> float:
        return round(self.coordinator.energy_kwh[self._source], 4)


class CarStatusSensor(CarEntity, SensorEntity):
    """What the controller wants for this car and why."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [r.value for r in Reason]
    _attr_icon = "mdi:information-outline"

    def __init__(self, coordinator: SolarChargerCoordinator, car: CarRuntime) -> None:
        super().__init__(coordinator, car, "status")

    @property
    def native_value(self) -> str | None:
        snap = self.snapshot
        return snap.decision.reason.value if snap else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        snap = self.snapshot
        if snap is None:
            return {}
        control = bool(self.coordinator.site_settings.get(SET_CONTROL_ENABLED))
        action = snap.decision.action
        return {
            "action": action.value,
            "target_amps": snap.decision.amps if action == Action.CHARGE else 0,
            "requested_amps": snap.requested_amps,
            "control_enabled": control,
            "dry_run": not control,
            "last_command": snap.command,
            "last_error": self.car.last_error,
            "soc": snap.state.soc,
            "charge_limit": snap.state.charge_limit,
            "plugged_in": snap.state.plugged_in,
            "at_home": snap.state.at_home,
            "charging": snap.state.charging,
            "actual_amps": snap.state.actual_amps,
            "fuse_free_amps": None if snap.decision.fuse_free_a is None else round(snap.decision.fuse_free_a, 1),
            "fuse_capped": snap.decision.fuse_capped,
        }

    @callback
    def _handle_coordinator_update(self) -> None:
        self.async_write_ha_state()


class CarReasonSensor(CarEntity, SensorEntity):
    """Why the car is or isn't charging, as a sentence with numbers."""

    _attr_icon = "mdi:comment-question-outline"

    def __init__(self, coordinator: SolarChargerCoordinator, car: CarRuntime) -> None:
        super().__init__(coordinator, car, "reason")

    @property
    def native_value(self) -> str | None:
        snap = self.snapshot
        if snap is None:
            return None
        control = bool(self.coordinator.site_settings.get(SET_CONTROL_ENABLED))
        fuse = self.coordinator.data.settings.main_fuse_a if self.coordinator.data.settings else None
        turn = self.coordinator.cars.get(snap.decision.turn_car_id or "")
        text = explain(
            snap.decision,
            snap.state,
            dt_util.utcnow(),
            control_enabled=control,
            main_fuse_a=fuse,
            turn_name=turn.title if turn else None,
        )
        if self.car.last_error:
            text = f"Last command failed: {self.car.last_error}. {text}"
        return text[:MAX_LENGTH]


class CarTargetCurrentSensor(CarEntity, SensorEntity):
    """The current the controller wants for this car (0 = not charging)."""

    _attr_device_class = SensorDeviceClass.CURRENT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
    _attr_icon = "mdi:current-ac"

    def __init__(self, coordinator: SolarChargerCoordinator, car: CarRuntime) -> None:
        super().__init__(coordinator, car, "target_current")

    @property
    def native_value(self) -> int | None:
        snap = self.snapshot
        if snap is None:
            return None
        return snap.decision.amps if snap.decision.action == Action.CHARGE else 0


class CarPackwatchStatusSensor(CarEntity, SensorEntity):
    """Diagnostic connection and push status for Packwatch telemetry."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:cloud-upload-outline"

    def __init__(self, coordinator: SolarChargerCoordinator, car: CarRuntime) -> None:
        super().__init__(coordinator, car, "packwatch_status")

    @property
    def native_value(self) -> str:
        return self.car.packwatch.status_text()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        pw = self.car.packwatch
        ctl = self.car.packwatch_control
        return {
            "configured": pw.configured,
            "url": pw.url,
            "last_push": pw.last_push.isoformat() if pw.last_push else None,
            "last_test": pw.last_test.isoformat() if pw.last_test else None,
            "last_http_status": pw.last_http_status,
            "last_error": pw.last_error,
            "last_sample_ms": pw.last_sample_ms,
            "consecutive_failures": pw.consecutive_failures,
            "control": ctl.enabled,
            "control_connected": ctl.connected,
            "control_last_sync": ctl.last_sync.isoformat() if ctl.last_sync else None,
            "control_last_error": ctl.last_error,
            "control_last_request": ctl.last_request,
            "control_last_request_at": ctl.last_request_at.isoformat() if ctl.last_request_at else None,
        }
