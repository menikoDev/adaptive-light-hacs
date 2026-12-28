"""Entries that list the same lamp: who owns it, and the hand-off mark they share."""
from __future__ import annotations

from .bus import shared_bus
from .const import DOMAIN
from .light import _has_color


class SharingMixin:
    """Ownership across every loaded zone manager. Used by the manager."""

    def _bus(self) -> dict:
        return shared_bus(self.hass)

    def _peers(self) -> list["SharingMixin"]:
        peers: list[SharingMixin] = []
        data = getattr(self.hass, "data", None)
        if isinstance(data, dict):
            bucket = data.get(DOMAIN)
            if isinstance(bucket, dict):
                for mgr in bucket.values():
                    if isinstance(mgr, SharingMixin):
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

    def _away_holds(self, lamp: str) -> bool:
        """The away light plays with this lamp now."""
        away = self._bus().get("away")
        return away is not None and away.holds(lamp)

    def away_zone(self, zone: str) -> bool:
        """A zone with such a lamp rests as a whole."""
        return any(self._away_holds(lamp) for lamp in self.cfg.zones[zone]["lamps"])

    def _owner_of(self, lamp: str):
        plant = self._plant_owner(lamp)
        if plant is not None:
            return plant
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
        if not active:
            # The zone that let the lamp go last also finishes with it, with its own steps.
            last = self._bus()["owners"].get(lamp)
            for _rank, zone, mgr, _active in rows:
                if last == (id(mgr), zone):
                    return mgr, zone
        pool = active or rows
        pool.sort(key=lambda row: (-row[0], row[1]))
        _rank, zone, mgr, _active = pool[0]
        return mgr, zone

    def _zone_light(self, ident) -> dict:
        """What the zone named by a bus owner id sends with turn_on, or nothing."""
        if not isinstance(ident, tuple) or len(ident) != 2:
            return {}
        mgr_id, zone = ident
        for mgr in self._peers():
            if id(mgr) == mgr_id and zone in mgr.cfg.zones:
                return mgr._zone_fields(zone)
        return {}

    def _owns(self, zone: str, lamp: str) -> bool:
        found = self._owner_of(lamp)
        return found is not None and found[0] is self and found[1] == zone

    def _left_lit(self, zone: str) -> bool:
        """The zone has timed out and owns a lamp that nobody has turned off.

        Another zone was still waiting a moment ago, when this one checked, and is done by now.
        """
        return zone in self._released and zone in self.cfg.zones and not self.is_active(zone) and any(
            self.is_on(lamp) and self._expect.get(lamp) != "off" and self._owns(zone, lamp)
            for lamp in self.cfg.zones[zone]["lamps"]
        )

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
                and _has_color(self._zone_light(prev))
                and not _has_color(found[0]._zone_fields(found[1]))
            ):
                await self._mark_adaptive_lighting([lamp], False)
            if found is None or (found[0] is self and found[1] == zone):
                continue
            if found[0] is self:
                self._again.add(found[1])
            else:
                await found[0].apply(found[1])
