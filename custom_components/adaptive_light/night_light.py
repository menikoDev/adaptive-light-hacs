"""Night light and steps: pure rules, no Home Assistant.

Night light: inside its window the zone turns lamps on dim and warm, in the same call.
Steps: at night the light grows brighter while somebody stays; at any hour the lamps
dim step by step before they turn off, so a person can come back in time.
"""
from __future__ import annotations

from .control import in_night_window

# A lamp that comes on this bright at night and was not sent there was powered by a wall switch.
WALL_SWITCH_LEVEL = 250
# Each step up at night makes the light this much cooler.
STEP_KELVIN = 300
STEP_KELVIN_MAX = 6500
# Seconds a step takes to fade, up or down.
TRANSITION_S = 2


def level_from_percent(percent: float) -> int:
    """Percent of full brightness as a 1–255 level. Never 0: 0 would turn the lamp off."""
    return max(1, min(255, round(float(percent) * 255 / 100)))


def night_light_on(spec: dict, hour: int, minute: int) -> bool:
    """The zone uses night light and the local time is inside its window."""
    if spec.get("night_light") is not True:
        return False
    return in_night_window(hour, minute, spec.get("night_light_start") or "", spec.get("night_light_end") or "")


def steps_on(spec: dict) -> bool:
    return spec.get("steps") is True and int(spec.get("step_count") or 0) > 0


def night_fields(spec: dict, stage: int) -> dict:
    """Brightness and color temperature for a night step. Step 0 is the night light itself."""
    stage = max(0, int(stage))
    percent = float(spec.get("night_light_brightness") or 30)
    kelvin = int(spec.get("night_light_color_temp") or 2200)
    if stage:
        percent = min(100.0, percent + stage * float(spec.get("step_percent") or 0))
        kelvin = min(STEP_KELVIN_MAX, kelvin + stage * STEP_KELVIN)
    return {"brightness": level_from_percent(percent), "color_temp_kelvin": kelvin}


def next_stage(spec: dict, stage: int, stage_at: float, now: float, occupied: bool) -> int:
    """One step up per interval, only while somebody is in the zone, never past the count."""
    if not occupied or not steps_on(spec):
        return stage
    if stage >= int(spec["step_count"]):
        return stage
    if now - stage_at < float(spec.get("step_interval") or 30):
        return stage
    return stage + 1


def dim_level(start: int, spec: dict, index: int) -> int:
    """Brightness for dimming step ``index`` (1 = first), from the level the lamp had. Never below 1.

    A step is ``step_percent`` of full brightness, but never more than an even share of the
    level the lamp had: a lamp at 20 % used to go almost dark on the first step.
    """
    percent = index * float(spec.get("step_percent") or 0) * 255 / 100
    share = int(start) * index / (int(spec.get("step_count") or 0) + 1)
    drop = min(percent, share)
    return max(1, round(int(start) - drop))


def dim_index(started: float, now: float, spec: dict) -> int:
    """Dimming step due now. The first is immediate. ``step_count + 1`` means turn off."""
    interval = float(spec.get("step_interval") or 30)
    return int((now - started) // interval) + 1


def wall_switch(old, new) -> bool:
    """A lamp that came on, or jumped, to full brightness. Power-on level 254 reports as 254 or 255."""
    if getattr(new, "state", None) != "on":
        return False
    level = _level(new)
    if level is None or level < WALL_SWITCH_LEVEL:
        return False
    if old is None or getattr(old, "state", None) != "on":
        return True
    before = _level(old)
    return before is None or before < WALL_SWITCH_LEVEL


def _level(state) -> int | None:
    value = (getattr(state, "attributes", None) or {}).get("brightness")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)
