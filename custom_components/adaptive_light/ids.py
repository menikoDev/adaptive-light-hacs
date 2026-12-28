"""Entity ids the integration creates."""
from __future__ import annotations

from .model import Config


def expected_entities(cfg: Config) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {"binary_sensor": [], "switch": [], "sensor": []}
    for zone in cfg.zone_order:
        out["binary_sensor"].append(f"binary_sensor.{zone}_occupied")
        out["switch"].append(f"switch.{zone}_enabled")
        out["sensor"].append(f"sensor.{zone}_estimate")
        out["sensor"].append(f"sensor.{zone}_last_change")
    for zone, spec in cfg.zones.items():
        if spec.get("plant") is True:
            out["switch"].append(f"switch.{zone}_plant_light")
        if spec.get("lamp_choice") is True and len(spec["lamps"]) > 1:
            out["switch"].extend(f"switch.{lamp.split('.', 1)[1]}_in_use" for lamp in spec["lamps"])
    return out
