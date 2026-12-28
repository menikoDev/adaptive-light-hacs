"""Turn a zone's lamps on when any presence sensor is on, and off after the timeout.

A lamp switched off by hand stays off until somebody else switches it on. The zone's own
timeout ``turn_off`` does not count as a hand switch.
"""
from __future__ import annotations

import time
from typing import Any, Callable

from .bus import own_context
from .control import decide, in_night_window, in_windows as _in_windows, next_average_change, weighted_average
from .decision_log import DecisionLogMixin
from .door import DoorMixin
from .last_change import KEPT_OFF, LastChangeMixin
from .lamp_choice import LampChoiceMixin
from .light import (  # noqa: F401  (_service_color is imported from here by tests)
    _adaptive_lighting_context, _group_lamps, _light_close, _manual_control, _reported_light, _service_color,
    _with_lamp_light,
)
from .manual_color import MANUAL_GUARD_S
from .manual_color import ManualColorMixin
from .model import Config
from .night_light import (
    TRANSITION_S, WALL_SWITCH_LEVEL, dim_index, dim_level, next_stage, night_fields, night_light_on, steps_on, wall_switch,
)
from .plan import PlanMixin
from .plant import PlantMixin
from .persistence import MANUAL_OFF_EPOCH, PersistedState
from .sharing import SharingMixin
from .sources import _reading, controller_outdoor  # noqa: F401

_SERVICE = {"on": "turn_on", "off": "turn_off"}

# Somebody else turns a dark lamp on and it is off again this soon: a script signalled
# with it. Nobody switched off a lamp the zone was holding on.
SIGNAL_S = 3.0

# The longest sleep until the edge of the active hours, in minutes. Past it the zone only
# looks at the clock again, so a daylight saving change cannot hide the edge for long.
HOURS_CHECK_MIN = 60


class AdaptiveLightManager(LampChoiceMixin, SharingMixin, ManualColorMixin, DecisionLogMixin, DoorMixin, LastChangeMixin, PlanMixin, PlantMixin):
    def __init__(self, hass, raw: dict, store=None, now: Callable[[], float] | None = None, local_now: Callable | None = None) -> None:
        self.hass = hass
        self.cfg = Config.from_dict(raw)
        self.store = store
        self._now = now or time.time
        self._local_now = local_now
        self.enabled: dict[str, bool] = {zone: True for zone in self.cfg.zone_order}
        self.manual_off: set[str] = set()
        self.left_out: set[str] = set()
        # Lamps somebody switched on, not a zone. A bright room does not turn them off.
        self.by_hand: set[str] = set()
        # Zones whose off timeout runs only because such a lamp was lit with nobody there.
        self._hand_wait: set[str] = set()
        self._night_hold: set[str] = set()
        self._last_motion: dict[str, float] = {}
        # Zones held off at night where somebody lit or changed a lamp by hand, and when.
        self._night_hand: dict[str, float] = {}
        self._seen: dict[str, bool] = {}
        self._off_since: dict[str, float] = {}
        self._present_since: dict[str, float] = {}
        self._init_door()
        self._init_last_change()
        self._init_plant()
        self._lux_samples: dict[str, list[tuple[float, float]]] = {}
        self._manual_clear: dict[str, int] = {}
        self._expect: dict[str, str] = {}
        self._own_contexts: set[str] = set()
        self._lamp_seen: dict[str, str] = {}
        self._lamp_light: dict[str, dict] = {}
        self._log_state: dict[tuple[str, str], str] = {}
        self._decision: dict[str, str] = {}
        self._decision_reason: dict[str, str] = {}
        self._recheck: set[str] = set()
        self._block_logged: set[str] = set()
        self._lux_hold: set[str] = set()
        self._released: set[str] = set()
        # Zones seen inside their hours, and the lamps still lit when those hours ended.
        self._in_hours: set[str] = set()
        self._leftover: dict[str, set[str]] = {}
        self._apply_stack: set[str] = set()
        self._again: set[str] = set()
        self._hold_sent: dict[str, float] = {}
        # Color and brightness a person chose by hand, per zone and lamp, and when this
        # manager last sent a lamp its held light.
        self._manual_light: dict[tuple[str, str], dict] = {}
        self._manual_last: dict[tuple[str, str], tuple[float, dict | None]] = {}
        self._asked: dict[str, None] = {}
        self._sent_at: dict[str, float] = {}
        # Night light: per zone, the step reached and when. Lamps a wall switch powered at
        # night. Dimming before off: when it started, the step reached, each lamp's level.
        self._night: dict[str, dict] = {}
        self._wall: set[str] = set()
        self._soft: dict[str, dict] = {}
        self._sent_level: dict[str, tuple[float, int | None]] = {}
        self._stopped = False
        self._lamps = {entity for spec in self.cfg.zones.values() for entity in spec["lamps"]}
        self._remember_lamps()
        self._listeners: list[Callable[[], None]] = []
        self._unsubs: list[Callable[[], None]] = []
        self._timers: dict[str, Callable[[], None]] = {}

    def now(self) -> float:
        return self._now()

    def add_listener(self, fn: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(fn)
        return lambda: self._listeners.remove(fn) if fn in self._listeners else None

    def _notify(self) -> None:
        for fn in list(self._listeners):
            fn()

    def _notify_shared(self) -> None:
        """Entries with the same lamps show a plan that depends on this one."""
        for mgr in self._peers():
            if mgr is not self and mgr._lamps & self._lamps:
                mgr._notify()

    def is_on(self, entity: str) -> bool:
        state = self.hass.states.get(entity)
        return state is not None and state.state == "on"

    def occupied(self, zone: str) -> bool:
        """Somebody is there: a presence sensor is on, or they are behind a closed door."""
        return self.sensed(zone) or self.behind_door(zone)

    def sensed(self, zone: str) -> bool:
        return any(self.is_on(entity) for entity in self.cfg.zones[zone]["presence"])

    def estimate(self, zone: str) -> float | None:
        """Lux from one source: the zone sensor, or outdoor radiation when the zone has none."""
        spec = self.cfg.zones.get(zone)
        if spec is None:
            return None
        if spec.get("lux"):
            room = _reading(self.hass, spec["lux"])
            if room is None:
                return None
            return room * float(spec.get("lux_coefficient") or 1)
        entity, factor = controller_outdoor(self.hass)
        if not entity:
            return None
        radiation = _reading(self.hass, entity)
        if radiation is None:
            return None
        return radiation * factor

    async def async_load(self) -> None:
        if self.store is None:
            return
        saved = PersistedState.from_dict(
            await self.store.async_load(), zones=self.cfg.zone_order, lamps=sorted(self._lamps)
        )
        self.enabled.update(saved.enabled)
        self.manual_off = set(saved.manual_off)
        self.load_choice(saved.left_out)
        self.by_hand = {lamp for lamp in saved.by_hand if self._lamp_state(lamp) != "off"}
        self._night_hold = set(saved.night_hold)
        self._load_plant(saved.plant_on, saved.plant_held)
        # A lamp lit by hand before the restart gets the whole still period again.
        self._night_hand = {zone: self.now() for zone in self._night_hold}
        if saved.manual_off_epoch < MANUAL_OFF_EPOCH:
            self.manual_off.clear()
        cleared = False
        for zone, spec in self.cfg.zones.items():
            generation = spec.get("manual_clear") or 0
            known = saved.manual_clear.get(zone, 0)
            if isinstance(generation, int) and generation > known:
                for lamp in spec["lamps"]:
                    if lamp in self.manual_off:
                        cleared = True
                        self._emit(zone, lamp, "manual-off", "clear", "save-recheck")
                    self.manual_off.discard(lamp)
                    self._block_logged.discard(lamp)
                    self._share_manual(lamp, False)
                self._recheck.add(zone)
            self._manual_clear[zone] = max(generation if isinstance(generation, int) else 0, known)
        if cleared:
            self.save()

    def set_enabled(self, zone: str, on: bool) -> None:
        """The zone enable switch. Off, then on, forgets lamps a person switched off."""
        was_on = self.enabled.get(zone, True)
        self.enabled[zone] = on
        if on and not was_on:
            self.release_manual(zone)
            self._forget_manual(zone, "zone-enabled")
        self.save()

    def release_manual(self, zone: str) -> None:
        """Drop the hand-off mark on this zone's lamps. Other zones' lamps stay marked."""
        spec = self.cfg.zones.get(zone)
        if spec is None:
            return
        before = set(self.manual_off)
        for lamp in spec["lamps"]:
            if self._manual_blocked(lamp):
                self._emit(zone, lamp, "manual-off", "clear", "zone-enabled")
            self._share_manual(lamp, False)
            self._block_logged.discard(lamp)
        if self.manual_off != before:
            self.save()

    def save(self) -> None:
        if self.store is None:
            return
        self.store.async_delay_save(self._snapshot)

    def _snapshot(self) -> dict:
        return PersistedState(
            dict(self.enabled), set(self.manual_off), set(self._night_hold), manual_clear=dict(self._manual_clear),
            left_out=set(self.left_out), by_hand=set(self.by_hand),
            plant_on=set(self.plant_on), plant_held=set(self._plant_held),
        ).to_dict()

    async def apply(self, zone: str) -> str:
        """Apply one zone, then the zone that just became owner of a shared lamp."""
        if zone in self._apply_stack:
            self._again.add(zone)
            return "reenter"
        self._apply_stack.add(zone)
        try:
            result = await self._apply_zone(zone)
            if zone in self.cfg.zones:
                await self._handoff(zone)
                if self._left_lit(zone):
                    await self._apply_zone(zone)
            while self._again:
                nxt = self._again.pop()
                if nxt in self._apply_stack:
                    continue
                self._apply_stack.add(nxt)
                await self._apply_zone(nxt)
                if nxt in self.cfg.zones:
                    await self._handoff(nxt)
            return result
        finally:
            self._apply_stack.clear()
            self._again.clear()
            self._notify_shared()

    async def _apply_zone(self, zone: str) -> str:
        """Apply the presence rule. Only the owner calls the light service."""
        if zone not in self.cfg.zones:
            return "skip"
        spec = self.cfg.zones[zone]
        self._track_door(zone)
        if self.occupied(zone):
            self._present_since.setdefault(zone, self.now())
        else:
            self._present_since.pop(zone, None)
        self._log_enabled(zone)
        self._log_occupied(zone)
        self._lux_hold.discard(zone)
        if self._presence_changed():
            await self._spread_sensor_activity()
        if await self._plant_step(zone, spec):
            self._notify()
            return "plant"
        if not self.enabled.get(zone, True):
            self._log_decision(zone, "disabled", "disabled")
            self._off_since.pop(zone, None)
            self._soft.pop(zone, None)
            self._notify()
            return "disabled"
        if not self._in_active_hours(spec):
            # Outside its hours the zone does not turn lamps on. Ownership is refused
            # in _owner_of, so a shared lamp goes to a zone that is inside its hours.
            command = await self._after_hours(zone, spec)
            self._notify()
            return command
        if spec.get("active_hours") and zone not in self._in_hours:
            self._forget_manual(zone, "hours-start")
        self._in_hours.add(zone)
        self._leftover.pop(zone, None)
        if not spec.get("night"):
            self._night_hold.discard(zone)
        await self._night_light_edge(zone, spec)
        if self._night_quiet(zone, spec):
            self._off_since.pop(zone, None)
            if self._night_hand_wait(zone, spec) > 0:
                # The light somebody asked for stays. The other lamps stay off.
                self._log_decision(zone, "wait", "night-by-hand")
                self._notify()
                return "night"
            self._log_decision(zone, "off", "night-mode")
            await self._set_lamps(zone, spec["lamps"], "off", "night-mode")
            self._notify()
            return "night"
        level = self.estimate(zone)
        threshold = float(spec.get("threshold", 50))
        window_min = float(spec.get("window") or 10)
        window = window_min * 60.0
        self._log_estimate(zone, spec, level)
        self._log_thresholds(zone, threshold, window_min)
        if threshold > 0 and level is not None:
            self._note_lux(zone, level, window)
        average = weighted_average(self._lux_samples.get(zone, []), self.now(), window) if threshold > 0 else None
        occupied = self.occupied(zone)
        if occupied:
            self._released.discard(zone)
            self._hand_wait.discard(zone)
        # A finished off-timeout must not start again on a lux tick. That wait used to
        # look like presence and let a dark refrigerator steal a shared lamp.
        if not occupied and zone in self._released:
            command, since = "wait", None
            timed_out = False
        else:
            command, since = decide(occupied, self._off_since.get(zone), self.now(), self._off_timeout(zone))
            timed_out = command == "off"
        if command == "on" and threshold > 0 and average is not None:
            if average > threshold:
                command, since = "off", None
                self._lux_hold.add(zone)
            elif not average < threshold:
                command, since = "wait", None
        if timed_out:
            self._released.add(zone)
            self._hand_wait.discard(zone)
        if since is None:
            self._off_since.pop(zone, None)
        else:
            self._off_since[zone] = since
        # A finished timeout answers "wait" so a lux tick cannot look like presence.
        # That same answer used to keep a lit shared lamp on when this idle zone
        # became the owner again: the previous zone had already let go, and nobody
        # called turn_off.
        handed_back = False
        if command == "wait" and not occupied and zone in self._released:
            if any(self._owns(zone, lamp) and self.is_on(lamp) for lamp in spec["lamps"]):
                command = "off"
                handed_back = True
                self._off_since.pop(zone, None)
        entry_wait = False
        if command == "on" and self.now() - self._present_since.get(zone, self.now()) < self._entry_delay(spec):
            command = "wait"
            entry_wait = True
        if entry_wait:
            reason = "entry-delay"
        elif command == "on":
            reason = self._on_reason(zone, threshold, average)
        elif handed_back:
            reason = "hand-back"
        elif command == "off" and zone in self._lux_hold:
            reason = "average-above"
        elif command == "off":
            reason = "timeout"
        elif not occupied:
            reason = "no-presence"
        else:
            reason = "average-at-threshold"
        self._recheck.discard(zone)
        if zone in self._soft:
            # Somebody came back while the lamps were dimming: the light returns at once.
            if occupied:
                result = await self._soft_restore(zone)
            else:
                result = await self._soft_step(zone, spec)
            self._notify()
            return result
        if command == "off" and reason in ("timeout", "hand-back") and self._start_soft(zone, spec):
            result = await self._soft_step(zone, spec)
            self._notify()
            return result
        if command == "on" and zone in self._night:
            session = self._night[zone]
            stage = next_stage(spec, session["stage"], session["stage_at"], self.now(), occupied)
            if stage != session["stage"]:
                session.update(stage=stage, stage_at=self.now())
                reason = "night-step"
        self._log_decision(zone, command if command in _SERVICE else "wait", reason)
        if command in _SERVICE:
            await self._set_lamps(zone, spec["lamps"], command, reason)
        self._notify()
        return command

    async def _after_hours(self, zone: str, spec: dict) -> str:
        """Finish with the lamps that were lit when the hours ended.

        They stay on while somebody is there and go off after the usual timeout. A lamp
        switched on later belongs to whoever switched it on, so it is left alone.
        """
        if zone in self._in_hours:
            self._in_hours.discard(zone)
            self._leftover[zone] = {lamp for lamp in spec["lamps"] if self.is_on(lamp)}
        left = [lamp for lamp in spec["lamps"] if lamp in self._leftover.get(zone, ())]
        command, since = "wait", None
        if left:
            command, since = decide(
                self.occupied(zone), self._off_since.get(zone), self.now(), self._off_timeout(zone)
            )
        if since is None:
            self._off_since.pop(zone, None)
        else:
            self._off_since[zone] = since
        free = [lamp for lamp in left if not self._needed_elsewhere(zone, lamp)] if command == "off" else []
        if not free:
            self._log_decision(zone, "wait", "outside-hours")
            return "wait"
        self._log_decision(zone, "off", "hours-ended")
        await self._set_lamps(zone, free, "off", "hours-ended", owned=False)
        return "off"

    def _needed_elsewhere(self, zone: str, lamp: str) -> bool:
        """Another zone owns the lamp now, or somebody is still in a zone that lists it."""
        if self._owner_of(lamp) is not None:
            return True
        return any(
            lamp in spec["lamps"] and mgr.enabled.get(other, True)
            and (mgr.occupied(other) or mgr._timeout_pending(other))
            for mgr in self._peers() if not mgr._stopped
            for other, spec in mgr.cfg.zones.items()
            if not (mgr is self and other == zone)
        )


    def _timeout_pending(self, zone: str) -> bool:
        since = self._off_since.get(zone)
        if since is None or zone not in self.cfg.zones:
            return False
        return self.now() - since < self._off_timeout(zone)

    def _off_timeout(self, zone: str) -> float:
        """Seconds with nobody there before the lamps go off.

        A zone with long mode on uses its wall switch timeout while a wall switch lit one of its lamps.
        """
        spec = self.cfg.zones[zone]
        if spec.get("wall_switch") is True and any(entity in self._wall for entity in spec["lamps"]):
            return float(spec["wall_timeout"])
        return float(spec["off_timeout"])

    def _in_active_hours(self, spec: dict) -> bool:
        """The switch off, or an empty list, means always active. Any window is enough, including overnight."""
        if spec.get("active_hours") is not True:
            return True
        windows = spec.get("active_windows") or []
        if not windows:
            return True
        hour, minute = self._clock()
        return _in_windows(windows, hour, minute)

    def _hours_delay(self, spec: dict) -> float | None:
        """Seconds until the zone enters or leaves its hours, or until the next look at the clock.

        ``None`` when the zone is always active.
        """
        windows = spec.get("active_windows") or []
        if spec.get("active_hours") is not True or not windows:
            return None
        return self._edge_delay(windows)

    def _edge_delay(self, windows: list[dict]) -> float:
        """Seconds until the time enters or leaves ``windows``, at most ``HOURS_CHECK_MIN`` minutes."""
        current = self._local()
        minute = current.hour * 60 + current.minute
        inside = _in_windows(windows, current.hour, current.minute)
        for ahead in range(1, HOURS_CHECK_MIN + 1):
            if _in_windows(windows, *divmod((minute + ahead) % (24 * 60), 60)) != inside:
                break
        return ahead * 60 - current.second - current.microsecond / 1e6

    def is_active(self, zone: str) -> bool:
        """Enabled, inside its hours, and presence, a running off timeout, night hold, or a lux hold."""
        if zone not in self.cfg.zones or not self.enabled.get(zone, True):
            return False
        if not self._in_active_hours(self.cfg.zones[zone]) and not self.plant_now(zone):
            return False
        return (
            self.plant_now(zone)
            or self.occupied(zone)
            or zone in self._night_hold
            or self._timeout_pending(zone)
            or zone in self._lux_hold
            or zone in self._soft
        )


    def _presence_changed(self) -> bool:
        """True when a presence sensor changed state. The first reading is not a change, and a steady on is not one either.

        A sensor without a reading is skipped. After a restart it comes back a few seconds
        late, and that return is compared with its last reading, not taken for a movement.
        """
        changed = False
        for spec in self.cfg.zones.values():
            for entity in spec["presence"]:
                if getattr(self.hass.states.get(entity), "state", None) in (None, "unavailable", "unknown"):
                    continue
                on = self.is_on(entity)
                previous = self._seen.get(entity)
                self._seen[entity] = on
                if previous is None or previous == on:
                    continue
                changed = True
                for mgr in self._peers():
                    mgr._seen[entity] = on
        return changed

    async def _spread_sensor_activity(self) -> None:
        """Any presence change restarts every zone's night timer and wakes zones the event did not apply."""
        stamp = self.now()
        self._bus()["night_activity"] = stamp
        for mgr in self._peers():
            cleared = False
            for zone, spec in mgr.cfg.zones.items():
                mgr._last_motion[zone] = stamp
                if zone in mgr._night_hold:
                    mgr._night_hold.discard(zone)
                    cleared = True
            if cleared:
                mgr.save()
            if mgr is self:
                for zone, spec in mgr.cfg.zones.items():
                    if spec.get("night") and zone not in self._apply_stack:
                        self._again.add(zone)
                continue
            for zone, spec in mgr.cfg.zones.items():
                if spec.get("night"):
                    await mgr.apply(zone)

    def _entry_delay(self, spec: dict) -> float:
        """Seconds a presence sensor must stay on before the lamps turn on.

        The night field applies only while night mode's window is active and its
        switch is on. Off, the night delay is the day delay.
        """
        day = float(spec.get("entry_delay", 2))
        if spec.get("night_entry") is True and self._in_night(spec):
            return float(spec.get("night_entry_delay", 5))
        return day

    def _in_night(self, spec: dict) -> bool:
        if not spec.get("night"):
            return False
        hour, minute = self._clock()
        return in_night_window(hour, minute, spec["night_start"], spec["night_end"])

    def _clock(self) -> tuple[int, int]:
        current = self._local()
        return current.hour, current.minute

    def _local(self):
        if self._local_now is not None:
            return self._local_now()
        from datetime import datetime
        from zoneinfo import ZoneInfo

        tzname = getattr(getattr(self.hass, "config", None), "time_zone", None) or "UTC"
        try:
            tz = ZoneInfo(str(tzname))
        except Exception:
            tz = ZoneInfo("UTC")
        return datetime.now(tz)

    def _night_quiet(self, zone: str, spec: dict) -> bool:
        """Hold the lamps off after the still period with no presence-sensor change.

        A sensor that stays on is not activity. A later change of any presence sensor,
        in this zone or another, restarts the period and clears the hold. Outside the
        window the hold, once started, still waits for a change so morning alone does
        not turn the lamps back on.
        """
        if zone in self._night_hold:
            return True
        if not self._in_night(spec) or not self.occupied(zone):
            return False
        last = self._last_motion.get(zone)
        if last is None:
            self._last_motion[zone] = self.now()
            return False
        if self.now() - last < float(spec["night_still"]) * 60:
            return False
        self._night_hold.add(zone)
        self._night_hand.pop(zone, None)
        self.save()
        return True

    def _night_hand_wait(self, zone: str, spec: dict) -> float:
        """Seconds a light set by hand still stays on in a zone that night auto-off holds dark."""
        at = self._night_hand.get(zone)
        return 0.0 if at is None else float(spec["night_still"]) * 60 - (self.now() - at)

    def _changed_by_hand(self, entity: str, old, new, caused: bool | None, by_hand: bool) -> bool:
        """Somebody, or another automation, lit this lamp or asked for another light on it.

        A lit lamp that only reports a new value does not count: lamps settle for a while
        after every step of Adaptive Lighting, and the night would never be still.
        """
        if caused or getattr(new, "state", None) != "on" or _adaptive_lighting_context(new):
            return False
        if by_hand or self._powered_on(entity, old, new):
            return True
        return self._asked_for(new) and _reported_light(old) != _reported_light(new)

    def _note_night_hand(self, entity: str) -> None:
        """A hand on a lamp is a sign of somebody awake: the still period of its zones starts again.

        In a zone already held dark the hold stays, so one lamp lit by hand does not bring
        the others back. Only a presence sensor does that.
        """
        for zone, spec in self.cfg.zones.items():
            if entity not in spec["lamps"] or not spec.get("night"):
                continue
            if zone in self._night_hold:
                self._night_hand[zone] = self.now()
            else:
                self._last_motion[zone] = self.now()
            self._arm(zone)

    async def _set_lamps(self, zone: str, lamps: list[str], want: str, reason: str, owned: bool = True) -> None:
        spec = self.cfg.zones.get(zone) or {}
        if want == "on":
            self._maybe_start_night(zone, spec, lamps, owned)
        color_fields = self._zone_fields(zone) if want == "on" else {}
        planned: list[tuple[str, dict]] = []
        for entity in lamps:
            if owned and not self._owns(zone, entity):
                continue
            if want == "on" and not self.in_use(entity):
                continue
            if want == "on" and entity in self._wall:
                # A wall switch powered it: it stays bright until it goes off.
                continue
            if want == "off" and reason == "average-above" and entity in self._wall:
                # Its own light is what makes the room bright: only the timeout turns it off.
                continue
            if want == "off" and reason == "average-above" and entity in self.by_hand:
                # Somebody wanted this light although the room is bright.
                continue
            current = self._lamp_state(entity)
            held = self._held_for(zone, entity, color_fields) if want == "on" else {}
            # An already-correct lamp with no color or brightness stays untouched.
            # A held color or brightness is sent again only when the lamp shows something
            # else, so a color-temperature lamp does not remain at whatever Adaptive
            # Lighting last wrote. A color chosen by hand counts as the held one.
            if self._already(entity, want) and (
                not held or _light_close(self.hass.states.get(entity), held)
            ):
                continue
            fields = _with_lamp_light(held, self._light_for_turn(entity)) if want == "on" else {}
            if want == "on" and current == "on" and zone in self._night:
                fields["transition"] = TRANSITION_S
            facts = self._service_facts(zone, entity, want, fields)
            if want == "on" and self._manual_blocked(entity):
                if entity not in self._block_logged:
                    self._emit(zone, entity, current, "on", "manual-off-block", **facts)
                    self._block_logged.add(entity)
                    if current == "off":
                        self._note_change(zone, [entity], "off", KEPT_OFF)
                continue
            self._block_logged.discard(entity)
            self._emit(zone, entity, current, want, reason, **facts)
            planned.append((entity, fields))
        if not planned:
            return
        opposite = "off" if want == "on" else "on"
        self._note_command(zone, [lamp for lamp, _fields in planned if self._lamp_state(lamp) == opposite], want, reason)
        for entity, _fields in planned:
            for mgr in self._peers():
                if entity in mgr._lamps:
                    mgr._expect[entity] = want
            if want == "on":
                self._sent_at[entity] = self.now()
                self._sent_level[entity] = (self.now(), _fields.get("brightness"))
        context = self._own_context()
        kwargs = {"context": context} if context is not None else {}
        manual = _manual_control(color_fields) if want == "on" else None
        if manual is not None:
            # Mark the lamps before turn_on. Adaptive Lighting adapts an off→on
            # event and would otherwise replace a held color or brightness.
            await self._mark_adaptive_lighting([entity for entity, _fields in planned], manual)
        for fields, entities in _group_lamps(planned):
            data: dict[str, Any] = {"entity_id": entities, **fields}
            await self.hass.services.async_call("light", _SERVICE[want], data, **kwargs)
            if want == "on" and "brightness" in fields:
                # A combined brightness and color call is dropped by some lamps: the
                # light turns on, and the color never lands. Color goes last.
                color_only = {key: value for key, value in fields.items() if key != "brightness"}
                if color_only:
                    await self.hass.services.async_call(
                        "light", "turn_on", {"entity_id": entities, **color_only}, **kwargs
                    )
        if want == "off" and _manual_control(self._zone_fields(zone)) is not None:
            released = [entity for entity, _fields in planned if self._lamp_state(entity) == "off"]
            await self._mark_adaptive_lighting(released, False)

    def _zone_fields(self, zone: str) -> dict:
        """What the zone sends with turn_on: the night step while night light runs, else the held light."""
        spec = self.cfg.zones.get(zone) or {}
        session = self._night.get(zone)
        if session is not None:
            return night_fields(spec, session["stage"])
        return _service_color(spec)

    def _night_light_now(self, spec: dict) -> bool:
        hour, minute = self._clock()
        return night_light_on(spec, hour, minute)

    def _maybe_start_night(self, zone: str, spec: dict, lamps: list[str], owned: bool) -> None:
        """Night light starts when the zone turns a dark lamp on inside the window.

        Lamps that were already lit when the window began keep their light until they go off.
        """
        if zone in self._night or not self._night_light_now(spec):
            return
        if not any(
            self._lamp_state(entity) != "on" and self.in_use(entity) and not self._manual_blocked(entity)
            and (not owned or self._owns(zone, entity))
            for entity in lamps
        ):
            return
        self._night[zone] = {"stage": 0, "stage_at": self.now()}
        self._emit(zone, zone, "day", "night-light", "night-light")

    async def _night_light_edge(self, zone: str, spec: dict) -> None:
        """At the end of the window, lit lamps go back to Adaptive Lighting (or to the held light).

        That includes lamps a wall switch lit: the wall switch mark is for the night only.
        """
        if self._night_light_now(spec):
            return
        # Long mode keeps its mark past the window: it ends when the lamp goes off.
        walled = [] if spec.get("wall_switch") is True else [entity for entity in spec["lamps"] if entity in self._wall]
        if zone not in self._night and not walled:
            return
        for mgr in self._peers():
            mgr._wall.difference_update(walled)
        self._end_night(zone)
        self._emit(zone, zone, "night-light", "day", "night-light-end")
        lit = [
            entity for entity in spec["lamps"]
            if self.is_on(entity) and self._owns(zone, entity) and entity not in self._wall
        ]
        manual = _manual_control(_service_color(spec))
        await self._mark_adaptive_lighting(lit, manual if manual is not None else False)

    def _lamp_went_off(self, entity: str) -> None:
        """A lamp went off: the wall switch mark goes, and a zone with every lamp off ends its night step and dimming."""
        for mgr in self._peers():
            mgr._wall.discard(entity)
            if entity in mgr.by_hand:
                mgr.by_hand.discard(entity)
                mgr.save()
            for zone, spec in mgr.cfg.zones.items():
                if entity in spec["lamps"] and all(mgr._lamp_state(lamp) != "on" for lamp in spec["lamps"]):
                    if zone in mgr._hand_wait:
                        # Nobody was there and the lamp is dark again: nothing left to wait for.
                        mgr._hand_wait.discard(zone)
                        mgr._off_since.pop(zone, None)
                        mgr._released.add(zone)
                    mgr._end_night(zone)
                    mgr._soft.pop(zone, None)

    def _end_night(self, zone: str) -> None:
        """Night light ends. A level set by hand during it does not carry into the next night,
        unless the zone holds a light of its own, where Remember my color already decides."""
        if self._night.pop(zone, None) is None:
            return
        if not _service_color(self.cfg.zones.get(zone) or {}):
            self._forget_manual(zone, "night-light-end")

    def _powered_on(self, entity: str, old, new) -> bool:
        """The lamp came on, or jumped, to full brightness, and neither this integration nor
        Adaptive Lighting sent that. A lamp with a power-on level of 254 does this on its own
        when a wall switch gives it power."""
        if _adaptive_lighting_context(new) or not wall_switch(old, new):
            return False
        for mgr in self._peers():
            sent = mgr._sent_level.get(entity)
            if sent is not None and self.now() - sent[0] < MANUAL_GUARD_S and (sent[1] or 0) >= WALL_SWITCH_LEVEL:
                return False
        return True

    def _lit_by_hand(self, entity: str, new, caused: bool | None) -> bool:
        """The lamp came on, and neither a zone nor Adaptive Lighting asked for that.

        Every entry with this lamp gets the same event, and the first one uses up the expected
        state. Its answer is kept on the shared bus for the others.
        """
        seen = self._bus().setdefault("lit", {})
        known = seen.get(entity)
        if known is not None and known[0] is new:
            return known[1]
        answer = (
            not caused and self._lamp_seen.get(entity) == "off"
            and not any(mgr._expect.get(entity) == "on" for mgr in self._peers())
            and not _adaptive_lighting_context(new)
        )
        seen[entity] = (new, answer)
        return answer

    def _note_by_hand(self, entity: str) -> None:
        """Somebody switched the lamp on. It stays on in a bright room until it goes off."""
        for mgr in self._peers():
            if entity in mgr._lamps and entity not in mgr.by_hand:
                mgr.by_hand.add(entity)
                mgr.save()
        self._start_off_timer(entity, "by-hand")

    def _start_off_timer(self, entity: str, reason: str = "power-on") -> None:
        """A wall switch lit the lamp, but no presence sensor has seen anybody yet.

        The off timeout normally starts when the sensors go off. Here they may never change,
        so it starts now. Any presence resets it as usual.
        """
        for zone, spec in self.cfg.zones.items():
            if entity not in spec["lamps"] or not self.enabled.get(zone, True):
                continue
            if not self._in_active_hours(spec) or self.occupied(zone):
                continue
            if zone in self._off_since or zone in self._soft:
                continue
            if reason == "by-hand":
                # An idle zone would turn the lamp off at its next sensor event. It gets the whole
                # timeout instead. A lamp that another zone holds right now is not claimed.
                if zone not in self._released or not self._owns(zone, entity):
                    continue
                self._hand_wait.add(zone)
            self._off_since[zone] = self.now()
            self._released.discard(zone)
            self._emit(zone, entity, "-", "timeout", reason)
            self._arm(zone)

    def _extend_wall(self, entity: str) -> None:
        """Long mode: a change made at the lamp by hand counts as an event and restarts the wait."""
        for zone, spec in self.cfg.zones.items():
            if entity not in spec["lamps"] or spec.get("wall_switch") is not True or zone not in self._off_since:
                continue
            self._off_since[zone] = self.now()
            self._arm(zone)

    async def _note_wall_switch(self, entity: str, old, new, powered: bool) -> bool:
        """True when a wall switch powered the lamp at night, or at any hour in a zone with long mode.

        The zone then leaves it bright.
        """
        if entity in self._wall:
            return True
        if not powered:
            return False
        zones = [
            zone for zone, spec in self.cfg.zones.items()
            if entity in spec["lamps"] and self.enabled.get(zone, True)
            and (self._night_light_now(spec) or spec.get("wall_switch") is True)
        ]
        if not zones:
            return False
        for mgr in self._peers():
            if entity in mgr._lamps:
                mgr._wall.add(entity)
        brightness = (getattr(new, "attributes", None) or {}).get("brightness")
        before = "night-light" if self._night_light_now(self.cfg.zones[zones[0]]) else "day"
        self._emit(zones[0], entity, before, "wall-switch", "wall-switch", brightness=brightness)
        await self._mark_adaptive_lighting([entity], True)
        return True

    def _start_soft(self, zone: str, spec: dict) -> bool:
        """Begin dimming instead of turning off, when steps are on and an owned lamp is lit."""
        if not steps_on(spec):
            return False
        base: dict[str, int] = {}
        for entity in spec["lamps"]:
            if not self.is_on(entity) or not self._owns(zone, entity):
                continue
            level = self._light_for_turn(entity).get("brightness")
            base[entity] = int(level) if level else 255
        if not base:
            return False
        self._soft[zone] = {"at": self.now(), "index": 0, "base": base}
        return True

    async def _soft_step(self, zone: str, spec: dict) -> str:
        """The next dimming step, or off after the last one."""
        soft = self._soft[zone]
        index = dim_index(soft["at"], self.now(), spec)
        lamps = [entity for entity in soft["base"] if self.is_on(entity) and self._owns(zone, entity)]
        if index > int(spec.get("step_count") or 0) or not lamps:
            self._log_decision(zone, "off", "soft-off")
            await self._set_lamps(zone, lamps, "off", "soft-off")
            self._soft.pop(zone, None)
            await self._mark_adaptive_lighting([entity for entity in lamps if self._lamp_state(entity) == "off"], False)
            return "off"
        if index > soft["index"]:
            if soft["index"] == 0:
                # One call carries every mark. Night light already holds the color too.
                manual = _manual_control({**self._zone_fields(zone), "brightness": 1})
                await self._mark_adaptive_lighting([entity for entity in lamps if entity not in self._wall], manual)
                await self._mark_adaptive_lighting([entity for entity in lamps if entity in self._wall], True)
            soft["index"] = index
            self._log_decision(zone, "dim", f"soft-off-{index}")
            await self._send_light(zone, {
                entity: {"brightness": dim_level(soft["base"][entity], spec, index), "transition": TRANSITION_S}
                for entity in lamps
            }, "soft-off")
        return "dim"

    async def _soft_restore(self, zone: str) -> str:
        """Bring back the light the lamps had before dimming."""
        soft = self._soft.pop(zone)
        zone_fields = self._zone_fields(zone)
        per_lamp: dict[str, dict] = {}
        for entity, base in soft["base"].items():
            if not self.is_on(entity) or not self._owns(zone, entity):
                continue
            if entity in self._wall:
                fields = {"brightness": base}
            else:
                fields = _with_lamp_light(self._held_for(zone, entity, zone_fields), {"brightness": base})
            fields["transition"] = TRANSITION_S
            per_lamp[entity] = fields
        self._log_decision(zone, "on", "soft-off-back")
        await self._send_light(zone, per_lamp, "soft-off-back")
        back = [entity for entity in per_lamp if entity not in self._wall]
        manual = _manual_control(zone_fields)
        await self._mark_adaptive_lighting(back, manual if manual is not None else False)
        return "on"

    async def _send_light(self, zone: str, per_lamp: dict[str, dict], reason: str) -> None:
        """turn_on for lamps already lit, one call per distinct payload."""
        if not per_lamp:
            return
        for entity, fields in per_lamp.items():
            self._emit(zone, entity, "on", "on", reason, **self._service_facts(zone, entity, "on", fields))
            self._sent_at[entity] = self.now()
            self._sent_level[entity] = (self.now(), fields.get("brightness"))
        context = self._own_context()
        kwargs = {"context": context} if context is not None else {}
        for fields, entities in _group_lamps(list(per_lamp.items())):
            await self.hass.services.async_call("light", "turn_on", {"entity_id": entities, **fields}, **kwargs)

    def _own_context(self):
        context = own_context(self.hass)
        if context is not None:
            self._own_contexts.add(context.id)
        return context

    def _note_lux(self, zone: str, level: float, window: float) -> None:
        samples = self._lux_samples.setdefault(zone, [])
        now = self.now()
        if samples and samples[-1][0] == now:
            samples[-1] = (now, level)
        else:
            samples.append((now, level))
        start = now - window
        keep = 0
        for index, (stamp, _value) in enumerate(samples):
            if stamp <= start:
                keep = index
            else:
                break
        if keep:
            del samples[:keep]

    def _remember_lamps(self) -> None:
        for entity in self._lamps:
            state = self.hass.states.get(entity)
            if state is not None and state.state in ("on", "off"):
                self._lamp_seen[entity] = state.state
            self._remember_light(entity)

    def _remember_light(self, entity: str) -> None:
        """Keep the last color and brightness a lamp reported. An empty state does not erase them."""
        reported = _reported_light(self.hass.states.get(entity))
        if not reported:
            return
        saved = dict(self._lamp_light.get(entity, {}))
        # A dimming step is on the way to off. It is not the light to come back with.
        dimming = any(soft["index"] and entity in soft["base"] for mgr in self._peers() for soft in mgr._soft.values())
        if "brightness" in reported and not dimming:
            saved["brightness"] = reported["brightness"]
        color = {key: value for key, value in reported.items() if key != "brightness"}
        if color:
            for key in list(saved):
                if key != "brightness":
                    del saved[key]
            saved.update(color)
        self._lamp_light[entity] = saved

    def _light_for_turn(self, entity: str) -> dict:
        """Color and brightness to repeat: the lamp's current values, or the last ones."""
        self._remember_light(entity)
        return dict(self._lamp_light.get(entity, {}))

    def note_lamp_change(self, entity: str, new_state: str, *, caused_by_us: bool | None = None) -> None:
        """Record a lamp state change.

        A change the zone itself requested does not touch the manual-off flag. A hand
        switch is only an ``on`` to ``off`` change. A repeated ``off`` while the lamp
        was already off does not set the flag, and any other ``on`` clears it.

        A short signal, off to on to off within ``SIGNAL_S``, leaves the flag as it was
        before the signal. Every entry sharing the lamp sees the same change, so the
        flag from before is kept once, on the shared bus.
        """
        if entity not in self._lamps or new_state not in ("on", "off"):
            return
        self._remember_light(entity)
        if new_state == "off":
            for lamps in self._leftover.values():
                lamps.discard(entity)
            self._forget_lamp_on_off(entity)
            self._lamp_went_off(entity)
        previous = self._lamp_seen.get(entity)
        self._lamp_seen[entity] = new_state
        matched = any(mgr._expect.get(entity) == new_state for mgr in self._peers())
        if caused_by_us is None:
            caused_by_us = matched
        if matched:
            for mgr in self._peers():
                if mgr._expect.get(entity) == new_state:
                    mgr._expect.pop(entity, None)
        signals = self._bus()["signals"]
        if caused_by_us:
            signals.pop(entity, None)
            return
        before = set(self.manual_off)
        zone = self._zone_of(entity)
        signal = signals.get(entity)
        if new_state == "off" and previous == "on":
            short = signal is not None and self.now() - signal["at"] <= SIGNAL_S
            if short:
                signal["lit"] = False
            else:
                signals.pop(entity, None)
            blocked = signal["blocked"] if short else True
            self._share_manual(entity, blocked)
            self._emit(
                zone, entity, "clear", "manual-off" if blocked else "clear",
                "short-signal" if short else "manual-off",
            )
        elif new_state == "on":
            if previous == "off" and not (signal is not None and signal["lit"]):
                signals[entity] = {"at": self.now(), "blocked": self._manual_blocked(entity), "lit": True}
            if self._manual_blocked(entity):
                self._emit(zone, entity, "manual-off", "clear", "manual-off")
            self._share_manual(entity, False)
            self._block_logged.discard(entity)
        self._expect.pop(entity, None)
        if self.manual_off != before:
            self.save()

    def _caused_by_us(self, state) -> bool | None:
        ctx = getattr(state, "context", None)
        if ctx is None:
            return None
        cid = getattr(ctx, "id", None)
        parent = getattr(ctx, "parent_id", None)
        shared = self._bus()["contexts"]
        if cid in self._own_contexts or cid in shared or (parent and (parent in self._own_contexts or parent in shared)):
            return True
        return None

    def _already(self, entity: str, want: str) -> bool:
        state = self.hass.states.get(entity)
        return state is not None and state.state == want

    def _lamp_state(self, entity: str) -> str:
        state = self.hass.states.get(entity)
        raw = getattr(state, "state", None) if state is not None else None
        return raw if raw in ("on", "off") else "-"

    def _zone_of(self, entity: str) -> str:
        for zone, spec in self.cfg.zones.items():
            if entity in spec["lamps"]:
                return zone
        return ""


    def cancel_timer(self, zone: str) -> None:
        cancel = self._timers.pop(zone, None)
        if cancel is not None:
            cancel()

    def _arm(self, zone: str) -> None:
        from homeassistant.helpers.event import async_call_later

        self.cancel_timer(zone)
        if self._stopped or not self.enabled.get(zone, True):
            return
        delay = self._pending_delay(zone)
        if delay is None or delay <= 0:
            return

        async def _fire(_now: Any) -> None:
            self._timers.pop(zone, None)
            await self.apply(zone)
            self._arm(zone)

        self._timers[zone] = async_call_later(self.hass, delay, _fire)

    def _pending_delay(self, zone: str) -> float | None:
        spec = self.cfg.zones[zone]
        delays: list[float] = self._door_delay(zone)
        delays.extend(self._plant_delay(zone))
        hours = self._hours_delay(spec)
        if hours is not None:
            delays.append(hours)
        since = self._off_since.get(zone)
        if since is not None:
            delays.append(self._off_timeout(zone) - (self.now() - since))
        if self.occupied(zone):
            started = self._present_since.get(zone)
            if started is not None:
                delays.append(self._entry_delay(spec) - (self.now() - started))
        if zone not in self._night_hold and self._in_night(spec) and self.occupied(zone):
            last = self._last_motion.get(zone)
            if last is not None:
                delays.append(float(spec["night_still"]) * 60 - (self.now() - last))
        if zone in self._night_hold:
            delays.append(self._night_hand_wait(zone, spec))
        if float(spec.get("threshold") or 0) > 0:
            samples = self._lux_samples.get(zone) or []
            window = float(spec.get("window") or 10) * 60.0
            delay = next_average_change(samples, self.now(), float(spec.get("threshold") or 0), window)
            if delay is not None:
                delays.append(delay)
        soft = self._soft.get(zone)
        if soft is not None:
            delays.append(soft["at"] + soft["index"] * float(spec.get("step_interval") or 30) - self.now())
        session = self._night.get(zone)
        if session is not None or any(entity in self._wall for entity in spec["lamps"]):
            delays.append(self._edge_delay([{"start": spec["night_light_start"], "end": spec["night_light_end"]}]))
        if session is not None:
            if self.occupied(zone) and steps_on(spec) and session["stage"] < int(spec["step_count"]):
                delays.append(session["stage_at"] + float(spec["step_interval"]) - self.now())
        pending = [item for item in delays if item > 0]
        return min(pending) if pending else None

    async def _on_event(self, event) -> None:
        entity = event.data.get("entity_id")
        new = event.data.get("new_state")
        if entity in self._lamps and new is not None:
            state = getattr(new, "state", None)
            if state in ("unavailable", "unknown"):
                # A wall switch cut the power. The lamp never reports off, so the mark goes here.
                for mgr in self._peers():
                    mgr._wall.discard(entity)
            caused = self._caused_by_us(new)
            by_hand = state == "on" and self._lit_by_hand(entity, new, caused)
            hand = self._changed_by_hand(entity, event.data.get("old_state"), new, caused, by_hand)
            self._note_outside(entity, event.data.get("old_state"), new, caused)
            self.note_lamp_change(entity, state, caused_by_us=caused)
            plant = self._plant_owner(entity)
            if plant is not None:
                # The lamp shines for a plant: no rule for a person's light applies to it.
                if plant[0] is self:
                    self._plant_changed(plant[1], entity, event.data.get("old_state"), new, caused)
                    if getattr(event.data.get("old_state"), "state", None) not in ("on", "off"):
                        await self.apply(plant[1])
                    self._arm(plant[1])
                self._notify()
                return
            if state == "off" and caused:
                await self._mark_adaptive_lighting([entity], False)
            elif state == "on" and not caused and entity in self.left_out and (
                getattr(event.data.get("old_state"), "state", None) in (None, "unavailable", "unknown")
            ):
                # The wall switch gave the power back and the lamp lit by itself.
                await self._drop_left_out([entity])
            elif state == "on" and not caused:
                old = event.data.get("old_state")
                powered = self._powered_on(entity, old, new)
                if not await self._note_wall_switch(entity, old, new, powered):
                    self._note_manual_light(entity, old, new)
                    await self._rehold(entity)
                if by_hand:
                    self._note_by_hand(entity)
                if powered:
                    self._start_off_timer(entity)
                elif entity in self._wall:
                    self._extend_wall(entity)
            if hand:
                self._note_night_hand(entity)
            self._notify()
        radiation, _factor = controller_outdoor(self.hass)
        for zone, spec in self.cfg.zones.items():
            if entity in spec["presence"] or entity in (spec.get("lux"), spec.get("door")) or (radiation and entity == radiation):
                await self.apply(zone)
                self._arm(zone)

    def _watched(self) -> set[str]:
        entities = set(self._lamps)
        for spec in self.cfg.zones.values():
            entities.update(spec["presence"])
            for field in ("lux", "door"):
                if spec.get(field):
                    entities.add(spec[field])
        radiation, _factor = controller_outdoor(self.hass)
        if radiation:
            entities.add(radiation)
        return entities

    async def async_start(self) -> None:
        from homeassistant.core import callback
        from homeassistant.helpers.event import async_track_state_change_event

        self._remember_lamps()
        entities = sorted(self._watched())
        if entities:
            self._unsubs.append(async_track_state_change_event(self.hass, entities, self._on_event))
        bus = getattr(self.hass, "bus", None)
        if bus is not None:
            @callback
            def _light_call(event) -> None:
                self._note_light_call(event)

            self._unsubs.append(bus.async_listen("call_service", _light_call))
        await self._drop_left_out(sorted(self.left_out))
        for zone in self.cfg.zone_order:
            await self.apply(zone)
            self._arm(zone)

    async def async_replace_config(self, raw: dict) -> None:
        """Run a saved config on this zone.

        The lamp list and the active-hours window are whatever was just written.
        A lamp that left is given to a zone that still lists it. The previous
        outside-hours decision does not stay behind.
        """
        previous = set(self._lamps)
        self.cfg = Config.from_dict(raw)
        for zone in self.cfg.zone_order:
            self.enabled.setdefault(zone, True)
        self._lamps = {entity for spec in self.cfg.zones.values() for entity in spec["lamps"]}
        self._remember_lamps()
        self._decision.clear()
        self._decision_reason.clear()
        self._log_state.clear()
        removed = previous - self._lamps
        self._forget_owners(removed)
        for zone in self.cfg.zone_order:
            await self.apply(zone)
        await self.reassign(removed)

    def async_stop(self) -> None:
        self._stopped = True
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        for zone in list(self._timers):
            self.cancel_timer(zone)
        self._forget_owners(set(self._lamps))

    def _forget_owners(self, lamps: set[str]) -> None:
        """Drop bus owners that name this manager for ``lamps`` it no longer keeps."""
        if not lamps:
            return
        owners = self._bus()["owners"]
        mine = id(self)
        for lamp in lamps:
            ident = owners.get(lamp)
            if isinstance(ident, tuple) and ident[0] == mine:
                owners.pop(lamp, None)

    async def reassign(self, lamps: set[str]) -> None:
        """Point each lamp at the live zone that lists it, or at nobody."""
        if not lamps:
            return
        owners = self._bus()["owners"]
        pending: list[tuple[AdaptiveLightManager, str]] = []
        for lamp in lamps:
            found = self._owner_of(lamp)
            if found is None:
                owners.pop(lamp, None)
                continue
            ident = (id(found[0]), found[1])
            owners[lamp] = ident
            if ident not in {(id(mgr), zone) for mgr, zone in pending}:
                pending.append(found)
        for mgr, zone in pending:
            await mgr.apply(zone)

    async def async_flush(self) -> None:
        if self.store is not None:
            await self.store.async_save(self._snapshot())

    async def _mark_adaptive_lighting(self, lamps: list[str], manual: bool | str) -> None:
        """Ask Adaptive Lighting not to adapt one attribute, or to take the lamp back.

        ``manual`` is ``"color"``, ``"brightness"``, or True for both. False clears
        every mark. A held color that is empty does not reach this method: there is
        nothing to protect, and the call would force Adaptive Lighting to adapt.
        Clearing happens only after the lamp is already off, so that service cannot
        turn it back on. The switch's own settings are left alone.
        """
        if not lamps:
            return
        services = getattr(self.hass, "services", None)
        has = getattr(services, "has_service", None)
        if not callable(has) or not has("adaptive_lighting", "set_manual_control"):
            return
        try:
            await services.async_call(
                "adaptive_lighting",
                "set_manual_control",
                {"lights": list(lamps), "manual_control": manual},
            )
        except Exception:
            return
