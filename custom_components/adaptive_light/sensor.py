from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import LIGHT_LUX

from .const import DOMAIN
from .entity import AdaptiveEntity, zone_device
from .last_change import OPTIONS


async def async_setup_entry(hass, entry, async_add_entities):
    mgr = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([kind(mgr, zone) for zone in mgr.cfg.zone_order for kind in (ZoneEstimate, ZoneLastChange)])


class ZoneEstimate(AdaptiveEntity, SensorEntity):
    """The zone's light estimate in lux. One source, never a sum."""

    _attr_device_class = SensorDeviceClass.ILLUMINANCE
    _attr_native_unit_of_measurement = LIGHT_LUX
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    def __init__(self, mgr, zone: str) -> None:
        super().__init__(mgr, "sensor", f"{zone}_estimate", None, zone_device(mgr, zone))
        self._attr_has_entity_name = True
        self._attr_translation_key = "estimate"
        self._attr_name = None
        self._zone = zone

    @property
    def native_value(self) -> float | None:
        return self.mgr.estimate(self._zone)

    @property
    def extra_state_attributes(self) -> dict:
        """The threshold stands next to the value, so a chart can draw both."""
        spec = self.mgr.cfg.zones.get(self._zone) or {}
        return {"threshold": spec.get("threshold") or 0}


class ZoneLastChange(AdaptiveEntity, SensorEntity):
    """Why a lamp of the zone went on or off last. ``turned`` and ``lamps`` tell what happened."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = OPTIONS
    _attr_icon = "mdi:lightbulb-question"

    def __init__(self, mgr, zone: str) -> None:
        super().__init__(mgr, "sensor", f"{zone}_last_change", None, zone_device(mgr, zone))
        self._attr_has_entity_name = True
        self._attr_translation_key = "last_change"
        del self._attr_name
        self._zone = zone

    @property
    def native_value(self) -> str | None:
        return (self.mgr.last_change.get(self._zone) or {}).get("reason")

    @property
    def extra_state_attributes(self) -> dict:
        spec = self.mgr.cfg.zones.get(self._zone) or {}
        change = self.mgr.last_change.get(self._zone) or {}
        return {"zone_lamps": list(spec.get("lamps") or []), **{key: change.get(key) for key in ("turned", "lamps", "at")}}
