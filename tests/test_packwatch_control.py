"""Tests for the optional Packwatch charge control sync (charge mode and charge limit)."""

from __future__ import annotations

from datetime import timedelta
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
    CONF_PACKWATCH_CONTROL,
    CONF_PACKWATCH_TOKEN,
    CONF_PACKWATCH_URL,
    CONF_PHASES,
    DOMAIN,
    SUBENTRY_CAR,
)
from custom_components.tesla_sun_charge.packwatch import (
    ControlRequest,
    async_sync_control,
    build_control_payload,
    parse_control_request,
)
from tests.test_integration import CAR, CAR_KEYS, SITE_DATA, VIN, car_subentry, eid, set_car, set_site
from tests.test_packwatch import PING_URL, PW_TOKEN, PW_URL

SYNC_URL = f"{PW_URL}/api/vehicles/{VIN}/charge-control/sync"
NO_REQUEST = {"ok": True, "server_time_ms": 1_765_650_000_000, "request": None}


def with_request(**request) -> dict:
    return {**NO_REQUEST, "request": request}


@pytest.fixture
def control_car_device(hass: HomeAssistant) -> str:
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


# ------------------------------------------------------------------ pure tests


def test_build_control_payload() -> None:
    assert build_control_payload("auto") == {"mode": "auto", "remote_control": True}
    assert build_control_payload("auto", remote_control=False) == {"mode": "auto", "remote_control": False}
    assert build_control_payload(
        "max", charge_limit=79.6, control_enabled=False, answer={"id": 4, "ok": True, "error": None}
    ) == {
        "mode": "max",
        "remote_control": True,
        "charge_limit": 80,
        "control_enabled": False,
        "applied": {"id": 4, "ok": True, "error": None},
    }
    assert "charge_limit" not in build_control_payload("auto", charge_limit=float("nan"))
    assert "charge_limit" not in build_control_payload("auto", charge_limit=140)


def test_parse_control_request() -> None:
    assert parse_control_request(NO_REQUEST) is None
    assert parse_control_request(None) is None
    assert parse_control_request({"request": "max"}) is None
    assert parse_control_request({"request": {"mode": "max"}}) is None  # no id
    assert parse_control_request({"request": {"id": True, "mode": "max"}}) is None
    assert parse_control_request(with_request(id=7, mode="max")) == ControlRequest(id=7, mode="max")
    assert parse_control_request(with_request(id=8, charge_limit=90)) == ControlRequest(id=8, charge_limit=90.0)
    assert parse_control_request(with_request(id=9, mode="", charge_limit="90")) == ControlRequest(id=9)


async def test_sync_control_results(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    session = async_get_clientsession(hass)
    payload = build_control_payload("auto", charge_limit=80)

    aioclient_mock.post(SYNC_URL, status=200, json=with_request(id=3, mode="off"))
    result, request = await async_sync_control(session, f"{PW_URL}/", VIN, PW_TOKEN, payload)
    assert result.ok
    assert request == ControlRequest(id=3, mode="off")
    method, url, body, headers = aioclient_mock.mock_calls[-1]
    assert (method, str(url), body) == ("POST", SYNC_URL, payload)
    assert headers["Authorization"] == f"Bearer {PW_TOKEN}"

    for status, code, text in (
        (401, "invalid_auth", "Unauthorized"),
        (404, "http_error", "no charge control"),
        (500, "http_error", "HTTP 500"),
    ):
        aioclient_mock.clear_requests()
        aioclient_mock.post(SYNC_URL, status=status)
        result, request = await async_sync_control(session, PW_URL, VIN, PW_TOKEN, payload)
        assert (result.ok, result.error_code, request) == (False, code, None)
        assert text in (result.error_message or "")
        assert PW_TOKEN not in (result.error_message or "")

    aioclient_mock.clear_requests()
    aioclient_mock.post(SYNC_URL, exc=aiohttp.ClientConnectionError("refused"))
    result, request = await async_sync_control(session, PW_URL, VIN, PW_TOKEN, payload)
    assert (result.ok, result.error_code, request) == (False, "cannot_connect", None)


# ------------------------------------------------------------------ sync loop


async def _setup(hass: HomeAssistant, device_id: str, control: bool = True) -> MockConfigEntry:
    set_site(hass, grid_export_w=0, pv_w=0, battery_w=0, wc_kw=0, wc_vin=VIN)
    set_car(hass, plugged=True, charging=False, soc=50, limit=80, amps_request=6, actual=0)
    hass.states.async_set(CAR["limit"], "80", {"unit_of_measurement": "%", "min": 50, "max": 100})
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Tesla Sun Charge",
        data=SITE_DATA,
        subentries_data=[
            car_subentry(
                device_id,
                **{CONF_PACKWATCH_URL: PW_URL, CONF_PACKWATCH_TOKEN: PW_TOKEN, CONF_PACKWATCH_CONTROL: control},
            )
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: int = 15) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)


def _sync_bodies(aioclient_mock: AiohttpClientMocker) -> list[dict]:
    return [body for _method, url, body, _headers in aioclient_mock.mock_calls if str(url).split("?")[0] == SYNC_URL]


def _sync_urls(aioclient_mock: AiohttpClientMocker) -> list[str]:
    return [str(url) for _method, url, _body, _headers in aioclient_mock.mock_calls if str(url).startswith(SYNC_URL)]


async def test_read_only_sync_reports_remote_control_false_and_ignores_requests(
    hass: HomeAssistant,
    control_car_device: str,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """When Packwatch is configured without remote control, report remote_control: false and never apply requests."""
    aioclient_mock.post(SYNC_URL, status=200, json=with_request(id=99, mode="max", charge_limit=95))
    await _setup(hass, control_car_device, control=False)
    set_value = async_mock_service(hass, "number", "set_value")

    await _tick(hass, freezer)
    assert _sync_bodies(aioclient_mock) == [
        {"mode": "manual", "remote_control": False, "charge_limit": 80, "control_enabled": False}
    ]
    assert _sync_urls(aioclient_mock) == [SYNC_URL]  # read-only: no waiting
    assert hass.states.get(eid(hass, "select", "mode")).state == "manual"
    assert set_value == []

    status = hass.states.get("sensor.test_car_sun_charge_packwatch_status")
    assert status.attributes["control"] is False
    assert status.attributes["control_connected"] is True


async def test_read_only_sync_backs_off_quietly_on_404(
    hass: HomeAssistant,
    control_car_device: str,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Older Packwatch servers without /charge-control/sync back off quietly when remote control is off."""
    aioclient_mock.post(SYNC_URL, status=404)
    await _setup(hass, control_car_device, control=False)
    with caplog.at_level(logging.WARNING, logger="custom_components.tesla_sun_charge"):
        caplog.clear()
        await _tick(hass, freezer)
        await _tick(hass, freezer, 300)  # still within 600 s quiet backoff
    assert len(_sync_bodies(aioclient_mock)) == 1
    assert [
        r
        for r in caplog.records
        if r.name.startswith("custom_components.tesla_sun_charge") and r.levelno >= logging.WARNING
    ] == []


async def test_reports_mode_and_limit_every_15_seconds(
    hass: HomeAssistant,
    control_car_device: str,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    aioclient_mock.post(SYNC_URL, status=200, json=NO_REQUEST)
    await _setup(hass, control_car_device)
    assert _sync_bodies(aioclient_mock) == []

    await _tick(hass, freezer)
    assert _sync_bodies(aioclient_mock) == [
        {"mode": "manual", "remote_control": True, "charge_limit": 80, "control_enabled": False}
    ]
    assert aioclient_mock.mock_calls[-1][3]["Authorization"] == f"Bearer {PW_TOKEN}"

    # A change made in Home Assistant shows up in the next report.
    await hass.services.async_call(
        "select", "select_option", {"entity_id": eid(hass, "select", "mode"), "option": "auto"}, blocking=True
    )
    await _tick(hass, freezer)
    assert _sync_bodies(aioclient_mock)[-1]["mode"] == "auto"
    status = hass.states.get("sensor.test_car_sun_charge_packwatch_status")
    assert status.attributes["control"] is True
    assert status.attributes["control_connected"] is True
    assert status.attributes["control_last_error"] is None


async def test_trip_planner_handoff_switches_auto_to_manual_and_acks(
    hass: HomeAssistant,
    control_car_device: str,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """Packwatch Trip Planner requests mode='manual'; Sun Charge switches and immediately acks."""
    aioclient_mock.post(SYNC_URL, status=200, json=with_request(id=42, mode="manual"))
    await _setup(hass, control_car_device)
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.tesla_sun_charge_control_cars"}, blocking=True
    )
    await hass.services.async_call(
        "select", "select_option", {"entity_id": eid(hass, "select", "mode"), "option": "auto"}, blocking=True
    )

    await _tick(hass, freezer)
    assert hass.states.get(eid(hass, "select", "mode")).state == "manual"
    bodies = _sync_bodies(aioclient_mock)
    assert len(bodies) == 3  # report, answer, then straight back to waiting
    assert bodies[0] == {"mode": "auto", "remote_control": True, "charge_limit": 80, "control_enabled": True}
    assert bodies[1] == {
        "mode": "manual",
        "remote_control": True,
        "charge_limit": 80,
        "control_enabled": True,
        "applied": {"id": 42, "ok": True, "error": None},
    }


async def test_applies_a_change_made_in_packwatch_and_answers(
    hass: HomeAssistant,
    control_car_device: str,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    aioclient_mock.post(SYNC_URL, status=200, json=with_request(id=7, mode="max", charge_limit=90))
    await _setup(hass, control_car_device)
    set_value = async_mock_service(hass, "number", "set_value")

    await _tick(hass, freezer)
    # The mode is the integration's own setting; the limit is a command to the car.
    assert hass.states.get(eid(hass, "select", "mode")).state == "max"
    assert [c.data for c in set_value] == [{"entity_id": CAR["limit"], "value": 90}]
    # Report (waiting for a change), then the answer right away with the new mode, then
    # straight back to waiting for the next change.
    bodies = _sync_bodies(aioclient_mock)
    assert len(bodies) == 3
    assert _sync_urls(aioclient_mock) == [f"{SYNC_URL}?wait=25", SYNC_URL, f"{SYNC_URL}?wait=25"]
    assert "applied" not in bodies[0]
    assert bodies[1]["mode"] == "max"
    assert bodies[1]["applied"] == {"id": 7, "ok": True, "error": None}
    status = hass.states.get("sensor.test_car_sun_charge_packwatch_status")
    assert status.attributes["control_last_request"] == "mode max, charge limit 90 %"

    # Packwatch hands out the same request again (it missed the answer): it is not
    # applied twice, only answered again.
    await _tick(hass, freezer)
    await _tick(hass, freezer)
    assert len(set_value) == 1
    assert _sync_bodies(aioclient_mock)[-1]["applied"] == {"id": 7, "ok": True, "error": None}

    # Once Packwatch has it, later reports carry no answer.
    aioclient_mock.clear_requests()
    aioclient_mock.post(SYNC_URL, status=200, json=NO_REQUEST)
    await _tick(hass, freezer)
    await _tick(hass, freezer)
    assert "applied" not in _sync_bodies(aioclient_mock)[-1]


async def test_limit_already_set_sends_no_command_and_unknown_mode_fails(
    hass: HomeAssistant,
    control_car_device: str,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    aioclient_mock.post(SYNC_URL, status=200, json=with_request(id=1, mode="turbo", charge_limit=80))
    await _setup(hass, control_car_device)
    set_value = async_mock_service(hass, "number", "set_value")
    await _tick(hass, freezer)
    assert set_value == []
    assert hass.states.get(eid(hass, "select", "mode")).state == "manual"
    # The answer (the next body waits for the next change again).
    assert _sync_bodies(aioclient_mock)[1]["applied"] == {"id": 1, "ok": False, "error": "unknown charge mode turbo"}


async def test_a_failed_car_command_is_reported(
    hass: HomeAssistant,
    control_car_device: str,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    async def fail(call) -> None:
        raise HomeAssistantError("vehicle unavailable")

    aioclient_mock.post(SYNC_URL, status=200, json=with_request(id=2, charge_limit=30))
    await _setup(hass, control_car_device)
    hass.services.async_register("number", "set_value", fail)
    await _tick(hass, freezer)
    answer = _sync_bodies(aioclient_mock)[1]["applied"]
    assert (answer["id"], answer["ok"]) == (2, False)
    assert "number.set_value failed: vehicle unavailable" in answer["error"]
    assert hass.states.get(eid(hass, "select", "mode")).state == "manual"  # the mode was not asked for


async def test_packwatch_down_backs_off_and_never_touches_the_car(
    hass: HomeAssistant,
    control_car_device: str,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    aioclient_mock.post(SYNC_URL, exc=aiohttp.ClientConnectionError("refused"))
    await _setup(hass, control_car_device)
    set_value = async_mock_service(hass, "number", "set_value")
    await _tick(hass, freezer)
    assert len(_sync_bodies(aioclient_mock)) == 1
    await _tick(hass, freezer)  # 15 s later: inside the 30 s backoff
    assert len(_sync_bodies(aioclient_mock)) == 1
    await _tick(hass, freezer, 30)
    assert len(_sync_bodies(aioclient_mock)) == 2
    assert set_value == []
    status = hass.states.get("sensor.test_car_sun_charge_packwatch_status")
    assert status.attributes["control_connected"] is False
    assert "Connection error" in status.attributes["control_last_error"]
    assert PW_TOKEN not in str(dict(status.attributes))


async def test_car_option_needs_packwatch_url_and_token(
    hass: HomeAssistant,
    control_car_device: str,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    set_site(hass, grid_export_w=0, pv_w=0, battery_w=0)
    entry = MockConfigEntry(domain=DOMAIN, title="Tesla Sun Charge", data=SITE_DATA)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    flow = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_CAR), context={"source": config_entries.SOURCE_USER}
    )
    flow = await hass.config_entries.subentries.async_configure(flow["flow_id"], {"device_id": control_car_device})
    base_input = {CONF_CAR_CHARGER: "wall_connector", CONF_MIN_AMPS: 6, CONF_MAX_AMPS: 16, CONF_PHASES: "3"}

    flow = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {**base_input, CONF_PACKWATCH_CONTROL: True}
    )
    assert flow["type"] is FlowResultType.FORM
    assert flow["errors"] == {CONF_PACKWATCH_CONTROL: "packwatch_control_needs_packwatch"}

    aioclient_mock.get(PING_URL, status=200, json={"ok": True})
    flow = await hass.config_entries.subentries.async_configure(
        flow["flow_id"],
        {**base_input, CONF_PACKWATCH_URL: PW_URL, CONF_PACKWATCH_TOKEN: PW_TOKEN, CONF_PACKWATCH_CONTROL: True},
    )
    assert flow["type"] is FlowResultType.CREATE_ENTRY
    assert flow["data"][CONF_PACKWATCH_CONTROL] is True
