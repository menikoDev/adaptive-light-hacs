from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import LIGHT_LUX

from .const import DOMAIN
from .entity import AdaptiveEntity, zone_device
from .last_change import OPTIONS
from .plan import OPTIONS as PLAN_OPTIONS


async def async_setup_entry(hass, entry, async_add_entities):
    mgr = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([kind(mgr, zone) for zone in mgr.cfg.zone_order for kind in (ZoneEstimate, ZoneLastChange, ZonePlan)])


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


class ZonePlan(AdaptiveEntity, SensorEntity):
    """What happens to the lamps of the zone next: ``next`` with times, ``leaving`` for after everybody left."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = PLAN_OPTIONS
    _attr_icon = "mdi:lightbulb-auto"
    # They change with every step and every brightness, the history needs only the state.
    _unrecorded_attributes = frozenset({"zone_lamps", "lamps", "next", "leaving"})

    def __init__(self, mgr, zone: str) -> None:
        super().__init__(mgr, "sensor", f"{zone}_plan", None, zone_device(mgr, zone))
        self._attr_has_entity_name = True
        self._attr_translation_key = "plan"
        del self._attr_name
        self._zone = zone

    @property
    def native_value(self) -> str | None:
        return self.mgr.plan(self._zone)["state"] if self._zone in self.mgr.cfg.zones else None

    @property
    def extra_state_attributes(self) -> dict:
        if self._zone not in self.mgr.cfg.zones:
            return {}
        plan = self.mgr.plan(self._zone)
        return {
            "zone_lamps": list(self.mgr.cfg.zones[self._zone]["lamps"]),
            **{key: plan[key] for key in ("lamps", "next", "leaving")},
        }
