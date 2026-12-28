from __future__ import annotations

from homeassistant.components.switch import SwitchEntity

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN
from .entity import AdaptiveEntity, zone_device
from .lamp_choice import LastLampError

IN_USE = "_in_use"
PLANT = "_plant_light"


async def async_setup_entry(hass, entry, async_add_entities):
    mgr = hass.data[DOMAIN][entry.entry_id]
    # A lamp chosen in another zone already has its switch there.
    taken = {lamp for peer in mgr._peers() if peer is not mgr for _zone, lamp in peer.choice_lamps()}
    lamps = [LampInUse(mgr, zone, lamp) for zone, lamp in mgr.choice_lamps() if lamp not in taken]
    plants = [PlantLight(mgr, zone) for zone in mgr.plant_zones()]
    _forget_old(hass, entry, {item.unique_id for item in lamps + plants})
    async_add_entities([ZoneEnabled(mgr, zone) for zone in mgr.cfg.zone_order] + plants + lamps + ([AwaySwitch(mgr)] if mgr.away is not None else []))


def _forget_old(hass, entry, keep: set[str]) -> None:
    """Remove the switches of lamps that are no longer chosen here, and of a plant light that is switched off in the settings."""
    registry = er.async_get(hass)
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if item.domain == "switch" and item.unique_id.endswith((IN_USE, PLANT)) and item.unique_id not in keep:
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


class PlantLight(AdaptiveEntity, SwitchEntity):
    """On: the lamps of the zone shine for a plant inside the plant hours."""

    _attr_icon = "mdi:flower"

    def __init__(self, mgr, zone: str) -> None:
        super().__init__(mgr, "switch", f"{zone}{PLANT}", None, zone_device(mgr, zone))
        self._attr_has_entity_name = True
        self._attr_translation_key = "plant_light"
        del self._attr_name
        self._zone = zone

    @property
    def is_on(self) -> bool:
        return self._zone in self.mgr.plant_on

    @property
    def extra_state_attributes(self) -> dict:
        spec = self.mgr.cfg.zones.get(self._zone) or {}
        return {
            "shining": self.mgr.plant_now(self._zone), "lamps": list(spec.get("lamps") or []),
            "start": spec.get("plant_start"), "end": spec.get("plant_end"),
        }

    async def async_turn_on(self, **kwargs) -> None:
        await self.mgr.set_plant(self._zone, True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.mgr.set_plant(self._zone, False)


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


class AwaySwitch(AdaptiveEntity, SwitchEntity, RestoreEntity):
    """On: with nobody at home the lamps live an evening of their own."""

    _attr_icon = "mdi:home-lightbulb"
    # They change all evening long, the history needs only the state.
    _unrecorded_attributes = frozenset({"lamp", "until", "tonight"})

    def __init__(self, mgr) -> None:
        super().__init__(mgr, "switch", "away_light", None, DeviceInfo(
            identifiers={(DOMAIN, "away_light")}, name="Adaptive Light: Away Light", manufacturer="Adaptive Light", model="Away Light",
        ))
        # Its name is the name of the device.
        self._attr_has_entity_name = True

    @property
    def is_on(self) -> bool:
        return self.mgr.away.on

    @property
    def extra_state_attributes(self) -> dict:
        away = self.mgr.away
        steps = away.evening()
        now = away.now()
        until = next((end for start, end, _lamp in steps if start <= now < end), None) if away.active else None
        return {
            "active": away.active, "lamp": away.lamp, "until": until and until.isoformat(timespec="seconds"),
            "tonight": [steps[0][0].isoformat(timespec="minutes"), steps[-1][1].isoformat(timespec="minutes")] if steps else [],
            "lamps": away.lamps, "missing": away.missing(), "enough": away.enough(),
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        away = self.mgr.away
        self.async_on_remove(away.add_listener(self.async_write_ha_state))
        last = await self.async_get_last_state()
        if last is not None:
            away.on = last.state == "on"
            away.unfinished = last.attributes.get("active") is True
        await away.async_start()

    async def async_turn_on(self, **kwargs) -> None:
        await self.mgr.away.async_set(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.mgr.away.async_set(False)
