"""Tests for the human-readable reason."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.tesla_sun_charge.control import (
    Action,
    CarState,
    Controller,
    Decision,
    Mode,
    Reason,
    Settings,
    SiteState,
)
from custom_components.tesla_sun_charge.explain import (
    MAX_LENGTH,
    explain,
    explain_battery,
    fmt_power,
    fmt_wait,
    settings_issues,
)

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)


def car(**kw) -> CarState:
    base = {
        "car_id": "a",
        "mode": Mode.AUTO,
        "priority": 1,
        "min_soc": 20,
        "max_soc": 90,
        "min_amps": 6,
        "max_amps": 16,
        "phases": 3,
        "plugged_in": True,
        "at_home": True,
        "soc": 50,
        "charge_limit": 80,
    }
    return CarState(**{**base, **kw})


def settings(**kw) -> Settings:
    base = {
        "buffer_w": 0,
        "battery_min_soc": 20,
        "battery_reserve_w": 0,
        "battery_discharge_to_cars": False,
        "battery_max_discharge_w": 0,
        "start_delay": timedelta(minutes=5),
        "stop_delay": timedelta(minutes=5),
    }
    return Settings(**{**base, **kw})


def test_formatting() -> None:
    assert fmt_power(1234) == "1.2 kW"
    assert fmt_power(800.4) == "800 W"
    assert fmt_wait(NOW, NOW + timedelta(seconds=30)) == "in under a minute"
    assert fmt_wait(NOW, NOW + timedelta(seconds=150)) == "in 3 min"
    assert fmt_wait(NOW, None) == "soon"


def test_not_enough_solar_at_night() -> None:
    # Importing 1.1 kW: nothing spare.
    result = Controller().decide(NOW, SiteState(grid_w=1076), [car()], settings())
    text = explain(result.decisions[0], car(), NOW, control_enabled=True)
    assert text == "Not enough solar: surplus none (short by 1.1 kW), needs 4.1 kW to start at 6 A."


def test_waiting_to_start_counts_down() -> None:
    ctrl = Controller()
    ctrl.decide(NOW, SiteState(grid_w=-5000), [car()], settings())
    later = NOW + timedelta(minutes=2)
    d = ctrl.decide(later, SiteState(grid_w=-5000), [car()], settings()).decisions[0]
    assert d.reason == Reason.WAITING_TO_START
    assert explain(d, car(), later, control_enabled=True) == (
        "Surplus 5.0 kW is enough (4.1 kW needed). Starting in 3 min if it lasts."
    )


def test_waiting_to_stop_counts_down() -> None:
    charging = car(charging=True, actual_amps=6, voltage=230)
    ctrl = Controller()
    d = ctrl.decide(NOW, SiteState(grid_w=3000), [charging], settings()).decisions[0]
    assert d.reason == Reason.WAITING_TO_STOP
    text = explain(d, charging, NOW + timedelta(seconds=10), control_enabled=True)
    assert text.startswith("Surplus 1.1 kW is under the 4.1 kW needed. Stopping in 5 min")


def test_solar_and_max() -> None:
    c = car(charging=True, actual_amps=10, voltage=230)
    d = Controller().decide(NOW, SiteState(grid_w=-1000), [c], settings()).decisions[0]
    assert explain(d, c, NOW, control_enabled=True) == "Charging from surplus solar at 11 A (7.6 kW)."
    m = car(mode=Mode.MAX)
    d = Controller().decide(NOW, SiteState(grid_w=0), [m], settings()).decisions[0]
    assert explain(d, m, NOW, control_enabled=True) == (
        "Max mode: charging at 16 A (11.0 kW) up to the car's charge limit (80%)."
    )


def test_dry_run_note() -> None:
    m = car(mode=Mode.MAX)
    d = Controller().decide(NOW, SiteState(grid_w=0), [m], settings()).decisions[0]
    assert explain(d, m, NOW, control_enabled=False).endswith("Dry run: nothing sent (turn on Control cars).")
    man = car(mode=Mode.MANUAL)
    d = Controller().decide(NOW, SiteState(grid_w=0), [man], settings()).decisions[0]
    assert "Dry run" not in explain(d, man, NOW, control_enabled=False)


@pytest.mark.parametrize(
    ("state", "contains"),
    [
        (car(mode=Mode.OFF), "Mode is Off."),
        (car(mode=Mode.MANUAL), "Mode is Manual"),
        (car(at_home=False), "not at home"),
        (car(plugged_in=False), "not plugged in"),
        (car(soc=80, charge_limit=80), "at 80% and its charge limit is 80%"),
        (car(soc=10), "below the minimum 20%"),
        (car(soc=90, charge_limit=100), "solar maximum of 90%"),
    ],
)
def test_every_reason_has_text(state: CarState, contains: str) -> None:
    d = Controller().decide(NOW, SiteState(grid_w=-20000), [state], settings()).decisions[0]
    assert contains in explain(d, state, NOW, control_enabled=True)


def test_grid_unavailable_and_length() -> None:
    d = Controller().decide(NOW, SiteState(grid_w=None), [car()], settings()).decisions[0]
    assert "grid power reading is missing" in explain(d, car(), NOW, control_enabled=True)
    for reason in Reason:
        text = explain(Decision("a", Action.NONE, reason), car(), NOW, control_enabled=False)
        assert 0 < len(text) <= MAX_LENGTH


def test_charge_limit_hysteresis_is_explained() -> None:
    c = car(soc=58, charge_limit=60)
    d = Controller().decide(NOW, SiteState(grid_w=-20000), [c], settings()).decisions[0]
    assert explain(d, c, NOW, control_enabled=True).startswith(
        "The car is at 58%, within 3% of its 60% charge limit: too little to start a charge for."
    )


BATTERY_SETTINGS = Settings(battery_min_soc=20, battery_reserve_w=500, battery_max_discharge_w=1500)


@pytest.mark.parametrize(
    ("site", "discharge", "state", "contains"),
    [
        (
            SiteState(grid_w=0, battery_w=0, battery_soc=19, battery_offline=True, battery_temp_c=1.8),
            False,
            "offline",
            ["0 V", "1.8 °C"],
        ),
        (SiteState(grid_w=0, battery_w=2100, battery_soc=19), False, "charging", ["2.1 kW", "500 W stays"]),
        (SiteState(grid_w=0, battery_w=2100, battery_soc=60), False, "charging", ["may take this power"]),
        (SiteState(grid_w=0, battery_w=0, battery_soc=19, battery_temp_c=1.8), False, "idle", ["too cold (1.8 °C)"]),
        (SiteState(grid_w=0, battery_w=0, battery_soc=19), False, "idle", ["isn't charging it"]),
        (SiteState(grid_w=0, battery_w=-800, battery_soc=60), True, "discharging", ["800 W", "1.5 kW", "above 30%"]),
        (SiteState(grid_w=0), False, "unknown", ["No reading"]),
    ],
)
def test_explain_battery(site, discharge, state, contains) -> None:
    got_state, text = explain_battery(site, BATTERY_SETTINGS, discharge)
    assert got_state == state
    for part in contains:
        assert part in text
    assert len(text) <= MAX_LENGTH


def test_explain_grid_top_up() -> None:
    d = Decision("a", Action.CHARGE, Reason.GRID_TOP_UP, 6, available_w=2600)
    text = explain(d, car(charging=True), NOW, control_enabled=True)
    assert "6 A" in text and "1.5 kW from the grid" in text


def test_settings_issues_finds_contradictions() -> None:
    # The setup that prompted this: battery min 0 % with a reserve and daytime discharge on,
    # car Max SoC above its own limit, and a top-up as big as the minimum.
    s = Settings(
        battery_min_soc=0,
        battery_reserve_w=500,
        battery_discharge_to_cars=True,
        battery_max_discharge_w=1500,
        grid_top_up_w=4500,
    )
    c = car(max_soc=80, charge_limit=70)
    issues = settings_issues(s, [("Car", c)], has_battery=True)
    assert len(issues) == 4
    assert any("reserve" in i and "never applies" in i for i in issues)
    assert any("down to 0%" in i for i in issues)
    assert any("stops at 70%" in i for i in issues)
    assert any("even without sun" in i for i in issues)
    # Without a home battery the battery settings don't matter.
    assert len(settings_issues(s, [("Car", c)], has_battery=False)) == 2


def test_settings_issues_ok() -> None:
    s = Settings(battery_min_soc=20, battery_reserve_w=500, grid_top_up_w=1500)
    assert settings_issues(s, [("Car", car(max_soc=80, charge_limit=90))], has_battery=True) == []


def test_explain_waiting_for_turn() -> None:
    d = Decision("b", Action.NONE, Reason.WAITING_FOR_TURN, until=NOW + timedelta(minutes=25))
    text = explain(d, car(), NOW, control_enabled=True, turn_name="Model Y")
    assert "Model Y is charging" in text and "in 25 min" in text
