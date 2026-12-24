"""Setup assistant: site setup, options, and "Add car"."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    DeviceSelector,
    DeviceSelectorConfig,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
import voluptuous as vol

from .car_mapping import (
    SUPPORTED_PLATFORMS,
    TESLA_FLEET,
    RegistryEntry,
    map_entities,
    missing_roles,
    vin_from_identifiers,
)
from .const import (
    CHARGER_OTHER,
    CHARGER_WALL,
    CONF_BATTERY_CAPACITY,
    CONF_BATTERY_CHARGING_POSITIVE,
    CONF_BATTERY_POWER,
    CONF_BATTERY_SOC,
    CONF_BATTERY_TEMPERATURE,
    CONF_BATTERY_VOLTAGE,
    CONF_CAR_BATTERY_CAPACITY,
    CONF_CAR_CHARGER,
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
    MAX_AMPS_LIMIT,
    SUBENTRY_CAR,
    car_charger,
    needs_priority,
    supply_standard,
)
from .discovery import async_suggest
from .packwatch import async_ping, normalize_base_url

POWER_SENSOR = EntitySelector(EntitySelectorConfig(domain="sensor"))
ANY_SENSOR = EntitySelector(EntitySelectorConfig(domain="sensor"))


def _current(hass: HomeAssistant, entity_id: str | None) -> str:
    """Current state with unit, for showing next to a field."""
    if not entity_id or (st := hass.states.get(entity_id)) is None:
        return "-"
    unit = st.attributes.get("unit_of_measurement") or ""
    return f"{st.state} {unit}".strip()


def _grid_schema() -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_GRID_POWER): POWER_SENSOR,
            vol.Required(CONF_GRID_EXPORT_POSITIVE, default=False): BooleanSelector(),
            vol.Optional(CONF_PV_POWER): POWER_SENSOR,
        }
    )


def _connection_schema() -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_HOUSE_PHASES, default="3"): SelectSelector(
                SelectSelectorConfig(options=["1", "2", "3"], translation_key=CONF_HOUSE_PHASES)
            ),
            vol.Optional(CONF_MAIN_FUSE): NumberSelector(
                NumberSelectorConfig(min=0, max=1000, step=1, unit_of_measurement="A", mode=NumberSelectorMode.BOX)
            ),
            vol.Optional(CONF_GRID_VOLTAGE): ANY_SENSOR,
            **{vol.Optional(k): POWER_SENSOR for k in CONF_PHASE_POWER},
        }
    )


def _battery_schema() -> vol.Schema:
    return vol.Schema(
        {
            vol.Optional(CONF_BATTERY_POWER): POWER_SENSOR,
            vol.Required(CONF_BATTERY_CHARGING_POSITIVE, default=True): BooleanSelector(),
            vol.Optional(CONF_BATTERY_SOC): ANY_SENSOR,
            vol.Optional(CONF_BATTERY_CAPACITY): NumberSelector(
                NumberSelectorConfig(min=0, max=500, step=0.1, unit_of_measurement="kWh", mode=NumberSelectorMode.BOX)
            ),
            vol.Optional(CONF_BATTERY_VOLTAGE): ANY_SENSOR,
            vol.Optional(CONF_BATTERY_TEMPERATURE): ANY_SENSOR,
        }
    )


def _charger_schema() -> vol.Schema:
    return vol.Schema(
        {
            vol.Optional(CONF_CHARGER_POWER): POWER_SENSOR,
            vol.Optional(CONF_CHARGER_VIN): ANY_SENSOR,
        }
    )


def _clean_site(user_input: dict[str, Any]) -> dict[str, Any]:
    """Store numbers as numbers; an empty main fuse means no limit (0)."""
    data = dict(user_input)
    if CONF_HOUSE_PHASES in data:
        data[CONF_HOUSE_PHASES] = int(data[CONF_HOUSE_PHASES])
    data[CONF_MAIN_FUSE] = float(data.get(CONF_MAIN_FUSE) or 0)
    return data


def _validate(hass: HomeAssistant, data: dict[str, Any], keys: tuple[str, ...]) -> dict[str, str]:
    errors = {}
    for key in keys:
        if (entity_id := data.get(key)) and hass.states.get(entity_id) is None:
            errors[key] = "entity_not_found"
    return errors


def _grid_placeholders(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, str]:
    return {
        "grid_now": _current(hass, data.get(CONF_GRID_POWER)),
        "pv_now": _current(hass, data.get(CONF_PV_POWER)),
    }


def _connection_placeholders(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, str]:
    phase_v, car_v, phases = supply_standard(hass.config.country)
    standard = f"{phase_v:.0f}/{car_v:.0f} V split-phase" if phases == 2 else f"{phase_v:.0f} V per phase"
    return {
        "country": hass.config.country or "not set",
        "standard": standard,
        "voltage_now": _current(hass, data.get(CONF_GRID_VOLTAGE)),
    }


def _battery_placeholders(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, str]:
    return {
        "battery_now": _current(hass, data.get(CONF_BATTERY_POWER)),
        "soc_now": _current(hass, data.get(CONF_BATTERY_SOC)),
    }


class SolarChargerConfigFlow(ConfigFlow, domain=DOMAIN):
    """Site setup in three steps: grid & solar, home battery, charger."""

    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._suggested: dict[str, str] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> SolarChargerOptionsFlow:
        return SolarChargerOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(cls, config_entry: ConfigEntry) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_CAR: CarSubentryFlow}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        if not self._suggested:
            self._suggested = await async_suggest(self.hass)
            self._suggested.setdefault(CONF_HOUSE_PHASES, str(supply_standard(self.hass.config.country)[2]))
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _validate(self.hass, user_input, (CONF_GRID_POWER, CONF_PV_POWER))
            if not errors:
                self._data.update(user_input)
                return await self.async_step_connection()
        values = user_input or self._suggested
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(_grid_schema(), values),
            errors=errors,
            description_placeholders=_grid_placeholders(self.hass, values),
        )

    async def async_step_connection(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The grid connection: phases, voltage and the main fuse."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _validate(self.hass, user_input, (CONF_GRID_VOLTAGE, *CONF_PHASE_POWER))
            if not errors:
                self._data.update(_clean_site(user_input))
                return await self.async_step_battery()
        values = user_input or self._suggested
        return self.async_show_form(
            step_id="connection",
            data_schema=self.add_suggested_values_to_schema(_connection_schema(), values),
            errors=errors,
            description_placeholders=_connection_placeholders(self.hass, values),
        )

    async def async_step_battery(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _validate(
                self.hass,
                user_input,
                (CONF_BATTERY_POWER, CONF_BATTERY_SOC, CONF_BATTERY_VOLTAGE, CONF_BATTERY_TEMPERATURE),
            )
            if not errors:
                self._data.update(user_input)
                return await self.async_step_charger()
        values = user_input or self._suggested
        return self.async_show_form(
            step_id="battery",
            data_schema=self.add_suggested_values_to_schema(_battery_schema(), values),
            errors=errors,
            description_placeholders=_battery_placeholders(self.hass, values),
        )

    async def async_step_charger(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _validate(self.hass, user_input, (CONF_CHARGER_POWER, CONF_CHARGER_VIN))
            if not errors:
                self._data.update(user_input)
                return self.async_create_entry(title="Tesla Sun Charge", data=self._data)
        values = user_input or self._suggested
        return self.async_show_form(
            step_id="charger",
            data_schema=self.add_suggested_values_to_schema(_charger_schema(), values),
            errors=errors,
        )


class SolarChargerOptionsFlow(OptionsFlow):
    """Change the site setup later (Configure button)."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        current = {**self.config_entry.data, **self.config_entry.options}
        schema = vol.Schema(
            {
                **_grid_schema().schema,
                **_connection_schema().schema,
                **_battery_schema().schema,
                **_charger_schema().schema,
            }
        )
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _validate(
                self.hass,
                user_input,
                (
                    CONF_GRID_POWER,
                    CONF_PV_POWER,
                    CONF_GRID_VOLTAGE,
                    *CONF_PHASE_POWER,
                    CONF_BATTERY_POWER,
                    CONF_BATTERY_SOC,
                    CONF_BATTERY_VOLTAGE,
                    CONF_BATTERY_TEMPERATURE,
                    CONF_CHARGER_POWER,
                    CONF_CHARGER_VIN,
                ),
            )
            if not errors:
                return self.async_create_entry(data=_clean_site(user_input))
        values = user_input or current
        if CONF_HOUSE_PHASES in values:
            values = {**values, CONF_HOUSE_PHASES: str(values[CONF_HOUSE_PHASES])}
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(schema, values),
            errors=errors,
            description_placeholders={
                **_grid_placeholders(self.hass, values),
                **_connection_placeholders(self.hass, values),
                **_battery_placeholders(self.hass, values),
            },
        )


PRIORITY_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PRIORITY, default=1): NumberSelector(
            NumberSelectorConfig(min=1, max=10, step=1, mode=NumberSelectorMode.BOX)
        )
    }
)


def _car_schema(site_has_charger: bool) -> vol.Schema:
    charger = (
        {
            vol.Required(CONF_CAR_CHARGER, default=CHARGER_WALL): SelectSelector(
                SelectSelectorConfig(options=[CHARGER_WALL, CHARGER_OTHER], translation_key=CONF_CAR_CHARGER)
            )
        }
        if site_has_charger
        else {}
    )
    return vol.Schema(
        {
            **charger,
            vol.Required(CONF_MIN_AMPS, default=DEFAULT_MIN_AMPS): NumberSelector(
                NumberSelectorConfig(
                    min=1, max=MAX_AMPS_LIMIT, step=1, unit_of_measurement="A", mode=NumberSelectorMode.BOX
                )
            ),
            vol.Required(CONF_MAX_AMPS, default=DEFAULT_MAX_AMPS): NumberSelector(
                NumberSelectorConfig(
                    min=1, max=MAX_AMPS_LIMIT, step=1, unit_of_measurement="A", mode=NumberSelectorMode.BOX
                )
            ),
            vol.Required(CONF_PHASES, default=str(DEFAULT_PHASES)): SelectSelector(
                SelectSelectorConfig(options=["1", "2", "3"], translation_key=CONF_PHASES)
            ),
            vol.Optional(CONF_CAR_BATTERY_CAPACITY): NumberSelector(
                NumberSelectorConfig(min=0, max=250, step=0.1, unit_of_measurement="kWh", mode=NumberSelectorMode.BOX)
            ),
            vol.Optional(CONF_PACKWATCH_URL): TextSelector(TextSelectorConfig(type=TextSelectorType.URL)),
            vol.Optional(CONF_PACKWATCH_TOKEN): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
            vol.Optional(CONF_PACKWATCH_CONTROL, default=False): BooleanSelector(),
        }
    )


def _clean_car(user_input: dict[str, Any], site_has_charger: bool) -> tuple[dict[str, Any], dict[str, str]]:
    data: dict[str, Any] = {
        CONF_CAR_CHARGER: user_input.get(CONF_CAR_CHARGER, CHARGER_WALL) if site_has_charger else CHARGER_OTHER,
        CONF_MIN_AMPS: int(user_input[CONF_MIN_AMPS]),
        CONF_MAX_AMPS: int(user_input[CONF_MAX_AMPS]),
        CONF_PHASES: int(user_input[CONF_PHASES]),
    }
    if user_input.get(CONF_CAR_BATTERY_CAPACITY):
        data[CONF_CAR_BATTERY_CAPACITY] = float(user_input[CONF_CAR_BATTERY_CAPACITY])
    errors: dict[str, str] = {}
    if data[CONF_MIN_AMPS] > data[CONF_MAX_AMPS]:
        errors[CONF_MIN_AMPS] = "min_above_max"

    pw_url = (user_input.get(CONF_PACKWATCH_URL) or "").strip()
    pw_token = (user_input.get(CONF_PACKWATCH_TOKEN) or "").strip()
    if pw_url and not pw_token:
        errors[CONF_PACKWATCH_TOKEN] = "packwatch_token_required"
    elif pw_token and not pw_url:
        errors[CONF_PACKWATCH_URL] = "packwatch_url_required"
    elif pw_url and pw_token:
        normalized = normalize_base_url(pw_url)
        if normalized is None:
            errors[CONF_PACKWATCH_URL] = "packwatch_invalid_url"
        else:
            data[CONF_PACKWATCH_URL] = normalized
            data[CONF_PACKWATCH_TOKEN] = pw_token
    if user_input.get(CONF_PACKWATCH_CONTROL):
        if pw_url or pw_token:
            data[CONF_PACKWATCH_CONTROL] = True
        else:
            errors[CONF_PACKWATCH_CONTROL] = "packwatch_control_needs_packwatch"
    return data, errors


async def _validate_packwatch(hass: HomeAssistant, data: dict[str, Any], vin: str | None) -> dict[str, str]:
    """Ping Packwatch when configured so invalid URL/token/VIN is caught on save."""
    url = data.get(CONF_PACKWATCH_URL)
    token = data.get(CONF_PACKWATCH_TOKEN)
    if not url or not token:
        return {}
    if not vin:
        return {CONF_PACKWATCH_URL: "packwatch_missing_vin"}
    result = await async_ping(async_get_clientsession(hass), url, vin, token)
    if result.ok:
        return {}
    if result.error_code == "invalid_auth":
        return {CONF_PACKWATCH_TOKEN: "packwatch_invalid_auth"}
    if result.error_code == "invalid_url":
        return {CONF_PACKWATCH_URL: "packwatch_invalid_url"}
    if result.error_code == "cannot_connect":
        return {CONF_PACKWATCH_URL: "packwatch_cannot_connect"}
    return {CONF_PACKWATCH_URL: "packwatch_http_error"}


class CarSubentryFlow(ConfigSubentryFlow):
    """Add or reconfigure a car."""

    def __init__(self) -> None:
        self._car: dict[str, Any] = {}
        self._data: dict[str, Any] = {}

    def _site_has_charger(self) -> bool:
        entry = self._get_entry()
        config = {**entry.data, **entry.options}
        return bool(config.get(CONF_CHARGER_POWER) or config.get(CONF_CHARGER_VIN))

    def _other_chargers(self, exclude: str | None = None) -> list[str]:
        entry = self._get_entry()
        config = {**entry.data, **entry.options}
        return [
            car_charger(s.data, config)
            for s in entry.subentries.values()
            if s.subentry_type == SUBENTRY_CAR and s.subentry_id != exclude
        ]

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            device = dr.async_get(self.hass).async_get(user_input[CONF_DEVICE_ID])
            platform = next(
                (p for p in SUPPORTED_PLATFORMS if device and any(i[0] == p for i in device.identifiers)),
                None,
            )
            if device is None or platform is None:
                errors[CONF_DEVICE_ID] = "unsupported_device"
            else:
                ent_reg = er.async_get(self.hass)
                entries = [
                    RegistryEntry(e.entity_id, e.platform, e.translation_key, e.disabled)
                    for e in er.async_entries_for_device(ent_reg, device.id, include_disabled_entities=True)
                ]
                mapping = map_entities(platform, entries)
                vin = vin_from_identifiers(device.identifiers, platform)
                if missing := missing_roles(mapping):
                    errors[CONF_DEVICE_ID] = "missing_entities"
                    self._missing = ", ".join(missing)
                elif vin and any(s.unique_id == vin for s in self._get_entry().subentries.values()):
                    return self.async_abort(reason="already_configured")
                else:
                    self._car = {
                        CONF_DEVICE_ID: device.id,
                        CONF_PLATFORM: platform,
                        CONF_VIN: vin,
                        "title": device.name_by_user or device.name or "Car",
                    }
                    return await self.async_step_settings()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Required(CONF_DEVICE_ID): DeviceSelector(DeviceSelectorConfig(integration=TESLA_FLEET))}
            ),
            errors=errors,
            description_placeholders={"missing": getattr(self, "_missing", "")},
        )

    async def async_step_settings(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            data, errors = _clean_car(user_input, self._site_has_charger())
            if not errors:
                errors = await _validate_packwatch(self.hass, data, self._car.get(CONF_VIN))
            if not errors:
                self._data = data
                if needs_priority(data[CONF_CAR_CHARGER], self._other_chargers()):
                    return await self.async_step_priority()
                return self._create_car({CONF_PRIORITY: 1})
        schema = _car_schema(self._site_has_charger())
        if user_input is not None:
            schema = self.add_suggested_values_to_schema(schema, user_input)
        return self.async_show_form(
            step_id="settings",
            data_schema=schema,
            errors=errors,
            description_placeholders={"car": self._car.get("title", "")},
        )

    async def async_step_priority(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Only asked when this car can charge at the same time as another one."""
        if user_input is not None:
            return self._create_car({CONF_PRIORITY: int(user_input[CONF_PRIORITY])})
        return self.async_show_form(
            step_id="priority",
            data_schema=PRIORITY_SCHEMA,
            description_placeholders={"car": self._car.get("title", "")},
        )

    def _create_car(self, extra: dict[str, Any]) -> SubentryFlowResult:
        title = self._car.pop("title")
        return self.async_create_entry(
            title=title, data={**self._car, **self._data, **extra}, unique_id=self._car.get(CONF_VIN)
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        subentry = self._get_reconfigure_subentry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data, errors = _clean_car(user_input, self._site_has_charger())
            if not errors:
                errors = await _validate_packwatch(self.hass, data, subentry.data.get(CONF_VIN))
            if not errors:
                keep = {k: subentry.data[k] for k in (CONF_DEVICE_ID, CONF_PLATFORM, CONF_VIN) if k in subentry.data}
                self._data = {**keep, **data}
                if needs_priority(data[CONF_CAR_CHARGER], self._other_chargers(subentry.subentry_id)):
                    return await self.async_step_reconfigure_priority()
                return self.async_update_and_abort(self._get_entry(), subentry, data={**self._data, CONF_PRIORITY: 1})
        entry = self._get_entry()
        values = {
            **subentry.data,
            CONF_PHASES: str(subentry.data.get(CONF_PHASES, DEFAULT_PHASES)),
            CONF_CAR_CHARGER: car_charger(subentry.data, {**entry.data, **entry.options}),
        }
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                _car_schema(self._site_has_charger()), user_input or values
            ),
            errors=errors,
            description_placeholders={"car": subentry.title},
        )

    async def async_step_reconfigure_priority(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        subentry = self._get_reconfigure_subentry()
        if user_input is not None:
            return self.async_update_and_abort(
                self._get_entry(), subentry, data={**self._data, CONF_PRIORITY: int(user_input[CONF_PRIORITY])}
            )
        return self.async_show_form(
            step_id="reconfigure_priority",
            data_schema=self.add_suggested_values_to_schema(
                PRIORITY_SCHEMA, {CONF_PRIORITY: subentry.data.get(CONF_PRIORITY, 1)}
            ),
            description_placeholders={"car": subentry.title},
        )
