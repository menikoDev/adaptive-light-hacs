"""Configuration: zones only.

A zone has a name, one or more lamps, one or more presence sensors, and an off timeout
in seconds. Night mode is optional: during its window, the still period with no
presence-sensor change turns the lamps off even if a sensor stays on. Night light, also
optional, turns lamps on dim and warm inside its own window. Steps brighten the night light
while somebody stays, and dim the lamps before they turn off. Older shapes are dropped.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .away import AWAY_BRIGHTNESS, AWAY_FROM, AWAY_UNTIL
from .plant import PLANT_BRIGHTNESS, PLANT_COLOR_TEMP, PLANT_END, PLANT_START

CONFIG_VERSION = 5
KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")


# What can tell that somebody is at home: on, home, or more than zero.
AWAY_HOME = ("input_boolean", "binary_sensor", "person", "group", "zone")


def empty_config() -> dict:
    return {"version": CONFIG_VERSION, "zones": []}


class ConfigError(ValueError):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail = code, detail


def _priority(value: Any) -> int:
    """Missing, empty, and negative priorities are 0. Higher numbers win."""
    if value in (None, ""):
        return 0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if isinstance(value, float) and not value.is_integer():
        return 0
    number = int(value)
    return number if number > 0 else 0


def rgb_channels(red: Any, green: Any, blue: Any) -> list[int] | str | None:
    """'' when every box is empty. A filled box makes the empty ones 0. None when a box is not 0–255."""
    raw = (red, green, blue)
    if all(part in (None, "") for part in raw):
        return ""
    out: list[int] = []
    for part in raw:
        if part in (None, ""):
            out.append(0)
            continue
        if isinstance(part, bool) or not isinstance(part, (int, float)):
            return None
        if isinstance(part, float) and not part.is_integer():
            return None
        number = int(part)
        if number < 0 or number > 255:
            return None
        out.append(number)
    return out


def _color(value: Any) -> str | list[int]:
    """Empty when the zone does not choose a color. A name or an RGB triple otherwise."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)) and len(value) == 3 and not any(isinstance(part, bool) for part in value):
        rgb: list[int] = []
        for part in value:
            if isinstance(part, bool) or not isinstance(part, (int, float)):
                return ""
            if isinstance(part, float) and not part.is_integer():
                return ""
            number = int(part)
            if number < 0 or number > 255:
                return ""
            rgb.append(number)
        return rgb
    return ""


def _color_temp(value: Any) -> int | None:
    """Unset when the zone does not choose a color temperature. Kelvin otherwise, 1000–10000."""
    if value in (None, ""):
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    number = int(value)
    if number < 1000 or number > 10000:
        return None
    return number


def _brightness(value: Any) -> int | None:
    """Unset when the zone does not choose a brightness. Otherwise 0–255."""
    if value in (None, ""):
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    number = int(value)
    if number < 0 or number > 255:
        return None
    return number


def _window(value: Any) -> int:
    """Minutes of lux history. Missing, empty, or not a positive number is 10."""
    number = _timeout(value)
    if number is None or number < 1:
        return 10
    return number


def _timeout(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    number = int(value)
    if number < 0:
        return None
    return number


def _open_clock(value: Any) -> str:
    """A clock the user left empty. Empty and invalid both mean no limit."""
    if not isinstance(value, str) or not value.strip():
        return ""
    return _clock(value, "")


_WINDOW_TEXT = re.compile(r"^(\d{1,2}:\d{2})\s*[-–—]\s*(\d{1,2}:\d{2})$")


def parse_window_text(value: Any) -> dict | None:
    """``HH:MM-HH:MM``. Equal clocks are not a window."""
    if not isinstance(value, str):
        return None
    match = _WINDOW_TEXT.match(value.strip())
    if match is None:
        return None
    start = _clock(match.group(1), "")
    end = _clock(match.group(2), "")
    if not start or not end or start == end:
        return None
    return {"start": start, "end": end}


def _window_item(item: Any) -> dict | None:
    if isinstance(item, str):
        return parse_window_text(item)
    if isinstance(item, dict):
        start = _open_clock(item.get("start"))
        end = _open_clock(item.get("end"))
        if start and end and start != end:
            return {"start": start, "end": end}
    return None


WINDOW_SLOTS = 8


def sort_windows(windows: list[dict]) -> list[dict]:
    """Earliest start first. ``HH:MM`` sorts in time order, so an overnight window follows its start."""
    return sorted(windows, key=lambda window: (window.get("start") or "", window.get("end") or ""))


def _pair_clock(value: Any) -> str | None:
    """A From or To field. Empty is ``''``. Invalid is None. Seconds from a time picker are ignored."""
    if value in (None, ""):
        return ""
    if not isinstance(value, str):
        return None
    clock = _clock(value.strip(), "")
    if not clock:
        return None
    return clock


def windows_from_numbered(pairs: list[tuple[int, Any, Any]]) -> tuple[list[dict], int | None]:
    """From/To pairs from Group 1, Group 2, and so on.

    Both empty skips that group. One side, or equal times, is not a window: the group number is returned.
    The kept windows are sorted by start.
    """
    out: list[dict] = []
    for number, start_raw, end_raw in pairs:
        start = _pair_clock(start_raw)
        end = _pair_clock(end_raw)
        if start is None or end is None or bool(start) != bool(end) or (start and start == end):
            return [], number
        if not start and not end:
            continue
        window = {"start": start, "end": end}
        if window not in out:
            out.append(window)
    return sort_windows(out), None


def collect_windows(value: Any) -> list[dict]:
    """Keep well-formed windows and drop the rest. Order stays, duplicates go."""
    if isinstance(value, str):
        value = [part.strip() for part in re.split(r"[\n,]", value) if part.strip()]
    if not isinstance(value, list):
        return []
    out: list[dict] = []
    for item in value:
        window = _window_item(item)
        if window and window not in out:
            out.append(window)
    return out


def windows_input(value: Any) -> tuple[list[dict], bool]:
    """Parse a form value. ``([], False)`` is an empty list. ``([], True)`` is not a window."""
    if value in (None, "", []):
        return [], False
    if isinstance(value, str):
        parts = [part.strip() for part in re.split(r"[\n,]", value) if part.strip()]
        if not parts:
            return [], False
        value = parts
    if not isinstance(value, list):
        return [], True
    out: list[dict] = []
    for item in value:
        window = _window_item(item)
        if window is None:
            return [], True
        if window not in out:
            out.append(window)
    return sort_windows(out), False


def zone_windows(raw: dict) -> list[dict]:
    """The saved list. A missing list still reads the old From/Until pair. An empty list stays empty."""
    if not isinstance(raw, dict):
        return []
    if "active_windows" in raw:
        return sort_windows(collect_windows(raw.get("active_windows")))
    start = _open_clock(raw.get("active_start"))
    end = _open_clock(raw.get("active_end"))
    if start and end and start != end:
        return [{"start": start, "end": end}]
    return []


def _clock(value: Any, default: str) -> str:
    if not isinstance(value, str):
        return default
    parts = value.strip().split(":")
    if len(parts) < 2:
        return default
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        return default
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return default
    return f"{hour:02d}:{minute:02d}"


def _factor(value: Any, default: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if value <= 0:
        return default
    number = float(value)
    if number.is_integer():
        return int(number)
    return number


def _still(value: Any) -> int:
    number = _timeout(value)
    if number is None or number < 1:
        return 60
    return min(number, 24 * 60)


def bounded(value: Any, default: int, low: int, high: int) -> int:
    """A whole number from ``low`` to ``high``. Missing, invalid, or out of range uses the default."""
    if value in (None, ""):
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if isinstance(value, float) and not value.is_integer():
        return default
    number = int(value)
    if number < low or number > high:
        return default
    return number


# Night light and steps: defaults and limits, shared with the form.
NIGHT_LIGHT_START = "23:00"
NIGHT_LIGHT_END = "07:30"
NIGHT_LIGHT_BRIGHTNESS = 30
NIGHT_LIGHT_COLOR_TEMP = 2200
STEP_COUNT = 3
STEP_PERCENT = 15
STEP_INTERVAL = 30
STEP_COUNT_MAX = 10
STEP_INTERVAL_MAX = 3600
# Long mode after a wall switch: seconds with no event before the lamps turn off.
WALL_TIMEOUT = 600
WALL_TIMEOUT_MAX = 14400


def _entry_seconds(value: Any, default: int) -> int:
    """Seconds before lamps turn on. Missing or invalid uses the default. Zero is immediate."""
    if value in (None, ""):
        return default
    number = _timeout(value)
    if number is None:
        return default
    return min(number, 24 * 60 * 60)


def _entities(value: Any, domain: str) -> list[str] | None:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not value:
        return None
    prefix = domain + "."
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.startswith(prefix) or item in out:
            return None
        out.append(item)
    return out


def _zone(raw: Any, used: set[str]) -> dict | None:
    if not isinstance(raw, dict):
        return None
    key, name = raw.get("key"), raw.get("name")
    if not isinstance(key, str) or not KEY_RE.match(key) or key in used:
        return None
    if not isinstance(name, str) or not name.strip():
        return None
    lamps = _entities(raw.get("lamps"), "light")
    presence = _entities(raw.get("presence"), "binary_sensor")
    timeout = _timeout(raw.get("off_timeout"))
    if lamps is None or presence is None or timeout is None:
        return None
    lux = raw.get("lux") or ""
    if not isinstance(lux, str) or (lux and not lux.startswith("sensor.")):
        lux = ""
    door = raw.get("door") or ""
    if not isinstance(door, str) or (door and not door.startswith("binary_sensor.")):
        door = ""
    threshold = _timeout(raw.get("threshold"))
    if threshold is None:
        threshold = 50
    window = _window(raw.get("window"))
    priority = _priority(raw.get("priority"))
    color = _color(raw.get("color"))
    color_temp = _color_temp(raw.get("color_temp"))
    brightness = _brightness(raw.get("brightness"))
    hold_color = raw.get("hold_color") is True
    hold_brightness = raw.get("hold_brightness") is True
    generation = raw.get("manual_clear")
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
        generation = 0
    return {
        "key": key, "name": name.strip(), "lamps": lamps, "presence": presence, "off_timeout": timeout,
        "door": door, "lux": lux, "threshold": threshold, "window": window, "priority": priority,
        "color": color, "color_temp": color_temp, "brightness": brightness,
        "hold_color": hold_color, "hold_brightness": hold_brightness,
        "respect_manual": raw.get("respect_manual") is not False,
        "remember_manual": raw.get("remember_manual") is not False,
        "lux_coefficient": _factor(raw.get("lux_coefficient"), 1),
        "manual_clear": generation,
        "night": raw.get("night") is True,
        "night_start": _clock(raw.get("night_start"), "02:00"),
        "night_end": _clock(raw.get("night_end"), "06:00"),
        "night_still": _still(raw.get("night_still")),
        "entry_delay": _entry_seconds(raw.get("entry_delay"), 2),
        "night_entry": raw.get("night_entry") is True,
        "night_entry_delay": _entry_seconds(raw.get("night_entry_delay"), 5),
        "active_hours": raw.get("active_hours") is True,
        "active_windows": zone_windows(raw),
        "night_light": raw.get("night_light") is True,
        "night_light_start": _clock(raw.get("night_light_start"), NIGHT_LIGHT_START),
        "night_light_end": _clock(raw.get("night_light_end"), NIGHT_LIGHT_END),
        "night_light_brightness": bounded(raw.get("night_light_brightness"), NIGHT_LIGHT_BRIGHTNESS, 1, 100),
        "night_light_color_temp": bounded(raw.get("night_light_color_temp"), NIGHT_LIGHT_COLOR_TEMP, 1000, 10000),
        "steps": raw.get("steps") is True,
        "step_count": bounded(raw.get("step_count"), STEP_COUNT, 1, STEP_COUNT_MAX),
        "step_percent": bounded(raw.get("step_percent"), STEP_PERCENT, 1, 100),
        "step_interval": bounded(raw.get("step_interval"), STEP_INTERVAL, 1, STEP_INTERVAL_MAX),
        "lamp_choice": raw.get("lamp_choice") is True,
        "wall_switch": raw.get("wall_switch") is True,
        "wall_timeout": bounded(raw.get("wall_timeout"), WALL_TIMEOUT, 1, WALL_TIMEOUT_MAX),
        "plant": raw.get("plant") is True,
        "plant_start": _clock(raw.get("plant_start"), PLANT_START),
        "plant_end": _clock(raw.get("plant_end"), PLANT_END),
        "plant_brightness": bounded(raw.get("plant_brightness"), PLANT_BRIGHTNESS, 1, 100),
        "plant_color_temp": bounded(raw.get("plant_color_temp"), PLANT_COLOR_TEMP, 1000, 10000),
    }


def outdoor_block(raw: Any) -> dict:
    """Controller-wide outdoor light. An empty radiation sensor means zones without a lux sensor stay on presence only."""
    if not isinstance(raw, dict):
        raw = {}
    radiation = raw.get("radiation") or ""
    if not isinstance(radiation, str) or (radiation and not radiation.startswith("sensor.")):
        radiation = ""
    return {"radiation": radiation, "factor": _factor(raw.get("factor"), 0.6)}


def away_block(raw: dict) -> dict:
    """The away light of the whole home."""
    def one(key: str, *domains: str) -> str:
        value = raw.get(key) or ""
        return value if isinstance(value, str) and value.split(".", 1)[0] in domains else ""

    def lamps(key: str) -> list[str]:
        items = raw.get(key) if isinstance(raw.get(key), list) else []
        return list(dict.fromkeys(item for item in items if isinstance(item, str) and item.startswith("light.")))

    return {
        "home": one("home", *AWAY_HOME), "rooms": lamps("rooms"), "bedroom": one("bedroom", "light"),
        "passage": one("passage", "light"), "plant_lamps": lamps("plant_lamps"), "door": one("door", "binary_sensor"),
        "from": _clock(raw.get("from"), AWAY_FROM), "until": _clock(raw.get("until"), AWAY_UNTIL),
        "brightness": bounded(raw.get("brightness"), AWAY_BRIGHTNESS, 1, 100),
    }


def normalise(raw: Any) -> dict:
    """Keep only zones that have the four fields. Older shapes are dropped, not converted."""
    out = empty_config()
    if not isinstance(raw, dict) or not isinstance(raw.get("zones"), list):
        return out
    used: set[str] = set()
    for item in raw["zones"]:
        zone = _zone(item, used)
        if zone is None:
            continue
        used.add(zone["key"])
        out["zones"].append(zone)
    if isinstance(raw.get("outdoor"), dict):
        out["outdoor"] = outdoor_block(raw["outdoor"])
    if isinstance(raw.get("away"), dict):
        out["away"] = away_block(raw["away"])
    return out


def validate(cfg: dict) -> list[ConfigError]:
    errors: list[ConfigError] = []
    if not cfg.get("zones"):
        errors.append(ConfigError("need_zone"))
    seen: set[str] = set()
    for zone in cfg.get("zones") or []:
        if zone["key"] in seen:
            errors.append(ConfigError("duplicate_key", zone["key"]))
        seen.add(zone["key"])
        if not zone["lamps"]:
            errors.append(ConfigError("need_lamps", zone["name"]))
        if not zone["presence"]:
            errors.append(ConfigError("need_presence", zone["name"]))
        if not isinstance(zone["off_timeout"], int) or zone["off_timeout"] < 0:
            errors.append(ConfigError("bad_timeout", zone["name"]))
    return errors


def unique_key(base: str, used: set[str]) -> str:
    base = base if isinstance(base, str) and KEY_RE.match(base) else "zone"
    if base not in used:
        return base
    n = 2
    while f"{base}_{n}" in used:
        n += 1
    return f"{base}_{n}"


def upsert_zone(cfg: dict, zone: dict) -> None:
    zones = []
    replaced = False
    for current in cfg.get("zones") or []:
        if current["key"] == zone["key"]:
            zones.append(zone)
            replaced = True
        else:
            zones.append(current)
    if not replaced:
        zones.append(zone)
    cfg["zones"] = zones


@dataclass
class Config:
    version: int
    zones: dict[str, dict]
    zone_order: list[str]
    outdoor: dict | None = None
    away: dict | None = None

    @classmethod
    def from_dict(cls, raw: Any) -> "Config":
        data = normalise(raw)
        zones = {z["key"]: z for z in data["zones"]}
        return cls(CONFIG_VERSION, zones, [z["key"] for z in data["zones"]], data.get("outdoor"), data.get("away"))

    def to_dict(self) -> dict:
        out = {"version": CONFIG_VERSION, "zones": [self.zones[k] for k in self.zone_order]}
        if self.outdoor is not None:
            out["outdoor"] = dict(self.outdoor)
        if self.away is not None:
            out["away"] = dict(self.away)
        return out
