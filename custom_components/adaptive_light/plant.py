"""Plant light: inside its hours the lamps of the zone shine for a plant, whether somebody is there or not.

A switch of the zone turns it on. While it runs, presence, the lux threshold, night modes and
other zones do not touch these lamps. A change by hand is allowed for ``HAND_S`` and is then
undone: the plant needs its hours. To stop it for good, switch the plant light off.
"""
from __future__ import annotations

from .control import in_night_window
from .light import _adaptive_lighting_context, _light_close
from .night_light import level_from_percent

PLANT_START = "09:00"
PLANT_END = "19:00"
PLANT_BRIGHTNESS = 100
PLANT_COLOR_TEMP = 5000
# Look at the lamps this often: a command may get lost, and a lamp may lose power.
CHECK_S = 60.0
# What somebody does to the lamp by hand stays this long.
HAND_S = 300.0
# A lamp that cannot show the asked light is not asked for it more often than this.
TRIES = 3


def plant_fields(spec: dict) -> dict:
    return {
        "brightness": level_from_percent(spec.get("plant_brightness") or PLANT_BRIGHTNESS),
        "color_temp_kelvin": int(spec.get("plant_color_temp") or PLANT_COLOR_TEMP),
    }


class PlantMixin:
    """The plant light of a zone. Used by the manager."""

    def _init_plant(self) -> None:
        # Zones with the switch on, and zones whose lamps shine for the plant right now.
        self.plant_on: set[str] = set()
        self._plant_held: set[str] = set()
        # Per lamp: how often the light was asked for, and since when a person has it otherwise.
        self._plant_tries: dict[str, int] = {}
        self._plant_hand: dict[str, float] = {}

    def plant_zones(self) -> list[str]:
        return [zone for zone in self.cfg.zone_order if self.cfg.zones[zone].get("plant") is True]

    def _load_plant(self, on: set[str], held: set[str]) -> None:
        self.plant_on = {zone for zone in on if zone in self.plant_zones()}
        # Kept so the lamps are handed back when the hours ended while Home Assistant was off.
        self._plant_held = {zone for zone in held if zone in self.cfg.zones}

    def plant_now(self, zone: str) -> bool:
        """The switch is on and the time is inside the hours. A paused zone does nothing."""
        spec = self.cfg.zones.get(zone) or {}
        if zone not in self.plant_on or spec.get("plant") is not True or self._stopped:
            return False
        if not self.enabled.get(zone, True):
            return False
        return in_night_window(*self._clock(), spec["plant_start"], spec["plant_end"])

    def _plant_owner(self, lamp: str):
        """The zone that lights this lamp for a plant now, in any entry."""
        for mgr in self._peers():
            for zone, spec in mgr.cfg.zones.items():
                if lamp in spec["lamps"] and mgr.plant_now(zone):
                    return mgr, zone
        return None

    async def set_plant(self, zone: str, on: bool) -> None:
        if on:
            self.plant_on.add(zone)
        else:
            self.plant_on.discard(zone)
        self.save()
        await self.apply(zone)
        self._arm(zone)
        self._notify()

    def _plant_delay(self, zone: str) -> list[float]:
        spec = self.cfg.zones[zone]
        if zone not in self.plant_on or spec.get("plant") is not True:
            return []
        edge = self._edge_delay([{"start": spec["plant_start"], "end": spec["plant_end"]}])
        return [min(edge, CHECK_S)] if self.plant_now(zone) else [edge]

    def _plant_forget(self, lamps) -> None:
        for lamp in lamps:
            self._plant_tries.pop(lamp, None)
            self._plant_hand.pop(lamp, None)

    async def _plant_step(self, zone: str, spec: dict) -> bool:
        """True while the lamps belong to the plant. The rest of the zone's rules then do not run."""
        if not self.plant_now(zone):
            if zone in self._plant_held:
                await self._plant_end(zone, spec)
            return False
        if zone not in self._plant_held:
            self._plant_held.add(zone)
            self._plant_forget(spec["lamps"])
            self.save()
        self._soft.pop(zone, None)
        self._off_since.pop(zone, None)
        self._end_night(zone)
        self._lux_samples.pop(zone, None)
        self._log_decision(zone, "on", "plant")
        want = plant_fields(spec)
        for lamp in spec["lamps"]:
            found = self._plant_owner(lamp)
            if not self.in_use(lamp) or found is None or found[0] is not self or found[1] != zone:
                continue
            state = self.hass.states.get(lamp)
            if self._lamp_state(lamp) == "-":
                # No power or no answer. It gets its light as soon as it is back.
                self._plant_forget([lamp])
                continue
            if _light_close(state, want):
                self._plant_forget([lamp])
                continue
            hand = self._plant_hand.get(lamp)
            if hand is not None and self.now() - hand < HAND_S:
                continue
            tries = self._plant_tries.get(lamp, 0)
            if self.is_on(lamp) and tries >= TRIES:
                continue
            last = self._sent_at.get(lamp)
            if tries and last is not None and self.now() - last < CHECK_S - 1:
                continue
            self._plant_hand.pop(lamp, None)
            self._plant_tries[lamp] = tries + 1
            await self._plant_send(zone, lamp, want)
        return True

    async def _plant_send(self, zone: str, lamp: str, want: dict) -> None:
        was = self._lamp_state(lamp)
        for mgr in self._peers():
            if lamp in mgr._lamps:
                mgr._wall.discard(lamp)
                if was != "on":
                    mgr._expect[lamp] = "on"
        self._share_manual(lamp, False)
        if was == "off":
            self._note_command(zone, [lamp], "on", "plant")
        # Marked first: Adaptive Lighting would otherwise dim the lamp to its own level.
        await self._mark_adaptive_lighting([lamp], True)
        fields = dict(want)
        if _light_close(self.hass.states.get(lamp), {"brightness": want["brightness"]}):
            # Some lamps drop the color of a combined call: then it goes alone.
            fields.pop("brightness")
        await self._send_light(zone, {lamp: fields}, "plant")

    def _plant_changed(self, zone: str, lamp: str, old, new, caused: bool | None) -> None:
        """A lamp of the plant changed. Somebody's hand gets its few minutes, anything else is put right soon."""
        was, now = getattr(old, "state", None), getattr(new, "state", None)
        if now not in ("on", "off") or was not in ("on", "off"):
            # The lamp lost its power or got it back: it is asked for its light anew.
            self._plant_forget([lamp])
            return
        if caused or _adaptive_lighting_context(new):
            return
        if _light_close(new, plant_fields(self.cfg.zones[zone])):
            return
        if now == "on" and not self._asked_for(new):
            # The lamp only reports how it settles after our command.
            return
        self._plant_hand.setdefault(lamp, self.now())

    async def _plant_end(self, zone: str, spec: dict) -> None:
        """The hours are over: with somebody there the light stays and follows the zone again, else it goes off."""
        self._plant_held.discard(zone)
        self._plant_forget(spec["lamps"])
        self._log_decision(zone, "wait", "plant-end")
        # A plant may have its light outside the active hours too: the zone then finishes with these lamps.
        self._in_hours.add(zone)
        lit = [lamp for lamp in spec["lamps"] if self.is_on(lamp) and self._plant_owner(lamp) is None]
        if self.occupied(zone):
            for lamp in lit:
                # Its own light must not count as a bright room and switch it off.
                self.by_hand.add(lamp)
        elif self.enabled.get(zone, True):
            self._released.add(zone)
        self.save()
        await self._mark_adaptive_lighting(lit, False)
