"""A color or brightness a person chose by hand on a lamp the zone holds."""
from __future__ import annotations

from .light import _COLOR_KEYS, _adaptive_lighting_context, _color_matches, _held_part, _light_close

# A lamp report this soon after the zone's own command is the lamp settling, not a hand change.
MANUAL_GUARD_S = 3.0


class ManualColorMixin:
    """Keeps, remembers, and forgets hand choices. Used by the manager."""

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
        if zone in self._soft or entity in self._wall:
            return
        held = self._zone_fields(zone)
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
        if zone in self._soft or entity in self._wall:
            return
        fields = self._held_for(zone, entity, self._zone_fields(zone))
        if not fields or _color_matches(self.hass, entity, fields):
            return
        if _light_close(self.hass.states.get(entity), fields):
            return
        last = self._hold_sent.get(entity)
        if last is not None and self.now() - last < 1:
            return
        self._hold_sent[entity] = self.now()
        await self.apply(zone)
