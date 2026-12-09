# Screenshots

What HA Tesla Sun Charge looks like in a real Home Assistant install. The car name and the inverter
brand are blurred. All numbers are real readings from a winter midday: about 6.7 kW of solar, and
a home battery that is offline in the cold.

- [The dashboard](#the-dashboard)
- [The devices](#the-devices)
- [The setup wizard](#the-setup-wizard)

## The dashboard

The dashboard comes from [dashboard.yaml](dashboard.yaml). It has four tabs: car, history,
settings and help.

### Car tab

![Car tab of the dashboard](images/dashboard-car.png)

**Left column: the car.**
- **Charge now** switches the car to *Max* and starts charging. **Stop charging** stops the car
  and switches it to *Manual*.
- **Charge mode** is *Off*, *Manual*, *Auto (solar)* or *Max*.
- **Why** says in one sentence what the integration is doing and why.
- Below that: the car's battery and its own charge limit (which always wins), the current the
  integration asks for (*Target current*) and what the Wall Connector actually measures, and
  whether the car is plugged in.
- **Control cars** is the master switch. Off means dry run: it shows what it would do but
  doesn't touch the car.

**Middle column: now.**
- **What's happening** puts the power flow into words. Here the sun makes 6.7 kW, the house uses
  1.0 kW and the car 4.9 kW, and 0.8 kW goes to the grid.
- **Home battery** explains the battery. In this example it is offline: the inverter sees 0 V,
  and at 2 °C batteries often protect themselves. Nothing is held back for it, so the car gets
  that sun instead.
- **The car overview** shows how many cars are plugged in, the sun available for cars, and each
  car's battery (now → limit), status and current.
- **Live power** is the real-time flow between solar, grid, home battery, house and car.
- **Available for car** is the surplus after the house, the buffer and the battery reserve. The
  collapsed panel under it shows how that number is worked out.

**Right column: today and temperatures.**
- Energy since midnight, using Home Assistant's energy dashboard.
- Temperatures from your sensors (outside, home battery, inverter, charger handle, car inside and
  outside), with a note on what each means for charging.

### History tab

![History tab of the dashboard](images/dashboard-history.png)

- **Power (W):** solar, grid (+ export / − import), home battery, house and car through the day.
  You can see the car (purple) take the surplus that used to go to the grid (yellow) once solar
  charging starts around noon.
- **Car charging by source (W):** how much of the car's power came from solar, the grid or the
  home battery. Around 12:05 a little came from the home battery (*Battery → car during day*),
  then it was solar only.

### Settings tab

![Settings tab of the dashboard](images/dashboard-settings.png)

- **Settings to review** appears when settings contradict each other. Here the car's Max SoC
  (80 %) is above the car's own charge limit (70 %), so the car stops at 70 %.
- **Control cars:** the master switch (off = dry run).
- **Power buffer:** sun left alone so a kettle doesn't pull from the grid straight away.
- **Grid top-up:** when the sun is almost enough for the car's minimum, charge anyway and let the
  grid cover the gap, up to this much, instead of exporting the sun.
- **Battery min SoC / charging reserve:** below the line, the home battery gets up to the reserve
  first, but only what it actually takes.
- **Battery → car during day / Battery max to car:** lets the home battery top up the car on
  almost-sunny-enough days, and caps how hard it may push.
- **Start / stop delay:** how long the sun must stay strong (or weak) before charging starts (or
  stops), so passing clouds don't flip the car on and off.
- **Per car (right):** *Min SoC* means "below this, charge at full speed from anything". *Max SoC*
  means "free sun is enough up to here".

### Help tab

![Help tab of the dashboard](images/dashboard-help.png)

A plain-language page inside the dashboard: the idea, the charge modes, what to do before a trip,
every setting in a sentence, and things that are good to know.

## The devices

The integration creates one **Tesla Sun Charge** device for the site and one **Sun Charge**
device for each car.

### Car device

![Car Sun Charge device page](images/device-car.png)

The car's controls (charge mode, charge now / stop, min and max SoC) and its sensors (reason,
status, target current). The **Activity** log keeps every decision with its reason, so you can
see later why the car sped up, slowed down or stopped.

### Site device

![Site Tesla Sun Charge device page](images/device-site.png)

- **Controls:** *Control cars* and *When cars share the sun*. The second one is *Priority*
  (lowest number first) or *Take turns* (equal time each, for cars on different chargers).
- **Sensors:** car charging power split by source (solar, grid, home battery), energy totals for
  the Energy dashboard, the home battery's status and explanation, house consumption without
  cars, and power available for cars.

## The setup wizard

These are the steps of **Add integration → Tesla Sun Charge**. You can change them later under
**Configure**. The sensors are detected for you; check them and press Submit.

### Grid and solar

![Setup: grid and solar](images/setup-grid.png)

- The top line shows the live readings, so you can check the signs: grid, solar, battery and the
  voltage standard for your Home Assistant country.
- **Grid power sensor** is your meter. Tick *positive when exporting* if export shows as a
  positive number.
- **Solar power sensor** is optional. It is used for house consumption and the source split.
- **Phases of the house's grid connection:** 1 (single-phase), 2 (North American 120/240 V
  split-phase) or 3 (three-phase).
- **Main fuse (A per phase):** see the next step.

### Main fuse, voltage and phases

![Setup: main fuse, voltage and per-phase power](images/setup-fuse-phases.png)

- **Main fuse:** the most current the whole house may draw from the grid on each phase before the
  main breaker trips (40 for 3 × 40 A). In *Auto* and *Max* the car is slowed down or paused so
  house plus car stays 2 A under it. *Manual* leaves the car alone. Leave it empty for no limit.
- **Grid voltage sensor** is optional, for example the Wall Connector's grid voltage. Without it
  the country standard is used: 230 V, or 120/240 V in North America.
- **Grid power per phase (L1, L2, L3)** is optional: all three or none. With them the fuse limit
  looks at the most loaded phase instead of assuming an even spread.

### Home battery

![Setup: home battery](images/setup-battery.png)

- **Power and state of charge sensors.** Untick *positive while charging* if your inverter shows
  charging as negative. Leave them empty if you have no home battery.
- **Usable capacity** in kWh. Type it in if the inverter reports a wrong value.
- **Voltage sensor** is optional. At 0 V the battery counts as offline: nothing is held back for
  it or expected from it.
- **Temperature sensor** is optional. It is shown on the dashboard and used to explain why a cold
  battery won't charge.

### Charger

![Setup: charger](images/setup-charger.png)

- **Charger power sensor:** the Wall Connector's measured power, which is more accurate than the
  car's own value.
- **Plugged-in car VIN sensor:** the VIN of the car on the Wall Connector (Tesla Fleet). It tells
  the integration which car is plugged in.

### Adding a car

![Setup: a car](images/setup-car.png)

Press **Add car** on the integration page and pick the car.
- **Charger:** *the Wall Connector set up in this integration* (live power, and it knows which car
  is plugged in) or *another charger or socket* (uses the car's own data).
- **Minimum / maximum current:** usually 6 A up to what the car, the wallbox and the wiring
  allow.
- **Phases the charger uses:** 1 for single-phase and for North American 240 V; 2 for two phases
  of a three-phase supply; 3 for three-phase.
- **Priority** is asked only when you have more than one charger, because two cars can't share one
  charger.
