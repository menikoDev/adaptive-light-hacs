"""Turn a zone's lamps on when any presence sensor is on, and off after the timeout.

A lamp switched off by hand stays off until somebody else switches it on. The zone's own
timeout ``turn_off`` does not count as a hand switch.
"""
from __future__ import annotations

import time
from typing import Any, Callable

from .bus import own_context, shared_bus
from .const import DOMAIN
from .control import decide, in_night_window, next_average_change, weighted_average
from .events import emit
from .model import Config, outdoor_block
from .persistence import MANUAL_OFF_EPOCH, PersistedState

_SERVICE = {"on": "turn_on", "off": "turn_off"}

# Somebody else turns a dark lamp on and it is off again this soon: a script signalled
# with it. Nobody switched off a lamp the zone was holding on.
SIGNAL_S = 3.0
# A lamp report this soon after the zone's own command is the lamp settling, not a hand change.
MANUAL_GUARD_S = 3.0

# The longest sleep until the edge of the active hours, in minutes. Past it the zone only
# looks at the clock again, so a daylight saving change cannot hide the edge for long.
HOURS_CHECK_MIN = 60


class AdaptiveLightManager:
    def __init__(self, hass, raw: dict, store=None, now: Callable[[], float] | None = None, local_now: Callable | None = None) -> None:
        self.hass = hass
        self.cfg = Config.from_dict(raw)
        self.store = store
        self._now = now or time.time
        self._local_now = local_now
        self.enabled: dict[str, bool] = {zone: True for zone in self.cfg.zone_order}
        self.manual_off: set[str] = set()
        self._night_hold: set[str] = set()
        self._last_motion: dict[str, float] = {}
        self._seen: dict[str, bool] = {}
        self._off_since: dict[str, float] = {}
        self._present_since: dict[str, float] = {}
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
        self._sent_at: dict[str, float] = {}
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

    def is_on(self, entity: str) -> bool:
        state = self.hass.states.get(entity)
        return state is not None and state.state == "on"

    def occupied(self, zone: str) -> bool:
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
        self._night_hold = set(saved.night_hold)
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

    async def _apply_zone(self, zone: str) -> str:
        """Apply the presence rule. Only the owner calls the light service."""
        if zone not in self.cfg.zones:
            return "skip"
        spec = self.cfg.zones[zone]
        if self.occupied(zone):
            self._present_since.setdefault(zone, self.now())
        else:
            self._present_since.pop(zone, None)
        self._log_enabled(zone)
        self._log_occupied(zone)
        self._lux_hold.discard(zone)
        if self._presence_changed():
            await self._spread_sensor_activity()
        if not self.enabled.get(zone, True):
            self._log_decision(zone, "disabled", "disabled")
            self._off_since.pop(zone, None)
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
        if self._night_quiet(zone, spec):
            self._off_since.pop(zone, None)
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
        # A finished off-timeout must not start again on a lux tick. That wait used to
        # look like presence and let a dark refrigerator steal a shared lamp.
        if not occupied and zone in self._released:
            command, since = "wait", None
            timed_out = False
        else:
            command, since = decide(occupied, self._off_since.get(zone), self.now(), float(spec["off_timeout"]))
            timed_out = command == "off"
        if command == "on" and threshold > 0 and average is not None:
            if average > threshold:
                command, since = "off", None
                self._lux_hold.add(zone)
            elif not average < threshold:
                command, since = "wait", None
        if timed_out:
            self._released.add(zone)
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
                self.occupied(zone), self._off_since.get(zone), self.now(), float(spec["off_timeout"])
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

    def _bus(self) -> dict:
        return shared_bus(self.hass)

    def _peers(self) -> list["AdaptiveLightManager"]:
        peers: list[AdaptiveLightManager] = []
        data = getattr(self.hass, "data", None)
        if isinstance(data, dict):
            bucket = data.get(DOMAIN)
            if isinstance(bucket, dict):
                for mgr in bucket.values():
                    if isinstance(mgr, AdaptiveLightManager):
                        peers.append(mgr)
        if all(mgr is not self for mgr in peers):
            peers.append(self)
        return peers

    def _share_manual(self, entity: str, blocked: bool) -> None:
        for mgr in self._peers():
            if entity not in mgr._lamps:
                continue
            before = entity in mgr.manual_off
            if blocked:
                mgr.manual_off.add(entity)
            else:
                mgr.manual_off.discard(entity)
                mgr._block_logged.discard(entity)
            if mgr is not self and before != (entity in mgr.manual_off):
                mgr.save()

    def _manual_blocked(self, entity: str) -> bool:
        return any(entity in mgr.manual_off for mgr in self._peers() if entity in mgr._lamps or mgr is self)

    def _timeout_pending(self, zone: str) -> bool:
        since = self._off_since.get(zone)
        if since is None or zone not in self.cfg.zones:
            return False
        return self.now() - since < float(self.cfg.zones[zone]["off_timeout"])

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
        if not self._in_active_hours(self.cfg.zones[zone]):
            return False
        return (
            self.occupied(zone)
            or zone in self._night_hold
            or self._timeout_pending(zone)
            or zone in self._lux_hold
        )

    def _owner_of(self, lamp: str):
        rows = []
        for mgr in self._peers():
            for zone, spec in mgr.cfg.zones.items():
                if mgr._stopped:
                    continue
                if lamp not in spec["lamps"] or not mgr.enabled.get(zone, True):
                    continue
                if not mgr._in_active_hours(spec):
                    continue
                rows.append((int(spec.get("priority") or 0), zone, mgr, mgr.is_active(zone)))
        if not rows:
            return None
        active = [row for row in rows if row[3]]
        pool = active or rows
        pool.sort(key=lambda row: (-row[0], row[1]))
        _rank, zone, mgr, _active = pool[0]
        return mgr, zone

    def _zone_spec(self, ident) -> dict | None:
        if not isinstance(ident, tuple) or len(ident) != 2:
            return None
        mgr_id, zone = ident
        for mgr in self._peers():
            if id(mgr) == mgr_id:
                return mgr.cfg.zones.get(zone)
        return None

    def _owns(self, zone: str, lamp: str) -> bool:
        found = self._owner_of(lamp)
        return found is not None and found[0] is self and found[1] == zone

    async def _handoff(self, zone: str) -> None:
        spec = self.cfg.zones.get(zone)
        if spec is None:
            return
        owners = self._bus()["owners"]
        for lamp in spec["lamps"]:
            found = self._owner_of(lamp)
            ident = None if found is None else (id(found[0]), found[1])
            seen = lamp in owners
            prev = owners.get(lamp)
            if seen and prev == ident:
                continue
            owners[lamp] = ident
            old = prev[1] if isinstance(prev, tuple) else "-"
            new = ident[1] if ident is not None else "-"
            if old != new:
                self._emit(new if new != "-" else old, lamp, old, new, "owner")
            # The zone that let go may have locked the color in Adaptive Lighting.
            # The zone that receives the lamp does not hold color, so that lock has
            # to come off. Otherwise the lamp stays the previous RGB.
            if (
                found is not None
                and _sends_color(self._zone_spec(prev))
                and not _sends_color(found[0].cfg.zones.get(found[1]))
            ):
                await self._mark_adaptive_lighting([lamp], False)
            if found is None or (found[0] is self and found[1] == zone):
                continue
            if found[0] is self:
                self._again.add(found[1])
            else:
                await found[0].apply(found[1])

    def _presence_changed(self) -> bool:
        """True when a presence sensor changed state. The first reading is not a change, and a steady on is not one either."""
        changed = False
        for spec in self.cfg.zones.values():
            for entity in spec["presence"]:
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
        self.save()
        return True

    async def _set_lamps(self, zone: str, lamps: list[str], want: str, reason: str, owned: bool = True) -> None:
        spec = self.cfg.zones.get(zone) or {}
        color_fields = _service_color(spec) if want == "on" else {}
        planned: list[tuple[str, dict]] = []
        for entity in lamps:
            if owned and not self._owns(zone, entity):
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
            facts = self._service_facts(zone, entity, want, fields)
            if want == "on" and self._manual_blocked(entity):
                if entity not in self._block_logged:
                    self._emit(zone, entity, current, "on", "manual-off-block", **facts)
                    self._block_logged.add(entity)
                continue
            self._block_logged.discard(entity)
            self._emit(zone, entity, current, want, reason, **facts)
            planned.append((entity, fields))
        if not planned:
            return
        for entity, _fields in planned:
            for mgr in self._peers():
                if entity in mgr._lamps:
                    mgr._expect[entity] = want
            if want == "on":
                self._sent_at[entity] = self.now()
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
        if want == "off" and _manual_control(_service_color(spec)) is not None:
            released = [entity for entity, _fields in planned if self._lamp_state(entity) == "off"]
            await self._mark_adaptive_lighting(released, False)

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
        if "brightness" in reported:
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

    def _emit(self, zone: str, entity: str, old, new, reason: str, **facts) -> None:
        emit(zone, entity, old, new, reason, self.now(), **facts)

    def _service_facts(self, zone: str, entity: str, want: str, data: dict) -> dict:
        spec = self.cfg.zones.get(zone) or {}
        threshold = int(spec.get("threshold") or 0)
        window_min = int(spec.get("window") or 10)
        level = self.estimate(zone) if zone in self.cfg.zones else None
        average = (
            weighted_average(self._lux_samples.get(zone, []), self.now(), window_min * 60.0)
            if threshold > 0 else None
        )
        found = self._owner_of(entity)
        rgb = data.get("rgb_color")
        if isinstance(rgb, list):
            rgb = ",".join(str(part) for part in rgb)
        elif "color_name" in data:
            rgb = data["color_name"]
        return {
            "service": "turn_on" if want == "on" else "turn_off",
            "rgb": rgb,
            "kelvin": data.get("color_temp_kelvin"),
            "brightness": data.get("brightness"),
            "presence": "on" if zone in self.cfg.zones and self.occupied(zone) else "off",
            "estimate": _logged_number(level),
            "average": None if average is None else _logged_number(round(float(average), 2)),
            "threshold": threshold,
            "window": window_min,
            "owner": found[1] if found else None,
        }

    def _log_value(self, zone: str, kind: str, entity: str, new: str, reason: str) -> None:
        key = (zone, kind)
        if key in self._log_state and self._log_state[key] == new:
            return
        old = self._log_state.get(key, "-")
        self._log_state[key] = new
        self._emit(zone, entity, old, new, reason)

    def _log_enabled(self, zone: str) -> None:
        new = "on" if self.enabled.get(zone, True) else "off"
        self._log_value(zone, "enabled", f"switch.{zone}_enabled", new, "enabled")

    def _log_occupied(self, zone: str) -> None:
        new = "on" if self.occupied(zone) else "off"
        self._log_value(zone, "occupied", f"binary_sensor.{zone}_occupied", new, "occupied")

    def _log_estimate(self, zone: str, spec: dict, level: float | None) -> None:
        new = "-" if level is None else f"{float(level):g}"
        self._log_value(zone, "estimate", spec.get("lux") or "estimate", new, "estimate")

    def _log_thresholds(self, zone: str, threshold: float, window_min: float) -> None:
        self._log_value(zone, "thresholds", zone, f"threshold={threshold:g},window={window_min:g}", "thresholds")

    def _log_decision(self, zone: str, new: str, reason: str) -> None:
        if self._decision.get(zone) == new and self._decision_reason.get(zone) == reason:
            return
        old = self._decision.get(zone, "-")
        self._decision[zone] = new
        self._decision_reason[zone] = reason
        self._emit(zone, zone, old, new, reason)

    def _on_reason(self, zone: str, threshold: float, average: float | None) -> str:
        if zone in self._recheck:
            return "save-recheck"
        if threshold > 0 and average is not None and average < threshold:
            return "average-below"
        return "presence"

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
        delays: list[float] = []
        hours = self._hours_delay(spec)
        if hours is not None:
            delays.append(hours)
        since = self._off_since.get(zone)
        if since is not None:
            delays.append(float(spec["off_timeout"]) - (self.now() - since))
        if self.occupied(zone):
            started = self._present_since.get(zone)
            if started is not None:
                delays.append(self._entry_delay(spec) - (self.now() - started))
        if zone not in self._night_hold and self._in_night(spec) and self.occupied(zone):
            last = self._last_motion.get(zone)
            if last is not None:
                delays.append(float(spec["night_still"]) * 60 - (self.now() - last))
        if float(spec.get("threshold") or 0) > 0:
            samples = self._lux_samples.get(zone) or []
            window = float(spec.get("window") or 10) * 60.0
            delay = next_average_change(samples, self.now(), float(spec.get("threshold") or 0), window)
            if delay is not None:
                delays.append(delay)
        pending = [item for item in delays if item > 0]
        return min(pending) if pending else None

    async def _on_event(self, event) -> None:
        entity = event.data.get("entity_id")
        new = event.data.get("new_state")
        if entity in self._lamps and new is not None:
            state = getattr(new, "state", None)
            caused = self._caused_by_us(new)
            self.note_lamp_change(entity, state, caused_by_us=caused)
            if state == "off" and caused:
                await self._mark_adaptive_lighting([entity], False)
            elif state == "on" and not caused:
                self._note_manual_light(entity, event.data.get("old_state"), new)
                await self._rehold(entity)
        radiation, _factor = controller_outdoor(self.hass)
        for zone, spec in self.cfg.zones.items():
            if entity in spec["presence"] or entity == spec.get("lux") or (radiation and entity == radiation):
                await self.apply(zone)
                self._arm(zone)

    def _watched(self) -> set[str]:
        entities = set(self._lamps)
        for spec in self.cfg.zones.values():
            entities.update(spec["presence"])
            if spec.get("lux"):
                entities.add(spec["lux"])
        radiation, _factor = controller_outdoor(self.hass)
        if radiation:
            entities.add(radiation)
        return entities

    async def async_start(self) -> None:
        from homeassistant.helpers.event import async_track_state_change_event

        self._remember_lamps()
        entities = sorted(self._watched())
        if entities:
            self._unsubs.append(async_track_state_change_event(self.hass, entities, self._on_event))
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

    def _held_for(self, zone: str, entity: str, color_fields: dict) -> dict:
        """The zone's held color and brightness, with a hand choice for this lamp in their place."""
        if not color_fields:
            return {}
        spec = self.cfg.zones.get(zone) or {}
        chosen = self._manual_light.get((zone, entity)) if spec.get("respect_manual") is not False else None
        if not chosen:
            return dict(color_fields)
        data = dict(color_fields)
        if any(key in chosen for key in _COLOR_KEYS):
            for key in _COLOR_KEYS:
                data.pop(key, None)
        data.update(chosen)
        return data

    def _note_manual_light(self, entity: str, old, new) -> None:
        """Keep a color or brightness a person set on a lamp the zone holds.

        Only a lamp that was on and stays on counts. Reports from Adaptive Lighting, from
        this integration, and the lamp settling just after our own command do not count,
        and neither does a value close to what the zone already holds.
        """
        if old is None or getattr(old, "state", None) != "on" or getattr(new, "state", None) != "on":
            return
        if _adaptive_lighting_context(new) or self._caused_by_us(new):
            return
        last = max((mgr._sent_at.get(entity, float("-inf")) for mgr in self._peers()), default=float("-inf"))
        if self.now() - last < MANUAL_GUARD_S:
            return
        found = self._owner_of(entity)
        if found is None or found[0] is not self:
            return
        zone = found[1]
        spec = self.cfg.zones.get(zone) or {}
        if spec.get("respect_manual") is False:
            return
        held = _service_color(spec)
        if not held:
            return
        chosen = _held_part(new, held)
        if not chosen or chosen == _held_part(old, held):
            return
        if _light_close(new, self._held_for(zone, entity, held)):
            return
        self._manual_light[(zone, entity)] = chosen
        self._emit(
            zone, entity, "held", "manual", "manual-color",
            rgb=",".join(str(part) for part in chosen["rgb_color"]) if "rgb_color" in chosen else None,
            kelvin=chosen.get("color_temp_kelvin"), brightness=chosen.get("brightness"),
        )

    def _forget_manual(self, zone: str, reason: str) -> None:
        for key in [key for key in self._manual_light if key[0] == zone]:
            del self._manual_light[key]
            self._emit(zone, key[1], "manual", "held", reason)

    def _forget_lamp_on_off(self, entity: str) -> None:
        """A lamp that went off forgets the hand color in zones that do not remember it."""
        for mgr in self._peers():
            for key in [key for key in mgr._manual_light if key[1] == entity]:
                spec = mgr.cfg.zones.get(key[0]) or {}
                if spec.get("remember_manual") is False:
                    del mgr._manual_light[key]
                    mgr._emit(key[0], entity, "manual", "held", "lamp-off")

    async def _rehold(self, entity: str) -> None:
        """Send the zone color again when something else repaints a lamp we still want on."""
        found = self._owner_of(entity)
        if found is None or found[0] is not self:
            return
        _mgr, zone = found
        if zone not in self.cfg.zones or not self.is_active(zone):
            return
        fields = self._held_for(zone, entity, _service_color(self.cfg.zones[zone]))
        if not fields or _color_matches(self.hass, entity, fields):
            return
        if _light_close(self.hass.states.get(entity), fields):
            return
        last = self._hold_sent.get(entity)
        if last is not None and self.now() - last < 1:
            return
        self._hold_sent[entity] = self.now()
        await self.apply(zone)


def _in_windows(windows: list, hour: int, minute: int) -> bool:
    return any(
        in_night_window(hour, minute, window.get("start") or "", window.get("end") or "")
        for window in windows
        if isinstance(window, dict)
    )


def _logged_number(value):
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _color_matches(hass, entity: str, fields: dict) -> bool:
    """True when the lamp already shows the color and brightness we would send."""
    state = hass.states.get(entity)
    attrs = getattr(state, "attributes", None) or {}
    if "color_temp_kelvin" in fields:
        current = attrs.get("color_temp_kelvin")
        if not isinstance(current, (int, float)) or isinstance(current, bool):
            return False
        if int(current) != int(fields["color_temp_kelvin"]):
            return False
    if "rgb_color" in fields:
        current = attrs.get("rgb_color")
        if tuple(current or ()) != tuple(fields["rgb_color"]):
            return False
    if "color_name" in fields:
        return False
    if "brightness" in fields:
        current = attrs.get("brightness")
        if not isinstance(current, (int, float)) or isinstance(current, bool):
            return False
        if int(current) != int(fields["brightness"]):
            return False
    return True


_COLOR_KEYS = (
    "rgb_color", "rgbw_color", "rgbww_color", "hs_color", "xy_color", "color_temp_kelvin", "color_name",
)
_MODE_COLOR = {
    "rgb": "rgb_color",
    "rgbw": "rgbw_color",
    "rgbww": "rgbww_color",
    "hs": "hs_color",
    "xy": "xy_color",
    "color_temp": "color_temp_kelvin",
    "white": "color_temp_kelvin",
}


def _reported_light(state) -> dict[str, Any]:
    """Color and brightness still on a lamp state. One color, matching its color mode."""
    attrs = getattr(state, "attributes", None) or {}
    data: dict[str, Any] = {}
    brightness = _brightness_value(attrs.get("brightness"))
    if brightness is not None:
        data["brightness"] = brightness
    mode = attrs.get("color_mode")
    preferred = _MODE_COLOR.get(mode) if isinstance(mode, str) else None
    order = (preferred,) if preferred else _COLOR_KEYS
    seen = set()
    for key in (*order, *_COLOR_KEYS):
        if key in seen or key is None:
            continue
        seen.add(key)
        value = _color_value(key, attrs.get(key))
        if value is not None:
            data[key] = value
            break
    return data


def _brightness_value(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    number = int(value)
    if number < 1 or number > 255:
        return None
    return number


def _color_value(key: str, value: Any) -> Any:
    if key == "color_name":
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None
    if key == "color_temp_kelvin":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if isinstance(value, float) and not value.is_integer():
            return None
        number = int(value)
        if number < 1000 or number > 10000:
            return None
        return number
    size = {"rgb_color": 3, "rgbw_color": 4, "rgbww_color": 5, "hs_color": 2, "xy_color": 2}.get(key)
    if size is None or not isinstance(value, (list, tuple)) or len(value) != size:
        return None
    numbers = []
    for part in value:
        if isinstance(part, bool) or not isinstance(part, (int, float)):
            return None
        numbers.append(part)
    if key in ("rgb_color", "rgbw_color", "rgbww_color"):
        if any((isinstance(part, float) and not part.is_integer()) or not (0 <= int(part) <= 255) for part in numbers):
            return None
        return [int(part) for part in numbers]
    if key == "hs_color":
        hue, sat = numbers
        if not 0 <= float(hue) <= 360 or not 0 <= float(sat) <= 100:
            return None
        return [float(hue), float(sat)]
    x_value, y_value = numbers
    if not 0 <= float(x_value) <= 1 or not 0 <= float(y_value) <= 1:
        return None
    return [float(x_value), float(y_value)]


def _with_lamp_light(zone_fields: dict, lamp_fields: dict) -> dict:
    """Zone color and brightness win. The lamp fills whichever of the two the zone left out."""
    data = dict(zone_fields)
    zone_color = any(key in data for key in _COLOR_KEYS)
    if "brightness" not in data and "brightness" in lamp_fields:
        data["brightness"] = lamp_fields["brightness"]
    if not zone_color:
        for key in _COLOR_KEYS:
            if key in lamp_fields:
                data[key] = lamp_fields[key]
                break
    return data


def _group_lamps(planned: list[tuple[str, dict]]) -> list[tuple[dict, list[str]]]:
    """Lamps that share one color and brightness go in one call. Others stay apart."""
    groups: list[tuple[dict, list[str]]] = []
    index: dict[tuple, int] = {}
    for entity, fields in planned:
        key = _payload_key(fields)
        slot = index.get(key)
        if slot is None:
            index[key] = len(groups)
            groups.append((fields, [entity]))
        else:
            groups[slot][1].append(entity)
    return groups


def _payload_key(fields: dict) -> tuple:
    items = []
    for key in sorted(fields):
        value = fields[key]
        if isinstance(value, list):
            value = tuple(value)
        items.append((key, value))
    return tuple(items)


def _service_color(spec: dict) -> dict[str, Any]:
    """Held color and brightness for turn_on. RGB wins. Kelvin is used when RGB is empty."""
    data: dict[str, Any] = {}
    if spec.get("hold_color") is True:
        # A chosen RGB is the color. Kelvin is only used when red, green, and blue are all empty.
        chosen = _color_data(spec.get("color"))
        if chosen:
            data.update(chosen)
        else:
            kelvin = spec.get("color_temp")
            if isinstance(kelvin, int) and not isinstance(kelvin, bool):
                data["color_temp_kelvin"] = kelvin
    if spec.get("hold_brightness") is True:
        bright = spec.get("brightness")
        if isinstance(bright, int) and not isinstance(bright, bool):
            data["brightness"] = bright
    return data


def _sends_color(spec: dict | None) -> bool:
    """True when this zone would send an RGB, a color name, or kelvin."""
    if not spec:
        return False
    fields = _service_color(spec)
    return any(key in fields for key in ("rgb_color", "color_name", "color_temp_kelvin"))


def _manual_control(fields: dict) -> bool | str | None:
    """Adaptive Lighting ``manual_control`` value for the fields we actually send.

    One call has to carry every mark: a later call replaces the earlier one.
    True marks both color and brightness. An empty held color adds no field and
    does not ask Adaptive Lighting to do anything.
    """
    color = any(key in fields for key in ("color_temp_kelvin", "rgb_color", "color_name"))
    bright = "brightness" in fields
    if color and bright:
        return True
    if color:
        return "color"
    if bright:
        return "brightness"
    return None


def _color_data(color: Any) -> dict[str, Any]:
    """Service fields for a chosen color. Empty sends nothing, so Adaptive Lighting keeps the lamp."""
    if isinstance(color, str) and color.strip():
        return {"color_name": color.strip()}
    if (
        isinstance(color, list)
        and len(color) == 3
        and all(isinstance(part, int) and not isinstance(part, bool) and 0 <= part <= 255 for part in color)
    ):
        return {"rgb_color": list(color)}
    return {}


def _reading(hass, entity: str) -> float | None:
    if not entity:
        return None
    state = hass.states.get(entity)
    raw = getattr(state, "state", None) if state is not None else None
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None
    if isinstance(raw, str) and raw.strip().lower() in ("", "unknown", "unavailable", "none", "on", "off"):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def controller_outdoor(hass) -> tuple[str, float]:
    """Radiation sensor and factor shared by every zone. Tests may set hass.outdoor."""
    direct = getattr(hass, "outdoor", None)
    if isinstance(direct, dict):
        block = outdoor_block(direct)
        return block["radiation"], float(block["factor"])
    getter = getattr(getattr(hass, "config_entries", None), "async_entries", None)
    if not callable(getter):
        return "", 0.6
    radiation, factor = "", 0.6
    try:
        found = getter(DOMAIN)
    except Exception:
        return "", 0.6
    for entry in found or []:
        options = getattr(entry, "options", None) or {}
        data = getattr(entry, "data", None) or {}
        raw = options.get("config") if isinstance(options, dict) else None
        if not isinstance(raw, dict) and isinstance(data, dict):
            raw = data.get("config")
        if not isinstance(raw, dict) or not isinstance(raw.get("outdoor"), dict):
            continue
        block = outdoor_block(raw["outdoor"])
        radiation, factor = block["radiation"], float(block["factor"])
    return radiation, factor


def _adaptive_lighting_context(state) -> bool:
    """Adaptive Lighting puts ``:al:`` in the id of every context it creates."""
    ctx = getattr(state, "context", None)
    for value in (getattr(ctx, "id", None), getattr(ctx, "parent_id", None)):
        if isinstance(value, str) and ":al:" in value:
            return True
    return False


def _held_part(state, held: dict) -> dict:
    """The lamp's color and brightness, only for the parts the zone holds."""
    attrs = getattr(state, "attributes", None) or {}
    data: dict[str, Any] = {}
    if any(key in held for key in _COLOR_KEYS):
        kelvin = _color_value("color_temp_kelvin", attrs.get("color_temp_kelvin"))
        rgb = _color_value("rgb_color", attrs.get("rgb_color"))
        if attrs.get("color_mode") in ("color_temp", "white") and kelvin is not None:
            data["color_temp_kelvin"] = kelvin
        elif rgb is not None:
            data["rgb_color"] = rgb
        elif kelvin is not None:
            data["color_temp_kelvin"] = kelvin
    if "brightness" in held:
        bright = _brightness_value(attrs.get("brightness"))
        if bright is not None:
            data["brightness"] = bright
    return data


def _light_close(state, fields: dict) -> bool:
    """True when the lamp shows about the color and brightness in ``fields``.

    Lamps report a little off what they were sent: green 0,255,0 comes back as 4,255,0.
    """
    if state is None or getattr(state, "state", None) != "on":
        return False
    attrs = getattr(state, "attributes", None) or {}
    if "brightness" in fields:
        bright = _brightness_value(attrs.get("brightness"))
        if bright is None or abs(bright - int(fields["brightness"])) > 3:
            return False
    if "color_temp_kelvin" in fields:
        want = int(fields["color_temp_kelvin"])
        kelvin = _color_value("color_temp_kelvin", attrs.get("color_temp_kelvin"))
        if kelvin is None or attrs.get("color_mode") not in (None, "color_temp", "white"):
            return False
        if abs(kelvin - want) > max(60, want * 0.03):
            return False
    if "rgb_color" in fields:
        rgb = _color_value("rgb_color", attrs.get("rgb_color"))
        if rgb is None or attrs.get("color_mode") in ("color_temp", "white"):
            return False
        if max(abs(a - int(b)) for a, b in zip(rgb, fields["rgb_color"])) > 16:
            return False
    if any(key in fields for key in _COLOR_KEYS if key not in ("rgb_color", "color_temp_kelvin")):
        return False
    return True
