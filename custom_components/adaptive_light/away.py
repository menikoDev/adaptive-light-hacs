"""Away light: in the evening the lamps look as if somebody were at home.

One light moves through the flat: a room for a while, the corridor on the way, a dark gap now and then,
the bedroom at the end. Every evening has another order and other times. It runs only while nobody is at
home and it is dark outside. Meanwhile the zones of these lamps rest, so a cat does not break the picture.

The evening is drawn from the date, so a restart of Home Assistant goes on with the same evening.
"""
from __future__ import annotations

import asyncio
import random
from datetime import date, datetime, time, timedelta

from .bus import own_context, shared_bus
from .control import in_night_window
from .light import mark_adaptive_lighting
from .night_light import level_from_percent

AWAY_FROM = "22:15"
AWAY_UNTIL = "23:30"
AWAY_BRIGHTNESS = 60
COLOR_TEMP = 2700
# Civil dusk is at -6. At -3 a lit window is already seen well.
SUN = -3.0
START_JITTER_MIN = 20
# After everybody left, and after a start of Home Assistant.
SETTLE_S = 120.0
# Somebody without a known phone came in: the zones work as usual for this long.
VISIT_S = 45 * 60.0
TICK_S = 30
ENOUGH = 2


def plan_evening(rng: random.Random, start: datetime, end: datetime, rooms: list[str], bedroom: str = "",
                 passage: str = "", taken=lambda lamp, at: False) -> list[tuple[datetime, datetime, str]]:
    """Steps (from, until, lamp) without holes. An empty lamp is a dark gap."""
    def minutes(low: float, high: float) -> timedelta:
        return timedelta(seconds=round(rng.uniform(low, high) * 60))

    steps: list[tuple[datetime, datetime, str]] = []
    if start >= end or not (rooms or bedroom):
        return steps
    bed = max(start, end - minutes(20, 40)) if bedroom else end
    at, last = start, ""

    def add(length: timedelta, lamp: str, limit: datetime) -> None:
        nonlocal at
        until = min(at + length, limit)
        if until <= at:
            return
        if steps and steps[-1][2] == lamp:
            steps[-1] = (steps[-1][0], until, lamp)
        else:
            steps.append((at, until, lamp))
        at = until

    # The last minutes before bed are too short for another room.
    while bed - at >= timedelta(minutes=8):
        done = (at - start) / (bed - start)
        choice = [
            (lamp, 3 - 2.4 * done if index == 0 else 1 + done, (20, 60) if index == 0 else (25, 75))
            for index, lamp in enumerate(rooms)
        ]
        if bedroom and bedroom not in rooms:
            choice.append((bedroom, 0.4, (8, 20)))
        choice = [row for row in choice if not taken(row[0], at)]
        # With one lamp left it may come again, after a gap.
        others = [row for row in choice if row[0] != last]
        if not others:
            add(minutes(5, 20), "", bed)
            last = ""
            continue
        lamp, _weight, length = rng.choices(others, [row[1] for row in others])[0]
        add(minutes(*length), lamp, bed)
        last = lamp
        dice = rng.random()
        if dice < 0.15:
            add(minutes(5, 20), "", bed)
        elif passage and dice < 0.85:
            add(minutes(2, 6), passage, end)
    if bedroom:
        if passage and steps and steps[-1][2] not in (passage, bedroom):
            add(minutes(2, 6), passage, end)
        add(end - at, bedroom, end)
    else:
        add(end - at, last or steps[-1][2] if steps else rooms[0], end)
    return steps


class AwayLight:
    """Runs the evening. Its lamps belong to it while ``active`` is True."""

    def __init__(self, hass, spec: dict, seed: str, clock=None, dusk=None) -> None:
        self.hass = hass
        self.spec = spec
        self.seed = seed
        self._clock = clock
        self._dusk = dusk or self._sun_dusk
        self.on = False
        self.active = False
        # The evening before a restart was not finished: its lamps may still be lit.
        self.unfinished = False
        self.lamp = ""
        self._away_since: datetime | None = None
        self._visit: datetime | None = None
        self._steps: tuple | None = None
        self._lock = asyncio.Lock()
        self._unsubs: list = []
        self._listeners: list = []

    # What is set

    @property
    def rooms(self) -> list[str]:
        """Lamps of rooms one stays in, the bedroom last."""
        bedroom = self.spec["bedroom"]
        return [lamp for lamp in self.spec["rooms"] if lamp != bedroom] + ([bedroom] if bedroom else [])

    @property
    def lamps(self) -> list[str]:
        passage = self.spec["passage"]
        return self.rooms + ([passage] if passage and passage not in self.rooms else [])

    def now(self) -> datetime:
        if self._clock is not None:
            return self._clock()
        from homeassistant.util import dt as dt_util

        return dt_util.now()

    def _state(self, entity: str) -> str | None:
        state = self.hass.states.get(entity)
        return None if state is None else state.state

    def works(self, lamp: str) -> bool:
        return self._state(lamp) in ("on", "off")

    def missing(self) -> list[str]:
        return [lamp for lamp in self.lamps if not self.works(lamp)]

    def enough(self) -> bool:
        """One lamp in one room is no life. Two rooms are."""
        return sum(self.works(lamp) for lamp in self.rooms) >= min(ENOUGH, len(self.rooms))

    def somebody_home(self) -> bool:
        """An unknown position counts as away."""
        value = self._state(self.spec["home"])
        if value in ("on", "home"):
            return True
        try:
            return float(value or 0) > 0
        except ValueError:
            return False

    # When

    def _sun_dusk(self, day: date) -> datetime | None:
        from astral import SunDirection
        from astral.sun import time_at_elevation
        from homeassistant.helpers.sun import get_astral_location

        location, _height = get_astral_location(self.hass)
        try:
            return time_at_elevation(location.observer, SUN, day, SunDirection.SETTING, self.now().tzinfo)
        except ValueError:
            # The white nights: it does not get dark.
            return None

    def _plants(self) -> list[tuple[str, str]]:
        """The hours of the plant lights that are switched on."""
        from .const import DOMAIN

        rows = []
        for mgr in (self.hass.data.get(DOMAIN) or {}).values():
            for zone in getattr(mgr, "plant_on", ()):
                spec = mgr.cfg.zones.get(zone) or {}
                if spec.get("plant") is True and mgr.enabled.get(zone, True):
                    rows.append((spec["plant_start"], spec["plant_end"]))
        return sorted(rows)

    def evening(self) -> list[tuple[datetime, datetime, str]]:
        """The steps of this evening. Until noon the evening before counts."""
        now = self.now()
        day = (now - timedelta(hours=12)).date()
        plants = self._plants()
        key = (day, tuple(plants))
        if self._steps is not None and self._steps[0] == key:
            return self._steps[1]
        rng = random.Random(f"{self.seed}:{day.isoformat()}")

        def clock(value: str) -> datetime:
            hour, minute = (int(part) for part in value.split(":")[:2])
            return datetime.combine(day + timedelta(days=hour < 12), time(hour, minute), now.tzinfo)

        dusk = self._dusk(day)
        first, last = sorted((clock(self.spec["from"]), clock(self.spec["until"])))
        end = first + (last - first) * rng.random()
        steps: list = []
        if dusk is not None:
            start = dusk + timedelta(minutes=START_JITTER_MIN * rng.random())
            resting = set(self.spec["plant_lamps"])
            steps = plan_evening(
                rng, start, end, self.spec["rooms"], self.spec["bedroom"], self.spec["passage"],
                lambda lamp, at: lamp in resting and any(in_night_window(at.hour, at.minute, a, b) for a, b in plants),
            )
        self._steps = (key, steps)
        return steps

    def _wanted(self) -> tuple[bool, str]:
        """(the evening runs now, the lamp that shall be lit)."""
        now = self.now()
        if self.somebody_home():
            self._away_since = self._visit = None
            return False, ""
        if self._away_since is None:
            self._away_since = now
        if not self.on or (now - self._away_since).total_seconds() < SETTLE_S:
            return False, ""
        if self._visit is not None and (now - self._visit).total_seconds() < VISIT_S:
            return False, ""
        for index, (start, end, lamp) in enumerate(self.evening()):
            if start <= now < end:
                return True, self._instead(lamp, index)
        return False, ""

    def _instead(self, lamp: str, index: int) -> str:
        """A lamp without power is replaced by another room. The corridor is just left out."""
        if not lamp or self.works(lamp):
            return lamp
        if lamp not in self.rooms:
            return ""
        now, plants, resting = self.now(), self._plants(), set(self.spec["plant_lamps"])
        busy = any(in_night_window(now.hour, now.minute, a, b) for a, b in plants)
        others = [item for item in self.rooms if self.works(item) and not (busy and item in resting)]
        return random.Random(f"{self.seed}:{index}").choice(others) if others else ""

    # What it does

    def holds(self, lamp: str) -> bool:
        return self.active and lamp in self.lamps

    async def async_step(self) -> None:
        """Look at the clock and at the lamps, and put right what differs."""
        async with self._lock:
            active, lamp = self._wanted()
            if active:
                self.active, self.lamp, self.unfinished = True, lamp, False
                if lamp and self._state(lamp) == "off":
                    await self._turn_on(lamp)
                # The next lamp is lit first, then the last one goes off, as with a person.
                if not lamp or self._state(lamp) == "on":
                    await self._turn_off([item for item in self.lamps if item != lamp])
            elif self.active or self.unfinished:
                self.active, self.lamp, self.unfinished = False, "", False
                await self._release()
        self._notify()

    def _zones(self, lamp: str | None = None) -> list:
        from .const import DOMAIN

        mine = {lamp} if lamp else set(self.lamps)
        return [
            (mgr, zone) for mgr in (self.hass.data.get(DOMAIN) or {}).values()
            for zone, spec in mgr.cfg.zones.items() if not mgr._stopped and mine & set(spec["lamps"])
        ]

    def _of_plant(self, lamp: str) -> bool:
        return any(mgr.plant_now(zone) for mgr, zone in self._zones(lamp))

    async def _turn_on(self, lamp: str) -> None:
        if self._of_plant(lamp):
            return
        rng = random.Random(f"{self.seed}:{self.now().isoformat()}")
        percent = min(100, max(1, round(self.spec["brightness"] * rng.uniform(0.85, 1.15))))
        # Marked first: Adaptive Lighting would otherwise give the lamp its own light.
        await mark_adaptive_lighting(self.hass, [lamp], True)
        data = {"entity_id": lamp}
        modes = (getattr(self.hass.states.get(lamp), "attributes", None) or {}).get("supported_color_modes") or []
        if set(modes) - {"onoff"}:
            data["brightness"] = level_from_percent(percent)
        if "color_temp" in modes:
            data["color_temp_kelvin"] = COLOR_TEMP
        self._note(lamp, "on")
        await self._send("turn_on", data)

    async def _turn_off(self, lamps: list[str]) -> None:
        lit = [lamp for lamp in lamps if self._state(lamp) == "on" and not self._of_plant(lamp)]
        if not lit:
            return
        for lamp in lit:
            self._note(lamp, "off")
        await self._send("turn_off", {"entity_id": lit})
        await mark_adaptive_lighting(self.hass, lit, False)

    def _note(self, lamp: str, want: str) -> None:
        for mgr, zone in self._zones(lamp):
            mgr._expect[lamp] = want
            mgr._note_command(zone, [lamp], want, "away")

    async def _send(self, service: str, data: dict) -> None:
        from homeassistant.exceptions import HomeAssistantError

        try:
            await self.hass.services.async_call("light", service, data, blocking=True, context=own_context(self.hass))
        except HomeAssistantError:
            # The next look tries again.
            return

    async def _release(self) -> None:
        """The evening is over or somebody came: lamps go off, except where somebody is, and the zones take over."""
        kept = [
            lamp for lamp in self.lamps
            if any(mgr.enabled.get(zone, True) and mgr.occupied(zone) for mgr, zone in self._zones(lamp))
        ]
        await self._turn_off([lamp for lamp in self.lamps if lamp not in kept])
        await mark_adaptive_lighting(self.hass, [lamp for lamp in kept if self._state(lamp) == "on"], False)
        zones = self._zones()
        for mgr, zone in zones:
            mgr.release_manual(zone)
        for mgr, zone in zones:
            await mgr.apply(zone)
            mgr._arm(zone)

    # Life in Home Assistant

    async def async_set(self, on: bool) -> None:
        self.on = on
        await self.async_step()

    def add_listener(self, fn):
        self._listeners.append(fn)
        return lambda: self._listeners.remove(fn) if fn in self._listeners else None

    def _notify(self) -> None:
        for fn in list(self._listeners):
            fn()

    async def _on_change(self, event) -> None:
        entity, old, new = (event.data.get(key) for key in ("entity_id", "old_state", "new_state"))
        values = [getattr(state, "state", None) for state in (old, new)]
        if entity == self.spec["door"] and values in (["off", "on"], ["on", "off"]) and self._away_since is not None:
            self._visit = self.now()
        await self.async_step()

    async def async_start(self) -> None:
        from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval

        shared_bus(self.hass)["away"] = self
        watched = [entity for entity in (self.spec["home"], self.spec["door"], *self.lamps) if entity]

        async def _tick(_now) -> None:
            await self.async_step()

        self._unsubs = [
            async_track_state_change_event(self.hass, watched, self._on_change),
            async_track_time_interval(self.hass, _tick, timedelta(seconds=TICK_S)),
        ]
        await self.async_step()

    def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        bus = shared_bus(self.hass)
        if bus.get("away") is self:
            bus.pop("away")
