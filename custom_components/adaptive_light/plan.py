"""What happens to the lamps of a zone next. It only reads the manager and changes nothing.

``next`` are steps with a fixed time. ``leaving`` are the steps after the last person has
left, in seconds from that moment, while somebody is still there. A level is a percentage
of full brightness, 0 means off.
"""
from __future__ import annotations

from datetime import datetime, timezone

from .control import clock_minutes
from .night_light import dim_level, night_fields, steps_on

DISABLED = "disabled"
OUTSIDE_HOURS = "outside_hours"
NIGHT_OFF = "night_off"
PRESENT = "present"
LEAVING = "leaving"
DIMMING = "dimming"
BRIGHT = "bright"
KEPT_OFF = "kept_off"
OTHER_ZONE = "other_zone"
STAYS_ON = "stays_on"
IDLE = "idle"
PLANT = "plant"
AWAY = "away"
OPTIONS = sorted([
    DISABLED, OUTSIDE_HOURS, NIGHT_OFF, PRESENT, LEAVING, DIMMING, BRIGHT, KEPT_OFF, OTHER_ZONE, STAYS_ON, IDLE, PLANT, AWAY,
])


def percent(level: float) -> int:
    return max(1, min(100, round(float(level) * 100 / 255)))


def _iso(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, tz=timezone.utc).isoformat(timespec="seconds")


class PlanMixin:
    """The plan of a zone. Used by the manager."""

    def plan(self, zone: str) -> dict:
        spec = self.cfg.zones[zone]
        lit = [lamp for lamp in spec["lamps"] if self.is_on(lamp) and self._owns(zone, lamp)]
        out = {"state": IDLE, "lamps": lit, "next": [], "leaving": []}
        if not self.enabled.get(zone, True):
            return {**out, "state": DISABLED, "lamps": [lamp for lamp in spec["lamps"] if self.is_on(lamp)]}
        if self.plant_now(zone):
            end = self.now() + self._until(spec["plant_end"])
            return {**out, "state": PLANT, "next": [] if self.occupied(zone) else self._plan_times([(end, {lamp: 0 for lamp in lit})] if lit else [])}
        if self.away_zone(zone):
            return {**out, "state": AWAY, "lamps": [lamp for lamp in spec["lamps"] if self.is_on(lamp)]}
        if not self._in_active_hours(spec):
            return self._plan_after_hours(zone, spec, out)
        if zone in self._night_hold:
            wait = self._night_hand_wait(zone, spec)
            if not lit or wait <= 0:
                return {**out, "state": NIGHT_OFF}
            return {**out, "state": PRESENT, "next": self._plan_times([(self.now() + wait, {lamp: 0 for lamp in lit})])}
        if zone in self._soft and not self.occupied(zone):
            soft = self._soft[zone]
            lamps = {lamp: level for lamp, level in soft["base"].items() if lamp in lit}
            steps = self._plan_dimming(spec, lamps, soft["at"], first=soft["index"] + 1)
            return {**out, "state": DIMMING, "next": self._plan_times(steps)}
        if self.occupied(zone):
            return self._plan_present(zone, spec, out, lit)
        if not lit:
            return out
        since = self._off_since.get(zone)
        if since is None:
            return {**out, "state": STAYS_ON}
        steps = self._plan_shared(zone, lit, since + self._off_timeout(zone), later=False)
        return {**out, "state": LEAVING if steps else OTHER_ZONE, "next": self._plan_times(steps)}

    def _until(self, clock: str) -> float:
        """Seconds until the local time ``clock``."""
        current = self._local()
        minute = current.hour * 60 + current.minute
        return ((clock_minutes(clock) - minute) % (24 * 60)) * 60 - current.second - current.microsecond / 1e6

    def _plan_present(self, zone: str, spec: dict, out: dict, lit: list[str]) -> dict:
        if not lit:
            if zone in self._lux_hold or self._decision_reason.get(zone) == "average-at-threshold":
                return {**out, "state": BRIGHT}
            if any(self._manual_blocked(lamp) for lamp in spec["lamps"]):
                return {**out, "state": KEPT_OFF}
            return {**out, "state": PRESENT}
        steps: list[tuple[float, dict]] = []
        session = self._night.get(zone)
        free = [lamp for lamp in lit if lamp not in self._wall]
        if session is not None and steps_on(spec) and free:
            for stage in range(session["stage"] + 1, int(spec["step_count"]) + 1):
                at = session["stage_at"] + (stage - session["stage"]) * float(spec.get("step_interval") or 30)
                steps.append((at, {lamp: percent(night_fields(spec, stage)["brightness"]) for lamp in free}))
        last = self._last_motion.get(zone)
        if self._in_night(spec) and last is not None:
            quiet = last + float(spec["night_still"]) * 60
            steps = [step for step in steps if step[0] < quiet] + [(quiet, {lamp: 0 for lamp in lit})]
        after = self._plan_shared(zone, lit, self._off_timeout(zone), later=True)
        leaving = [{"after": round(at), "levels": levels} for at, levels in after]
        return {**out, "state": PRESENT, "next": self._plan_times(steps), "leaving": leaving}

    def _plan_after_hours(self, zone: str, spec: dict, out: dict) -> dict:
        """Outside the hours only lamps that were lit at their end go off, at once and without steps."""
        left = [lamp for lamp in spec["lamps"] if lamp in self._leftover.get(zone, ()) and self.is_on(lamp)]
        left = [lamp for lamp in left if not self._needed_elsewhere(zone, lamp)]
        since = self._off_since.get(zone)
        steps = [] if since is None or not left else [(since + self._off_timeout(zone), {lamp: 0 for lamp in left})]
        return {**out, "state": OUTSIDE_HOURS, "lamps": left, "next": self._plan_times(steps)}

    def _plan_shared(self, zone: str, lamps: list[str], end: float, later: bool) -> list[tuple[float, dict]]:
        """The way to off for every lamp. The zone that lets a shared lamp go last decides how it goes off.

        ``later``: everybody leaves all zones at one moment, times count from there. Otherwise
        somebody may still be in another zone, and a lamp that stays on for them has no steps.
        """
        merged: dict[float, dict] = {}
        for lamp in lamps:
            level = int(self._lamp_light.get(lamp, {}).get("brightness") or 255)
            best: tuple | None = (end, self, self.cfg.zones[zone])
            for mgr in self._peers():
                for other, spec in mgr.cfg.zones.items():
                    if (mgr is self and other == zone) or mgr._stopped or lamp not in spec["lamps"] or not mgr.is_active(other):
                        continue
                    if later:
                        until = mgr._off_timeout(other) if mgr.occupied(other) else None
                    elif mgr.occupied(other) or not mgr._timeout_pending(other):
                        best = None
                        break
                    else:
                        until = mgr._off_since[other] + mgr._off_timeout(other)
                    if until is not None and until > best[0]:
                        best = (until, mgr, spec)
                if best is None:
                    break
            if best is None:
                continue
            for at, levels in self._plan_off(best[2], {lamp: level}, best[0]):
                merged.setdefault(at, {}).update(levels)
        return sorted(merged.items())

    def _plan_off(self, spec: dict, lamps: dict[str, int], at: float) -> list[tuple[float, dict]]:
        return self._plan_dimming(spec, lamps, at) if steps_on(spec) else [(at, {lamp: 0 for lamp in lamps})]

    def _plan_dimming(self, spec: dict, lamps: dict[str, int], at: float, first: int = 1) -> list[tuple[float, dict]]:
        """The steps of the soft off. The first is immediate, off comes one interval after the last."""
        if not lamps:
            return []
        count, every = int(spec.get("step_count") or 0), float(spec.get("step_interval") or 30)
        return [
            (at + (index - 1) * every, {
                lamp: 0 if index > count else percent(dim_level(level, spec, index)) for lamp, level in lamps.items()
            })
            for index in range(first, count + 2)
        ]

    @staticmethod
    def _plan_times(steps: list[tuple[float, dict]]) -> list[dict]:
        return [{"at": _iso(at), "levels": levels} for at, levels in steps]
