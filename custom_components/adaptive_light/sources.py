"""Lux readings: a zone sensor, or the outdoor radiation shared by every zone."""
from __future__ import annotations

from .const import DOMAIN
from .model import outdoor_block


def _reading(hass, entity: str) -> float | None:
    if not entity:
        return None
    state = hass.states.get(entity)
    raw = getattr(state, "state", None) if state is not None else None
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None
    if isinstance(raw, str) and raw.strip().lower() in ("", "unknown", "unavailable", "none", "on", "off"):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def controller_outdoor(hass) -> tuple[str, float]:
    """Radiation sensor and factor shared by every zone. Tests may set hass.outdoor."""
    direct = getattr(hass, "outdoor", None)
    if isinstance(direct, dict):
        block = outdoor_block(direct)
        return block["radiation"], float(block["factor"])
    getter = getattr(getattr(hass, "config_entries", None), "async_entries", None)
    if not callable(getter):
        return "", 0.6
    radiation, factor = "", 0.6
    try:
        found = getter(DOMAIN)
    except Exception:
        return "", 0.6
    for entry in found or []:
        options = getattr(entry, "options", None) or {}
        data = getattr(entry, "data", None) or {}
        raw = options.get("config") if isinstance(options, dict) else None
        if not isinstance(raw, dict) and isinstance(data, dict):
            raw = data.get("config")
        if not isinstance(raw, dict) or not isinstance(raw.get("outdoor"), dict):
            continue
        block = outdoor_block(raw["outdoor"])
        radiation, factor = block["radiation"], float(block["factor"])
    return radiation, factor
