# Tesla Solar Charger: Plan

Status: **draft for review** (rewritten 2026-12-08 for a Python Home Assistant integration).

## 1. Goal

Charge my Teslas automatically at home, from surplus solar power where possible, and reach
charging targets as cheaply as possible otherwise.

- Personal use: one household, no accounts, no licences, no cloud backend of our own.
- One or more cars, **added one by one in the UI**, taking turns on one Tesla Wall Connector.
- Takes the **home battery** and **home consumption** into account, with forecasting and
  scheduling.
- Lives **inside Home Assistant as a custom integration** (Python), installed through HACS.
- Same functionality as [TeslaSolarCharger](https://github.com/pkuehnel/TeslaSolarCharger),
  written **from scratch**. Upstream is under a proprietary licence that forbids derivative
  works, so we only use it to learn *what* it does (behaviour, defaults), never to translate
  code. A copy lives in the git-ignored `reference/` folder for lookup.

## 2. Architecture

```
┌──────────────────────────────── Home Assistant ────────────────────────────────┐
│  inverter integration ───── grid, PV, battery power/SoC, battery controls      │
│  tesla_wall_connector ───── plug, per-phase current/voltage                    │
│  tesla_fleet ────────────── car: SoC, plug, charging, amps, start/stop         │
│                             wall connector: VIN of the plugged-in car          │
│  (later) ESPHome tesla-ble ─ same car controls over Bluetooth, no API cost     │
│  recorder ───────────────── history for forecasts (purge_keep_days: 30)        │
│                                                                                │
│  ┌──────────── custom integration: tesla_solar_charger ─────────────┐          │
│  │ reads states directly · control loop every 30 s · planner        │          │
│  │ calls services: switch.turn_on/off, number.set_value             │          │
│  │ exposes entities: modes, settings, status, plan, targets         │          │
│  └──────────────────────────────────────────────────────────────────┘          │
└────────────────────────────────────────────────────────────────────────────────┘
```

### Key decisions

| Decision | Why |
|---|---|
| **Python custom integration, not a separate app** (decided 2026-12-08) | All devices and data are already in HA. Living inside it removes the API client, database, web server and Docker packaging, and makes every mode and setting a normal HA entity (dashboards, automations, phone app). Trade-off accepted: runs in HA's process, so it must be careful (async, no blocking calls), and may need small fixes after HA updates. |
| **Pure logic separated from HA** | `control.py`, `planner.py`, `forecast.py` etc. have **no HA imports**: data in, decisions out. Unit-tested with plain pytest. A thin HA layer reads states and calls services. |
| **Cars added as config subentries** | The integration page gets an **"Add car"** button. You pick the car's HA device (Tesla Fleet now, ESPHome tesla-ble later). Its entities are found automatically through the entity registry's *translation keys* (e.g. `charge_state_battery_level`), so renaming entities doesn't break anything. Every mapped entity can be overridden. |
| **Settings are entities** | Mode, min/max SoC, buffer, battery settings etc. are `select` / `number` / `switch` entities that remember their value across restarts (`RestoreEntity`). Change them from any dashboard or automation. No settings database. |
| **Charging targets as a calendar** | Each car gets a **calendar entity**. A target is an event at the target time named e.g. `80%`. HA's calendar UI already supports one-off and **recurring** events, so we need no custom editor. |
| **History from HA's recorder** | Consumption, PV and battery history come from the recorder (states for 30 days, long-term hourly statistics beyond). No duplicate storage. |
| **Car control through Tesla Fleet first, Bluetooth later** | Fleet works today. Commands are rate-limited (amps only on change, start/stop ≤ once per minute) to keep Tesla's per-request costs low. An ESP32 with ESPHome tesla-ble can be added later as a free local path; the integration then prefers it. |
| **Distribution through HACS** | HACS is already installed. It needs a **public** GitHub repo. Alternative: copy `custom_components/tesla_solar_charger` into HA's `/config/custom_components` (Samba/SSH) and restart. |

## 3. Inputs

| Input | Use |
|---|---|
| Grid power | Core surplus signal. Sign is configurable (many meters report `+export`) |
| PV power | Fallback surplus without a grid meter; forecast learning; house consumption |
| Home battery power and SoC | Reserve, redirect, daytime discharge, dynamic min SoC |
| Home battery capacity | Manual value (20 kWh; inverter wrongly reports 50 kWh) |
| Per car: online, plugged, charging state, actual amps, voltage, SoC, charge limit, at home | Control |
| Wall Connector: vehicle connected, connected VIN, per-phase current and voltage | Which car is plugged in, measured power and voltage |
| Solar forecast (Forecast.Solar / Solcast entities) | Planning, battery min SoC |
| Grid price (Nordpool/Tibber/ENTSO-E entity) or fixed time-of-use tariff | Cheapest grid slots, costs |

Units are taken from each entity's `unit_of_measurement` (W/kW, A, %, kWh/Wh).
**House consumption** = PV − export − battery charging − car charging (the inverter's
`house_total_load` includes the car).

**Overrides.** Every input is a *value source*: an entity plus optional `invert`, `factor`,
`offset`, or a fixed `override` value that replaces the reading entirely (e.g. battery
capacity = 20 kWh). Set in the integration's setup/options; overridden values are shown as
such in diagnostics.

## 4. Real-time control (every 30 s)

### 4.1 Power available
1. **Surplus** = grid export. Without a grid meter: PV power − car charging power.
2. − **power buffer**. Negative values allowed, to deliberately draw a little grid power.
3. **Home battery**: add the battery's current power back, so power going into the battery
   can go to the car instead and power coming out of it isn't used for the car. While SoC is
   below *battery min SoC*, reserve *battery charging power* for it.
4. **Daytime battery discharge into the car** (optional): between sunrise and sunset, while
   SoC is above min SoC + 10 points (and until it reaches min SoC), add up to *max battery
   discharge power for cars*.
5. Add back what the cars already draw. The result is the budget for all cars.

### 4.2 Guards
- **Settle time** (default 25 s): skip adjusting if the last current change is newer than this
  (twice this right after plug-in while the car ramps up).
- **Stale data**: grid data older than 2 min or `unavailable` means no increases; past the
  stop delay, cars in solar mode stop. Max-mode cars keep charging.

### 4.3 Per car
- **Voltage**: measured charger or Wall Connector voltage if > 70 V, otherwise the learned
  average, otherwise 230 V. **Phases**: from the car, otherwise configured (yours: 3).
- Amps = ⌊power ÷ (voltage × phases)⌋, clamped to min/max amps.
- **Switch-on / switch-off current** (default = min amps): start after the start delay
  (default 5 min), stop after the stop delay (default 5 min). If switch-off is set below min
  amps, hold min amps while the surplus covers the switch-off current.
- **Charge-limit hysteresis**: don't start while SoC > the car's own limit − 3.
- **Sharing**: active schedule slots first, then priority. Optional *max combined current*
  across cars.
- **Which car is plugged in**: the Wall Connector's connected **VIN** (Fleet energy site)
  identifies it directly; each car's own plug sensor confirms. Cars not at home or not plugged
  in are skipped.
- **Commands**: `number.set_value` (amps) only when the value changes; `switch.turn_on/off`
  at most once per minute per car; wake first if the car is asleep, at most once per 15 min.

### 4.4 Modes (per car, a `select` entity)
| Mode | Behaviour |
|---|---|
| **Off** | Never charges; stops charging if running. |
| **Manual** | Hands off. |
| **Auto** | Solar surplus, plus **min SoC** (full speed below it), **max SoC** (no solar charging above it), and **charging targets**. |
| **Max** | Max amps now, no delays. |

## 5. Planning and scheduling

### 5.1 Charging targets (calendar entity per car)
- An event at time T named `80%` means "80 % by T". One-off or recurring (HA calendar UI).
  An optional keyword in the event (e.g. `80% battery`) allows using the home battery down to
  its min SoC.
- The next target is searched within 7 days. It counts as met when SoC reaches it, or the car
  is unplugged/away.
- **Energy needed** = (target − SoC) × usable kWh × (1 + charge loss, default 15 %).

### 5.2 Planning a target, in order
1. **Overdue and still short**: charge at full power now.
2. **Expected solar**: predicted surplus per hour (forecast production − predicted
   consumption − what the home battery needs to reach min SoC) before the target counts toward
   the need; expected, not forced.
3. **Home battery** (if allowed): usable energy above min SoC at the target time.
4. **Grid, cheapest slots first** for the rest, preferring fewer, longer blocks (*switch cost*,
   default 0.05 per extra start); on a tie, later slots. **If prices don't reach the target
   time, charge as late as possible.**
5. **Clean-up**: bridge gaps ≤ 20 min, merge neighbours, respect max combined current.
- An active slot sets a power floor; delays are skipped and max SoC may be exceeded.
- The plan is published as a sensor (next slot, energy, cost) with all slots in its attributes,
  so it can be drawn with a chart card.

### 5.3 Forecasting
- **House consumption**: recency-weighted average per hour of day over the last 21 days, from
  the recorder.
- **Solar production**: Forecast.Solar or Solcast entity × learned per-hour correction factor
  (actual ÷ forecast, recency-weighted, 21 days).
- **Sunrise/sunset**: from HA's `sun` integration / location.

### 5.4 Prices
- Fixed tariff with time-of-use windows, or a dynamic price entity (upcoming prices from its
  attributes) with optional surcharge %. Solar is free in planning; feed-in only for costs.

### 5.5 Learning
- Usable capacity for each car and the home battery from charging runs with ≥ 20 points of SoC
  change (median of the latest 30, used once ≥ 5 consistent measurements exist); average home
  voltage. For the home battery, energy needed to charge and energy delivered are learned
  separately (gives its efficiency).
- Entered values are never changed and are used until enough is learned. Shown per car/battery:
  learning status, a warning if the learned value differs a lot from the entered one, all
  measurements with the reason any was rejected, a reset button, and a switch to turn learning off.
- Stored with HA's `Store` helper (a small JSON file in `.storage`).

## 6. Home battery

### 6.1 Battery usage settings (entities), M1
| Setting | Meaning |
|---|---|
| Battery min SoC (for cars) | Below this, cars get no battery power and the battery's charging power is reserved first |
| Battery charging power reserve | Power held back for the battery while below min SoC |
| Use battery for cars during the day | Between sunrise and sunset, discharge into the cars down to min SoC (starts ≥ 10 points above) |
| Max battery discharge power for cars | Upper limit of battery power counted as available for the cars |

### 6.2 Protecting the battery while a car charges, M2
A hybrid inverter typically covers *any* house load from the battery, the car included. To
enforce the settings above (no battery drain while a car charges in Max mode, on a grid
schedule or at night), the integration limits discharge while a car charges from the grid
through the inverter's controls in HA (e.g. raise its "battery min SoC on grid" number
to the current SoC), and **always restores** the original values afterwards, including after a
restart. Tested on the real inverter before it's enabled.

### 6.3 Forecast- and price-based battery control, M4
- **Dynamic min SoC**: simulate the battery hour by hour until the next sunrise (or sunset if
  "full by sunset"), and set min SoC so it lasts until solar covers the house, plus a margin,
  limited to 5–95 %.
- **Price-based**: hold the battery when grid power is cheaper than battery power, and charge
  it from the grid in the cheapest hours (battery wear cost default 0.05 per kWh).

## 7. What you see in HA

- **Integration page**: site settings (entities, battery capacity, overrides) and an
  **Add car** button; each car can be reconfigured or removed.
- **Per car device**: mode (`select`), min/max SoC (`number`), status and "why not charging"
  (`sensor`), target amps, power from solar, charging targets (`calendar`), plan (`sensor`).
- **Site device**: available power, house consumption, power buffer, battery settings, start/
  stop delays.
- **Repairs/notifications**: stale data, commands failing, Fleet errors; optional `notify.*`
  messages (charging started/stopped, target at risk).
- **Dashboard**: an example dashboard YAML in `docs/` (power flow, cars, plan chart).
- **Diagnostics** download for debugging.

## 8. Repository layout

```
custom_components/tesla_solar_charger/
  manifest.json, const.py, __init__.py   setup, platforms, unload
  config_flow.py                         site setup, options, car subentries (+ reconfigure)
  car_mapping.py                         device → entities via translation keys (Fleet, ESPHome)
  sources.py                             value sources: read, units, invert/factor/override, staleness
  control.py                             PURE: surplus, start/stop, modes, sharing
  coordinator.py                         30 s loop: read → decide → act; rate limits; wake
  planner.py, forecast.py, learning.py   PURE (M3)
  battery.py                             battery protection / dynamic min SoC (M2/M4)
  entity.py, select.py, number.py, switch.py, sensor.py, calendar.py
  diagnostics.py, strings.json, translations/en.json
tests/                                   pytest + pytest-homeassistant-custom-component (HA 2026.7.3)
hacs.json, pyproject.toml, README.md, docs/
```

Every module with logic gets unit tests (happy path, boundaries, failures). The HA layer gets
integration tests with a fake HA (config flow, entities, service calls).

## 9. Milestones

| # | Scope | Result |
|---|---|---|
| **M1 Core** | Config flow (site), **Add car** subentry with auto-mapping, value sources + overrides, control (4.x), modes, Fleet commands with rate limits, settings/status entities, battery usage settings (6.1), diagnostics | Charges from solar and respects the home battery. **Usable day to day.** |
| **M2 Battery and data** | Battery protection while a car charges (6.2), daytime battery discharge, voltage/capacity learning, repairs and notifications, example dashboard | Full real-time parity |
| **M3 Forecast and targets** | Calendar targets, consumption prediction, solar forecast + correction, planner with fixed/dynamic prices, plan sensor | "80 % by 7:00", solar first, cheapest grid hours |
| **M4 Home battery control** | Dynamic min SoC, price-based battery windows | Upstream battery features |
| **M5 Costs and BLE** | Session/monthly costs, solar share; ESPHome tesla-ble as preferred control path | Reporting, lower API cost |

Not planned: OCPP wallboxes and phase switching (the Wall Connector supports neither); cloud,
licences, multi-user.

## 10. Reference installation

Developed against a hybrid inverter with a home battery (via `solax_modbus`), a three-phase
Tesla Wall Connector (local integration + Tesla Fleet energy site) and a Model 3 through Tesla
Fleet, on HA 2026.7. Installation-specific details are kept out of the repository
(`docs/local/`, git-ignored).

## 11. Data for later machine learning

Decision (2026-12-08): store everything needed to train models later, but start with simple,
transparent statistics (recency-weighted averages), which are hard to beat with little data.

- **Signals**: every relevant sensor (grid, PV, battery, house, car power, SoC, Wall Connector,
  weather such as cloud cover and temperature) is recorded by HA's statistics: hourly
  mean/min/max **kept forever**, 5-minute detail for 10 days. All our sensors set `state_class`
  so they are included.
- **Decision log**: each control cycle's inputs, decision and reason, and each charging session
  (start, end, kWh, solar/battery/grid share, SoC before/after) are appended to a compact
  JSON-lines log in HA's config folder, rotated by size.
- **Pluggable models**: consumption and solar forecasts sit behind a small interface, so a trained
  model (e.g. gradient boosting on hour, weekday, season and weather) can replace the statistical
  one once there is enough history, without touching the planner.
- **Candidate targets**: house consumption per hour, solar correction factor per hour/weather,
  car plug-in times and energy needed per weekday.

## 12. Open questions

1. **Tariff**: fixed, day/night, or dynamic? Price per kWh and feed-in price (M3).
2. **Forecast.Solar** setup: panel direction, tilt, kWp (M3).
3. Recorder: set `purge_keep_days: 30` (or MariaDB) so forecasts have enough history (M3).
4. HACS needs a **public** GitHub repo; otherwise install by copying the folder. Which one?
