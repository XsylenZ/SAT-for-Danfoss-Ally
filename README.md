# Danfoss Ally OTGW

A Home Assistant custom integration that controls a central heating boiler through an
[OpenTherm Gateway (OTGW)](https://otgw.tclcode.com/), driven by what your Danfoss Ally
radiator thermostats are asking for.

> **Unofficial.** This project is not made, endorsed or supported by Danfoss. "Danfoss" and
> "Ally" are only used to describe the thermostats this integration works with.

## Origin and license

This integration is a fork of [Smart Autotune Thermostat (SAT)](https://github.com/Alexwijn/SAT)
by [@Alexwijn](https://github.com/Alexwijn) and contributors. The boiler control (OpenTherm communication, heating curve,
PID control, pulse width modulation, overshoot protection calibration) comes from SAT.

Like SAT, it is licensed under the [GNU General Public License v3.0](LICENSE).

## How it works

The Danfoss Ally TRVs are the thermostats: you set the temperature of every room on its TRVs (or
with Home Assistant schedules). This integration only decides when the boiler fires, and how hot.

- **Setup** asks for the connection to the OpenTherm Gateway and the outside temperature, which
  sets the base flow temperature through the heating curve. A local outdoor sensor is best.
- **Without the outside temperature**, the boiler keeps heating on the last known value (6 hours
  by default), and then on an assumed one (5 °C by default). The TRVs keep every room at its target,
  so this only changes how warm the water is. The `outside_temperature_source` attribute shows
  which one is used. This can be turned off, then the boiler stays off until it is back.
- **The heating switch** (`switch.<name>`) turns the control of the boiler on and off. There is no
  target temperature of its own: the flow temperature follows the target of the TRV that is
  currently driving the boiler.
- **Frost guard**: when none of the TRVs is available, and it is below 3 °C outside, the boiler
  heats as if the house wants 10 °C. With a typical heating curve coefficient, this only makes the
  boiler fire when it really freezes; 15 °C fires it from around -2 °C outside. Both values are in
  the System Configuration options.

Entities that help to see what is going on:

| Entity | Shows |
|---|---|
| `switch.<name>` | On/off, and as attributes: the zones, `heat_demand`, `heat_allowed`, `frost_guard`, `failsafe`, PID and PWM state |
| `sensor.danfoss_ally_trvs_<name>` | Every Danfoss Ally TRV found, its area, its zone (or none), its status, temperatures, valve opening and load |
| `binary_sensor.heat_demand` | Whether any zone is calling for heat |
| `sensor.requested_setpoint_<name>` | The flow temperature that the heating curve and PID ask for |

TRVs that are not in any zone, and zones without any TRV, are logged as warnings.

## Changing the setup

**Reconfigure** (⋮ on the integration) changes one part of the setup, keeping the zones and
options:

- **Gateway connection**: e.g. a new socket address of a Nodo OTGW. A new address is tested
  before it is saved.
- **Outside temperature**.
- **Overshoot protection value**: calibrate again, or enter it. While calibrating, the integration
  lets go of the gateway, which accepts only one connection, and takes over again afterwards.

**Download diagnostics** (⋮ on the integration) gives a file with all settings, the zones, every
TRV and the current state of the boiler control. It contains no passwords or tokens.

## Zones

Rooms are set up as **zones**, based on your Home Assistant areas. Open the options of the
integration (**Configure**) and choose **Zones**. The screen shows every zone with its settings and
TRVs, and a dropdown to:

- **change one zone**: its settings only, then you are back at the overview;
- **add or remove zones**: pick the areas whose TRVs this integration controls. Only areas that
  contain a Danfoss Ally are listed. Existing zones keep their settings;
- **save and close**: nothing is saved before this.

In every zone, a TRV only starts asking for heat when its room is at least the **minimum temperature
difference** (0.3 °C by default) below its target: a tenth of a degree below has reached it in
practice. Once asking, it keeps asking until the TRV itself is satisfied, so the room does reach its
target. And it only asks when its valve (`pi_heating_demand`) is at least the
**minimum valve opening** (20% by default) open. A nearly closed valve hardly lets any water through:
the TRV is regulating its last tenths of a degree with the heat that is already there, and firing the
boiler for it would only make the boiler overshoot and cut out. Once a TRV asks for heat, it keeps
asking until its valve is 5% below the minimum, so a valve around it doesn't switch the boiler on and
off. TRVs that don't report their valve opening always count; a TRV that does, but hasn't reported it
yet (e.g. right after a restart), waits until it has. 0 turns this off.

With **Circulate residual heat** (System Configuration, off by default), a TRV that still wants a
little heat with its valve below the minimum gets the warm water that's left in the boiler and the
pipes: central heating stays on with the minimum setpoint, so the boiler only runs its pump, while
the water is above 35 °C and for at most 15 minutes, once after every burn. If the boiler fires
anyway, circulating stops until Home Assistant restarts. The `circulating` attribute of the heating
switch shows when it does.

Every zone either heats:

- **Independent**: the boiler fires as soon as one TRV in the zone asks for heat. Use this for
  rooms that must heat on their own, like a study or bedrooms.
- **Together**: the boiler waits until enough TRVs in the zone ask for heat (a minimum number of
  TRVs, or a minimum total valve opening from `pi_heating_demand`), so it can burn longer instead of
  short-cycling on one small radiator. Once the zone calls for heat, it keeps calling until all of
  its TRVs are satisfied. **Never wait longer than** makes sure a single TRV still gets heat after a
  while. New zones with more than one TRV start as Together.

The TRVs of a zone are found automatically: every Danfoss Ally (`014G2461`) device in that area.
Other climate devices in the same area, like air conditioning, are ignored. Adding, moving or
removing a TRV in Home Assistant is picked up right away, without reconfiguring.

### Load balancing

A room with more than one TRV, like a living room with five radiators, works best when its TRVs
share the work instead of each regulating on its own. Danfoss Ally TRVs support this: every TRV
reports a `load_estimate`, and a gateway writes the mean of a room's estimates back to each of them
as `load_room_mean`. Without a Danfoss gateway nobody does that, and the TRVs keep `-8000`
("undefined").

With **Load balancing** turned on for a zone, this integration plays that gateway:

- Every interval (15 minutes by default, in System Configuration), it writes the mean of the load
  estimates of the zone's TRVs to each of them, but only where the value changed.
- TRVs that are unavailable, or whose estimate is unknown or older than an hour, are left out of
  the mean. With fewer than two estimates left, the TRVs get "undefined" again and regulate on
  their own. Turning load balancing off does the same.
- It only writes while the heating switch is on.

Load balancing is off by default, turn it on per zone in **Configure → Zones**.

### Boiler mode

A Danfoss gateway also tells its TRVs whether heat is available (`heat_available`). Without a
gateway nobody does, so the TRVs assume warm water is always there, like with district heating:
when the boiler is off, a TRV just below its target keeps opening its valve, waiting for heat that
isn't coming. Once it hears that no heat is available, a Danfoss Ally switches to its boiler mode
for 48 hours, meant for a heat source that switches on and off.

With **Boiler mode** turned on for a zone, this integration tells its TRVs that heat is available
while the boiler is heating or circulating, and that it isn't as soon as it stops (or when the
fail-safe turns the boiler off), only when that changes. Every other TRV, and every TRV while the
heating switch is off or the integration is removed, is told heat is available again: the factory
default. Off by default.

What the TRV does with it depends on its firmware and its Heating System Mode (Danfoss attribute
`0x4059`):

- Firmware 20 doesn't have boiler mode and ignores `heat_available`; update it to firmware 32 in
  Zigbee2MQTT → OTA first.
- Mode 0 (Auto, the default) switches to boiler mode for 48 hours after hearing that no heat is
  available. Mode 1 (Boiler) always is. Zigbee2MQTT has no entity for it; set it once per TRV with
  the `mqtt.publish` action:

  ```yaml
  action: mqtt.publish
  data:
    topic: zigbee2mqtt/<TRV name>/set
    payload: '{"write": {"cluster": "hvacThermostat", "payload": {"16473": {"value": 1, "type": 32}}, "options": {"manufacturerCode": 4678}}}'
  ```

  Read it back with `'{"read": {"cluster": "hvacThermostat", "attributes": [16473], "options": {"manufacturerCode": 4678}}}'`
  and look for `Read result of 'hvacThermostat': {"16473":1}` in the Zigbee2MQTT logs (log level debug).

In boiler mode the TRV keeps its own hysteresis: measured on firmware 32, it asked for heat again
at half a degree below its target once its room cooled down, while hearing that no heat was
available. Where it stops differs: one TRV stopped just below its target, another only at 0.7
degrees above it. While idle near its target it keeps its valve open, so it takes the heat at once
when the boiler fires; well above its target it closes. Zigbee2MQTT describes `heat_available`
off as a way to save battery: the TRV appears not to run its motor while no heat is available.
Live, valves mostly stayed where they were, with an occasional small move. Boiler mode still needs **Boiler mode**
turned on here: without hearing that no heat is available, the TRV keeps waiting for heat that
isn't coming.

### Setpoint offset

A TRV measures right next to its radiator, so the room itself is often colder than the TRV shows:
live, the TV corner was 19–19.5 °C at sitting height while its TRVs showed 19.8–20.0 °C. With a
**Setpoint offset** for a zone (−2.5 to +2.5 °C, 0 by default), every TRV of that zone gets it
written to `regulation_setpoint_offset` and regulates to its target plus the offset, and this
integration heats for that same target. Your schedule keeps its own temperatures. Measure the room
at sitting height for a while and set the difference, e.g. +0.6 when the TRVs show 20 °C and the
room is 19.4 °C.

- The offset is written only when a TRV has another one, and while the heating switch is on.
- The integration owns the offset of these TRVs: a value set by hand is overwritten with the one
  of its zone, so 0 when the zone has none.
- Removing the integration sets it back to 0.
- The direction follows the Danfoss name (target plus offset). After setting it, check that the TRV
  keeps heating up to its target plus the offset.

### Warm-up planning

Turning a room up an hour early burns gas for nobody; turning it up when you get up leaves it cold
for the first hour. With **Warm-up planning** turned on for a zone (off by default), this integration
learns how fast that zone warms up, and tells you when to turn it up to be warm at the time you want.
It only reads the zone: it never changes a target or how the boiler is controlled, you turn the zone
up yourself.

Every zone with planning gets its own device, **Danfoss Ally OTGW <Zone>**, under the device of this
integration and in the area of the zone, so these entities show up in that room (an area you give that
device yourself stays). Turning planning off for a zone removes its device and these entities. It has:

| Entity | What it is |
|---|---|
| **<Zone> Comfort temperature** | The temperature you want it to be (20 °C by default), to plan for |
| **<Zone> Warm at** | When it should be that warm (07:00 by default) |
| **<Zone> Warm-up time** | How long it takes from the current target to the comfort temperature, in minutes |
| **<Zone> Turn on at** | When to turn it up: the next Warm at, minus the warm-up time |
| **<Zone> Warm-up speed** | Minutes per degree at the current outside temperature, with the warm-ups it learned from |
| **<Zone> Reset warm-up learning** | Forget what it learned, e.g. after changing the radiators |

How it learns and estimates:

- A warm-up starts when the zone's target goes up at least 1 °C (TRVs turned up one by one within
  10 minutes count as one) while the zone is at least 0.8 °C below its new target. Everything is
  measured on the mean reading of its TRVs, which is how the zone as a whole behaves. It's warm once
  that mean is within 0.2 °C of their target plus the setpoint offset, or once it stopped rising
  for 30 minutes within 0.8 °C of it, after rising at least half the way: as warm as the zone gets,
  e.g. with one radiator that always stays behind. The minutes per degree up to there are kept, with
  the outside temperature.
- Turned down halfway, TRVs unavailable, or longer than 8 hours: not learned. Once it has 4
  warm-ups, one that is more than 3 times faster or slower than usual is left out too (a window
  open).
- It keeps the last 10 warm-ups, so a change to the radiators is learned within a week or so. With
  4 or more, at least 3 °C outside apart, it estimates how much slower it gets when it's colder
  (never faster); with fewer it uses their median, and without any 30 minutes per degree.
- The warm-up starts from the current reading, or from the current target plus the offset when the
  room is still warmer than that: set back to 18 °C in the evening, it plans for a room that has
  cooled down to 18 °C (plus the offset) by the morning. At the comfort temperature already, the
  warm-up time is 0.
- What it learned and the times you set are kept across restarts, and also when planning is
  turned off and on again. Removing the integration removes them.
- A Turn on at in the past means: turn it up now, it won't be warm in time.

The mean of all TRVs in the zone counts, so one slow radiator doesn't make every estimate too long.
A zone whose mean stops rising further than 0.8 °C below its target doesn't learn from that
warm-up: then something else was going on, like the boiler not heating.

### Water temperature learning

SAT was made for heating one room: one heating curve and one PID decide how warm the water is. With
zones, every room has its own radiators, and they're not alike: a small radiator gives about half
its rated heat at 50 °C water, so its room stops getting warmer below its target while the large
radiators elsewhere have plenty. The PID doesn't push harder then, its integral only works within
0.1 °C of the target, so the boiler can burn for hours for a few tenths of a degree.

With **Water temperature learning** turned on for a zone (off by default), this integration learns
how much warmer than the heating curve the water has to be for that zone:

- While the zone calls for heat and is more than 0.2 °C below its target plus the setpoint offset,
  with the mean reading of its TRVs not rising 0.1 °C for 20 minutes, the water gets 3 °C warmer
  for it (at most 30 °C). Then it gets another 20 minutes.
- Only while a valve of its heating TRVs is at least 85% open. Close to its target a TRV closes its
  valve partly by itself: then it holds back the heat, the water isn't short, and the 20 minutes
  start over. TRVs that don't report their valve opening don't hold it back.
- The boost counts from the water the boiler really makes: the heating curve plus the PID, but
  never less than the minimum setpoint. Below that the boiler runs at its minimum anyway, so a
  boost counted from the heating curve would do nothing on mild days. (A boost learned before this
  counted from the heating curve, so it starts over once.)
- That boost is kept, also across restarts, and used from the start the next time the zone calls.
  After every call that reached the target without needing more, 1 °C comes off again, so it
  settles at what the zone needs.
- With several zones calling, the one that needs the most decides; without a zone with a boost
  calling, the water temperature is the same as before.
- When the zone doesn't get warmer even at the maximum setpoint, its radiators can't do more. Its
  call is put on hold at the temperature it reached, so the boiler stops, until it cooled down
  0.3 °C below that; then it heats again, with the boost it has. Turning its TRVs down or up ends
  the hold. The reason is logged as a warning.

Every zone with learning gets, on its zone device: **<Zone> Water temperature boost** (what it
learned, with an `on_hold` attribute) and **<Zone> Reset water temperature learning**, e.g. after
replacing a radiator. Turning learning off keeps what it learned for when it is turned on again;
removing the integration removes it.

This does change how the boiler is controlled, while that zone calls for heat. A larger radiator is
the better fix for a room that can't keep up: then the whole house can stay at low, efficient water
temperatures, while this makes the water warmer for that room.

The `zones` attribute of the heating switch shows every zone, its TRVs, which of them are heating,
their total valve opening, whether the zone is calling for heat, its setpoint offset, its load room mean, and its water
temperature boost and hold. The Danfoss
Ally TRVs sensor shows the `load_estimate` and `load_room_mean` of every TRV.

## Settings

Changing any setting reloads the integration; no restart of Home Assistant is needed.

| Where | Settings |
|---|---|
| Configure → General | PID controller, maximum setpoint, heating curve coefficient, **Overshoot Hold**, **Use Derivative** |
| Configure → Zones | The zones and their settings, including **load balancing**, **boiler mode**, **setpoint offset**, **warm-up planning** and **water temperature learning** |
| Configure → System Configuration | Duty cycles, sensor age, **load balancing interval**, **circulate residual heat**, **frost guard**, **outside temperature fallback** |
| Configure → Advanced Options | PWM, consumption, relative modulation, sample time |
| ⋮ → Reconfigure | Gateway connection, outside temperature, overshoot protection value |

## What it changes compared to SAT

- The TRVs are the thermostats: no inside sensor, presets, window sensors or target temperature of
  its own; the boiler is controlled by a switch, driven by zones of TRVs.
- A room only drives the boiler while its TRV reports that it is actually heating, and keeps
  requesting heat until the TRV itself is satisfied (configurable **Overshoot Hold**). The hold
  follows how far the valve is open (`pi_heating_demand`): a wide open valve keeps almost the full
  hold, a nearly closed one only asks for a little (at least 0.2), so the boiler doesn't heat water
  that the radiator can't take. With several rooms calling, the one that needs the most decides the
  flow temperature; the TRVs of the other rooms take only their share.
- The boiler never fires when no zone is calling for heat. A burn that is already running may
  finish, for at most 10 minutes.
- TRVs that stop reporting, or become unavailable, are left out instead of keeping the boiler
  burning. Without any available TRV, only the frost guard heats.
- Without the outside temperature, the boiler keeps heating on the last known and then an assumed
  value, instead of keeping its last setpoint.
- Switching the room that drives the boiler no longer causes a derivative spike in the PID.
- The derivative of the PID can be turned off (**Use Derivative**, on by default). A TRV measures
  right next to its radiator, which warms up faster than the room: live, the derivative dropped
  the setpoint from 64 to 40 °C while the rooms were still up to 0.9 °C below their target, ending
  the burn early. Without it, the boiler steers on the difference and the integral only.
- **Warm-up planning** per zone (off by default): it learns how fast a zone warms up and tells you
  when to turn it up to be warm in time, without changing anything itself.
- **Water temperature learning** per zone (off by default): it learns how much warmer than the
  heating curve the water has to be for a zone with small radiators, and puts the call of a zone on
  hold when it doesn't get warmer even at the maximum setpoint.
- Changing settings keeps the connection to the gateway; a gateway that doesn't accept the
  connection is retried by Home Assistant instead of hanging.
- No error reporting to external services.

## Installation

Requires Home Assistant 2025.8 or newer.

1. In HACS, add this repository as a custom repository of type **Integration**.
2. Download **Danfoss Ally OTGW** and restart Home Assistant.
3. Add the integration under **Settings → Devices & services**: the gateway connection, the
   outside temperature and the overshoot protection value.
4. In **Configure → Zones**, add the areas with your Danfoss Ally TRVs.
5. Turn on the heating switch.

Do not run this integration and SAT against the same boiler at the same time: both would try
to control the OpenTherm Gateway.
