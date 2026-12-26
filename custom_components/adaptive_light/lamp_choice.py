"""Choose which lamps of a zone are in use. A lamp left out stays off in every zone that lists it."""
from __future__ import annotations

from .night_light import TRANSITION_S


class LastLampError(Exception):
    """The last lamp in use cannot be left out."""


class LampChoiceMixin:
    """One switch per lamp for a zone with the choice on. Used by the manager.

    The choice sits on the shared bus, so every zone respects it, also while the entry
    that holds the switches reloads. Each manager saves the lamps it left out itself.
    """

    def _bus_left_out(self) -> set[str]:
        return self._bus().setdefault("left_out", set())

    def choice_lamps(self) -> list[tuple[str, str]]:
        """(zone, lamp) for every lamp that gets a switch here. One lamp has one switch, even in two zones."""
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        for zone, spec in self.cfg.zones.items():
            if spec.get("lamp_choice") is not True or len(spec["lamps"]) < 2:
                continue
            for lamp in spec["lamps"]:
                if lamp not in seen:
                    seen.add(lamp)
                    out.append((zone, lamp))
        return out

    def in_use(self, lamp: str) -> bool:
        return lamp not in self._bus_left_out()

    def load_choice(self, saved: set[str]) -> None:
        """Take the saved choice. A zone with every lamp left out, or a lamp that is no longer chosen here, starts clean."""
        zones: dict[str, list[str]] = {}
        for zone, lamp in self.choice_lamps():
            zones.setdefault(zone, []).append(lamp)
        self.left_out = {
            lamp for lamps in zones.values() if any(item not in saved for item in lamps)
            for lamp in lamps if lamp in saved
        }
        shared = self._bus_left_out()
        shared.difference_update(saved | {lamp for lamps in zones.values() for lamp in lamps})
        shared.update(self.left_out)

    def rename_choice(self, old: str, new: str) -> None:
        """A renamed lamp keeps its place in the choice."""
        if old in self.left_out:
            self.left_out = (self.left_out - {old}) | {new}
            shared = self._bus_left_out()
            shared.discard(old)
            shared.add(new)
            self.save()

    async def set_in_use(self, zone: str, lamp: str, use: bool) -> None:
        spec = self.cfg.zones.get(zone)
        if spec is None or lamp not in spec["lamps"] or self.in_use(lamp) == use:
            return
        others = [item for item in spec["lamps"] if item != lamp]
        if not use:
            if not any(self.in_use(item) for item in others):
                raise LastLampError(lamp)
            self.left_out.add(lamp)
            self._bus_left_out().add(lamp)
            self._emit(zone, lamp, "in-use", "left-out", "lamp-choice")
            self.save()
            await self._set_lamps(zone, [lamp], "off", "lamp-choice", owned=False)
            self._notify()
            return
        self.left_out.discard(lamp)
        self._bus_left_out().discard(lamp)
        # Off because it was left out, not because somebody switched it off by hand.
        self._share_manual(lamp, False)
        self._emit(zone, lamp, "left-out", "in-use", "lamp-choice")
        self.save()
        for mgr in self._peers():
            if mgr._stopped:
                continue
            for name, other in mgr.cfg.zones.items():
                if lamp in other["lamps"]:
                    await mgr.apply(name)
        lit = [item for item in others if self.is_on(item) and self.in_use(item)]
        if lit and not self.is_on(lamp):
            await self._join(zone, lamp, lit[0])
        self._notify()

    async def _join(self, zone: str, lamp: str, lit: str) -> None:
        """The room is lit: the lamp comes back with the light of a lamp that is on."""
        fields = {**self._light_for_turn(lit), "transition": TRANSITION_S}
        self._emit(zone, lamp, "off", "on", "lamp-choice", **self._service_facts(zone, lamp, "on", fields))
        for mgr in self._peers():
            if lamp in mgr._lamps:
                mgr._expect[lamp] = "on"
        self._sent_at[lamp] = self.now()
        self._sent_level[lamp] = (self.now(), fields.get("brightness"))
        context = self._own_context()
        kwargs = {"context": context} if context is not None else {}
        await self.hass.services.async_call("light", "turn_on", {"entity_id": [lamp], **fields}, **kwargs)

    async def _drop_left_out(self, lamps: list[str]) -> None:
        """Switch off lamps that came on without anybody choosing them: at start, or when the power came back."""
        for zone, lamp in self.choice_lamps():
            if lamp in lamps and lamp in self.left_out:
                await self._set_lamps(zone, [lamp], "off", "lamp-choice", owned=False)
