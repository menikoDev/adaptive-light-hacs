"""What every entry of this integration shares on one Home Assistant instance."""
from __future__ import annotations


def shared_bus(hass) -> dict:
    bus = getattr(hass, "_adaptive_light_bus", None)
    if not isinstance(bus, dict):
        bus = {"contexts": set(), "owners": {}, "signals": {}}
        setattr(hass, "_adaptive_light_bus", bus)
    return bus


def own_context(hass):
    """A context every zone recognises as ours. None outside Home Assistant."""
    try:
        from homeassistant.core import Context
    except ImportError:
        return None
    context = Context()
    shared_bus(hass)["contexts"].add(context.id)
    return context
