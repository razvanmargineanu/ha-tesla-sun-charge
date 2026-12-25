"""The control loop: read → decide → act, every 30 seconds."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .car_mapping import (
    CHARGING_STATES,
    RegistryEntry,
    Role,
    is_vin,
    map_entities,
)
from .const import (
    CAR_DEFAULTS,
    CHARGER_WALL,
    CONF_BATTERY_CHARGING_POSITIVE,
    CONF_BATTERY_POWER,
    CONF_BATTERY_SOC,
    CONF_BATTERY_TEMPERATURE,
    CONF_BATTERY_VOLTAGE,
    CONF_CHARGER_POWER,
    CONF_CHARGER_VIN,
    CONF_DEVICE_ID,
    CONF_GRID_EXPORT_POSITIVE,
    CONF_GRID_POWER,
    CONF_GRID_VOLTAGE,
    CONF_HOUSE_PHASES,
    CONF_MAIN_FUSE,
    CONF_MAX_AMPS,
    CONF_MIN_AMPS,
    CONF_PACKWATCH_CONTROL,
    CONF_PACKWATCH_TOKEN,
    CONF_PACKWATCH_URL,
    CONF_PHASE_POWER,
    CONF_PHASES,
    CONF_PLATFORM,
    CONF_PRIORITY,
    CONF_PV_POWER,
    CONF_VIN,
    DEFAULT_MAX_AMPS,
    DEFAULT_MIN_AMPS,
    DEFAULT_PHASES,
    DOMAIN,
    GRID_MAX_AGE,
    PACKWATCH_CONTROL_INTERVAL,
    PACKWATCH_CONTROL_WAIT,
    SERVICE_TIMEOUT,
    SET_BATTERY_DISCHARGE,
    SET_BATTERY_MAX_DISCHARGE,
    SET_BATTERY_MIN_SOC,
    SET_BATTERY_RESERVE,
    SET_BUFFER,
    SET_CONTROL_ENABLED,
    SET_GRID_TOP_UP,
    SET_MAX_SOC,
    SET_MIN_SOC,
    SET_MODE,
    SET_SHARING,
    SET_START_DELAY,
    SET_STOP_DELAY,
    SET_TURN_LENGTH,
    SETTLE_TIME,
    SITE_DEFAULTS,
    START_RETRY_INTERVAL,
    SUBENTRY_CAR,
    SWITCH_COMMAND_INTERVAL,
    UPDATE_INTERVAL,
    car_charger,
    supply_standard,
)
from .control import (
    MIN_PLAUSIBLE_VOLTAGE,
    Action,
    CarState,
    Controller,
    Decision,
    Mode,
    Settings,
    Sharing,
    SiteState,
)
from .energy import PowerSplit, energy_kwh, split_car_power
from .packwatch import (
    ControlRequest,
    PackwatchControlState,
    PackwatchResult,
    PackwatchState,
    async_ping,
    async_push_energy_source,
    async_sync_control,
    build_control_payload,
    build_energy_source_payload,
    normalize_base_url,
)
from .sources import Kind, ValueSource, parse_bool, parse_number, resolve

_LOGGER = logging.getLogger(__name__)

ENERGY_SOURCES = ("solar", "battery", "grid")

UNKNOWN_STATES = ("unknown", "unavailable")

REFRESH_COOLDOWN = 1.0  # seconds

# Car entities whose change should be reflected right away (not grid power,
# which changes every few seconds and is handled by the regular cycle).
WATCHED_ROLES = (Role.PLUGGED_IN, Role.LOCATION, Role.SOC, Role.CHARGE_LIMIT, Role.CHARGING_STATE)

# The Wall Connector's power above this means a car is charging.
CHARGER_ACTIVE_W = 300.0

# A battery voltage below this means the inverter has lost the battery.
BATTERY_OFFLINE_V = 1.0

# The Wall Connector's VIN sensor drops to "unknown" for a minute now and then
# while the car is still plugged in. Keep the last VIN this long through that.
CHARGER_VIN_HOLD = timedelta(minutes=10)

# Tesla refuses commands that are already in effect; those are not failures.
_ALREADY_DONE = {"turn_on": "is_charging", "turn_off": "not_charging"}


def _already_done(service: str, err: Exception) -> bool:
    marker = _ALREADY_DONE.get(service)
    return marker is not None and marker in str(err)


@dataclass
class CarRuntime:
    """Per-car state kept between cycles."""

    subentry_id: str
    title: str
    vin: str | None
    mapping: dict[Role, str]
    settings: dict[str, Any]
    last_switch_command: datetime | None = None
    last_amps_command: datetime | None = None
    last_error: str | None = None
    was_charging: bool = False
    packwatch: PackwatchState = field(default_factory=PackwatchState)
    packwatch_control: PackwatchControlState = field(default_factory=PackwatchControlState)


@dataclass
class CarSnapshot:
    """What the entities show for one car."""

    state: CarState
    decision: Decision
    requested_amps: float | None
    command: str | None  # last command sent this cycle, if any


@dataclass
class Snapshot:
    """Result of one cycle, shown by the entities."""

    available_w: float | None = None
    breakdown: dict[str, float] | None = None
    battery_discharge_active: bool = False
    site: SiteState | None = None
    settings: Settings | None = None
    battery_voltage: float | None = None
    split: PowerSplit | None = None
    cars: dict[str, CarSnapshot] = field(default_factory=dict)


class SolarChargerCoordinator(DataUpdateCoordinator[Snapshot]):
    """Runs the control loop."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
            always_update=True,
            # Re-decide quickly after a setting or car change (default waits up to 10 s).
            request_refresh_debouncer=Debouncer(hass, _LOGGER, cooldown=REFRESH_COOLDOWN, immediate=True),
        )
        self.controller = Controller()
        self.site_settings: dict[str, Any] = dict(SITE_DEFAULTS)
        self.energy_kwh: dict[str, float] = dict.fromkeys(ENERGY_SOURCES, 0.0)
        self._last_cycle: datetime | None = None
        self._held_vin: tuple[str, datetime] | None = None  # last charger VIN and when it was seen
        self._packwatch_timers: dict[str, CALLBACK_TYPE] = {}
        self._packwatch_stopped = True
        self.cars: dict[str, CarRuntime] = {}
        for subentry in entry.subentries.values():
            if subentry.subentry_type == SUBENTRY_CAR:
                self.cars[subentry.subentry_id] = self._car_runtime(subentry)

    # ------------------------------------------------------------------ config

    @property
    def config(self) -> dict[str, Any]:
        """Site configuration (options override initial data)."""
        return {**self.config_entry.data, **self.config_entry.options}

    def _car_runtime(self, subentry: ConfigSubentry) -> CarRuntime:
        platform = subentry.data.get(CONF_PLATFORM, "tesla_fleet")
        ent_reg = er.async_get(self.hass)
        entries = [
            RegistryEntry(e.entity_id, e.platform, e.translation_key, e.disabled)
            for e in er.async_entries_for_device(ent_reg, subentry.data[CONF_DEVICE_ID], include_disabled_entities=True)
        ]
        mapping = map_entities(platform, entries)
        if not dr.async_get(self.hass).async_get(subentry.data[CONF_DEVICE_ID]):
            _LOGGER.warning("Device for car %s no longer exists", subentry.title)
        pw_url = normalize_base_url(subentry.data.get(CONF_PACKWATCH_URL))
        pw_token = (subentry.data.get(CONF_PACKWATCH_TOKEN) or "").strip()
        return CarRuntime(
            subentry_id=subentry.subentry_id,
            title=subentry.title,
            vin=subentry.data.get(CONF_VIN),
            mapping=mapping,
            settings=dict(CAR_DEFAULTS),
            packwatch=PackwatchState(configured=bool(pw_url and pw_token), url=pw_url),
            packwatch_control=PackwatchControlState(
                enabled=bool(pw_url and pw_token and subentry.data.get(CONF_PACKWATCH_CONTROL))
            ),
        )

    def set_site_setting(self, key: str, value: Any) -> None:
        """Called by setting entities."""
        self.site_settings[key] = value

    def set_car_setting(self, subentry_id: str, key: str, value: Any) -> None:
        """Called by per-car setting entities."""
        if car := self.cars.get(subentry_id):
            car.settings[key] = value

    @callback
    def async_watch_entities(self) -> CALLBACK_TYPE:
        """Re-decide right away when a car or the charger changes. Returns the unsubscribe."""
        watched = {car.mapping[role] for car in self.cars.values() for role in WATCHED_ROLES if role in car.mapping}
        if vin_entity := self.config.get(CONF_CHARGER_VIN):
            watched.add(vin_entity)

        @callback
        def _changed(event: Event[EventStateChangedData]) -> None:
            old, new = event.data["old_state"], event.data["new_state"]
            if old is None or new is None or old.state != new.state:
                self.hass.async_create_task(self.async_request_refresh())

        return async_track_state_change_event(self.hass, sorted(watched), _changed)

    def set_car_mode(self, subentry_id: str, mode: Mode) -> None:
        """Change a car's mode and tell the entities right away."""
        self.set_car_setting(subentry_id, SET_MODE, mode.value)
        self.async_update_listeners()

    # ------------------------------------------------------------------ buttons

    async def async_charge_now(self, subentry_id: str) -> None:
        """Start charging at full current now, and keep it going (Max mode).

        A button press is an explicit command from the user, so it is sent
        even while automatic control is off (dry run).
        """
        car = self.cars[subentry_id]
        switch, amps_entity = self._command_entities(car)
        self.set_car_mode(subentry_id, Mode.MAX)
        sub = self.config_entry.subentries[subentry_id].data
        now = dt_util.utcnow()
        car.last_amps_command = car.last_switch_command = now
        amps_ok = await self._call(
            car,
            "number",
            "set_value",
            {"entity_id": amps_entity, "value": int(sub.get(CONF_MAX_AMPS, DEFAULT_MAX_AMPS))},
        )
        error = None if amps_ok else car.last_error
        if not await self._call(car, "switch", "turn_on", {"entity_id": switch}):
            error = car.last_error
        await self.async_request_refresh()
        if error:
            raise HomeAssistantError(f"{car.title}: {error}")

    async def async_stop_charging(self, subentry_id: str) -> None:
        """Stop charging now and leave the car alone (Manual mode)."""
        car = self.cars[subentry_id]
        switch, _ = self._command_entities(car)
        self.set_car_mode(subentry_id, Mode.MANUAL)
        car.last_switch_command = dt_util.utcnow()
        ok = await self._call(car, "switch", "turn_off", {"entity_id": switch})
        await self.async_request_refresh()
        if not ok:
            raise HomeAssistantError(f"{car.title}: {car.last_error}")

    async def async_test_packwatch(self, subentry_id: str) -> None:
        """Test Packwatch connectivity for one car and update its diagnostic status."""
        car = self.cars[subentry_id]
        now = dt_util.utcnow()
        url, token, vin = self._packwatch_config(car, self._charger_vin(now))
        car.packwatch.configured = bool(url and token)
        car.packwatch.url = url
        if not url or not token:
            car.packwatch.connected = False
            car.packwatch.last_error = None
            self.async_update_listeners()
            raise HomeAssistantError(f"{car.title}: Packwatch is not configured")
        if not vin:
            result = PackwatchResult(ok=False, error_code="missing_vin", error_message="Vehicle VIN is missing")
            car.packwatch.record_failure(now, result, is_push=False)
            self.async_update_listeners()
            raise HomeAssistantError(f"{car.title}: {car.packwatch.last_error}")

        result = await async_ping(async_get_clientsession(self.hass), url, vin, token)
        if result.ok:
            car.packwatch.record_success(now, result, is_push=False)
            self.async_update_listeners()
            return
        car.packwatch.record_failure(now, result, is_push=False)
        _LOGGER.warning("%s: Packwatch connection test failed (%s)", car.title, car.packwatch.last_error)
        self.async_update_listeners()
        raise HomeAssistantError(f"{car.title}: Packwatch test failed ({car.packwatch.last_error})")

    def _packwatch_config(
        self, car: CarRuntime, charger_vin: str | None = None
    ) -> tuple[str | None, str | None, str | None]:
        sub = self.config_entry.subentries[car.subentry_id].data
        url = normalize_base_url(sub.get(CONF_PACKWATCH_URL))
        token = (sub.get(CONF_PACKWATCH_TOKEN) or "").strip() or None
        vin = car.vin or (charger_vin if car_charger(sub, self.config) == CHARGER_WALL else None)
        return url, token, vin

    @staticmethod
    def _command_entities(car: CarRuntime) -> tuple[str, str]:
        switch = car.mapping.get(Role.CHARGE_SWITCH)
        amps_entity = car.mapping.get(Role.CHARGE_CURRENT)
        if not switch or not amps_entity:
            raise HomeAssistantError(f"{car.title}: charge switch or current entity is missing")
        return switch, amps_entity

    # ------------------------------------------------------------------ Packwatch charge control

    @callback
    def async_start_packwatch_control(self) -> CALLBACK_TYPE:
        """Sync charge mode and charge limit with Packwatch, for the cars that allow it.

        Each car runs its own rounds, apart from the control loop: a slow Packwatch or a
        car that has to wake up for a new charge limit never delays charging control.
        A round asks Packwatch to hold the answer until a change is asked for there
        (long-poll, up to PACKWATCH_CONTROL_WAIT), so a change applies within about a
        second. Rounds start at most every PACKWATCH_CONTROL_INTERVAL, so a Packwatch
        that answers at once (older versions) is asked every 15 s as before.
        Returns the unsubscribe.
        """
        # Cars that do not allow changes still report (read-only, every 15 s).
        cars = [car for car in self.cars.values() if car.packwatch.configured]
        if not cars:
            return lambda: None
        self._packwatch_stopped = False
        for car in cars:
            self._schedule_packwatch_round(car, PACKWATCH_CONTROL_INTERVAL.total_seconds())

        @callback
        def stop() -> None:
            self._packwatch_stopped = True
            for unsub in self._packwatch_timers.values():
                unsub()
            self._packwatch_timers.clear()

        return stop

    @callback
    def _schedule_packwatch_round(self, car: CarRuntime, delay: float) -> None:
        if self._packwatch_stopped:
            return
        if delay <= 0:
            self._start_packwatch_round(car)
            return

        @callback
        def fire(_now: datetime) -> None:
            self._packwatch_timers.pop(car.subentry_id, None)
            self._start_packwatch_round(car)

        self._packwatch_timers[car.subentry_id] = async_call_later(self.hass, delay, fire)

    @callback
    def _start_packwatch_round(self, car: CarRuntime) -> None:
        if self._packwatch_stopped:
            return
        # Cancelled when the entry unloads.
        self.config_entry.async_create_background_task(
            self.hass, self._packwatch_round(car), f"{DOMAIN} Packwatch charge control {car.title}"
        )

    async def _packwatch_round(self, car: CarRuntime) -> None:
        started = dt_util.utcnow()
        applied = False
        try:
            wait = PACKWATCH_CONTROL_WAIT if car.packwatch_control.enabled else 0
            applied = await self._sync_packwatch_control(car, wait=wait)
        except Exception:  # Packwatch must never break anything here
            _LOGGER.debug("%s: Packwatch charge control sync failed", car.title, exc_info=True)
        ctl = car.packwatch_control
        now = dt_util.utcnow()
        if ctl.next_retry_after is not None and now < ctl.next_retry_after:
            delay = (ctl.next_retry_after - now).total_seconds()
        elif applied:
            delay = 0.0  # listen again at once: the owner may change something else
        else:
            delay = (PACKWATCH_CONTROL_INTERVAL - (now - started)).total_seconds()
        self._schedule_packwatch_round(car, delay)

    def _packwatch_control_payload(self, car: CarRuntime, now: datetime) -> dict[str, Any]:
        mode = car.settings.get(SET_MODE, CAR_DEFAULTS[SET_MODE])
        return build_control_payload(
            str(mode) if mode in Mode._value2member_map_ else Mode.MANUAL.value,
            charge_limit=self._read(ValueSource(car.mapping.get(Role.CHARGE_LIMIT)), Kind.PERCENT, now),
            remote_control=car.packwatch_control.enabled,
            control_enabled=bool(self.site_settings.get(SET_CONTROL_ENABLED)),
            answer=car.packwatch_control.unsent_answer if car.packwatch_control.enabled else None,
        )

    async def _sync_packwatch_control(self, car: CarRuntime, wait: int = 0) -> bool:
        """One exchange with Packwatch, waiting up to `wait` s for a change; True when a
        new change was applied."""
        ctl = car.packwatch_control
        now = dt_util.utcnow()
        url, token, _ = self._packwatch_config(car)
        # Only the car's own VIN: the charger's VIN is not enough to take commands for a car.
        if not url or not token or not car.vin or ctl.should_skip_for_backoff(now):
            return False
        session = async_get_clientsession(self.hass)

        async def exchange(wait: int = 0) -> ControlRequest | None:
            sent = ctl.unsent_answer if ctl.enabled else None
            result, request = await async_sync_control(
                session, url, car.vin, token, self._packwatch_control_payload(car, dt_util.utcnow()), wait=wait
            )
            if not result.ok:
                if ctl.record_failure(dt_util.utcnow(), result):
                    _LOGGER.warning("%s: Packwatch charge control sync failed (%s)", car.title, ctl.last_error)
                self.async_update_listeners()
                return None
            ctl.record_success(dt_util.utcnow())
            if sent is not None and ctl.unsent_answer is sent:
                ctl.unsent_answer = None
            self.async_update_listeners()
            return request

        request = await exchange(wait)
        if request is None or not ctl.enabled:
            return False
        if request.id == ctl.last_request_id:
            # Packwatch missed the answer: send it again on the next round.
            ctl.unsent_answer = ctl.last_answer
            return False
        answer = await self._apply_packwatch_request(car, request)
        ctl.last_request_id = request.id
        ctl.last_answer = ctl.unsent_answer = answer
        self.async_update_listeners()
        await exchange()  # answer right away, with the new mode and limit
        if request.mode is not None:
            await self.async_request_refresh()
        return True

    async def _apply_packwatch_request(self, car: CarRuntime, request: ControlRequest) -> dict[str, Any]:
        """Make the change asked for in Packwatch. Like a button press, it is the user's
        own command, so the charge limit is sent even while automatic control is off."""
        ctl = car.packwatch_control
        parts: list[str] = []
        errors: list[str] = []
        if request.mode is not None:
            parts.append(f"mode {request.mode}")
            if request.mode in Mode._value2member_map_:
                self.set_car_mode(car.subentry_id, Mode(request.mode))
            else:
                errors.append(f"unknown charge mode {request.mode}")
        if request.charge_limit is not None:
            parts.append(f"charge limit {round(request.charge_limit)} %")
            if error := await self._set_charge_limit(car, request.charge_limit):
                errors.append(error)
        ctl.last_request = ", ".join(parts) or "nothing"
        ctl.last_request_at = dt_util.utcnow()
        if errors:
            _LOGGER.warning("%s: change from Packwatch (%s) failed: %s", car.title, ctl.last_request, "; ".join(errors))
        else:
            _LOGGER.info("%s: change from Packwatch applied: %s", car.title, ctl.last_request)
        return {"id": request.id, "ok": not errors, "error": "; ".join(errors) or None}

    async def _set_charge_limit(self, car: CarRuntime, percent: float) -> str | None:
        """Set the car's own charge limit; returns an error text, or None when it is set."""
        entity = car.mapping.get(Role.CHARGE_LIMIT)
        state = self._state(entity)
        if not entity or state is None:
            return "the car has no charge limit entity"
        lo = parse_number(str(state.attributes.get("min"))) or 50.0
        hi = parse_number(str(state.attributes.get("max"))) or 100.0
        value = round(min(max(percent, lo), hi))
        current = parse_number(state.state)
        if current is not None and round(current) == value:
            return None
        if await self._call(car, "number", "set_value", {"entity_id": entity, "value": value}):
            return None
        return car.last_error or "setting the charge limit failed"

    # ------------------------------------------------------------------ reading

    def _state(self, entity_id: str | None) -> State | None:
        return self.hass.states.get(entity_id) if entity_id else None

    def _read(self, source: ValueSource, kind: Kind, now: datetime, max_age: timedelta | None = None) -> float | None:
        if not source.configured:
            return None
        st = self._state(source.entity_id)
        if st is None:
            return resolve(source, kind, None, None)
        last = max(st.last_updated, getattr(st, "last_reported", st.last_updated))
        return resolve(source, kind, st.state, st.attributes.get("unit_of_measurement"), now - last, max_age)

    def _read_site(self, now: datetime) -> tuple[SiteState, float | None]:
        cfg = self.config
        grid = self._read(
            ValueSource(cfg.get(CONF_GRID_POWER), invert=cfg.get(CONF_GRID_EXPORT_POSITIVE, False)),
            Kind.POWER,
            now,
            GRID_MAX_AGE,
        )
        battery_w = self._read(
            ValueSource(
                cfg.get(CONF_BATTERY_POWER),
                invert=not cfg.get(CONF_BATTERY_CHARGING_POSITIVE, True),
            ),
            Kind.POWER,
            now,
            GRID_MAX_AGE,
        )
        soc = self._read(ValueSource(cfg.get(CONF_BATTERY_SOC)), Kind.PERCENT, now)
        pv = self._read(ValueSource(cfg.get(CONF_PV_POWER)), Kind.POWER, now, GRID_MAX_AGE)
        sun = self._state("sun.sun")
        daytime = sun is not None and sun.state == "above_horizon"
        voltage = self.battery_voltage(now)
        invert = cfg.get(CONF_GRID_EXPORT_POSITIVE, False)
        phase_w = None
        if any(cfg.get(k) for k in CONF_PHASE_POWER):
            readings = [
                self._read(ValueSource(cfg.get(k), invert=invert), Kind.POWER, now, GRID_MAX_AGE)
                for k in CONF_PHASE_POWER
                if cfg.get(k)
            ]
            if all(r is not None for r in readings):
                phase_w = tuple(readings)
        return SiteState(
            phase_w=phase_w,
            grid_w=grid,
            battery_w=battery_w,
            battery_soc=soc,
            is_daytime=daytime,
            battery_offline=voltage is not None and voltage < BATTERY_OFFLINE_V,
            battery_temp_c=self._temperature_c(cfg.get(CONF_BATTERY_TEMPERATURE)),
        ), pv

    def supply(self, now: datetime | None = None) -> tuple[float, float]:
        """(phase voltage, voltage a car charges with) from a sensor or the country's standard."""
        std_phase, std_car, _ = supply_standard(self.hass.config.country)
        measured = self._read(ValueSource(self.config.get(CONF_GRID_VOLTAGE)), Kind.VOLTAGE, now or dt_util.utcnow())
        phase = measured if measured is not None and measured > MIN_PLAUSIBLE_VOLTAGE else std_phase
        return phase, phase * std_car / std_phase

    def house_phases(self) -> int:
        _, _, usual = supply_standard(self.hass.config.country)
        return int(self.config.get(CONF_HOUSE_PHASES) or usual)

    def battery_voltage(self, now: datetime) -> float | None:
        return self._read(ValueSource(self.config.get(CONF_BATTERY_VOLTAGE)), Kind.VOLTAGE, now)

    def _temperature_c(self, entity_id: str | None) -> float | None:
        st = self._state(entity_id)
        value = parse_number(st.state) if st else None
        if value is None:
            return None
        unit = st.attributes.get("unit_of_measurement") or UnitOfTemperature.CELSIUS
        try:
            return TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS)
        except HomeAssistantError, ValueError:
            return None

    def _charger_vin(self, now: datetime) -> str | None:
        st = self._state(self.config.get(CONF_CHARGER_VIN))
        if st is not None and is_vin(st.state):
            self._held_vin = (st.state, now)
            return st.state
        # A brief "unknown"/"unavailable" is a reading gap, not an unplug.
        if st is not None and st.state in UNKNOWN_STATES and self._held_vin:
            vin, seen = self._held_vin
            if now - seen <= CHARGER_VIN_HOLD:
                return vin
        self._held_vin = None
        return None

    def _read_car(
        self, car: CarRuntime, now: datetime, charger_vin: str | None, charger_w: float | None = None
    ) -> CarState:
        m = car.mapping

        def num(role: Role, kind: Kind) -> float | None:
            return self._read(ValueSource(m.get(role)), kind, now)

        def flag(role: Role) -> bool | None:
            st = self._state(m.get(role))
            return parse_bool(st.state) if st else None

        location = self._state(m.get(Role.LOCATION))
        # Only a known place other than home means away. Fleet reports
        # "unknown" for a while when the car sleeps; that is not "away".
        at_home = location is None or location.state in ("home", *UNKNOWN_STATES)
        charging_state = self._state(m.get(Role.CHARGING_STATE))
        charging = charging_state is not None and charging_state.state in CHARGING_STATES
        plugged_flag = flag(Role.PLUGGED_IN)
        plugged = bool(plugged_flag)
        sub = self.config_entry.subentries[car.subentry_id].data
        # A car on another charger or socket only has its own data: the site
        # charger's VIN and power say nothing about it.
        if car_charger(sub, self.config) != CHARGER_WALL:
            charger_vin = None
            charger_w = None
        # The Wall Connector's VIN tells which car is on it. Another car's VIN
        # means this one isn't plugged in here; this car's VIN means it is,
        # even while the car sleeps and its own sensor is unknown. No VIN
        # (no session) decides nothing.
        if charger_vin and car.vin:
            if charger_vin != car.vin:
                plugged = False
            elif plugged_flag is None:
                plugged = True

        cfg_mode = car.settings.get(SET_MODE, "manual")
        phases = int(sub.get(CONF_PHASES, DEFAULT_PHASES))
        voltage = num(Role.VOLTAGE, Kind.VOLTAGE)
        _, car_v = self.supply(now)
        actual_amps = num(Role.ACTUAL_CURRENT, Kind.CURRENT) or 0.0
        # Fleet data can be minutes old; the Wall Connector reports every few
        # seconds. When it says this car is on it, trust its power.
        on_charger = charger_vin is not None and car.vin is not None and charger_vin == car.vin
        on_wall = car_charger(sub, self.config) == CHARGER_WALL
        if on_wall and not charger_vin and not self.config.get(CONF_CHARGER_VIN) and self._wall_cars() == 1:
            on_charger = plugged  # the only car on the Wall Connector and no VIN sensor: it must be this one
        if on_charger:
            at_home = True  # it's on our Wall Connector
        if on_charger and charger_w is not None:
            charging = charger_w > CHARGER_ACTIVE_W
            per_amp = (voltage if voltage and voltage > MIN_PLAUSIBLE_VOLTAGE else car_v) * max(phases, 1)
            actual_amps = charger_w / per_amp if charging else 0.0

        return CarState(
            car_id=car.subentry_id,
            mode=Mode(cfg_mode) if cfg_mode in Mode._value2member_map_ else Mode.MANUAL,
            priority=int(sub.get(CONF_PRIORITY, 1)),
            min_soc=float(car.settings.get(SET_MIN_SOC, 0)),
            max_soc=float(car.settings.get(SET_MAX_SOC, 100)),
            min_amps=int(sub.get(CONF_MIN_AMPS, DEFAULT_MIN_AMPS)),
            max_amps=int(sub.get(CONF_MAX_AMPS, DEFAULT_MAX_AMPS)),
            phases=phases,
            at_home=at_home,
            plugged_in=plugged,
            charging=charging,
            soc=num(Role.SOC, Kind.PERCENT),
            charge_limit=num(Role.CHARGE_LIMIT, Kind.PERCENT),
            actual_amps=actual_amps,
            voltage=voltage,
            default_voltage=car_v,
        )

    def _wall_cars(self) -> int:
        """Number of cars that use the site's charger."""
        subs = self.config_entry.subentries
        return sum(1 for c in self.cars.values() if car_charger(subs[c.subentry_id].data, self.config) == CHARGER_WALL)

    def _settings(self) -> Settings:
        s = self.site_settings
        return Settings(
            buffer_w=float(s[SET_BUFFER]),
            battery_min_soc=float(s[SET_BATTERY_MIN_SOC]),
            battery_reserve_w=float(s[SET_BATTERY_RESERVE]),
            battery_discharge_to_cars=bool(s[SET_BATTERY_DISCHARGE]),
            battery_max_discharge_w=float(s[SET_BATTERY_MAX_DISCHARGE]),
            start_delay=timedelta(minutes=float(s[SET_START_DELAY])),
            stop_delay=timedelta(minutes=float(s[SET_STOP_DELAY])),
            grid_top_up_w=float(s.get(SET_GRID_TOP_UP, 0)),
            sharing=Sharing(s.get(SET_SHARING, Sharing.PRIORITY)),
            turn_length=timedelta(minutes=float(s.get(SET_TURN_LENGTH, 60))),
            main_fuse_a=float(self.config.get(CONF_MAIN_FUSE) or 0) or None,
            house_phases=self.house_phases(),
            voltage=self.supply()[0],
        )

    # ------------------------------------------------------------------ cycle

    async def _async_update_data(self) -> Snapshot:
        now = dt_util.utcnow()
        site, pv = self._read_site(now)
        charger_vin = self._charger_vin(now)
        charger_w = self._read(ValueSource(self.config.get(CONF_CHARGER_POWER)), Kind.POWER, now, GRID_MAX_AGE)
        states = [self._read_car(c, now, charger_vin, charger_w) for c in self.cars.values()]
        settings = self._settings()
        result = self.controller.decide(now, site, states, settings)

        split = self._update_energy(now, site, pv, states)

        snapshot = Snapshot(
            available_w=result.available_w,
            breakdown=result.breakdown,
            battery_discharge_active=result.battery_discharge_active,
            site=site,
            settings=settings,
            battery_voltage=self.battery_voltage(now),
            split=split,
        )
        enabled = bool(self.site_settings.get(SET_CONTROL_ENABLED))
        for state, decision in zip(states, result.decisions, strict=True):
            car = self.cars[state.car_id]
            requested = self._read(ValueSource(car.mapping.get(Role.CHARGE_CURRENT)), Kind.CURRENT, now)
            command = None
            if enabled:
                command = await self._apply(now, car, state, decision, requested)
            snapshot.cars[state.car_id] = CarSnapshot(state, decision, requested, command)

        for state in states:
            car = self.cars[state.car_id]
            await self._push_packwatch(now, car, site, pv, split, states, state, charger_vin)
        return snapshot

    def _build_packwatch_payload(
        self,
        now: datetime,
        site: SiteState,
        pv: float | None,
        split: PowerSplit | None,
        states: list[CarState],
        state: CarState,
    ) -> dict[str, int | float]:
        ts_ms = int(now.timestamp() * 1000)
        solar_kw: float | None = None
        home_battery_kw: float | None = None
        grid_kw: float | None = None

        if split is not None:
            if not state.charging:
                share = 0.0
            else:
                charging = [s for s in states if s.charging]
                if len(charging) <= 1:
                    share = 1.0
                else:
                    total_w = sum(max(s.power_w, 0.0) for s in charging)
                    share = max(state.power_w, 0.0) / total_w if total_w > 0 else 1.0 / len(charging)

            pv_unavailable = bool(self.config.get(CONF_PV_POWER)) and pv is None
            batt_unavailable = bool(self.config.get(CONF_BATTERY_POWER)) and site.battery_w is None
            if not pv_unavailable or share == 0.0:
                solar_kw = split.solar_w * share / 1000.0
            if not batt_unavailable or share == 0.0:
                home_battery_kw = split.battery_w * share / 1000.0
            grid_kw = split.grid_w * share / 1000.0

        return build_energy_source_payload(
            ts_ms,
            solar_kw=solar_kw,
            home_battery_kw=home_battery_kw,
            grid_kw=grid_kw,
            solar_kwh_total=self.energy_kwh.get("solar"),
            home_battery_kwh_total=self.energy_kwh.get("battery"),
            grid_kwh_total=self.energy_kwh.get("grid"),
        )

    async def _push_packwatch(
        self,
        now: datetime,
        car: CarRuntime,
        site: SiteState,
        pv: float | None,
        split: PowerSplit | None,
        states: list[CarState],
        state: CarState,
        charger_vin: str | None,
    ) -> None:
        """Push energy-source telemetry to Packwatch when charging or on stop transition."""
        url, token, vin = self._packwatch_config(car, charger_vin)
        car.packwatch.configured = bool(url and token)
        car.packwatch.url = url

        final_stop = car.was_charging and not state.charging
        car.was_charging = state.charging
        if not state.charging and not final_stop:
            return
        if not url or not token or not vin:
            return
        if not final_stop and car.packwatch.should_skip_for_backoff(now):
            return
        if final_stop and car.packwatch.consecutive_failures >= 3 and car.packwatch.should_skip_for_backoff(now):
            return

        payload = self._build_packwatch_payload(now, site, pv, split, states, state)
        try:
            result = await async_push_energy_source(
                async_get_clientsession(self.hass),
                url,
                vin,
                token,
                payload,
            )
        except Exception as err:  # Packwatch must never break charging control
            result = PackwatchResult(
                ok=False,
                error_code="cannot_connect",
                error_message=f"Unexpected error ({type(err).__name__})",
            )

        if result.ok:
            car.packwatch.record_success(now, result, is_push=True)
            return

        if car.packwatch.record_failure(now, result, is_push=True):
            _LOGGER.warning("%s: Packwatch push failed (%s)", car.title, car.packwatch.last_error)
        else:
            _LOGGER.debug("%s: Packwatch push failed (%s)", car.title, car.packwatch.last_error)

    def _car_power_w(self, states: list[CarState], now: datetime) -> float:
        measured = self._read(ValueSource(self.config.get(CONF_CHARGER_POWER)), Kind.POWER, now)
        if measured is None:
            return sum(s.power_w for s in states)
        # The Wall Connector measures its own car; cars elsewhere report their own power.
        subs = self.config_entry.subentries
        others = sum(s.power_w for s in states if car_charger(subs[s.car_id].data, self.config) != CHARGER_WALL)
        return measured + others

    def _update_energy(
        self, now: datetime, site: SiteState, pv: float | None, states: list[CarState]
    ) -> PowerSplit | None:
        split = split_car_power(pv, site.grid_w, site.battery_w, self._car_power_w(states, now))
        if split is not None and self._last_cycle is not None:
            elapsed = now - self._last_cycle
            limit = UPDATE_INTERVAL * 3
            self.energy_kwh["solar"] += energy_kwh(split.solar_w, elapsed, limit)
            self.energy_kwh["battery"] += energy_kwh(split.battery_w, elapsed, limit)
            self.energy_kwh["grid"] += energy_kwh(split.grid_w, elapsed, limit)
        self._last_cycle = now
        return split

    # ------------------------------------------------------------------ acting

    async def _apply(
        self,
        now: datetime,
        car: CarRuntime,
        state: CarState,
        decision: Decision,
        requested: float | None,
    ) -> str | None:
        """Send the commands for one decision, respecting rate limits."""
        switch = car.mapping.get(Role.CHARGE_SWITCH)
        amps_entity = car.mapping.get(Role.CHARGE_CURRENT)
        if not switch or not amps_entity:
            return None

        def switch_allowed() -> bool:
            return car.last_switch_command is None or now - car.last_switch_command >= SWITCH_COMMAND_INTERVAL

        def amps_allowed() -> bool:
            return car.last_amps_command is None or now - car.last_amps_command >= SETTLE_TIME

        if decision.action == Action.STOP and state.charging and switch_allowed():
            car.last_switch_command = now
            await self._call(car, "switch", "turn_off", {"entity_id": switch})
            return "stop"

        if decision.action != Action.CHARGE:
            return None
        sent = []
        amps = max(0, min(decision.amps, state.max_amps))
        if (requested is None or round(requested) != amps) and amps_allowed():
            car.last_amps_command = now
            if await self._call(car, "number", "set_value", {"entity_id": amps_entity, "value": amps}):
                sent.append(f"set {amps} A")
        switch_state = self._state(switch)
        start_pending = (switch_state is not None and switch_state.state == "on") or (
            car.last_switch_command is not None and now - car.last_switch_command < START_RETRY_INTERVAL
        )
        if not state.charging and not start_pending:
            car.last_switch_command = now
            if await self._call(car, "switch", "turn_on", {"entity_id": switch}):
                sent.append("start")
        return ", ".join(sent) or None

    async def _call(self, car: CarRuntime, domain: str, service: str, data: dict[str, Any]) -> bool:
        try:
            async with asyncio.timeout(SERVICE_TIMEOUT):
                await self.hass.services.async_call(domain, service, data, blocking=True)
        except (HomeAssistantError, TimeoutError) as err:
            if _already_done(service, err):
                car.last_error = None
                _LOGGER.debug("%s: %s.%s: already done (%s)", car.title, domain, service, err)
                return True
            car.last_error = f"{domain}.{service} failed: {err}"
            _LOGGER.warning("%s: %s", car.title, car.last_error)
            return False
        car.last_error = None
        _LOGGER.debug("%s: %s.%s %s", car.title, domain, service, data)
        return True
