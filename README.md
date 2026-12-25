<img src="assets/logo.png" width="96" height="96" alt="HA Tesla Sun Charge">

# HA Tesla Sun Charge

A Home Assistant custom integration that charges your Tesla(s) from **surplus solar power**,
taking your **home battery** and **house consumption** into account.

It reads your inverter, battery and Wall Connector from Home Assistant and controls the car's
charging current through the Tesla Fleet integration. Everything runs locally inside Home
Assistant. No cloud service, account or subscription is involved beyond what your existing
integrations already use.

![The dashboard's car tab](docs/images/dashboard-car.png)

More [screenshots with explanations](docs/SCREENSHOTS.md): the dashboard tabs, the device pages
and every step of the setup wizard.

> **Status: early (v0.11).** Core solar charging works and is covered by tests. Scheduling,
> forecasts and home battery control are on the [roadmap](docs/PLAN.md). Use at your own risk.

> **Renamed in v0.5.0** from *Tesla Solar Charger* (`tesla_solar_charger`) to avoid confusion with
> the unrelated TeslaSolarCharger project. The domain changed, so an existing install has to be
> removed and set up again; entity ids now start with `tesla_sun_charge` / `<car>_sun_charge`.

## Features

- **Setup assistant** that detects your grid, solar and battery sensors from the Energy dashboard
  and shows live readings so you can check the sign of each value.
- **Add car** button. Pick a car from the Tesla Fleet integration and its entities are found
  automatically.
- **Charge modes per car**: Off, Manual, Auto (solar) and Max, plus minimum and maximum SoC.
- **Solar following**: adjusts the charging current every 30 seconds to the available surplus,
  with start/stop delays, a power buffer, and the switch-on/off thresholds you'd expect.
- **Home battery aware**: power going into the battery can go to the car instead. The battery
  keeps a charging reserve below its minimum SoC and can optionally feed the cars during the day.
  With its voltage sensor set, a battery the inverter can't see (0 V, e.g. when too cold) is left
  out entirely, and a *Home battery explanation* sensor says what it's doing and why.
- **Main fuse protection**: tell it your main fuse (e.g. 3 × 25 A) and the car is slowed down or
  paused so house plus car never trips the main breaker (Auto and Max modes). Uses per-phase meter
  readings when available.
- **Any supply**: single-phase, three-phase, or North American 120/240 V split-phase. The voltage
  comes from a sensor or your Home Assistant country; cars can charge on 1, 2 or 3 phases.
- **Several cars**: on one Wall Connector its VIN sensor tells which car is plugged in, even
  while it sleeps. Cars on another wallbox or a socket use their own data. When cars on
  different chargers share too little sun, they go by priority or **take turns** for an equal
  share of the time. The dashboard lists every car with its battery, status and current.
- **Where the charge came from**: live power and energy counters for car charging from solar,
  home battery and grid, recorded by HA for graphs.
- **Packwatch charge-control handoff (optional)**: reports the car's charge mode, charge limit
  and control status to Packwatch every 15 seconds, and with your permission per car lets
  Packwatch (e.g. Trip Planner) switch the car to Manual mode or adjust its charge limit.
- **Packwatch telemetry push (optional)**: pushes each charging car's live solar / home battery /
  grid power (kW) and cumulative energy counters (kWh) to [Packwatch](#packwatch-optional) every
  30 seconds while charging, plus a final sample when charging stops.
- **Charge now / Stop charging** buttons for when you need the car full, e.g. before a trip.
- **Safe by default**: control starts **off** (dry run). You see what it would do before it
  sends anything to the car. Commands are rate-limited.

## Requirements

**New here? Follow the step-by-step [setup guide](docs/SETUP.md).** It covers the Tesla
developer app, the public key, the virtual key and the dashboard.

| | |
|---|---|
| **Required** | Home Assistant 2025.8 or newer (developed on 2026.12) |
| | A grid power sensor (meter or inverter) that updates at least every 30 seconds |
| | The [Tesla Fleet](https://www.home-assistant.io/integrations/tesla_fleet/) integration with your car, the *Vehicle Location* and *Vehicle Commands* scopes, and the virtual key added to the car |
| | A domain with HTTPS to host Tesla's public key (a Tesla Fleet requirement) |
| **Recommended** | [Tesla Wall Connector](https://www.home-assistant.io/integrations/tesla_wall_connector/) Gen 3 on Wi-Fi: live charging power and which car is plugged in |
| | [HACS](https://hacs.xyz) to install and update |
| **Optional** | Solar power; home battery power, SoC, voltage and temperature |
| | [power-flow-card-plus](https://github.com/flixlix/power-flow-card-plus) for the example dashboard |

## Installation

### HACS (recommended)

1. HACS → ⋮ → **Custom repositories** → add this repository's URL, category **Integration**.
2. Install **HA Tesla Sun Charge** and restart Home Assistant.

### Manual

Copy `custom_components/tesla_sun_charge` into your `config/custom_components/` folder and
restart Home Assistant.

## Setup

The short version; the [setup guide](docs/SETUP.md) has every step in detail, and
[the screenshots](docs/SCREENSHOTS.md#the-setup-wizard) show each wizard step.

1. **Settings → Devices & services → Add integration → Tesla Sun Charge.**
2. Confirm the detected **grid and solar** sensors. Tick *Grid power is positive when exporting*
   if your meter shows export as positive. The dialog shows the current readings to help.
   Then describe the **grid connection**: phases, main fuse (optional) and voltage.
3. Confirm the **home battery** sensors and enter its usable capacity, or skip if you have none.
   The voltage and temperature sensors are optional; they let it spot an offline or cold battery.
4. Confirm the **charger** sensors (Wall Connector power and the plugged-in VIN sensor).
5. On the integration page press **Add car**, pick your car, and check min/max current and phases.

Then on the car's *Sun Charge* device:

1. Set **Charge mode** to *Auto (solar)*.
2. Watch **Status** and **Target current** for a while. They show what the integration would do
   and why.
3. When it looks right, turn on **Control cars** on the *Tesla Sun Charge* device.

### Dashboard

[docs/dashboard.yaml](docs/dashboard.yaml) is a ready-made dashboard (car controls, live power
flow, temperatures, graphs, settings with explanations). Paste it into a new dashboard's raw
configuration editor and replace the example entity ids.

### Packwatch (optional)

To record solar, home battery and grid splits in Packwatch for a car:

1. In Packwatch, open **`#/settings` → Solar & Home Energy Webhook**, select your car, and
   generate a per-car webhook token (`pw_...`).
2. In Home Assistant, open **Settings → Devices & services → Tesla Sun Charge** and either add
   the car or choose **Change car settings** on an existing car.
3. Enter your **Packwatch URL** (e.g. `https://packwatch.example.com`) and **Packwatch webhook
   token**. Saving immediately verifies the URL, token and car VIN against
   `GET /api/vehicles/{vin}/energy-source/ping`.
4. While the car is charging, the integration pushes live `solar_kw`, `home_battery_kw`,
   `grid_kw` and cumulative `*_kwh_total` readings every 30 seconds (plus one final sample when
   charging stops). Use **Test Packwatch connection** and **Packwatch status** on the car device
   to verify connectivity at any time. Clear both fields to disable.
5. Optional: turn on **Let Packwatch change charging** in the same form. The integration syncs
   every 15 seconds with `POST /api/vehicles/{vin}/charge-control/sync` (reporting
   `remote_control: false` while off so Packwatch knows Sun Charge is linked and avoids
   conflicting schedules, and `remote_control: true` when on so Packwatch Trip Planner can hand
   charging to Manual mode or adjust the charge limit). With remote control on, the request asks
   Packwatch to hold the answer until a change is made (`?wait=25`), so a change applies within
   about a second (within ~15 seconds on a Packwatch that answers at once). Packwatch never
   connects to Home Assistant; the **Packwatch status** sensor's `control_*` attributes show the
   last sync and last applied change.

## Entities

| Device | Entity | Purpose |
|---|---|---|
| Tesla Sun Charge | Control cars (switch) | Master switch; off = dry run |
| | Power buffer, grid top-up to reach minimum, start/stop delay (numbers) | Tuning |
| | When cars share the sun (select), turn length | Priority or take turns, for cars on different chargers |
| | Home battery minimum SoC, charging reserve, max discharge to cars, use home battery for cars during the day | Battery usage |
| | Power available for cars, house consumption without cars, car charging power (+ from solar / home battery / grid) | Live power |
| | Car energy from solar / home battery / grid | Energy counters (kWh) |
| | Settings check | Lists settings that contradict each other or do nothing |
| | Home battery status, home battery explanation | Charging / discharging / idle / offline, with a sentence on why and what it means for the cars |
| *Car* Sun Charge | Charge mode (select) | Off / Manual / Auto / Max |
| | Minimum SoC, maximum SoC | Auto mode limits |
| | Status, target current | What it does, in short |
| | Reason | Why it is or isn't charging, with the numbers, e.g. *Not enough solar: surplus 1.2 kW, needs 4.1 kW to start at 6 A.* |
| | Charge now, stop charging (buttons) | Start at full current now (switches to Max), or stop now (switches to Manual). Sent even while control is off |
| | Test Packwatch connection (button), Packwatch status (sensor) | Diagnostic: ping Packwatch and show connection state, last push time and HTTP status |

## How it decides

Every 30 seconds:

1. Available power = grid export + what solar-controlled cars already draw + home battery
   charging power − the battery's reserve (below its minimum SoC, and never more than the
   battery is actually taking) − the power buffer.
2. If the surplus is below a car's minimum but within the *grid top-up*, the car charges at its
   minimum and the grid fills the gap, instead of the sun being exported.
3. Cars that charge at the same time (on different chargers) are served by priority, or take
   turns of the set length when there isn't enough sun for all of them.
   Current = available power ÷ (voltage × phases), between the car's minimum and maximum, and never more than the main fuse leaves free (also in Max mode).
4. A car starts once enough surplus has lasted the start delay, and stops once too little has
   lasted the stop delay. Meanwhile it holds the minimum current.
5. If grid data is missing or stale, the integration doesn't increase the current and
   eventually stops solar charging. Max mode is not affected.

See [docs/PLAN.md](docs/PLAN.md) for the full design and roadmap.

## Development

```bash
uv venv -p 3.14 .venv
uv pip install -p .venv "homeassistant==2026.7.3" pytest-homeassistant-custom-component ruff
.venv/bin/python -m pytest
.venv/bin/ruff check custom_components tests
```

## Credits and disclaimer

Inspired by the feature set of [TeslaSolarCharger](https://github.com/pkuehnel/TeslaSolarCharger).
This is an independent implementation, written from scratch, and contains no code from that
project.

Not affiliated with or endorsed by Tesla, Inc. "Tesla" is a trademark of Tesla, Inc.
