"""Keep a zone's saved entities in step with renames, and find the ones that are gone.

A zone stores entity ids. When someone renames a sensor in Home Assistant the old
id disappears and the zone keeps watching nothing, without any error. This module
holds the plain logic: rewrite an id everywhere in the saved config, and list the
saved ids that no longer exist.
"""
from __future__ import annotations

from typing import Any, Callable

# Zone fields that hold entity ids, in the order the settings form shows them.
ZONE_FIELDS = ("lamps", "presence", "door", "lux")
AWAY_FIELDS = ("home", "rooms", "bedroom", "passage", "plant_lamps", "door")


def rename(raw: Any, old: str, new: str) -> tuple[Any, bool]:
    """Return a copy of the saved config with ``old`` replaced by ``new``, and whether anything changed."""
    changed = False

    def walk(value: Any) -> Any:
        nonlocal changed
        if isinstance(value, str):
            if value == old:
                changed = True
                return new
            return value
        if isinstance(value, list):
            return [walk(item) for item in value]
        if isinstance(value, dict):
            return {key: walk(item) for key, item in value.items()}
        return value

    out = walk(raw)
    return out, changed


def _ids(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str) and item]
    return []


def missing(raw: Any, exists: Callable[[str], bool]) -> list[tuple[str, str, str]]:
    """Saved entity ids that do not exist, as (zone name, field, entity id)."""
    out: list[tuple[str, str, str]] = []
    if not isinstance(raw, dict):
        return out
    for zone in raw.get("zones") or []:
        if not isinstance(zone, dict):
            continue
        name = zone.get("name") or zone.get("key") or "?"
        for field in ZONE_FIELDS:
            for entity in _ids(zone.get(field)):
                if not exists(entity):
                    out.append((str(name), field, entity))
    outdoor = raw.get("outdoor")
    if isinstance(outdoor, dict):
        for field, value in outdoor.items():
            for entity in _ids(value):
                if "." in entity and entity.split(".", 1)[0] == "sensor" and not exists(entity):
                    out.append(("outdoor", str(field), entity))
    away = raw.get("away")
    if isinstance(away, dict):
        for field in AWAY_FIELDS:
            for entity in _ids(away.get(field)):
                if not exists(entity) and all(item[2] != entity for item in out):
                    out.append(("away", field, entity))
    return out


def describe(items: list[tuple[str, str, str]]) -> str:
    """One line per lost entity, for the repair message."""
    return "\n".join(f"- {zone}, {field}: `{entity}`" for zone, field, entity in items)
