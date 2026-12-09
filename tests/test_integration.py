"""Tests running the integration inside a test Home Assistant."""

from __future__ import annotations

from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory
from homeassistant import config_entries
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.tesla_sun_charge.const import (
    CONF_BATTERY_CAPACITY,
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
    CONF_MAX_AMPS,
    CONF_MIN_AMPS,
    CONF_PHASES,
    CONF_PLATFORM,
    CONF_PRIORITY,
    CONF_PV_POWER,
    CONF_VIN,
    DOMAIN,
    SUBENTRY_CAR,
)

VIN = "5YJ3E1EA7KF000001"  # made-up
OTHER_VIN = "5YJ3E1EA7KF000002"

GRID = "sensor.meter_power"
PV = "sensor.pv_power"
BATTERY = "sensor.battery_power"
SOC = "sensor.battery_soc"
WC_POWER = "sensor.wc_power"
WC_VIN = "sensor.wc_vin"
BATT_V = "sensor.battery_voltage"
BATT_T = "sensor.battery_temperature"

CAR = {
    "plugged": "binary_sensor.car_charge_cable",
    "online": "binary_sensor.car_status",
    "location": "device_tracker.car_location",
    "soc": "sensor.car_battery_level",
    "limit": "number.car_charge_limit",
    "state": "sensor.car_charging",
    "current": "sensor.car_charger_current",
    "voltage": "sensor.car_charger_voltage",
    "switch": "switch.car_charge",
    "amps": "number.car_charge_current",
}
CAR_KEYS = {
    "plugged": "charge_state_conn_charge_cable",
    "online": "state",
    "location": "location",
    "soc": "charge_state_battery_level",
    "limit": "charge_state_charge_limit_soc",
    "state": "charge_state_charging_state",
    "current": "charge_state_charger_actual_current",
    "voltage": "charge_state_charger_voltage",
    "switch": "charge_state_charging_state",
    "amps": "charge_state_charge_current_request",
}

SITE_DATA = {
    CONF_GRID_POWER: GRID,
    CONF_GRID_EXPORT_POSITIVE: True,
    CONF_PV_POWER: PV,
    CONF_BATTERY_POWER: BATTERY,
    CONF_BATTERY_CHARGING_POSITIVE: False,
    CONF_BATTERY_SOC: SOC,
    CONF_BATTERY_CAPACITY: 20,
    CONF_BATTERY_VOLTAGE: BATT_V,
    CONF_BATTERY_TEMPERATURE: BATT_T,
    CONF_CHARGER_POWER: WC_POWER,
    CONF_CHARGER_VIN: WC_VIN,
}


def set_site(
    hass: HomeAssistant,
    grid_export_w: float,
    pv_w: float = 0,
    battery_w: float = 0,
    soc: float = 50,
    wc_kw: float = 0,
    wc_vin: str = "unknown",
) -> None:
    """Site states as an inverter would report them (+export, -charging)."""
    hass.states.async_set(GRID, str(grid_export_w), {"unit_of_measurement": "W"})
    hass.states.async_set(PV, str(pv_w), {"unit_of_measurement": "W"})
    hass.states.async_set(BATTERY, str(battery_w), {"unit_of_measurement": "W"})
    hass.states.async_set(SOC, str(soc), {"unit_of_measurement": "%"})
    hass.states.async_set(WC_POWER, str(wc_kw), {"unit_of_measurement": "kW"})
    hass.states.async_set(WC_VIN, wc_vin)
    hass.states.async_set("sun.sun", "above_horizon")


def set_car(
    hass: HomeAssistant, *, plugged=True, charging=False, soc=50, limit=80, amps_request=16, actual=0, home=True
) -> None:
    hass.states.async_set(CAR["plugged"], "on" if plugged else "off")
    hass.states.async_set(CAR["online"], "on")
    hass.states.async_set(CAR["location"], "home" if home else "not_home")
    hass.states.async_set(CAR["soc"], str(soc), {"unit_of_measurement": "%"})
    hass.states.async_set(CAR["limit"], str(limit), {"unit_of_measurement": "%"})
    hass.states.async_set(CAR["state"], "charging" if charging else "stopped")
    hass.states.async_set(CAR["current"], str(actual), {"unit_of_measurement": "A"})
    hass.states.async_set(CAR["voltage"], "230" if charging else "1", {"unit_of_measurement": "V"})
    hass.states.async_set(CAR["switch"], "on" if charging else "off")
    hass.states.async_set(CAR["amps"], str(amps_request), {"unit_of_measurement": "A"})


@pytest.fixture
def fleet_car(hass: HomeAssistant) -> str:
    """A Tesla Fleet car device with its entities in the registries. Returns device id."""
    fleet_entry = MockConfigEntry(domain="tesla_fleet")
    fleet_entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=fleet_entry.entry_id,
        identifiers={("tesla_fleet", VIN)},
        name="Test Car",
        model="Model 3",
    )
    ent_reg = er.async_get(hass)
    for role, entity_id in CAR.items():
        domain, object_id = entity_id.split(".")
        ent_reg.async_get_or_create(
            domain,
            "tesla_fleet",
            f"{VIN}-{role}",
            suggested_object_id=object_id,
            device_id=device.id,
            config_entry=fleet_entry,
            translation_key=CAR_KEYS[role],
        )
    set_car(hass)
    return device.id


def car_subentry(device_id: str, **overrides) -> ConfigSubentryData:
    data = {
        CONF_DEVICE_ID: device_id,
        CONF_PLATFORM: "tesla_fleet",
        CONF_VIN: VIN,
        CONF_PRIORITY: 1,
        CONF_MIN_AMPS: 6,
        CONF_MAX_AMPS: 16,
        CONF_PHASES: 3,
        **overrides,
    }
    return ConfigSubentryData(data=data, subentry_type=SUBENTRY_CAR, title="Test Car", unique_id=VIN)


async def setup_entry(hass: HomeAssistant, device_id: str | None = None) -> MockConfigEntry:
    subentries = [car_subentry(device_id)] if device_id else []
    entry = MockConfigEntry(domain=DOMAIN, data=SITE_DATA, unique_id=DOMAIN, subentries_data=subentries)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def eid(hass: HomeAssistant, platform: str, unique_suffix: str) -> str:
    ent_reg = er.async_get(hass)
    for e in ent_reg.entities.values():
        if e.platform == DOMAIN and e.domain == platform and e.unique_id.endswith(f"_{unique_suffix}"):
            return e.entity_id
    raise AssertionError(f"no {platform} entity ending with {unique_suffix}")


def enable_control(entry: MockConfigEntry) -> None:
    """Turn control on without the switch service (tests mock switch.turn_on)."""
    entry.runtime_data.set_site_setting("control_enabled", True)


async def refresh(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


# ---------------------------------------------------------------- setup assistant


async def test_setup_assistant_full_flow(hass: HomeAssistant) -> None:
    set_site(hass, 0)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_GRID_POWER: GRID, CONF_GRID_EXPORT_POSITIVE: True, CONF_PV_POWER: PV}
    )
    assert result["step_id"] == "connection"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"house_phases": "3"})
    assert result["step_id"] == "battery"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_BATTERY_POWER: BATTERY,
            CONF_BATTERY_CHARGING_POSITIVE: False,
            CONF_BATTERY_SOC: SOC,
            CONF_BATTERY_CAPACITY: 20,
        },
    )
    assert result["step_id"] == "charger"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CHARGER_POWER: WC_POWER, CONF_CHARGER_VIN: WC_VIN}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        **{k: v for k, v in SITE_DATA.items() if k not in (CONF_BATTERY_VOLTAGE, CONF_BATTERY_TEMPERATURE)},
        "house_phases": 3,  # suggested from the country (default: Europe)
        "main_fuse": 0.0,  # none set
    }


async def test_setup_assistant_rejects_missing_entity(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_GRID_POWER: "sensor.does_not_exist", CONF_GRID_EXPORT_POSITIVE: False}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_GRID_POWER: "entity_not_found"}


async def test_setup_assistant_single_instance(hass: HomeAssistant) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, data=SITE_DATA).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"


async def test_add_car(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, 0)
    entry = await setup_entry(hass)
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_CAR), context={"source": config_entries.SOURCE_USER}
    )
    assert result["step_id"] == "user"
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {CONF_DEVICE_ID: fleet_car})
    assert result["step_id"] == "settings"
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"charger": "wall_connector", CONF_MIN_AMPS: 6, CONF_MAX_AMPS: 16, CONF_PHASES: "3"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    sub = next(iter(entry.subentries.values()))
    assert sub.unique_id == VIN and sub.title == "Test Car"
    assert sub.data[CONF_PHASES] == 3
    assert sub.data["charger"] == "wall_connector"
    assert sub.data[CONF_PRIORITY] == 1  # first car: no priority question

    # Adding the same car again is refused.
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_CAR), context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {CONF_DEVICE_ID: fleet_car})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"


async def test_add_car_min_above_max(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, 0)
    entry = await setup_entry(hass)
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_CAR), context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {CONF_DEVICE_ID: fleet_car})
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_MIN_AMPS: 20, CONF_MAX_AMPS: 16, CONF_PHASES: "3"}
    )
    assert result["errors"] == {CONF_MIN_AMPS: "min_above_max"}


async def test_add_car_with_missing_entities(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, 0)
    er.async_get(hass).async_update_entity(CAR["switch"], disabled_by=er.RegistryEntryDisabler.USER)
    entry = await setup_entry(hass)
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_CAR), context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {CONF_DEVICE_ID: fleet_car})
    assert result["errors"] == {CONF_DEVICE_ID: "missing_entities"}


# ---------------------------------------------------------------- control loop


async def test_entities_and_safe_defaults(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, 0)
    await setup_entry(hass, fleet_car)
    assert hass.states.get(eid(hass, "switch", "control_enabled")).state == "off"
    assert hass.states.get(eid(hass, "select", "mode")).state == "manual"
    assert hass.states.get(eid(hass, "sensor", "status")).state == "mode_manual"


async def test_control_switch(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, 0)
    entry = await setup_entry(hass, fleet_car)
    switch = eid(hass, "switch", "control_enabled")
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
    assert hass.states.get(switch).state == "on"
    assert entry.runtime_data.site_settings["control_enabled"] is True
    await hass.services.async_call("switch", "turn_off", {"entity_id": switch}, blocking=True)
    assert entry.runtime_data.site_settings["control_enabled"] is False


async def test_dry_run_sends_no_commands(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, 10000)
    entry = await setup_entry(hass, fleet_car)
    turn_on = async_mock_service(hass, "switch", "turn_on")
    set_value = async_mock_service(hass, "number", "set_value")
    await hass.services.async_call(
        "select", "select_option", {"entity_id": eid(hass, "select", "mode"), "option": "max"}, blocking=True
    )
    await refresh(hass, entry)
    status = hass.states.get(eid(hass, "sensor", "status"))
    assert status.state == "max_mode"
    assert status.attributes["dry_run"] is True
    assert hass.states.get(eid(hass, "sensor", "target_current")).state == "16"
    assert turn_on == [] and set_value == []


async def test_max_mode_starts_charging(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, -2000)  # importing
    set_car(hass, amps_request=10)
    entry = await setup_entry(hass, fleet_car)
    turn_on = async_mock_service(hass, "switch", "turn_on")
    set_value = async_mock_service(hass, "number", "set_value")
    await hass.services.async_call(
        "select", "select_option", {"entity_id": eid(hass, "select", "mode"), "option": "max"}, blocking=True
    )
    enable_control(entry)
    await refresh(hass, entry)
    assert [c.data for c in set_value] == [{"entity_id": CAR["amps"], "value": 16}]
    car_on = [c for c in turn_on if c.data["entity_id"] == CAR["switch"]]
    assert len(car_on) == 1

    # Rate limit: no second start within a minute.
    await refresh(hass, entry)
    assert len([c for c in turn_on if c.data["entity_id"] == CAR["switch"]]) == 1


async def test_auto_mode_follows_solar(hass: HomeAssistant, fleet_car: str, freezer: FrozenDateTimeFactory) -> None:
    set_site(hass, 1380, pv_w=8000)  # exporting 1380 W while charging 8 A
    set_car(hass, charging=True, actual=8, amps_request=8)
    entry = await setup_entry(hass, fleet_car)
    set_value = async_mock_service(hass, "number", "set_value")
    async_mock_service(hass, "switch", "turn_on")
    await hass.services.async_call(
        "select", "select_option", {"entity_id": eid(hass, "select", "mode"), "option": "auto"}, blocking=True
    )
    enable_control(entry)
    await refresh(hass, entry)
    assert set_value[-1].data == {"entity_id": CAR["amps"], "value": 10}
    assert hass.states.get(eid(hass, "sensor", "status")).state == "solar"


async def test_mode_off_stops_charging(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, 0)
    set_car(hass, charging=True, actual=16)
    entry = await setup_entry(hass, fleet_car)
    turn_off = async_mock_service(hass, "switch", "turn_off")
    enable_control(entry)
    await hass.services.async_call(
        "select", "select_option", {"entity_id": eid(hass, "select", "mode"), "option": "off"}, blocking=True
    )
    await refresh(hass, entry)
    assert [c.data for c in turn_off if c.data["entity_id"] == CAR["switch"]] == [{"entity_id": CAR["switch"]}]


async def test_other_car_on_charger_is_not_plugged(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, 10000, wc_vin=OTHER_VIN)
    entry = await setup_entry(hass, fleet_car)
    await hass.services.async_call(
        "select", "select_option", {"entity_id": eid(hass, "select", "mode"), "option": "max"}, blocking=True
    )
    await refresh(hass, entry)
    assert hass.states.get(eid(hass, "sensor", "status")).state == "not_plugged_in"


async def test_sleeping_car_plugged_via_charger_vin(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, 10000, wc_vin=VIN)
    hass.states.async_set(CAR["plugged"], "unknown")  # car asleep
    entry = await setup_entry(hass, fleet_car)
    await hass.services.async_call(
        "select", "select_option", {"entity_id": eid(hass, "select", "mode"), "option": "max"}, blocking=True
    )
    await refresh(hass, entry)
    status = hass.states.get(eid(hass, "sensor", "status"))
    assert status.state == "max_mode"
    assert status.attributes["plugged_in"] is True


async def test_charger_vin_gap_keeps_car_plugged(
    hass: HomeAssistant, fleet_car: str, freezer: FrozenDateTimeFactory
) -> None:
    set_site(hass, 10000, wc_vin=VIN)
    hass.states.async_set(CAR["plugged"], "unknown")  # car asleep
    entry = await setup_entry(hass, fleet_car)
    await hass.services.async_call(
        "select", "select_option", {"entity_id": eid(hass, "select", "mode"), "option": "max"}, blocking=True
    )
    await refresh(hass, entry)
    # The Wall Connector's VIN sensor blinks to unknown for a minute: still plugged.
    hass.states.async_set(WC_VIN, "unknown")
    freezer.tick(60)
    await refresh(hass, entry)
    assert hass.states.get(eid(hass, "sensor", "status")).state == "max_mode"

    # Unknown for longer than the hold: no longer trusted.
    freezer.tick(15 * 60)
    await refresh(hass, entry)
    assert hass.states.get(eid(hass, "sensor", "status")).state == "not_plugged_in"


async def test_sleeping_car_without_charger_vin_is_not_plugged(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, 10000)  # charger VIN unknown
    hass.states.async_set(CAR["plugged"], "unknown")
    entry = await setup_entry(hass, fleet_car)
    await hass.services.async_call(
        "select", "select_option", {"entity_id": eid(hass, "select", "mode"), "option": "max"}, blocking=True
    )
    await refresh(hass, entry)
    assert hass.states.get(eid(hass, "sensor", "status")).state == "not_plugged_in"


async def test_power_split_and_energy(hass: HomeAssistant, fleet_car: str, freezer: FrozenDateTimeFactory) -> None:
    # 3 kW solar, car 11 kW from the Wall Connector, house 1 kW, importing 9 kW.
    set_site(hass, -9000, pv_w=3000, wc_kw=11)
    entry = await setup_entry(hass, fleet_car)
    assert float(hass.states.get(eid(hass, "sensor", "car_power_solar")).state) == 2000
    assert float(hass.states.get(eid(hass, "sensor", "car_power_grid")).state) == 9000
    assert float(hass.states.get(eid(hass, "sensor", "house_power")).state) == 1000

    freezer.tick(timedelta(seconds=30))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    solar_kwh = float(hass.states.get(eid(hass, "sensor", "car_energy_solar")).state)
    assert solar_kwh == pytest.approx(2000 * 30 / 3_600_000, abs=1e-4)
    assert entry.runtime_data.energy_kwh["grid"] > 0


async def test_settings_survive_restart(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, 0)
    entry = await setup_entry(hass, fleet_car)
    await hass.services.async_call(
        "select", "select_option", {"entity_id": eid(hass, "select", "mode"), "option": "auto"}, blocking=True
    )
    await hass.services.async_call(
        "number", "set_value", {"entity_id": eid(hass, "number", "power_buffer"), "value": 300}, blocking=True
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(eid(hass, "select", "mode")).state == "auto"
    assert entry.runtime_data.site_settings["power_buffer"] == 300


async def test_unload(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, 0)
    entry = await setup_entry(hass, fleet_car)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is config_entries.ConfigEntryState.NOT_LOADED


# ---------------------------------------------------------------- buttons


async def test_charge_now_button_works_in_dry_run(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, -1000)
    set_car(hass, amps_request=8)
    entry = await setup_entry(hass, fleet_car)
    turn_on = async_mock_service(hass, "switch", "turn_on")
    set_value = async_mock_service(hass, "number", "set_value")
    await hass.services.async_call("button", "press", {"entity_id": eid(hass, "button", "charge_now")}, blocking=True)
    await hass.async_block_till_done()
    assert [c.data for c in set_value] == [{"entity_id": CAR["amps"], "value": 16}]
    assert [c.data for c in turn_on] == [{"entity_id": CAR["switch"]}]
    assert hass.states.get(eid(hass, "select", "mode")).state == "max"
    assert not entry.runtime_data.site_settings["control_enabled"]  # still dry run


async def test_charge_now_is_not_undone_by_control(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, -1000)  # no surplus: auto mode would not charge
    entry = await setup_entry(hass, fleet_car)
    await hass.services.async_call(
        "select", "select_option", {"entity_id": eid(hass, "select", "mode"), "option": "auto"}, blocking=True
    )
    async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "number", "set_value")
    turn_off = async_mock_service(hass, "switch", "turn_off")
    enable_control(entry)
    await hass.services.async_call("button", "press", {"entity_id": eid(hass, "button", "charge_now")}, blocking=True)
    set_car(hass, charging=True, actual=16)
    await refresh(hass, entry)
    assert turn_off == []
    assert entry.runtime_data.data.cars[next(iter(entry.runtime_data.cars))].decision.reason == "max_mode"


async def test_stop_charging_button(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, -1000)
    set_car(hass, charging=True, actual=16)
    entry = await setup_entry(hass, fleet_car)
    await hass.services.async_call(
        "select", "select_option", {"entity_id": eid(hass, "select", "mode"), "option": "max"}, blocking=True
    )
    turn_off = async_mock_service(hass, "switch", "turn_off")
    turn_on = async_mock_service(hass, "switch", "turn_on")
    enable_control(entry)
    await hass.services.async_call(
        "button", "press", {"entity_id": eid(hass, "button", "stop_charging")}, blocking=True
    )
    await refresh(hass, entry)
    assert [c.data for c in turn_off] == [{"entity_id": CAR["switch"]}]
    assert hass.states.get(eid(hass, "select", "mode")).state == "manual"
    assert turn_on == []  # manual mode: control leaves the car alone


async def test_charge_now_reports_failure(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, -1000)
    await setup_entry(hass, fleet_car)

    async def fail(call):
        raise HomeAssistantError("vehicle offline")

    hass.services.async_register("switch", "turn_on", fail)
    async_mock_service(hass, "number", "set_value")
    with pytest.raises(HomeAssistantError, match="vehicle offline"):
        await hass.services.async_call(
            "button", "press", {"entity_id": eid(hass, "button", "charge_now")}, blocking=True
        )


async def test_reason_sensor(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, -1076)  # importing at night
    entry = await setup_entry(hass, fleet_car)
    reason = eid(hass, "sensor", "reason")
    assert hass.states.get(reason).state.startswith("Mode is Manual")
    await hass.services.async_call(
        "select", "select_option", {"entity_id": eid(hass, "select", "mode"), "option": "auto"}, blocking=True
    )
    await refresh(hass, entry)
    assert hass.states.get(reason).state == (
        "Not enough solar: surplus none (short by 1.1 kW), needs 4.1 kW to start at 6 A."
    )


async def test_start_not_repeated_while_fleet_data_lags(
    hass: HomeAssistant, fleet_car: str, freezer: FrozenDateTimeFactory
) -> None:
    set_site(hass, -2000)
    entry = await setup_entry(hass, fleet_car)
    turn_on = async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "number", "set_value")
    await hass.services.async_call(
        "select", "select_option", {"entity_id": eid(hass, "select", "mode"), "option": "max"}, blocking=True
    )
    enable_control(entry)
    await refresh(hass, entry)
    assert len(turn_on) == 1
    # The car still reports "stopped" (Fleet hasn't polled yet): don't spam starts.
    freezer.tick(timedelta(minutes=3))
    await refresh(hass, entry)
    assert len(turn_on) == 1
    # Still not charging after 5 minutes: try again.
    freezer.tick(timedelta(minutes=3))
    await refresh(hass, entry)
    assert len(turn_on) == 2


async def test_wall_connector_power_beats_stale_fleet_data(hass: HomeAssistant, fleet_car: str) -> None:
    # Fleet still says "stopped, 0 A", but the Wall Connector delivers 10.8 kW to this car.
    set_site(hass, -12000, wc_kw=10.8, wc_vin=VIN)
    set_car(hass, charging=False, actual=0)
    entry = await setup_entry(hass, fleet_car)
    turn_on = async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "number", "set_value")
    await hass.services.async_call(
        "select", "select_option", {"entity_id": eid(hass, "select", "mode"), "option": "max"}, blocking=True
    )
    enable_control(entry)
    await refresh(hass, entry)
    snap = next(iter(entry.runtime_data.data.cars.values()))
    assert snap.state.charging
    assert snap.state.actual_amps == pytest.approx(10800 / 690)
    assert turn_on == []  # already charging: no start command

    # Auto mode counts the car's real draw: 12 kW import incl. 10.8 kW car -> 1.2 kW short.
    await hass.services.async_call(
        "select", "select_option", {"entity_id": eid(hass, "select", "mode"), "option": "auto"}, blocking=True
    )
    await refresh(hass, entry)
    assert entry.runtime_data.data.available_w == pytest.approx(-1200)


async def test_wall_connector_idle_means_not_charging(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, 0, wc_kw=0, wc_vin=VIN)
    set_car(hass, charging=True, actual=16)  # stale Fleet data
    entry = await setup_entry(hass, fleet_car)
    snap = next(iter(entry.runtime_data.data.cars.values()))
    assert not snap.state.charging


async def test_already_charging_is_not_an_error(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, -1000)
    entry = await setup_entry(hass, fleet_car)

    async def already(call):
        raise HomeAssistantError("Command was unsuccessful: is_charging")

    hass.services.async_register("switch", "turn_on", already)
    async_mock_service(hass, "number", "set_value")
    await hass.services.async_call("button", "press", {"entity_id": eid(hass, "button", "charge_now")}, blocking=True)
    assert next(iter(entry.runtime_data.cars.values())).last_error is None


@pytest.mark.parametrize(
    ("location", "wc_vin", "expected"),
    [
        ("unknown", "unknown", True),  # Fleet lost the location: not "away"
        ("unavailable", "unknown", True),
        ("not_home", VIN, True),  # stale location, but it's on our Wall Connector
        ("not_home", "unknown", False),
        ("work", "unknown", False),
    ],
)
async def test_at_home(hass: HomeAssistant, fleet_car: str, location: str, wc_vin: str, expected: bool) -> None:
    set_site(hass, 0, wc_vin=wc_vin)
    entry = await setup_entry(hass, fleet_car)
    hass.states.async_set(CAR["location"], location)
    await refresh(hass, entry)
    assert next(iter(entry.runtime_data.data.cars.values())).state.at_home is expected


async def test_setting_change_updates_status_right_away(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, -1000)
    set_car(hass, soc=50, limit=90)
    await setup_entry(hass, fleet_car)
    await hass.services.async_call(
        "select", "select_option", {"entity_id": eid(hass, "select", "mode"), "option": "auto"}, blocking=True
    )
    await hass.async_block_till_done()
    status = eid(hass, "sensor", "status")
    assert hass.states.get(status).state == "not_enough_solar"
    # Raise Min SoC above the car's level: status must change without waiting for the 30 s cycle.
    car_min_soc = next(
        e.entity_id
        for e in er.async_get(hass).entities.values()
        if e.platform == DOMAIN
        and e.domain == "number"
        and e.unique_id.endswith("_min_soc")
        and "battery" not in e.unique_id
    )
    await hass.services.async_call("number", "set_value", {"entity_id": car_min_soc, "value": 60}, blocking=True)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))  # past the 1 s cooldown
    await hass.async_block_till_done()
    assert hass.states.get(status).state == "below_min_soc"


async def test_car_change_updates_status_right_away(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, -1000)
    set_car(hass, soc=58, limit=60)
    await setup_entry(hass, fleet_car)
    await hass.services.async_call(
        "select", "select_option", {"entity_id": eid(hass, "select", "mode"), "option": "max"}, blocking=True
    )
    await hass.async_block_till_done()
    status = eid(hass, "sensor", "status")
    assert hass.states.get(status).state == "charge_limit_reached"
    # The user raises the car's charge limit in the Tesla app / Fleet entity.
    hass.states.async_set(CAR["limit"], "90", {"unit_of_measurement": "%"})
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))  # past the 1 s cooldown
    await hass.async_block_till_done()
    assert hass.states.get(status).state == "max_mode"


async def test_offline_home_battery_is_not_counted(hass: HomeAssistant) -> None:
    # Battery at 19 % (under min 20 %), 0 W, 0 V and cold: offline.
    set_site(hass, 3000, battery_w=0, soc=19)
    hass.states.async_set(BATT_V, "0.0", {"unit_of_measurement": "V"})
    hass.states.async_set(BATT_T, "1.8", {"unit_of_measurement": "°C"})
    entry = await setup_entry(hass)
    data = entry.runtime_data
    await data.async_refresh()
    await hass.async_block_till_done()
    assert data.data.site.battery_offline is True
    assert data.data.breakdown == {"grid_export": 3000, "solar_cars_charging": 0, "buffer": 0}
    state = hass.states.get(eid(hass, "sensor", "home_battery_state"))
    assert state.state == "offline"
    assert state.attributes["temperature_c"] == 1.8
    assert state.attributes["voltage"] == 0.0
    text = hass.states.get(eid(hass, "sensor", "home_battery_explanation")).state
    assert text.startswith("Offline") and "1.8 °C" in text

    # Back online: 418 V, charging 2 kW.
    hass.states.async_set(BATT_V, "418", {"unit_of_measurement": "V"})
    hass.states.async_set(BATTERY, "-2000", {"unit_of_measurement": "W"})
    await data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(eid(hass, "sensor", "home_battery_state")).state == "charging"


async def test_main_fuse_caps_max_mode(hass: HomeAssistant, fleet_car: str) -> None:
    """3 x 25 A fuse, house importing 4.6 kW (about 6.7 A per phase): the car gets 16 A at most."""
    set_site(hass, -4600)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**SITE_DATA, "main_fuse": 25, "house_phases": 3},
        unique_id=DOMAIN,
        subentries_data=[car_subentry(fleet_car)],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await hass.services.async_call(
        "select", "select_option", {"entity_id": eid(hass, "select", "mode"), "option": "max"}, blocking=True
    )
    await refresh(hass, entry)
    status = hass.states.get(eid(hass, "sensor", "status"))
    assert status.state == "max_mode"
    assert status.attributes["fuse_free_amps"] == pytest.approx(25 - 2 - 4600 / 690, abs=0.1)
    assert hass.states.get(eid(hass, "sensor", "target_current")).state == "16"

    # Oven and heat pump on: 14 kW import leaves about 2.7 A, below the 6 A minimum.
    set_site(hass, -14000)
    await refresh(hass, entry)
    assert hass.states.get(eid(hass, "sensor", "status")).state == "fuse_limit"
    reason = hass.states.get(eid(hass, "sensor", "reason")).state
    assert "25 A main fuse" in reason


async def test_settings_check_sensor(hass: HomeAssistant, fleet_car: str) -> None:
    set_site(hass, 0)
    entry = await setup_entry(hass, fleet_car)
    await refresh(hass, entry)
    state = hass.states.get(eid(hass, "sensor", "settings_check"))
    assert state.state == "OK" and state.attributes["issues"] == []
    await hass.services.async_call(
        "number", "set_value", {"entity_id": eid(hass, "number", "battery_reserve_power"), "value": 500}, blocking=True
    )
    await hass.services.async_call(
        "number", "set_value", {"entity_id": eid(hass, "number", "battery_min_soc"), "value": 0}, blocking=True
    )
    await refresh(hass, entry)
    state = hass.states.get(eid(hass, "sensor", "settings_check"))
    assert state.state == "1 to review"
    assert "never applies" in state.attributes["issues"][0]


async def test_car_on_other_charger_ignores_wall_connector(hass: HomeAssistant, fleet_car: str) -> None:
    """Car on a socket: the Wall Connector's VIN (another car) must not mark it unplugged."""
    set_site(hass, 10000, wc_vin=OTHER_VIN)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=SITE_DATA,
        unique_id=DOMAIN,
        subentries_data=[car_subentry(fleet_car, charger="other")],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await hass.services.async_call(
        "select", "select_option", {"entity_id": eid(hass, "select", "mode"), "option": "max"}, blocking=True
    )
    await refresh(hass, entry)
    status = hass.states.get(eid(hass, "sensor", "status"))
    assert status.state == "max_mode"
    assert status.attributes["plugged_in"] is True


def test_needs_priority() -> None:
    from custom_components.tesla_sun_charge.const import needs_priority

    assert needs_priority("wall_connector", []) is False  # first car
    assert needs_priority("wall_connector", ["wall_connector"]) is False  # same Wall Connector
    assert needs_priority("other", ["wall_connector"]) is True
    assert needs_priority("wall_connector", ["other"]) is True
    assert needs_priority("other", ["other"]) is True  # two different sockets
