![Adaptive Light](custom_components/adaptive_light/brand/icon.png)

# Adaptive Light

One living room has one lux sensor and several places that need the light for different reasons.

A person at the desk, someone at the fridge, and the room itself can all want the same ceiling lamp. They should not fight over it.

Adaptive Lighting already paints the color through the day. This integration decides who owns the lamp.

You walk to the fridge. The fridge zone has a higher priority, so it takes the lamp while you are there. Color and brightness stay with Adaptive Lighting unless that zone holds them.

You leave. The fridge zone lets the lamp go. The living-room zone gets it back.

The desk works the same way. While you are there, the desk zone owns the lamp. When you leave, the room has it again.

[![Open in Home Assistant and add this repository to HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=menikoDev&repository=adaptive-light-hacs&category=integration)

## Install with HACS

1. Use the button above, or add `https://github.com/menikoDev/adaptive-light-hacs` as an Integration repository.
2. Download Adaptive Light and restart Home Assistant.
3. Settings → Devices & services → Add integration → Adaptive Light.

Without HACS, copy `custom_components/adaptive_light` into `<config>/custom_components/` and restart Home Assistant.

## Zone

One config entry is one zone, with its own lamps and sensors. Another place is another entry.

### Presence

One or more `binary_sensor` entities. The zone is occupied when any of them is on. When every sensor has been off for longer than the timeout, the lamps turn off.

**Door sensor** is optional and meant for a room with one door, for example a bathroom. When a presence sensor sees somebody after the door has closed, the zone stays occupied until the door opens, also when they sit still and the sensor loses them. A sensor that is only slow to go off after somebody left does not count: it has to turn on after the closing, or still be on 70 seconds later. The zone lets go after an hour without any sign, for example when a cat is locked in. A door sensor without data is ignored, and the zone follows the presence sensors alone.

### Why a lamp changed

`sensor.<zone>_last_change` tells why a lamp of the zone went on or off last: somebody came, it got dark, nobody there, bright enough, by hand or another automation, and so on. Kept off means that somebody switched the lamp off by hand, so the zone did not turn it on. The attributes `turned`, `lamps` and `at` tell what happened and when. For a lamp shared by several zones, only the zone that switched it reports the change.

`sensor.<zone>_plan` (Next steps) tells what happens next. The state says why the light is as it is now: somebody is there, nobody there and off soon, dimming, bright enough, kept off by hand, and so on. The attribute `next` lists the steps with their time and the level of every lamp in percent, 0 is off. While somebody is there, `leaving` lists the same steps in seconds after the last person has left. For a lamp in several zones the zone that lets it go last decides.

### Renamed or missing entities

When you rename a lamp or sensor in Home Assistant, the zone follows the new id by itself and saves it in its settings. If a saved lamp or sensor no longer exists at all, a warning appears in Settings > System > Repairs. It names the zone and the lost entity. Pick the entity again in the zone settings; the warning goes away by itself once every entity exists.

### Switched off by hand

Turn one lamp off while the zone is holding it on. The zone remembers that lamp and leaves it off. Presence coming back does not turn it on. A lux average falling below the threshold does not turn it on. The other lamps in the zone still follow presence and lux.

Turn that lamp on by hand and the mark clears. Turn the zone enable switch off, then on, and the mark clears too. Leaving and coming back does not.

A short signal is not a hand switch. When a script turns a dark lamp on and it is off again within 3 seconds, the mark stays as it was before the signal. A momentary action never changes the mark, whatever its duration.

### Lux window

An optional lux sensor. The threshold is in lux. The window is in minutes and defaults to 10. The decision uses a weighted average over that window, not the instant reading. Newer samples weigh more. An average below the threshold turns the lamps on. An average above it turns them off. A falling average does not turn them off. Threshold 0 skips this check and follows presence only.

A lamp somebody switched on, in the app, with a cube, or from another automation, stays on although the average is above the threshold. It goes off when somebody switches it off, when the off timeout ends, or when the active hours end. The zone still turns off the lamps it switched on itself. The mark ends when the lamp goes off, and it survives a restart.

### Priority

An integer, 0 by default. The higher number takes a shared lamp. Only the owning zone calls that lamp.

![Zone name, lamps, presence, lux, threshold, window, and priority](docs/images/zone-form.png)

Name, lamps, presence, the lux window, and priority. The color bar and the unlabeled hold switch at the bottom of this shot are from an older form. The current form has one Color group: red, green, blue, a Kelvin slider, and one Hold color switch.

### Color and brightness

The Color group is red, green, and blue from 0 to 255, plus a Kelvin slider. Hold color sends RGB when any of the three boxes is filled, and Kelvin otherwise.

The Brightness group is a level from 0 to 255. Hold brightness sends that level.

An unchecked box sends nothing.

### Manual changes

This group matters only when Hold color or Hold brightness is on. Both switches are on by default.

Keep my color while the lamp is on: when you change the color or brightness of a lit lamp by hand, the zone keeps your choice and stops painting its own over it. Change it again and the new choice is kept. A dimmer, a cube, or a script that sets a color or brightness counts as your hand, also when it turns the lamp on. A blink or a dim down to off is not remembered: after off, the last light that stayed for five seconds is. Off: the zone paints its own color back at once.

Remember my color after the lamp goes off: on, your color comes back the next time this zone turns the lamp on. It is forgotten when the next active hours start, when the zone switch is turned off and on, or when Home Assistant restarts. Off: the zone color comes back the next time the lamp turns on.

A change counts as yours only when the lamp was already on, the lamp shows a clearly different color or brightness, and it did not come from Adaptive Lighting or from this zone. A report within 3 seconds of the zone's own command is the lamp settling and does not count. Another zone that takes a shared lamp uses its own color.

### Active hours

The Use these hours switch is off by default, so the zone stays active. On, the zone turns lamps on and takes shared lamps when the current time falls in any window. Each window is a numbered group, Group 1 and Group 2, with From and To time fields, the same kind as Night from and Night until. Fill the next empty group to add a window. Leave both times empty to skip that group. Saved groups are ordered by start time, so an overnight window such as 22:00 to 06:00 follows its start. No groups filled means always active. Off ignores every group. A zone saved as `09:00-12:00` still loads.

The zone wakes at the start of a window, so a lamp does not wait for the next sensor event. When a window ends, a lamp that is lit stays on while somebody is in the zone and goes off after the usual off timeout. A shared lamp goes to the other zone instead. A lamp switched on after the window ended is left alone.

![Active hours from 3:00 PM until 10:00 AM](docs/images/active-hours.png)

The shot is an older form, one From and Until that cross midnight. The current form is the switch plus Group 1, Group 2, and so on.

### Entry delay

Lamps turn on only after a presence sensor stays on. The Entry delay group has Day, s (default 2) and Night, s (default 5). Use a night delay is off by default, the same kind of switch as Use these hours, so night uses the day delay until that switch is on. On, the night delay applies inside the Night auto-off window. A shorter spike does not turn the lamps on. A change to off or clear does not turn them on. Zero is immediate.

### Night light

A separate window, 23:00 to 07:30 unless you change it. The switch defaults off. On, the zone turns lamps on dim and warm inside the window: 30 % and 2200 K by default. Brightness and color go in the same `light.turn_on`, and Adaptive Lighting is told to leave both alone first, so a lamp never flashes at its old brightness.

Lamps already lit when the window starts keep their light until they go off. When the window ends, lit lamps go back to Adaptive Lighting.

A light level you set by hand during the night is kept while the lamp is on and forgotten when it goes off, so the next night starts dim again.

#### Wall switch

A plain wall switch cuts the lamp's power. A lamp with a power-on level of 254, such as an IKEA Matter bulb, comes back at full brightness by itself. Inside the night light window, a lamp that comes on at brightness 250 or more without this zone sending it there counts as a wall switch. The zone leaves that lamp bright, tells Adaptive Lighting the lamp is under manual control, and does nothing more until the lamp goes off. A lamp that was lit dim and jumps to full brightness counts too. The mark ends when the lamp goes off, when it becomes unavailable because the switch cut its power, or when the night light window ends; then the lamp goes back to Adaptive Lighting.

The off timeout still turns it off when nobody is there. At any hour, a lamp a wall switch lit starts the off timeout at once if no presence sensor sees anybody, so it does not stay on until a sensor happens to change.

#### Wall switch: long mode

One switch and one number: Long timeout (600 s). The switch defaults off.

With it on, a wall switch counts at any hour, not only inside the night light window. The zone leaves the lamp bright and turns it off only after the long timeout with no event. Every change of a presence sensor in the zone, and every change you make at the lamp, starts the wait again; while a sensor sees somebody the lamp stays on. Room light from the lamp itself does not turn it off, and the mark does not end with the night light window. With steps on, the lamp dims before off as usual.

It needs a lamp that comes on at full brightness after a power cut and says so. An IKEA Matter bulb with Power-on level 254 does. Some Zigbee bulbs keep their last level, or come back without reporting it; those cannot be told apart from an ordinary lamp.

### Steps

One switch and three numbers: Number of steps (3), Change per step (15 %), and Interval (30 s). The switch defaults off.

At night, while somebody stays in the zone, the night light grows one step brighter and 300 K cooler every interval, up to the number of steps. With the defaults: 30 → 45 → 60 → 75 % and 2200 → 2500 → 2800 → 3100 K. A step waits until somebody is in the zone. The level reached stays until the lamps go off.

At any hour, when the off timeout ends, the lamps do not go dark at once. They dim one step every interval and turn off after the last one: with the defaults, 90 seconds of dimming. Any presence sensor turning on brings the light back at once: the night step at night, Adaptive Lighting by day. A step is never more than an even share of the level the lamp had, so a dim lamp does not go almost dark on the first step. After off, the lamp comes back with the light from before dimming. Only the presence timeout dims. A lux average above the threshold, night auto-off, and the end of active hours still turn lamps off at once.

### Plant light

For a plant under a lamp. Turn it on in the settings of the zone, set the hours (09:00 to 19:00), the brightness (100 %) and the color temperature (5000 K). The zone then gets the switch `switch.<zone>_plant_light`. It is off until you turn it on.

While the switch is on, all lamps of the zone shine with this light inside the hours, also with nobody there, in a bright room, and after a restart. The off timeout, the lux threshold, night light, night auto-off, active hours, and other zones with the same lamp do nothing to them, and Adaptive Lighting is told to leave them alone. A paused zone gives no plant light.

What you change by hand stays for 5 minutes, then the plant gets its light back. A lamp that lost its power gets the light as soon as it is back. The zone looks at its lamps once a minute and repeats a command that got lost.

When the hours end, or when you turn the switch off, the lamps go off if nobody is there. With somebody there they stay on and follow the zone again.

The switch has the attributes `shining` (true while the lamps belong to the plant), `lamps`, `start` and `end`, so an automation that turns everything off can leave these lamps alone.

### Away light

In the evening the lamps look as if somebody were at home. Add it once for the whole home: Settings, Devices & services, Adaptive Light, Add entry, Away light. It is off until you turn on `switch.away_light`.

It runs only while nobody is at home (the entity in "Somebody is at home"; an unknown state counts as away) and while it is dark outside: from about civil dusk until a random moment between the two end times. One lamp is lit at a time. The light goes from room to room, for some minutes through the corridor, stays dark for a while now and then, and ends in the bedroom. Order and times differ every day. A restart goes on with the same evening.

Meanwhile the zones with these lamps rest, so a cat turns nothing on. When somebody comes home, the lamps go off and the zones work as usual at once. When the entrance door moves and nobody is known to be at home, the zones work as usual for 45 minutes. A lamp without power is replaced by another room.

Lamps under "Not while a plant light shines" wait until the plant light is over, for example on the same floor.

The switch has the attributes `active`, `lamp`, `until`, `tonight` (start and end), `lamps`, `missing` (lamps that do not answer) and `enough` (lamps of at least two rooms answer), so an automation can warn you when you leave.

### Choose lamps

Turn it on in a zone with two lamps or more, and each lamp gets a switch, `switch.<lamp>_in_use`. Switch one off to leave the lamp out: it goes off, and no zone turns it on, also not another zone with the same lamp. The last lamp cannot be left out. A lamp you bring back lights at once when the room is lit. The choice survives a restart.

A lamp you left out can still be turned on by hand. If it lights by itself because its power came back, it goes off again. Turn the option on in one zone only. The switch has the attribute `lamp` with the lamp's entity ID, so your automations can respect the choice.

### Night auto-off

The form called this group Night mode before 0.8.0.


A separate window. It does not replace active hours. The switch defaults off, and off means the times do nothing. On, the from/to pair is one overnight window, 02:00 to 06:00 unless you change it. Inside that window the lamps turn off after the still period when no presence sensor changes state, in this zone or in any other zone. A sensor that stays on does not count. Neither does a sensor that was unavailable for a while and comes back with the same reading, for example after a restart. Any later state change starts the period again and turns the lamps back on.

A light you ask for also starts the period again: a wall switch, an app, a remote, or another automation that turns a lamp on or sets its brightness or color. If the zone is already dark for the night, only the lamp you turned on stays on, for one still period after your last change; the other lamps wait for a presence sensor. Adaptive Lighting, the zone's own commands, and a lamp that only reports a slightly different value do not count.

![Night mode, from 2:00 AM until 6:00 AM, still for 60 minutes](docs/images/night-mode.png)

## Adaptive Lighting

Adaptive Lighting is called only when Hold color or Hold brightness is on. The call marks the part the zone sent, so Adaptive Lighting does not change it. Empty red, green, blue, and Kelvin with Hold color on still does not call Adaptive Lighting. With both boxes off, Adaptive Lighting is not called.

### Turning a lamp on

Presence, a lux average below the threshold, and the return from night all turn a lamp on with `light.turn_on`. The call includes that lamp's color and brightness: the values it has now, or the last ones it reported. A call with only the entity id makes Adaptive Lighting recalculate at once. Color and brightness in the call let `adapt_only_on_bare_turn_on` leave the color alone. A lamp that has never reported either is still called with the entity id only. Hold color and Hold brightness still send the zone's own values. A lamp switched off by hand stays off.
