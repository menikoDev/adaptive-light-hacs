from __future__ import annotations

from homeassistant.components.switch import SwitchEntity

from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN
from .entity import AdaptiveEntity, zone_device
from .lamp_choice import LastLampError

IN_USE = "_in_use"


async def async_setup_entry(hass, entry, async_add_entities):
    mgr = hass.data[DOMAIN][entry.entry_id]
    # A lamp chosen in another zone already has its switch there.
    taken = {lamp for peer in mgr._peers() if peer is not mgr for _zone, lamp in peer.choice_lamps()}
    lamps = [LampInUse(mgr, zone, lamp) for zone, lamp in mgr.choice_lamps() if lamp not in taken]
    _forget_old_lamps(hass, entry, {item.unique_id for item in lamps})
    async_add_entities([ZoneEnabled(mgr, zone) for zone in mgr.cfg.zone_order] + lamps)


def _forget_old_lamps(hass, entry, keep: set[str]) -> None:
    """Remove the switches of lamps that are no longer chosen here."""
    registry = er.async_get(hass)
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if item.domain == "switch" and item.unique_id.endswith(IN_USE) and item.unique_id not in keep:
            registry.async_remove(item.entity_id)


class ZoneEnabled(AdaptiveEntity, SwitchEntity):
    """Pause the zone. While off, presence does not turn its lamps on or off."""

    _attr_icon = "mdi:light-switch"

    def __init__(self, mgr, zone: str) -> None:
        name = mgr.cfg.zones[zone]["name"]
        super().__init__(mgr, "switch", f"{zone}_enabled", f"{name} enabled", zone_device(mgr, zone))
        self._zone = zone

    @property
    def is_on(self) -> bool:
        return self.mgr.enabled.get(self._zone, True)

    async def async_turn_on(self, **kwargs) -> None:
        self.mgr.set_enabled(self._zone, True)
        await self.mgr.apply(self._zone)
        self.mgr._arm(self._zone)

    async def async_turn_off(self, **kwargs) -> None:
        self.mgr.set_enabled(self._zone, False)
        self.mgr.cancel_timer(self._zone)
        await self.mgr.apply(self._zone)
        self.mgr._notify()


class LampInUse(AdaptiveEntity, SwitchEntity):
    """Off: the lamp goes off and no zone turns it on. The attribute ``lamp`` lets automations respect the choice."""

    _attr_icon = "mdi:lightbulb-group"

    def __init__(self, mgr, zone: str, lamp: str) -> None:
        state = mgr.hass.states.get(lamp)
        name = (state.attributes.get("friendly_name") if state else None) or lamp.split(".", 1)[1].replace("_", " ").capitalize()
        super().__init__(mgr, "switch", f"{lamp.split('.', 1)[1]}{IN_USE}", f"{name} in use", zone_device(mgr, zone))
        self._zone = zone
        self._lamp = lamp
        self._attr_extra_state_attributes = {"lamp": lamp}

    @property
    def is_on(self) -> bool:
        return self.mgr.in_use(self._lamp)

    async def async_turn_on(self, **kwargs) -> None:
        await self.mgr.set_in_use(self._zone, self._lamp, True)

    async def async_turn_off(self, **kwargs) -> None:
        try:
            await self.mgr.set_in_use(self._zone, self._lamp, False)
        except LastLampError as err:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="last_lamp") from err
