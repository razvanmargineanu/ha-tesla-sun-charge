# Setup guide

From nothing to a Tesla that charges on spare sun. Plan about an hour, most of it for the
Tesla Fleet API (step 2), which needs a domain and a few forms at Tesla.

- [What you need](#what-you-need)
- [1. Your meter and inverter in Home Assistant](#1-your-meter-and-inverter-in-home-assistant)
- [2. Tesla Fleet (car data and commands)](#2-tesla-fleet-car-data-and-commands)
- [3. Tesla Wall Connector (recommended)](#3-tesla-wall-connector-recommended)
- [4. Install HA Tesla Sun Charge](#4-install-ha-tesla-sun-charge)
- [5. Run the setup assistant](#5-run-the-setup-assistant)
- [6. Add your car](#6-add-your-car)
- [7. Try it in dry run, then switch it on](#7-try-it-in-dry-run-then-switch-it-on)
- [8. Dashboard](#8-dashboard)
- [9. Packwatch telemetry push (optional)](#9-packwatch-telemetry-push-optional)
- [Settings explained](#settings-explained)
- [Troubleshooting](#troubleshooting)

## What you need

| | Required? | Why |
|---|---|---|
| A Tesla and a Tesla account | Required | The car is controlled through Tesla's Fleet API. |
| Home Assistant 2025.8 or newer | Required | HA OS or Supervised makes step 2 easiest (NGINX add-on). |
| A **grid power** sensor in HA | Required | Import/export at your meter, updated at least every 30 s. Usually from your inverter or smart meter integration. |
| A domain name with HTTPS | Required | Tesla only accepts apps whose public key is hosted on a domain you control. A free DuckDNS name works. |
| [HACS](https://hacs.xyz) | Recommended | Easiest way to install and update this integration. |
| Solar power sensor | Optional | Better house-consumption numbers and the "charged from solar / battery / grid" split. |
| Home battery power and SoC | Optional | Lets the car use power that would go into the battery, and protects the battery's minimum. |
| Home battery voltage and temperature | Optional | Detects a battery the inverter can't see (0 V, e.g. when too cold) and explains why. |
| Tesla Wall Connector Gen 3 on Wi-Fi | Recommended | Live charging power every few seconds, and which car is plugged in, even while it sleeps. Any other charger works too, using the car's own data. |

## 1. Your meter and inverter in Home Assistant

Install the integration for your inverter or meter (for example SolaX Modbus, Huawei Solar,
SolarEdge, Fronius, Enphase, Shelly EM, a P1 / DSMR meter). Then check:

1. **Grid power** shows import and export with opposite signs. Note which one is positive.
   Switch on the kettle: the value should move towards import.
2. It updates often. Open the sensor's history: you want a new value at least every 30 seconds.
   A sensor that updates once a minute or less makes the charging follow the sun badly.
3. If you have a home battery, find its **power** (and which sign means charging) and **SoC**.
   Voltage and temperature sensors are a bonus.
4. Optional but helpful: add grid, solar and battery to **Settings → Dashboards → Energy**. The
   setup assistant uses that page to pick the right sensors for you.

## 2. Tesla Fleet (car data and commands)

This integration talks to the car through Home Assistant's built-in
[Tesla Fleet](https://www.home-assistant.io/integrations/tesla_fleet/) integration. Its own page
is the authority; this is the short version.

### 2a. Host a public key on your domain

Tesla checks that the app belongs to a domain you control by downloading a public key from:

```
https://YOUR_DOMAIN/.well-known/appspecific/com.tesla.3p.public-key.pem
```

Home Assistant creates the key pair for you during step 2c (private key in
`config/tesla_fleet.key`) and shows the public key. You only need a place to serve it:

- **NGINX Home Assistant SSL proxy add-on** (the HA docs' recommended way):
  ```sh
  echo 'location /.well-known/appspecific/com.tesla.3p.public-key.pem {
    root /share/tesla;
  }' > /share/nginx_proxy_default_tesla.conf
  ```
  Put the public key file in `/share/tesla/.well-known/appspecific/`, set
  `customize.active: true` in the add-on's configuration, and restart it.
- Any other web server or reverse proxy you already run (Nginx Proxy Manager, Caddy, ...).
- A hosted service such as FleetKey.net if you have no domain.

Open the URL in a browser: it must show the key, over HTTPS, with a valid certificate.
Domains ending in `ddns.net` are known to be rejected by Tesla.

### 2b. Create a Tesla developer app

At [developer.tesla.com/request](https://developer.tesla.com/request):

- **OAuth grant type**: Authorization Code and Machine-to-Machine.
- **Allowed origin**: `https://YOUR_DOMAIN/`
- **Allowed redirect URI**: `https://my.home-assistant.io/redirect/oauth`
  (or `<your HA URL>/auth/external/callback` if you don't use My Home Assistant).
- **Scopes**: Vehicle Information, **Vehicle Location**, **Vehicle Commands**, and Energy
  Product Information if you have a Wall Connector or Powerwall on the account.
  Location is needed to know the car is at home; Commands to start, stop and set the current.
- Billing: Tesla gives personal accounts a monthly credit (USD 10 at the time of writing).
  This integration only sends a command when something changes: at most one current change
  every 30 seconds, and start/stop at most once a minute. Check your usage in the
  [developer dashboard](https://developer.tesla.com/en_US/dashboard) after the first sunny week.

Copy the **Client ID** and **Client Secret**.

### 2c. Add Tesla Fleet to Home Assistant

**Settings → Devices & services → Add integration → Tesla Fleet**. Enter the client ID and
secret, log in to Tesla and allow everything, enter your domain, and host the public key it
shows (2a) if you haven't yet.

### 2d. Add the virtual key to the car

Cars from late 2023 on (and all Model 3 / Y) only accept signed commands. Open
`https://tesla.com/_ak/YOUR_DOMAIN` on the phone that has the Tesla app (Safari on iPhone),
approve it, and confirm in the car with your key card. Repeat for each car.

Check: in HA, open the car device and toggle **Charge** while it's plugged in. If that works,
this integration can control the car too.

## 3. Tesla Wall Connector (recommended)

If you have a Gen 3 Wall Connector on Wi-Fi, add
[Tesla Wall Connector](https://www.home-assistant.io/integrations/tesla_wall_connector/)
(usually auto-discovered; otherwise enter its IP address). Turn on *single-phase* in its options
if your supply is single-phase.

It gives this integration the real charging power every few seconds. Tesla's own car data can
be minutes old, especially while the car sleeps.

If the Wall Connector is also on your Tesla account, Tesla Fleet adds a **Vehicle** sensor
that shows the VIN of the car on the charger. Use it in step 5: it tells which car is plugged
in, even while that car sleeps and reports "unknown".

## 4. Install HA Tesla Sun Charge

**HACS** (in newer Home Assistant versions it may be built in as *Marketplace*):

1. ⋮ → **Custom repositories** → add `https://github.com/razvanmargineanu/ha-tesla-sun-charge`,
   type **Integration**.
2. Search for **HA Tesla Sun Charge**, download it, and restart Home Assistant.

**Manually**: copy `custom_components/tesla_sun_charge` into your HA
`config/custom_components/` folder and restart.

## 5. Run the setup assistant

**Settings → Devices & services → Add integration → Tesla Sun Charge.** Each step shows the
live value of what you pick, so you can check it against your inverter's app.

1. **Grid and solar**
   - *Grid power sensor*: the meter from step 1.
   - *Grid power is positive when exporting*: tick it if export is positive. Most meters show
     import as positive (leave it unticked). Check the live value: while you export it should
     match the sign you chose.
   - *Solar power sensor*: optional, total PV production.
2. **Grid connection**
   - *Phases*: 1 (single-phase), 2 (North American 120/240 V split-phase) or 3 (three-phase).
     It is pre-filled from your Home Assistant country.
   - *Main fuse*: optional but recommended. The current per phase your house may draw before
     the main breaker trips, e.g. 25 for 3 × 25 A or 200 for a 200 A panel. The car is slowed
     down or paused so house plus car stays 2 A under it, also in Max mode. Its Reason says so:
     *Capped at 9 A by your 25 A main fuse*.
   - *Grid voltage sensor*: optional, e.g. the Wall Connector's *Grid voltage*. Without it the
     country's standard is used (230 V; 120/240 V in North America; 100/200 V in Japan).
   - *Grid power per phase* (L1, L2, L3): optional, all three or none, same sign as the grid
     power sensor. Many inverters and meters have them (sometimes disabled by default: enable
     them in the entity settings). With them the fuse limit watches the most loaded phase;
     without them it assumes the house load is spread evenly, which an oven on one phase isn't.
3. **Home battery** (leave empty if you have none)
   - *Battery power sensor* and *Battery power is positive while charging*.
   - *State of charge*, *usable capacity* (enter the real figure if the inverter reports a wrong
     one).
   - *Voltage* and *temperature*: optional. At 0 V the battery is treated as offline.
4. **Charger**
   - *Charger power sensor*: the Wall Connector's **Total power**.
   - *Plugged-in car VIN sensor*: Tesla Fleet's Wall Connector **Vehicle** sensor.

Everything can be changed later with **Configure** on the integration.

## 6. Add your car

On the integration's page press **Add car** and pick the car from Tesla Fleet. Its entities
are found automatically; it needs *Charge cable*, *Battery level*, *Charging*, the *Charge*
switch and the *Charge current* number to be enabled.

Then check the limits:

| Field | What to enter |
|---|---|
| Minimum current | 6 A for Teslas. Lower is not accepted by the car. |
| Maximum current | The lowest of: your Wall Connector's setting, the circuit breaker, the car. 16 A for 11 kW three-phase. |
| Phases | What the charger uses: 3 for three-phase, 2 for two phases of a three-phase supply, 1 for single-phase **and** for North American 240 V (the car sees 240 V across two legs). |
| Charger | *The Wall Connector set up in this integration* (live power, knows which car is plugged in) or *Another charger or socket* (the car's own data). Only asked if you set up a charger in step 5. |
| Priority | Only asked when this car can charge at the same time as another one, i.e. they use different chargers. 1 is served first when the sun isn't enough for both. Cars sharing the one Wall Connector never need it. |
| Packwatch URL / webhook token | Optional. Push live solar, home battery and grid splits to Packwatch while this car charges (see [step 9](#9-packwatch-telemetry-push-optional)). |
| Let Packwatch change charging | Optional, off by default. Shows this car's charge mode and charge limit in Packwatch and applies the changes made there (see [step 9](#9-packwatch-telemetry-push-optional)). Needs the Packwatch URL and token. |

Note the minimum: at 6 A on three phases the car needs about **4.1 kW** of spare power to start
(about 2.8 kW on two phases, 1.4 kW on single phase at 230 V, 1.4 kW at 240 V in North America).
Below that it waits.

## 7. Try it in dry run, then switch it on

Control starts **off**: the integration says what it would do but sends nothing.

1. On the car's *Sun Charge* device set **Charge mode** to **Auto (solar)**.
2. Watch **Reason** for a sunny hour. It explains every decision with numbers, for example
   *Not enough solar: surplus 3.8 kW, needs 4.1 kW to start at 6 A.*
3. Check **Power available for cars**: its attributes show how the number adds up (grid export,
   battery, reserve, buffer). If it is far off, a sign is probably the wrong way round (step 5).
4. When it looks right, turn on **Control cars** on the *Tesla Sun Charge* device.

The **Charge now** and **Stop charging** buttons work even in dry run.

## 8. Dashboard

[docs/dashboard.yaml](dashboard.yaml) is a ready-made dashboard with four tabs: Car (controls,
live power flow, today's energy, temperatures), Graphs, Settings (with explanations) and How it
works.

1. Install **power-flow-card-plus** from HACS (type *Dashboard*) for the live power animation.
2. **Settings → Dashboards → Add dashboard → New dashboard from scratch**, open it, then
   ✏️ → ⋮ → **Raw configuration editor**, and paste the file.
3. Replace the example entity ids (`my_car`, `sensor.inverter_*`) with yours. The comment at
   the top of the file lists them.

## 9. Packwatch telemetry push (optional)

If you use Packwatch to track your Tesla's battery and charging sessions, each car can push its
live solar, home battery and grid power splits (kW) and cumulative energy totals (kWh) while
charging:

1. In Packwatch, go to **`#/settings` → Solar & Home Energy Webhook**, select your vehicle, and
   create a webhook token (starts with `pw_`).
2. In Home Assistant, open **Settings → Devices & services → Tesla Sun Charge**, open **Change
   car settings** on your car (or fill the fields during **Add car**), and enter:
   - **Packwatch URL**: base URL of your Packwatch instance (e.g. `https://packwatch.example.com`;
     any trailing `/` is stripped automatically).
   - **Packwatch webhook token**: the `pw_...` token generated for that car.
3. On save, Home Assistant calls `GET {url}/api/vehicles/{vin}/energy-source/ping` (10 s timeout)
   to check the URL, token and VIN.
4. While the car is charging, readings are pushed every 30 seconds to
   `POST {url}/api/vehicles/{vin}/energy-source`, plus one final sample when charging stops so
   the final cumulative `*_kwh_total` counters are captured. Packwatch errors never interrupt
   solar charging control and back off automatically if the server is down.
5. On the car's *Sun Charge* device, **Test Packwatch connection** runs an on-demand ping and
   **Packwatch status** shows `Connected` or the last error along with the last push timestamp
   and HTTP status. Clear both fields in **Change car settings** to turn it off.
6. To change the charge mode and the car's charge limit from Packwatch, turn on **Let Packwatch
   change charging** in **Change car settings**. The integration then reports the mode and limit
   to `POST {url}/api/vehicles/{vin}/charge-control/sync?wait=25`; Packwatch holds that request
   until a change is made on its Charging page (up to 25 seconds, then the next one starts), so
   the change applies within about a second (an older Packwatch answers at once and is asked
   every 15 seconds). The integration applies it: a new mode like the **Charge mode** select, a new charge
   limit as a command to the car (also while **Control cars** is off). Packwatch never connects
   to Home Assistant, and a change that is not picked up within two minutes is dropped there, so
   nothing old is applied after an outage. While it is off, the mode and limit are still reported every 15 seconds, marked read-only, so Packwatch knows Sun Charge runs the car and avoids conflicting schedules; nothing from Packwatch is applied.

## Settings explained

On the *Tesla Sun Charge* device:

| Setting | Default | What it does |
|---|---|---|
| Control cars | Off | The master switch. Off = dry run. |
| Power buffer | 0 W | Spare power left alone so a kettle doesn't immediately pull from the grid. Larger = less import, slightly slower charging. |
| Grid top-up to reach minimum | 0 W | When spare sun is too little for the car's minimum (about 4.1 kW on three phases), charge at the minimum anyway and take up to this much from the grid, instead of exporting the sun. Above the minimum it still follows the sun exactly. E.g. 1,500 W starts at 2.6 kW of spare sun. |
| Start delay | 5 min | How long there must be enough sun before charging starts. |
| Stop delay | 5 min | How long there may be too little sun before charging stops. The car holds its minimum current meanwhile, importing the difference. |
| When cars share the sun | Priority | Only for cars on different chargers. *Priority*: priority 1 always goes first. *Take turns*: when the sun isn't enough for all, they swap every turn length so each gets an equal share of the time; with plenty of sun they charge together. |
| Turn length | 60 min | How long each car's turn lasts when taking turns. |
| Home battery minimum SoC | 20 % | Below this the home battery gets power first. |
| Home battery charging reserve | 0 W | Below the minimum SoC, up to this much of what the battery is actually taking stays with it. |
| Use home battery for cars during the day | Off | Lets the battery add power to the car on almost-sunny-enough days. Starts 10 % above the minimum, stops at it, never at night. |
| Home battery max discharge to cars | 0 W | How much the battery may add when the above is on. |

The **Settings check** sensor lists settings that contradict each other or do nothing, for
example a battery reserve with a minimum SoC of 0%, or a car Maximum SoC above the car's own
charge limit. The example dashboard shows it at the top of the Settings tab.

On each car's *Sun Charge* device:

| Setting | What it does |
|---|---|
| Charge mode | **Off**: never charges. **Manual**: hands off. **Auto**: spare sun only, but full speed from anything below Minimum SoC. **Max**: full speed now, up to the car's limit. |
| Minimum SoC | Auto mode: below this, charge at full speed from anything. |
| Maximum SoC | Auto mode: solar charging stops here. The car's own charge limit still applies. |

## Troubleshooting

**Reason says "Not enough solar" although I export power.** Compare the surplus with what it
needs: three-phase charging can't go below about 4.1 kW. The attributes of *Power available
for cars* show what is subtracted (buffer, home battery reserve).

**"Not plugged in" or "Not at home" while the car is on the charger.** A sleeping car reports
"unknown" to Tesla Fleet. Set the *Plugged-in car VIN sensor* (step 5): the Wall Connector knows
which car is connected even then. Also check that the Fleet app has the **Vehicle Location**
scope.

**Commands fail.** Add the virtual key to the car (step 2d) and check that toggling *Charge* in
the Tesla Fleet device works. *Last command failed: ...* in Reason shows Tesla's answer.

**It charges from the grid at the minimum current.** That is the stop delay riding out a cloud.
Shorten the stop delay or raise the power buffer if you'd rather it stopped sooner.

**The home battery doesn't charge and power is held back for it.** Set the battery voltage
sensor (Configure). The *Home battery explanation* sensor says whether it is offline, too cold or
simply full-current limited; power is only held back for what the battery really takes.

**"Paused to protect your main fuse".** The house plus the car's minimum current would exceed
the main fuse. It starts again when the house uses less. If it happens with little load, check
the fuse size and, if you set per-phase sensors, their sign (import must be positive like the
grid sensor's import).

**Status reacts slowly.** Settings and car changes are applied within about a second; grid
changes on the next 30-second cycle. Tesla's car data itself can lag by minutes; the Wall
Connector does not.

Still stuck? Download the diagnostics (integration ⋮ → Download diagnostics) and open an issue.
Diagnostics hide VINs but contain your car's name and entity ids, so read the file before you
post it.
