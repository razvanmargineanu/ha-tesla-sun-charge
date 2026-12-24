"""Tests for the optional Packwatch solar/home-battery/grid telemetry push."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
import logging

import aiohttp
from freezegun.api import FrozenDateTimeFactory
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.tesla_sun_charge.const import (
    CONF_CAR_CHARGER,
    CONF_MAX_AMPS,
    CONF_MIN_AMPS,
    CONF_PACKWATCH_TOKEN,
    CONF_PACKWATCH_URL,
    CONF_PHASES,
    DOMAIN,
    SUBENTRY_CAR,
)
from custom_components.tesla_sun_charge.diagnostics import async_get_config_entry_diagnostics
from custom_components.tesla_sun_charge.packwatch import (
    PackwatchResult,
    PackwatchState,
    async_ping,
    async_push_energy_source,
    build_energy_source_payload,
    normalize_base_url,
)
from tests.test_integration import (
    CAR,
    CAR_KEYS,
    GRID,
    PV,
    SITE_DATA,
    VIN,
    car_subentry,
    set_car,
    set_site,
)


@pytest.fixture
def car_device(hass: HomeAssistant) -> str:
    """Create a Tesla Fleet car device and its entities in registries."""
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


PW_URL = "https://packwatch.example.com"
PW_TOKEN = "pw_super_secret_test_token_12345"  # noqa: S105
PING_URL = f"{PW_URL}/api/vehicles/{VIN}/energy-source/ping"
INGEST_URL = f"{PW_URL}/api/vehicles/{VIN}/energy-source"
SYNC_URL = f"{PW_URL}/api/vehicles/{VIN}/charge-control/sync"


def _ingest_calls(aioclient_mock: AiohttpClientMocker) -> list:
    return [c for c in aioclient_mock.mock_calls if str(c[1]) == INGEST_URL]


# ------------------------------------------------------------------ pure tests


def test_normalize_base_url() -> None:
    assert normalize_base_url("https://packwatch.example.com/") == "https://packwatch.example.com"
    assert normalize_base_url("  http://localhost:8080///  ") == "http://localhost:8080"
    assert normalize_base_url("https://packwatch.example.com/sub/") == "https://packwatch.example.com/sub"
    assert normalize_base_url("") is None
    assert normalize_base_url(None) is None
    assert normalize_base_url("ftp://packwatch.example.com") is None
    assert normalize_base_url("packwatch.example.com") is None
    assert normalize_base_url("https://packwatch.example.com/has space") is None


def test_build_payload_clamps_negative_noise_and_omits_unavailable() -> None:
    payload = build_energy_source_payload(
        1_765_650_000_000,
        solar_kw=4.2,
        home_battery_kw=-0.01,
        grid_kw=-0.0,
        solar_kwh_total=124.5,
        home_battery_kwh_total=float("nan"),
        grid_kwh_total=float("inf"),
    )
    assert payload == {
        "ts_ms": 1_765_650_000_000,
        "solar_kw": 4.2,
        "home_battery_kw": 0.0,
        "grid_kw": 0.0,
        "solar_kwh_total": 124.5,
    }
    assert "home_battery_kwh_total" not in payload
    assert "grid_kwh_total" not in payload


def test_build_payload_omits_none_and_neg_inf() -> None:
    payload = build_energy_source_payload(
        1_765_650_000_000,
        solar_kw=None,
        home_battery_kw=float("-inf"),
        grid_kw=1.23456,
        solar_kwh_total=None,
        home_battery_kwh_total=None,
        grid_kwh_total=-0.0001,
    )
    assert payload == {
        "ts_ms": 1_765_650_000_000,
        "grid_kw": 1.2346,
        "grid_kwh_total": 0.0,
    }


def test_packwatch_state_backoff_and_recovery() -> None:
    state = PackwatchState(configured=True, url=PW_URL)
    assert state.status_text() == "Configured"

    t0 = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    err = PackwatchResult(ok=False, http_status=500, error_code="http_error", error_message="HTTP 500")

    assert state.record_failure(t0, err, is_push=True) is True  # 1st failure warns
    assert state.status_text() == "Error: HTTP 500"
    assert state.should_skip_for_backoff(t0 + timedelta(seconds=29)) is True
    assert state.should_skip_for_backoff(t0 + timedelta(seconds=30)) is False

    # 2nd..4th failures suppress warnings and increase backoff
    assert state.record_failure(t0 + timedelta(seconds=30), err, is_push=True) is False
    assert state.should_skip_for_backoff(t0 + timedelta(seconds=89)) is True
    assert state.should_skip_for_backoff(t0 + timedelta(seconds=90)) is False

    assert state.record_failure(t0 + timedelta(seconds=90), err, is_push=True) is False
    assert state.record_failure(t0 + timedelta(seconds=210), err, is_push=True) is False
    assert state.record_failure(t0 + timedelta(seconds=450), err, is_push=True) is True  # 5th warns again

    # Recovery clears error and backoff
    state.record_success(t0 + timedelta(minutes=20), PackwatchResult(ok=True, http_status=202), is_push=True)
    assert state.status_text() == "Connected"
    assert state.consecutive_failures == 0
    assert state.should_skip_for_backoff(t0 + timedelta(minutes=20)) is False


# ------------------------------------------------------------------ HTTP tests


async def test_ping_success_and_401(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    session = async_get_clientsession(hass)
    aioclient_mock.get(
        PING_URL,
        status=200,
        json={"ok": True, "vin": VIN, "server_time_ms": 1_765_650_000_000, "last_sample_ms": 1_765_649_970_000},
    )
    ok = await async_ping(session, f"{PW_URL}/", VIN, PW_TOKEN)
    assert ok.ok is True
    assert ok.http_status == 200
    assert ok.last_sample_ms == 1_765_649_970_000
    assert aioclient_mock.mock_calls[-1][3]["Authorization"] == f"Bearer {PW_TOKEN}"

    aioclient_mock.clear_requests()
    aioclient_mock.get(PING_URL, status=401, json={"error": "unauthorized"})
    denied = await async_ping(session, PW_URL, VIN, PW_TOKEN)
    assert denied.ok is False
    assert denied.http_status == 401
    assert denied.error_code == "invalid_auth"
    assert PW_TOKEN not in (denied.error_message or "")


async def test_push_accepts_202_and_dry_run_200(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    session = async_get_clientsession(hass)
    aioclient_mock.post(INGEST_URL, status=202, json={"ok": True, "ts_ms": 1_765_650_000_000})
    payload = build_energy_source_payload(1_765_650_000_000, solar_kw=4.2, home_battery_kw=0.0, grid_kw=0.0)
    res = await async_push_energy_source(session, PW_URL, VIN, PW_TOKEN, payload)
    assert res.ok is True
    assert res.http_status == 202
    assert aioclient_mock.mock_calls[-1][3]["Authorization"] == f"Bearer {PW_TOKEN}"
    assert aioclient_mock.mock_calls[-1][2] == payload

    aioclient_mock.clear_requests()
    aioclient_mock.post(f"{INGEST_URL}?dry_run=true", status=200, json={"ok": True, "dry_run": True})
    dry = await async_push_energy_source(session, PW_URL, VIN, PW_TOKEN, payload, dry_run=True)
    assert dry.ok is True
    assert dry.http_status == 200


# ------------------------------------------------------------------ config flow


async def _setup_entry_only(hass: HomeAssistant) -> MockConfigEntry:
    set_site(hass, grid_export_w=0, pv_w=0, battery_w=0)
    entry = MockConfigEntry(domain=DOMAIN, title="Tesla Sun Charge", data=SITE_DATA)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_car_subentry_validates_packwatch_ping_on_save(
    hass: HomeAssistant, car_device: str, aioclient_mock: AiohttpClientMocker
) -> None:
    entry = await _setup_entry_only(hass)

    # Start Add car flow -> select device
    flow = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_CAR),
        context={"source": config_entries.SOURCE_USER},
    )
    flow = await hass.config_entries.subentries.async_configure(flow["flow_id"], {"device_id": car_device})
    assert flow["step_id"] == "settings"

    base_input = {CONF_CAR_CHARGER: "wall_connector", CONF_MIN_AMPS: 6, CONF_MAX_AMPS: 16, CONF_PHASES: "3"}

    # Missing token when URL is set
    flow = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {**base_input, CONF_PACKWATCH_URL: PW_URL}
    )
    assert flow["type"] is FlowResultType.FORM
    assert flow["errors"] == {CONF_PACKWATCH_TOKEN: "packwatch_token_required"}

    # 401 from Packwatch ping shows clear auth error
    aioclient_mock.get(PING_URL, status=401)
    flow = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {**base_input, CONF_PACKWATCH_URL: PW_URL, CONF_PACKWATCH_TOKEN: PW_TOKEN}
    )
    assert flow["type"] is FlowResultType.FORM
    assert flow["errors"] == {CONF_PACKWATCH_TOKEN: "packwatch_invalid_auth"}

    # Network error from Packwatch ping shows connection error
    aioclient_mock.clear_requests()
    aioclient_mock.get(PING_URL, exc=aiohttp.ClientConnectionError("refused"))
    flow = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {**base_input, CONF_PACKWATCH_URL: PW_URL, CONF_PACKWATCH_TOKEN: PW_TOKEN}
    )
    assert flow["type"] is FlowResultType.FORM
    assert flow["errors"] == {CONF_PACKWATCH_URL: "packwatch_cannot_connect"}

    # 500 from Packwatch ping shows HTTP error
    aioclient_mock.clear_requests()
    aioclient_mock.get(PING_URL, status=500)
    flow = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {**base_input, CONF_PACKWATCH_URL: PW_URL, CONF_PACKWATCH_TOKEN: PW_TOKEN}
    )
    assert flow["type"] is FlowResultType.FORM
    assert flow["errors"] == {CONF_PACKWATCH_URL: "packwatch_http_error"}

    # 200 OK succeeds and strips trailing slash
    aioclient_mock.clear_requests()
    aioclient_mock.get(PING_URL, status=200, json={"ok": True, "vin": VIN})
    flow = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {**base_input, CONF_PACKWATCH_URL: f"{PW_URL}/", CONF_PACKWATCH_TOKEN: PW_TOKEN}
    )
    assert flow["type"] is FlowResultType.CREATE_ENTRY
    assert flow["data"][CONF_PACKWATCH_URL] == PW_URL
    assert flow["data"][CONF_PACKWATCH_TOKEN] == PW_TOKEN


# ------------------------------------------------------------------ push loop, button, sensor, diagnostics


async def _setup_with_packwatch(hass: HomeAssistant, device_id: str) -> MockConfigEntry:
    set_site(hass, grid_export_w=0, pv_w=0, battery_w=0, wc_kw=0, wc_vin=VIN)
    set_car(hass, plugged=True, charging=False, soc=50, limit=80, amps_request=6, actual=0)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Tesla Sun Charge",
        data=SITE_DATA,
        subentries_data=[
            car_subentry(
                device_id,
                **{CONF_PACKWATCH_URL: PW_URL, CONF_PACKWATCH_TOKEN: PW_TOKEN},
            )
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_test_button_and_diagnostic_sensor(
    hass: HomeAssistant, car_device: str, aioclient_mock: AiohttpClientMocker
) -> None:
    await _setup_with_packwatch(hass, car_device)

    status = hass.states.get("sensor.test_car_sun_charge_packwatch_status")
    assert status is not None
    assert status.state == "Configured"
    assert status.attributes["configured"] is True
    assert status.attributes["url"] == PW_URL
    assert PW_TOKEN not in json.dumps(dict(status.attributes))

    # Successful test button press
    aioclient_mock.get(
        PING_URL,
        status=200,
        json={"ok": True, "vin": VIN, "server_time_ms": 1_765_650_000_000, "last_sample_ms": 1_765_649_000_000},
    )
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.test_car_sun_charge_test_packwatch_connection"}, blocking=True
    )
    status = hass.states.get("sensor.test_car_sun_charge_packwatch_status")
    assert status.state == "Connected"
    assert status.attributes["last_http_status"] == 200
    assert status.attributes["last_sample_ms"] == 1_765_649_000_000
    assert status.attributes["last_test"] is not None

    # Failed test button press updates sensor to Error and raises HomeAssistantError
    aioclient_mock.clear_requests()
    aioclient_mock.get(PING_URL, status=401)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "button", "press", {"entity_id": "button.test_car_sun_charge_test_packwatch_connection"}, blocking=True
        )
    status = hass.states.get("sensor.test_car_sun_charge_packwatch_status")
    assert status.state.startswith("Error: Unauthorized (HTTP 401)")
    assert status.attributes["last_http_status"] == 401
    assert PW_TOKEN not in status.state


async def test_push_only_while_charging_plus_final_stop_sample(
    hass: HomeAssistant,
    car_device: str,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    aioclient_mock.post(INGEST_URL, status=202, json={"ok": True})
    aioclient_mock.post(SYNC_URL, status=200, json={"ok": True, "request": None})
    await _setup_with_packwatch(hass, car_device)

    # Idle on initial setup -> no POST sent
    assert len(_ingest_calls(aioclient_mock)) == 0

    # Still idle 30 s later -> still no POST
    freezer.tick(timedelta(seconds=30))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert len(_ingest_calls(aioclient_mock)) == 0

    # Car starts charging at 5.0 kW: 4.2 kW solar + 0.8 kW home battery discharging, 0 kW grid
    # House load = 0, PV = 4200 W, battery = +800 W (discharging since battery_charging_positive=False), grid = 0 W
    set_site(hass, grid_export_w=0, pv_w=4200, battery_w=800, wc_kw=5.0, wc_vin=VIN)
    set_car(hass, plugged=True, charging=True, soc=50, limit=80, amps_request=7, actual=7)
    await hass.async_block_till_done()
    # Watched charging_state change triggers an immediate refresh
    assert len(_ingest_calls(aioclient_mock)) == 1

    # 30 s later -> periodic push with integrated energy counters
    freezer.tick(timedelta(seconds=30))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()

    assert len(_ingest_calls(aioclient_mock)) == 2
    method, url, body, headers = _ingest_calls(aioclient_mock)[-1]
    assert method == "POST"
    assert str(url) == INGEST_URL
    assert headers["Authorization"] == f"Bearer {PW_TOKEN}"
    assert body["solar_kw"] == pytest.approx(4.2, abs=0.01)
    assert body["home_battery_kw"] == pytest.approx(0.8, abs=0.01)
    assert body["grid_kw"] == 0.0
    assert body["solar_kwh_total"] > 0.0
    assert body["home_battery_kwh_total"] > 0.0
    assert body["grid_kwh_total"] == 0.0
    assert isinstance(body["ts_ms"], int)

    status = hass.states.get("sensor.test_car_sun_charge_packwatch_status")
    assert status.state == "Connected"
    assert status.attributes["last_http_status"] == 202
    assert status.attributes["last_push"] is not None

    # Charging stops -> exactly one final stop sample with 0 kW and final cumulative kWh
    set_site(hass, grid_export_w=4200, pv_w=4200, battery_w=0, wc_kw=0.0, wc_vin=VIN)
    set_car(hass, plugged=True, charging=False, soc=51, limit=80, amps_request=7, actual=0)
    await hass.async_block_till_done()

    assert len(_ingest_calls(aioclient_mock)) == 3
    stop_body = _ingest_calls(aioclient_mock)[-1][2]
    assert stop_body["solar_kw"] == 0.0
    assert stop_body["home_battery_kw"] == 0.0
    assert stop_body["grid_kw"] == 0.0
    assert stop_body["solar_kwh_total"] == body["solar_kwh_total"]
    assert stop_body["home_battery_kwh_total"] == body["home_battery_kwh_total"]

    # Next idle 30 s cycle -> no further POST
    freezer.tick(timedelta(seconds=30))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert len(_ingest_calls(aioclient_mock)) == 3


async def test_push_omits_unavailable_sensors(
    hass: HomeAssistant,
    car_device: str,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    aioclient_mock.post(INGEST_URL, status=202, json={"ok": True})
    aioclient_mock.post(SYNC_URL, status=200, json={"ok": True, "request": None})
    await _setup_with_packwatch(hass, car_device)

    # Grid sensor unavailable while car is charging -> omit live kW fields, keep ts_ms + kWh totals
    set_site(hass, grid_export_w=0, pv_w=4200, battery_w=0, wc_kw=4.2, wc_vin=VIN)
    hass.states.async_set(GRID, "unavailable")
    set_car(hass, plugged=True, charging=True, soc=50, limit=80, amps_request=6, actual=6)
    await hass.async_block_till_done()

    assert len(_ingest_calls(aioclient_mock)) == 1
    body = _ingest_calls(aioclient_mock)[0][2]
    assert "solar_kw" not in body
    assert "home_battery_kw" not in body
    assert "grid_kw" not in body
    assert "ts_ms" in body

    # Grid returns, PV sensor goes unavailable -> omit solar_kw, include grid_kw and home_battery_kw
    set_site(hass, grid_export_w=-4200, pv_w=0, battery_w=0, wc_kw=4.2, wc_vin=VIN)
    hass.states.async_set(PV, "unavailable")
    freezer.tick(timedelta(seconds=30))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()

    assert len(_ingest_calls(aioclient_mock)) == 2
    body2 = _ingest_calls(aioclient_mock)[1][2]
    assert "solar_kw" not in body2
    assert body2["grid_kw"] == pytest.approx(4.2, abs=0.01)
    assert body2["home_battery_kw"] == 0.0


async def test_packwatch_failure_never_blocks_charging_control_or_leaks_token(
    hass: HomeAssistant,
    car_device: str,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Packwatch times out on every push
    aioclient_mock.post(INGEST_URL, exc=TimeoutError("timed out"))
    aioclient_mock.post(SYNC_URL, status=200, json={"ok": True, "request": None})
    entry = await _setup_with_packwatch(hass, car_device)

    # Enable solar control and set Max mode so control sends commands even while Packwatch fails
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.tesla_sun_charge_control_cars"}, blocking=True
    )
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": "select.test_car_sun_charge_charge_mode", "option": "max"},
        blocking=True,
    )
    # Mock Fleet services after setup so HA's own switch/number setup does not overwrite them
    turn_on = async_mock_service(hass, "switch", "turn_on")
    set_amps = async_mock_service(hass, "number", "set_value")

    set_site(hass, grid_export_w=5000, pv_w=6000, battery_w=0, wc_kw=4.2, wc_vin=VIN)
    set_car(hass, plugged=True, charging=True, soc=50, limit=80, amps_request=6, actual=6)

    with caplog.at_level(logging.WARNING, logger="custom_components.tesla_sun_charge"):
        freezer.tick(timedelta(seconds=30))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()

    # Normal solar charging control still sent the 16 A command despite Packwatch timeout
    assert any(c.data == {"entity_id": CAR["amps"], "value": 16} for c in set_amps)
    assert len(turn_on) == 0  # already charging

    status = hass.states.get("sensor.test_car_sun_charge_packwatch_status")
    assert status.state == "Error: Connection timed out"
    assert status.attributes["consecutive_failures"] == 1
    assert len(_ingest_calls(aioclient_mock)) == 1

    # Next cycle within 30 s backoff window -> skipped (no duplicate HTTP call)
    freezer.tick(timedelta(seconds=15))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert len(_ingest_calls(aioclient_mock)) == 1

    # Verify token never appears in logs or diagnostics
    assert PW_TOKEN not in caplog.text
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert PW_TOKEN not in json.dumps(diag)
    assert diag["cars"]["Test Car"]["packwatch"]["configured"] is True
    assert diag["cars"]["Test Car"]["packwatch"]["url"] == PW_URL


async def test_reconfigure_car_clears_packwatch_when_both_fields_empty(
    hass: HomeAssistant, car_device: str, aioclient_mock: AiohttpClientMocker
) -> None:
    entry = await _setup_with_packwatch(hass, car_device)
    subentry_id = next(iter(entry.subentries))

    flow = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_CAR),
        context={"source": config_entries.SOURCE_RECONFIGURE, "subentry_id": subentry_id},
    )
    assert flow["step_id"] == "reconfigure"

    # Clearing both Packwatch fields succeeds without any HTTP call and removes them
    flow = await hass.config_entries.subentries.async_configure(
        flow["flow_id"],
        {
            CONF_CAR_CHARGER: "wall_connector",
            CONF_MIN_AMPS: 6,
            CONF_MAX_AMPS: 16,
            CONF_PHASES: "3",
        },
    )
    assert flow["type"] is FlowResultType.ABORT
    assert flow["reason"] == "reconfigure_successful"
    assert len(aioclient_mock.mock_calls) == 0

    sub = entry.subentries[subentry_id]
    assert CONF_PACKWATCH_URL not in sub.data
    assert CONF_PACKWATCH_TOKEN not in sub.data
    await hass.async_block_till_done()
    status = hass.states.get("sensor.test_car_sun_charge_packwatch_status")
    assert status.state == "Not configured"
