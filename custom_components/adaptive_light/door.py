"""Somebody behind a closed door is still there, also when no sensor sees them.

A room with one door: the door closes, and after that a presence sensor sees somebody.
Nobody can leave without opening the door, so the zone stays occupied until it opens.
Whoever closes the door from outside is seen for a moment longer by a slow sensor.
So only a sensor that turns on after the closing counts, or one that is still on
``DOOR_SETTLE`` seconds after it.
"""
from __future__ import annotations

# Many motion sensors stay on for a minute after the last movement, so it is a little more than that.
DOOR_SETTLE = 70
# After this long without any sign the zone lets go: a cat locked in, or a door sensor that missed the opening.
DOOR_LIMIT = 3600


class DoorMixin:
    def _init_door(self) -> None:
        # Per zone: when the door closed, and when somebody was last seen behind it.
        self._door_closed: dict[str, float] = {}
        self._inside: dict[str, float] = {}
        self._door_seen: dict[str, bool] = {}

    def _door_shut(self, zone: str) -> bool:
        """A door contact is ``off`` when closed. No data is not a closed door."""
        door = self.cfg.zones[zone].get("door")
        state = self.hass.states.get(door) if door else None
        return state is not None and state.state == "off"

    def _track_door(self, zone: str) -> None:
        """Bring the door memory up to date. Called at the start of every apply."""
        if not self._door_shut(zone):
            self._door_closed.pop(zone, None)
            self._inside.pop(zone, None)
            self._door_seen.pop(zone, None)
            return
        now, seen = self.now(), self.sensed(zone)
        if zone not in self._door_closed:
            self._door_closed[zone] = now
        elif seen and (self._door_seen.get(zone) is False or now - self._door_closed[zone] >= DOOR_SETTLE):
            self._inside[zone] = now
        elif self._door_seen.get(zone) and zone in self._inside:
            # The sensor has just gone off: they were seen until now.
            self._inside[zone] = now
        self._door_seen[zone] = seen

    def behind_door(self, zone: str) -> bool:
        """Somebody was seen behind the closed door, and the limit has not passed."""
        since = self._inside.get(zone)
        return since is not None and self._door_shut(zone) and self.now() - since < DOOR_LIMIT

    def _door_delay(self, zone: str) -> list[float]:
        """Seconds until the door memory can change by itself."""
        out = []
        if self.behind_door(zone) and not self.sensed(zone):
            out.append(DOOR_LIMIT - (self.now() - self._inside[zone]))
        closed = self._door_closed.get(zone)
        if closed is not None and zone not in self._inside and self.sensed(zone):
            out.append(DOOR_SETTLE - (self.now() - closed))
        return out
