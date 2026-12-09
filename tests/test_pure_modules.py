"""Tests for sources, car mapping, energy split and discovery ranking."""

from __future__ import annotations

from datetime import timedelta

import pytest

from custom_components.tesla_sun_charge.car_mapping import (
    RegistryEntry,
    Role,
    is_vin,
    map_entities,
    missing_roles,
    vin_from_identifiers,
)
from custom_components.tesla_sun_charge.const import (
    CONF_BATTERY_POWER,
    CONF_BATTERY_SOC,
    CONF_CHARGER_POWER,
    CONF_CHARGER_VIN,
    CONF_GRID_POWER,
    CONF_PV_POWER,
)
from custom_components.tesla_sun_charge.discovery import Candidate, EnergyAnchors, suggest
from custom_components.tesla_sun_charge.energy import energy_kwh, split_car_power
from custom_components.tesla_sun_charge.sources import (
    Kind,
    ValueSource,
    parse_bool,
    parse_number,
    resolve,
    to_canonical,
)

VIN = "5YJ3E1EA7KF000001"  # made-up

# ---------------------------------------------------------------- sources


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("12.5", 12.5),
        ("-3", -3.0),
        ("unavailable", None),
        ("unknown", None),
        ("", None),
        (None, None),
        ("abc", None),
        ("nan", None),
        ("inf", None),
    ],
)
def test_parse_number(state, expected) -> None:
    assert parse_number(state) == expected


@pytest.mark.parametrize(
    ("value", "unit", "kind", "expected"),
    [
        (1.5, "kW", Kind.POWER, 1500.0),
        (1500, "W", Kind.POWER, 1500.0),
        (2, "MW", Kind.POWER, 2_000_000.0),
        (500, "Wh", Kind.ENERGY, 0.5),
        (3, "kWh", Kind.ENERGY, 3.0),
        (16, "A", Kind.CURRENT, 16.0),
        (230, "V", Kind.VOLTAGE, 230.0),
        (55, "%", Kind.PERCENT, 55.0),
        (7, None, Kind.POWER, 7.0),
        (7, "furlongs", Kind.POWER, None),
    ],
)
def test_to_canonical(value, unit, kind, expected) -> None:
    assert to_canonical(value, unit, kind) == expected


def test_resolve_invert_factor_offset() -> None:
    src = ValueSource("sensor.x", invert=True, factor=2, offset=10)
    assert resolve(src, Kind.POWER, "1", "kW", None) == -1990


def test_resolve_override_wins() -> None:
    assert resolve(ValueSource("sensor.x", override=20), Kind.ENERGY, "50", "kWh") == 20
    assert resolve(ValueSource(None, override=20), Kind.ENERGY, None, None) == 20


def test_resolve_stale_and_unavailable() -> None:
    src = ValueSource("sensor.x")
    assert resolve(src, Kind.POWER, "5", "W", timedelta(minutes=5), timedelta(minutes=2)) is None
    assert resolve(src, Kind.POWER, "5", "W", timedelta(minutes=1), timedelta(minutes=2)) == 5
    assert resolve(src, Kind.POWER, "unavailable", "W") is None
    assert resolve(src, Kind.POWER, "5", "bogus") is None


def test_value_source_configured() -> None:
    assert not ValueSource().configured
    assert ValueSource("sensor.x").configured
    assert ValueSource(override=1).configured


@pytest.mark.parametrize(
    ("state", "expected"),
    [("on", True), ("home", True), ("off", False), ("not_home", False), ("weird", None), (None, None)],
)
def test_parse_bool(state, expected) -> None:
    assert parse_bool(state) is expected


# ---------------------------------------------------------------- car mapping


def _fleet(entity_id: str, key: str, disabled: bool = False) -> RegistryEntry:
    return RegistryEntry(entity_id, "tesla_fleet", key, disabled)


FLEET_ENTRIES = [
    _fleet("binary_sensor.car_cable", "charge_state_conn_charge_cable"),
    _fleet("binary_sensor.car_status", "state"),
    _fleet("device_tracker.car_location", "location"),
    _fleet("sensor.car_battery", "charge_state_battery_level"),
    _fleet("number.car_limit", "charge_state_charge_limit_soc"),
    _fleet("sensor.car_charging", "charge_state_charging_state"),
    _fleet("sensor.car_current", "charge_state_charger_actual_current"),
    _fleet("sensor.car_voltage", "charge_state_charger_voltage"),
    _fleet("sensor.car_power", "charge_state_charger_power"),
    _fleet("switch.car_charge", "charge_state_charging_state"),
    _fleet("number.car_amps", "charge_state_charge_current_request"),
    # Same key, other domain: must not be confused.
    _fleet("sensor.car_cable_type", "charge_state_conn_charge_cable", disabled=True),
    RegistryEntry("sensor.other", "other_platform", "charge_state_battery_level"),
]


def test_map_entities_fleet() -> None:
    m = map_entities("tesla_fleet", FLEET_ENTRIES)
    assert m[Role.PLUGGED_IN] == "binary_sensor.car_cable"
    assert m[Role.CHARGING_STATE] == "sensor.car_charging"
    assert m[Role.CHARGE_SWITCH] == "switch.car_charge"
    assert m[Role.CHARGE_CURRENT] == "number.car_amps"
    assert m[Role.SOC] == "sensor.car_battery"
    assert len(m) == 11
    assert missing_roles(m) == []


def test_map_entities_disabled_and_missing() -> None:
    entries = [e for e in FLEET_ENTRIES if e.entity_id != "switch.car_charge"]
    entries.append(_fleet("switch.car_charge", "charge_state_charging_state", disabled=True))
    m = map_entities("tesla_fleet", entries)
    assert Role.CHARGE_SWITCH not in m
    assert missing_roles(m) == [Role.CHARGE_SWITCH]


def test_map_entities_unknown_platform() -> None:
    assert map_entities("nope", FLEET_ENTRIES) == {}


def test_vin_helpers() -> None:
    assert is_vin(VIN)
    assert not is_vin("12345")
    assert not is_vin("5YJ3E1EA7KF00000O")  # contains O
    assert not is_vin(None)
    assert vin_from_identifiers({("tesla_fleet", VIN)}, "tesla_fleet") == VIN
    assert vin_from_identifiers({("tesla_fleet", "1234")}, "tesla_fleet") is None
    assert vin_from_identifiers({("other", VIN)}, "tesla_fleet") is None


# ---------------------------------------------------------------- energy split


def test_split_all_solar() -> None:
    # 8 kW solar, house 1 kW, car 5 kW, 2 kW exported.
    s = split_car_power(pv_w=8000, grid_w=-2000, battery_w=0, car_w=5000)
    assert (s.house_w, s.solar_w, s.battery_w, s.grid_w) == (1000, 5000, 0, 0)


def test_split_solar_and_grid() -> None:
    # 3 kW solar, house 1 kW, car 11 kW -> 2 kW solar, 9 kW grid.
    s = split_car_power(pv_w=3000, grid_w=9000, battery_w=0, car_w=11000)
    assert (s.house_w, s.solar_w, s.battery_w, s.grid_w) == (1000, 2000, 0, 9000)


def test_split_battery_feeds_car() -> None:
    # Night: house 800 W, car 11 kW; battery delivers 5 kW, grid 6.8 kW.
    s = split_car_power(pv_w=0, grid_w=6800, battery_w=-5000, car_w=11000)
    assert s.house_w == 800
    assert s.solar_w == 0
    assert s.battery_w == pytest.approx(4200)  # 800 W of battery goes to the house first
    assert s.grid_w == pytest.approx(6800)


def test_split_no_car_and_missing_grid() -> None:
    s = split_car_power(pv_w=2000, grid_w=-500, battery_w=1000, car_w=0)
    assert (s.house_w, s.car_w, s.solar_w, s.grid_w) == (500, 0, 0, 0)
    assert split_car_power(1000, None, None, 0) is None


def test_split_never_negative() -> None:
    s = split_car_power(pv_w=None, grid_w=-100, battery_w=None, car_w=3000)
    assert s.house_w == 0 and s.solar_w == 0 and s.grid_w >= 0


def test_energy_kwh() -> None:
    assert energy_kwh(3600, timedelta(hours=1), timedelta(hours=2)) == pytest.approx(3.6)
    assert energy_kwh(3600, timedelta(hours=3), timedelta(hours=2)) == 0
    assert energy_kwh(-100, timedelta(seconds=30), timedelta(minutes=2)) == 0
    assert energy_kwh(100, timedelta(0), timedelta(minutes=2)) == 0


# ---------------------------------------------------------------- discovery


def _c(eid, dev="inv", dc="power", unit="W", platform="inverter_modbus", key=None) -> Candidate:
    return Candidate(eid, dev, dc, unit, platform, key)


CANDIDATES = [
    _c("sensor.inverter_meter_active_power"),
    _c("sensor.inverter_pv_power_total"),
    _c("sensor.inverter_pv_power_1"),
    _c("sensor.inverter_battery_power"),
    _c("sensor.inverter_house_total_load"),
    _c("sensor.inverter_maximum_battery_charge_power"),
    _c("sensor.inverter_battery_soc", dc="battery", unit="%"),
    _c("sensor.inverter_battery_soc_min_on_grid", dc=None, unit="%"),
    _c("sensor.phone_battery_level", dev="phone", dc="battery", unit="%", platform="mobile_app"),
    _c("sensor.wc_total_power", dev="wc", unit="kW", platform="tesla_wall_connector", key="total_power_w"),
    _c("sensor.wall_connector_vehicle", dev="wc2", dc=None, unit=None, platform="tesla_fleet", key="vin"),
    _c(
        "sensor.car_battery_level",
        dev="car",
        dc="battery",
        unit="%",
        platform="tesla_fleet",
        key="charge_state_battery_level",
    ),
]


def test_suggest_inverter_setup() -> None:
    s = suggest(CANDIDATES, EnergyAnchors(frozenset({"inv"}), frozenset({"inv"}), frozenset({"inv"})))
    assert s == {
        CONF_GRID_POWER: "sensor.inverter_meter_active_power",
        CONF_PV_POWER: "sensor.inverter_pv_power_total",
        CONF_BATTERY_POWER: "sensor.inverter_battery_power",
        CONF_BATTERY_SOC: "sensor.inverter_battery_soc",
        CONF_CHARGER_POWER: "sensor.wc_total_power",
        CONF_CHARGER_VIN: "sensor.wall_connector_vehicle",
    }


def test_suggest_nothing() -> None:
    assert suggest([], EnergyAnchors()) == {}


def test_suggest_prefers_energy_dashboard_device() -> None:
    cands = [_c("sensor.a_grid_power", dev="other"), _c("sensor.b_grid_power", dev="meter")]
    s = suggest(cands, EnergyAnchors(grid=frozenset({"meter"})))
    assert s[CONF_GRID_POWER] == "sensor.b_grid_power"


def test_supply_standard() -> None:
    from custom_components.tesla_sun_charge.const import supply_standard

    assert supply_standard("RO") == (230.0, 230.0, 3)
    assert supply_standard(None) == (230.0, 230.0, 3)
    assert supply_standard("US") == (120.0, 240.0, 2)
    assert supply_standard("JP") == (100.0, 200.0, 2)


def test_suggest_phase_power_and_voltage() -> None:
    from custom_components.tesla_sun_charge.const import CONF_GRID_VOLTAGE, CONF_PHASE_POWER

    cands = [
        Candidate("sensor.meter_active_power", None, "power", "W", "modbus"),
        *(Candidate(f"sensor.meter_active_power_{p}", None, "power", "W", "modbus") for p in ("l1", "l2", "l3")),
        Candidate("sensor.wc_grid_voltage", None, "voltage", "V", "tesla_wall_connector"),
    ]
    got = suggest(cands, EnergyAnchors())
    assert got[CONF_GRID_POWER] == "sensor.meter_active_power"
    assert [got[k] for k in CONF_PHASE_POWER] == [f"sensor.meter_active_power_{p}" for p in ("l1", "l2", "l3")]
    assert got[CONF_GRID_VOLTAGE] == "sensor.wc_grid_voltage"
