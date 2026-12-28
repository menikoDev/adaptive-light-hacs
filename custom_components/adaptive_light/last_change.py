"""Why a lamp of the zone went on or off last. The sensor shows it, the history of the sensor keeps the rest."""
from __future__ import annotations

from datetime import datetime, timezone

# The reasons of the zone's own commands, in the words of the sensor.
WORDS = {
    "presence": "presence",
    "average-below": "dark",
    "save-recheck": "settings",
    "night-step": "presence",
    "timeout": "nobody",
    "soft-off": "nobody",
    "hand-back": "nobody",
    "average-above": "bright",
    "night-mode": "night_mode",
    "hours-ended": "hours_ended",
    "lamp-choice": "lamp_choice",
    "plant": "plant",
    "away": "away",
}
BY_HAND = "by_hand"
POWER = "power"
KEPT_OFF = "kept_off"
OPTIONS = sorted({*WORDS.values(), BY_HAND, POWER, KEPT_OFF})


class LastChangeMixin:
    """Keeps the last change of a lamp for every zone. Used by the manager."""

    def _init_last_change(self) -> None:
        self.last_change: dict[str, dict] = {}

    def _note_change(self, zone: str, lamps: list[str], turned: str, reason: str) -> None:
        if not lamps or zone not in self.cfg.zones:
            return
        self.last_change[zone] = {
            "reason": reason,
            "turned": turned,
            "lamps": list(lamps),
            # Two equal changes in a row are still two records in the history.
            "at": datetime.fromtimestamp(self.now(), tz=timezone.utc).isoformat(timespec="milliseconds"),
        }
        self._notify()

    def _note_command(self, zone: str, lamps: list[str], want: str, reason: str) -> None:
        """The zone switches these lamps. A lamp without power is not switched by anybody."""
        self._note_change(zone, lamps, want, WORDS.get(reason, "settings"))

    def _note_outside(self, entity: str, old, new, caused: bool | None) -> None:
        """A lamp changed and no zone asked for that: a person, an app or another automation did.

        Must run before the expected state is used up. Every entry with this lamp gets the same
        event, so the first answer is kept on the shared bus for the others.
        """
        was, now = getattr(old, "state", None), getattr(new, "state", None)
        if now not in ("on", "off") or was == now:
            return
        seen = self._bus().setdefault("outside", {})
        known = seen.get(entity)
        if known is None or known[0] is not new:
            ours = bool(caused) or any(mgr._expect.get(entity) == now for mgr in self._peers())
            known = seen[entity] = (new, not ours)
        if not known[1]:
            return
        if was in ("on", "off"):
            reason = BY_HAND
        elif now == "on" and was is not None:
            reason = POWER
        else:
            return
        for zone, spec in self.cfg.zones.items():
            if entity in spec["lamps"]:
                self._note_change(zone, [entity], now, reason)
