"""One window, one zone. Another zone is another config entry."""
from __future__ import annotations

import copy
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.data_entry_flow import section
from homeassistant.core import callback
from homeassistant.helpers import selector as sel
from homeassistant.util import slugify

from .const import CONF_CONFIG, DOMAIN
from .model import (
    NIGHT_LIGHT_BRIGHTNESS, NIGHT_LIGHT_COLOR_TEMP, NIGHT_LIGHT_END, NIGHT_LIGHT_START, STEP_COUNT, STEP_COUNT_MAX,
    STEP_INTERVAL, STEP_INTERVAL_MAX, STEP_PERCENT, WALL_TIMEOUT, WALL_TIMEOUT_MAX,
)
from .model import AWAY_HOME, WINDOW_SLOTS, away_block, empty_config, normalise, outdoor_block, rgb_channels, unique_key, validate, windows_from_numbered, zone_windows
from .away import AWAY_BRIGHTNESS, AWAY_FROM, AWAY_UNTIL
from .plant import PLANT_BRIGHTNESS, PLANT_COLOR_TEMP, PLANT_END, PLANT_START
from .momentary import keep_section, parse_actions, write_action

# Schema keys are the translation keys. The visible words live in strings.json
# and translations/{en,ru}.json under the same key.


def _as_list(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [value]
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        if isinstance(item, str) and item and item not in out:
            out.append(item)
    return out


def _hhmm(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    parts = value.strip().split(":")
    if len(parts) < 2:
        return None
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return f"{hour:02d}:{minute:02d}"


def _priority_input(value: Any) -> int:
    if value in (None, ""):
        return 0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if isinstance(value, float) and not value.is_integer():
        return 0
    number = int(value)
    return number if number > 0 else 0


def _stored_channel(color: Any, index: int) -> int | None:
    """Prefill one box from a stored RGB triple. A color name has no number to show."""
    if isinstance(color, (list, tuple)) and len(color) == 3:
        part = color[index]
        if isinstance(part, bool) or not isinstance(part, (int, float)):
            return None
        if isinstance(part, float) and not part.is_integer():
            return None
        number = int(part)
        if 0 <= number <= 255:
            return number
    return None


def _color_temp_input(value: Any) -> int | None | bool:
    """None when empty, False when invalid, otherwise kelvin from 1000 to 10000."""
    if value in (None, ""):
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, float) and not value.is_integer():
        return False
    number = int(value)
    if number < 1000 or number > 10000:
        return False
    return number


def _brightness_input(value: Any) -> tuple[int | None, bool]:
    if value in (None, ""):
        return None, False
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, True
    if isinstance(value, float) and not value.is_integer():
        return None, True
    number = int(value)
    if number < 0 or number > 255:
        return None, True
    return number, False


def _timeout(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    number = int(value)
    if number < 0:
        return None
    return number


_GROUPS = ("color", "brightness_level", "manual_change", "active_hours", "night_mode", "entry", "night_light", "steps", "wall_switch", "plant_light")


def _ranged(user_input: dict, key: str, default: int, low: int, high: int, errors: dict, code: str) -> int:
    """A whole number from ``low`` to ``high``. Empty uses the default. Anything else is an error."""
    value = user_input.get(key)
    if value in (None, ""):
        return default
    number = _timeout(value)
    if number is None or number < low or number > high:
        errors[key] = code
        return default
    return number


def _group(key: str, fields: dict):
    """One collapsible block. The submitted value is a dict of the fields inside it."""
    return vol.Required(key), section(vol.Schema(fields), {"collapsed": False})


def _flatten(user_input: dict) -> dict:
    """Lift fields out of the groups so the rest of the flow can read them by name."""
    flat: dict = {}
    for key, value in user_input.items():
        if isinstance(value, dict) and (key in _GROUPS or (isinstance(key, str) and key.startswith("group_"))):
            flat.update(value)
        else:
            flat[key] = value
    return flat


def _form_pairs(current: dict) -> list[tuple[str, str]]:
    """From/To for each group on the form. At least two groups, plus a blank one to add another."""
    flat = _flatten(current) if isinstance(current, dict) else {}
    submitted: list[tuple[str, str]] = []
    seen = False
    for index in range(1, WINDOW_SLOTS + 1):
        start_key = f"group_{index}_from"
        end_key = f"group_{index}_to"
        if start_key in flat or end_key in flat:
            seen = True
            start = flat.get(start_key) or ""
            end = flat.get(end_key) or ""
            submitted.append((start if isinstance(start, str) else "", end if isinstance(end, str) else ""))
    if seen:
        return submitted
    windows = zone_windows(current if isinstance(current, dict) else {})
    pairs = [(window["start"], window["end"]) for window in windows]
    count = min(WINDOW_SLOTS, max(2, len(pairs) + 1))
    while len(pairs) < count:
        pairs.append(("", ""))
    return pairs[:count]


class _Fields:
    """The four fields, shared by the create flow and the options flow."""

    cfg: dict
    _zone: str = ""

    def _used_keys(self) -> set[str]:
        used: set[str] = set()
        getter = getattr(self, "_async_current_entries", None)
        entries = getter() if getter else []
        for entry in entries or []:
            raw = {}
            options = getattr(entry, "options", None) or {}
            data = getattr(entry, "data", None) or {}
            if isinstance(options, dict):
                raw = options.get(CONF_CONFIG) or raw
            if not raw and isinstance(data, dict):
                raw = data.get(CONF_CONFIG) or {}
            for zone in (raw.get("zones") or []) if isinstance(raw, dict) else []:
                key = zone.get("key") if isinstance(zone, dict) else None
                if isinstance(key, str) and key != self._zone:
                    used.add(key)
        return used

    def _current(self, submitted: dict | None) -> dict:
        if submitted is not None:
            return submitted
        for zone in self.cfg.get("zones") or []:
            if zone.get("key") == self._zone:
                return zone
        return {"off_timeout": 60}

    def _field(self, key: str, selector, value: Any):
        if value in (None, "", []):
            return vol.Required(key), selector
        return vol.Required(key, description={"suggested_value": value}), selector

    def _optional(self, key: str, selector, value: Any):
        if value in (None, "", []):
            return vol.Optional(key), selector
        return vol.Optional(key, description={"suggested_value": value}), selector

    def _schema(self, current: dict) -> vol.Schema:
        name, name_sel = self._field("name", sel.TextSelector(), current.get("name") or None)
        lamps, lamp_sel = self._field(
            "lamps", sel.EntitySelector(sel.EntitySelectorConfig(domain="light", multiple=True)), current.get("lamps") or []
        )
        presence, presence_sel = self._field(
            "presence",
            sel.EntitySelector(sel.EntitySelectorConfig(domain="binary_sensor", multiple=True)),
            current.get("presence") or [],
        )
        door, door_sel = self._optional(
            "door",
            sel.EntitySelector(sel.EntitySelectorConfig(domain="binary_sensor", device_class=["door", "opening"], multiple=False)),
            current.get("door") or None,
        )
        lux, lux_sel = self._optional(
            "lux",
            sel.EntitySelector(sel.EntitySelectorConfig(domain="sensor", multiple=False)),
            current.get("lux") or None,
        )
        threshold, threshold_sel = self._field(
            "threshold",
            sel.NumberSelector(sel.NumberSelectorConfig(
                min=0, max=100000, step=1, unit_of_measurement="lx", mode=sel.NumberSelectorMode.BOX,
            )),
            current.get("threshold", 50),
        )
        window, window_sel = self._field(
            "window",
            sel.NumberSelector(sel.NumberSelectorConfig(
                min=1, max=1440, step=1, unit_of_measurement="min", mode=sel.NumberSelectorMode.BOX,
            )),
            current.get("window", 10),
        )
        priority, priority_sel = self._field(
            "priority",
            sel.NumberSelector(sel.NumberSelectorConfig(
                min=0, max=1000, step=1, mode=sel.NumberSelectorMode.BOX,
            )),
            current.get("priority", 0),
        )
        stored = current.get("color")
        red, red_sel = self._optional(
            "color_r",
            sel.NumberSelector(sel.NumberSelectorConfig(min=0, max=255, step=1, mode=sel.NumberSelectorMode.BOX)),
            _stored_channel(stored, 0),
        )
        green, green_sel = self._optional(
            "color_g",
            sel.NumberSelector(sel.NumberSelectorConfig(min=0, max=255, step=1, mode=sel.NumberSelectorMode.BOX)),
            _stored_channel(stored, 1),
        )
        blue, blue_sel = self._optional(
            "color_b",
            sel.NumberSelector(sel.NumberSelectorConfig(min=0, max=255, step=1, mode=sel.NumberSelectorMode.BOX)),
            _stored_channel(stored, 2),
        )
        color_temp, color_temp_sel = self._optional(
            "color_temp",
            sel.ColorTempSelector(sel.ColorTempSelectorConfig(
                unit=sel.ColorTempSelectorUnit.KELVIN, min=1000, max=10000,
            )),
            current.get("color_temp"),
        )
        hold_color, hold_color_sel = self._field(
            "hold_color", sel.BooleanSelector(), current.get("hold_color") is True,
        )
        brightness, brightness_sel = self._optional(
            "brightness",
            sel.NumberSelector(sel.NumberSelectorConfig(
                min=0, max=255, step=1, mode=sel.NumberSelectorMode.SLIDER,
            )),
            current.get("brightness"),
        )
        hold_brightness, hold_brightness_sel = self._field(
            "hold_brightness", sel.BooleanSelector(), current.get("hold_brightness") is True,
        )
        respect, respect_sel = self._field(
            "respect_manual", sel.BooleanSelector(), current.get("respect_manual") is not False,
        )
        remember, remember_sel = self._field(
            "remember_manual", sel.BooleanSelector(), current.get("remember_manual") is not False,
        )
        timeout, timeout_sel = self._field(
            "off_timeout",
            sel.NumberSelector(sel.NumberSelectorConfig(
                min=0, max=604800, step=1, unit_of_measurement="s", mode=sel.NumberSelectorMode.BOX,
            )),
            current.get("off_timeout", 60),
        )
        stored_delay = current.get("entry_delay")
        day_delay, day_delay_sel = self._field(
            "entry_delay",
            sel.NumberSelector(sel.NumberSelectorConfig(
                min=0, max=86400, step=1, unit_of_measurement="s", mode=sel.NumberSelectorMode.BOX,
            )),
            2 if stored_delay is None else stored_delay,
        )
        night_entry, night_entry_sel = self._field(
            "night_entry", sel.BooleanSelector(), current.get("night_entry") is True,
        )
        stored_night_delay = current.get("night_entry_delay")
        night_delay, night_delay_sel = self._field(
            "night_entry_delay",
            sel.NumberSelector(sel.NumberSelectorConfig(
                min=0, max=86400, step=1, unit_of_measurement="s", mode=sel.NumberSelectorMode.BOX,
            )),
            5 if stored_night_delay is None else stored_night_delay,
        )
        night, night_sel = self._field("night", sel.BooleanSelector(), current.get("night") is True)
        start, start_sel = self._field("night_start", sel.TimeSelector(), current.get("night_start") or "02:00")
        end, end_sel = self._field("night_end", sel.TimeSelector(), current.get("night_end") or "06:00")
        still, still_sel = self._field(
            "night_still",
            sel.NumberSelector(sel.NumberSelectorConfig(min=1, max=720, step=1, unit_of_measurement="min", mode=sel.NumberSelectorMode.BOX)),
            current.get("night_still", 60),
        )
        night_light, night_light_sel = self._field("night_light", sel.BooleanSelector(), current.get("night_light") is True)
        nl_start, nl_start_sel = self._field(
            "night_light_start", sel.TimeSelector(), current.get("night_light_start") or NIGHT_LIGHT_START,
        )
        nl_end, nl_end_sel = self._field(
            "night_light_end", sel.TimeSelector(), current.get("night_light_end") or NIGHT_LIGHT_END,
        )
        nl_bright, nl_bright_sel = self._field(
            "night_light_brightness",
            sel.NumberSelector(sel.NumberSelectorConfig(
                min=1, max=100, step=1, unit_of_measurement="%", mode=sel.NumberSelectorMode.SLIDER,
            )),
            current.get("night_light_brightness") or NIGHT_LIGHT_BRIGHTNESS,
        )
        nl_kelvin, nl_kelvin_sel = self._field(
            "night_light_color_temp",
            sel.ColorTempSelector(sel.ColorTempSelectorConfig(
                unit=sel.ColorTempSelectorUnit.KELVIN, min=1500, max=6500,
            )),
            current.get("night_light_color_temp") or NIGHT_LIGHT_COLOR_TEMP,
        )
        steps, steps_sel = self._field("steps", sel.BooleanSelector(), current.get("steps") is True)
        step_count, step_count_sel = self._field(
            "step_count",
            sel.NumberSelector(sel.NumberSelectorConfig(
                min=1, max=STEP_COUNT_MAX, step=1, mode=sel.NumberSelectorMode.BOX,
            )),
            current.get("step_count") or STEP_COUNT,
        )
        step_percent, step_percent_sel = self._field(
            "step_percent",
            sel.NumberSelector(sel.NumberSelectorConfig(
                min=1, max=100, step=1, unit_of_measurement="%", mode=sel.NumberSelectorMode.BOX,
            )),
            current.get("step_percent") or STEP_PERCENT,
        )
        step_interval, step_interval_sel = self._field(
            "step_interval",
            sel.NumberSelector(sel.NumberSelectorConfig(
                min=1, max=STEP_INTERVAL_MAX, step=1, unit_of_measurement="s", mode=sel.NumberSelectorMode.BOX,
            )),
            current.get("step_interval") or STEP_INTERVAL,
        )
        wall, wall_sel = self._field("wall_switch", sel.BooleanSelector(), current.get("wall_switch") is True)
        wall_timeout, wall_timeout_sel = self._field(
            "wall_timeout",
            sel.NumberSelector(sel.NumberSelectorConfig(
                min=1, max=WALL_TIMEOUT_MAX, step=1, unit_of_measurement="s", mode=sel.NumberSelectorMode.BOX,
            )),
            current.get("wall_timeout") or WALL_TIMEOUT,
        )
        plant, plant_sel = self._field("plant", sel.BooleanSelector(), current.get("plant") is True)
        plant_start, plant_start_sel = self._field("plant_start", sel.TimeSelector(), current.get("plant_start") or PLANT_START)
        plant_end, plant_end_sel = self._field("plant_end", sel.TimeSelector(), current.get("plant_end") or PLANT_END)
        plant_bright, plant_bright_sel = self._field(
            "plant_brightness",
            sel.NumberSelector(sel.NumberSelectorConfig(
                min=1, max=100, step=1, unit_of_measurement="%", mode=sel.NumberSelectorMode.SLIDER,
            )),
            current.get("plant_brightness") or PLANT_BRIGHTNESS,
        )
        plant_kelvin, plant_kelvin_sel = self._field(
            "plant_color_temp",
            sel.ColorTempSelector(sel.ColorTempSelectorConfig(
                unit=sel.ColorTempSelectorUnit.KELVIN, min=2000, max=6500,
            )),
            current.get("plant_color_temp") or PLANT_COLOR_TEMP,
        )
        choice, choice_sel = self._field("lamp_choice", sel.BooleanSelector(), current.get("lamp_choice") is True)
        use_hours, use_hours_sel = self._field(
            "active_hours", sel.BooleanSelector(), current.get("active_hours") is True,
        )
        groups: dict = {}
        for index, (group_start, group_end) in enumerate(_form_pairs(current), start=1):
            from_key, from_sel = self._optional(f"group_{index}_from", sel.TimeSelector(), group_start or None)
            to_key, to_sel = self._optional(f"group_{index}_to", sel.TimeSelector(), group_end or None)
            group_key, group_section = _group(f"group_{index}", {from_key: from_sel, to_key: to_sel})
            groups[group_key] = group_section
        color_key, color_section = _group("color", {
            red: red_sel, green: green_sel, blue: blue_sel,
            color_temp: color_temp_sel, hold_color: hold_color_sel,
        })
        bright_key, bright_section = _group("brightness_level", {brightness: brightness_sel, hold_brightness: hold_brightness_sel})
        manual_key, manual_section = _group("manual_change", {respect: respect_sel, remember: remember_sel})
        hours_key, hours_section = _group("active_hours", {use_hours: use_hours_sel})
        night_key, night_section = _group("night_mode", {
            night: night_sel, start: start_sel, end: end_sel, still: still_sel,
        })
        night_light_key, night_light_section = _group("night_light", {
            night_light: night_light_sel, nl_start: nl_start_sel, nl_end: nl_end_sel,
            nl_bright: nl_bright_sel, nl_kelvin: nl_kelvin_sel,
        })
        steps_key, steps_section = _group("steps", {
            steps: steps_sel, step_count: step_count_sel, step_percent: step_percent_sel, step_interval: step_interval_sel,
        })
        wall_key, wall_section = _group("wall_switch", {wall: wall_sel, wall_timeout: wall_timeout_sel})
        plant_key, plant_section = _group("plant_light", {
            plant: plant_sel, plant_start: plant_start_sel, plant_end: plant_end_sel,
            plant_bright: plant_bright_sel, plant_kelvin: plant_kelvin_sel,
        })
        entry_key, entry_section = _group("entry", {
            day_delay: day_delay_sel, night_entry: night_entry_sel, night_delay: night_delay_sel,
        })
        return vol.Schema({
            name: name_sel, lamps: lamp_sel, choice: choice_sel, presence: presence_sel, door: door_sel, lux: lux_sel, threshold: threshold_sel, window: window_sel,
            priority: priority_sel, timeout: timeout_sel, entry_key: entry_section,
            color_key: color_section, bright_key: bright_section, manual_key: manual_section,
            hours_key: hours_section, **groups, night_light_key: night_light_section, steps_key: steps_section,
            wall_key: wall_section,
            night_key: night_section, plant_key: plant_section,
        })

    def _parse(self, user_input: dict) -> tuple[dict | None, dict]:
        user_input = _flatten(user_input)
        name = str(user_input.get("name") or "").strip()
        lamps = _as_list(user_input.get("lamps"))
        presence = _as_list(user_input.get("presence"))
        timeout = _timeout(user_input.get("off_timeout"))
        errors: dict[str, str] = {}
        if not name:
            errors["name"] = "need_name"
        if not lamps:
            errors["lamps"] = "need_lamps"
        elif any(not item.startswith("light.") for item in lamps):
            errors["lamps"] = "bad_lamp"
        if not presence:
            errors["presence"] = "need_presence"
        elif any(not item.startswith("binary_sensor.") for item in presence):
            errors["presence"] = "bad_presence"
        if timeout is None:
            errors["off_timeout"] = "bad_timeout"
        door = user_input.get("door") or ""
        if isinstance(door, list):
            door = door[0] if door else ""
        if not isinstance(door, str) or (door and not door.startswith("binary_sensor.")):
            errors["door"] = "bad_presence"
        lux = user_input.get("lux") or ""
        if isinstance(lux, list):
            lux = lux[0] if lux else ""
        if not isinstance(lux, str):
            lux = ""
        if lux and not lux.startswith("sensor."):
            errors["lux"] = "bad_lux"
        if "threshold" not in user_input or user_input.get("threshold") in (None, ""):
            threshold = 50
        else:
            threshold = _timeout(user_input.get("threshold"))
            if threshold is None:
                errors["threshold"] = "bad_threshold"
        if "window" not in user_input or user_input.get("window") in (None, ""):
            window = 10
        else:
            window = _timeout(user_input.get("window"))
            if window is None or window < 1:
                errors["window"] = "bad_window"
        priority = _priority_input(user_input.get("priority") if "priority" in user_input else None)
        color = rgb_channels(
            user_input.get("color_r") if "color_r" in user_input else None,
            user_input.get("color_g") if "color_g" in user_input else None,
            user_input.get("color_b") if "color_b" in user_input else None,
        )
        if color is None:
            errors["color_r"] = "bad_color"
            errors["color_g"] = "bad_color"
            errors["color_b"] = "bad_color"
            color = ""
        color_temp = _color_temp_input(user_input.get("color_temp") if "color_temp" in user_input else None)
        if color_temp is False:
            errors["color_temp"] = "bad_color_temp"
            color_temp = None
        brightness, brightness_bad = _brightness_input(user_input.get("brightness") if "brightness" in user_input else None)
        if brightness_bad:
            errors["brightness"] = "bad_brightness"
        night = user_input.get("night") is True
        active_hours = user_input.get("active_hours") is True
        entry_delay = _timeout(user_input.get("entry_delay")) if "entry_delay" in user_input and user_input.get("entry_delay") not in (None, "") else 2
        if "entry_delay" in user_input and user_input.get("entry_delay") not in (None, "") and entry_delay is None:
            errors["entry_delay"] = "bad_entry_delay"
            entry_delay = 2
        night_entry = user_input.get("night_entry") is True
        night_entry_delay = _timeout(user_input.get("night_entry_delay")) if "night_entry_delay" in user_input and user_input.get("night_entry_delay") not in (None, "") else 5
        if "night_entry_delay" in user_input and user_input.get("night_entry_delay") not in (None, "") and night_entry_delay is None:
            errors["night_entry_delay"] = "bad_entry_delay"
            night_entry_delay = 5
        numbered = []
        for index in range(1, WINDOW_SLOTS + 1):
            start_key = f"group_{index}_from"
            end_key = f"group_{index}_to"
            if start_key not in user_input and end_key not in user_input:
                continue
            numbered.append((index, user_input.get(start_key), user_input.get(end_key)))
        active_windows, bad_group = windows_from_numbered(numbered)
        if bad_group is not None:
            errors[f"group_{bad_group}_from"] = "bad_active_window"
        start = _hhmm(user_input.get("night_start")) or "02:00"
        end = _hhmm(user_input.get("night_end")) or "06:00"
        still = _timeout(user_input.get("night_still"))
        if still is None:
            still = 60
        if still < 1:
            errors["night_still"] = "bad_timeout"
        night_light_start = _hhmm(user_input.get("night_light_start")) or NIGHT_LIGHT_START
        night_light_end = _hhmm(user_input.get("night_light_end")) or NIGHT_LIGHT_END
        if night_light_start == night_light_end:
            errors["night_light_end"] = "bad_night_light_window"
        night_light_brightness = _ranged(
            user_input, "night_light_brightness", NIGHT_LIGHT_BRIGHTNESS, 1, 100, errors, "bad_percent",
        )
        night_light_color_temp = _ranged(
            user_input, "night_light_color_temp", NIGHT_LIGHT_COLOR_TEMP, 1000, 10000, errors, "bad_color_temp",
        )
        step_count = _ranged(user_input, "step_count", STEP_COUNT, 1, STEP_COUNT_MAX, errors, "bad_step_count")
        step_percent = _ranged(user_input, "step_percent", STEP_PERCENT, 1, 100, errors, "bad_percent")
        step_interval = _ranged(user_input, "step_interval", STEP_INTERVAL, 1, STEP_INTERVAL_MAX, errors, "bad_step_interval")
        wall_timeout = _ranged(user_input, "wall_timeout", WALL_TIMEOUT, 1, WALL_TIMEOUT_MAX, errors, "bad_wall_timeout")
        plant_start = _hhmm(user_input.get("plant_start")) or PLANT_START
        plant_end = _hhmm(user_input.get("plant_end")) or PLANT_END
        if plant_start == plant_end:
            errors["plant_end"] = "bad_night_light_window"
        plant_brightness = _ranged(user_input, "plant_brightness", PLANT_BRIGHTNESS, 1, 100, errors, "bad_percent")
        plant_color_temp = _ranged(user_input, "plant_color_temp", PLANT_COLOR_TEMP, 1000, 10000, errors, "bad_color_temp")
        if errors:
            return None, errors
        coefficient = 1
        for zone in self.cfg.get("zones") or []:
            if isinstance(zone, dict) and zone.get("key") == self._zone and zone.get("lux_coefficient") not in (None, ""):
                coefficient = zone["lux_coefficient"]
        return {
            "name": name, "lamps": lamps, "presence": presence, "off_timeout": timeout,
            "door": door, "lux": lux, "threshold": threshold, "window": window, "priority": priority,
            "color": color, "color_temp": color_temp, "brightness": brightness, "lux_coefficient": coefficient,
            "hold_color": user_input.get("hold_color") is True,
            "hold_brightness": user_input.get("hold_brightness") is True,
            "respect_manual": user_input.get("respect_manual", True) is not False,
            "remember_manual": user_input.get("remember_manual", True) is not False,
            "night": night, "night_start": start, "night_end": end, "night_still": still,
            "entry_delay": entry_delay, "night_entry": night_entry, "night_entry_delay": night_entry_delay,
            "active_hours": active_hours, "active_windows": active_windows,
            "night_light": user_input.get("night_light") is True,
            "night_light_start": night_light_start, "night_light_end": night_light_end,
            "night_light_brightness": night_light_brightness, "night_light_color_temp": night_light_color_temp,
            "steps": user_input.get("steps") is True,
            "step_count": step_count, "step_percent": step_percent, "step_interval": step_interval,
            "lamp_choice": user_input.get("lamp_choice") is True,
            "wall_switch": user_input.get("wall_switch") is True, "wall_timeout": wall_timeout,
            "plant": user_input.get("plant") is True, "plant_start": plant_start, "plant_end": plant_end,
            "plant_brightness": plant_brightness, "plant_color_temp": plant_color_temp,
        }, {}

    def _store(self, parsed: dict) -> str:
        actions = self.cfg.get("momentary_actions") if isinstance(self.cfg, dict) else None
        if not self._zone:
            self._zone = unique_key(slugify(parsed["name"]) or "zone", self._used_keys())
        previous_clear = 0
        for zone in self.cfg.get("zones") or []:
            if isinstance(zone, dict) and zone.get("key") == self._zone:
                generation = zone.get("manual_clear")
                if isinstance(generation, int) and not isinstance(generation, bool) and generation > 0:
                    previous_clear = generation
        self.cfg = empty_config()
        self.cfg["zones"] = [{"key": self._zone, **parsed, "manual_clear": previous_clear + 1}]
        if isinstance(actions, list):
            self.cfg["momentary_actions"] = actions
        return parsed["name"]

    def _write_options(self, title: str, cfg: dict) -> None:
        entries = getattr(self.hass, "config_entries", None)
        update = getattr(entries, "async_update_entry", None)
        if update is None or getattr(self, "config_entry", None) is None:
            return
        update(self.config_entry, title=title, options={CONF_CONFIG: cfg})

    def _form(self, current: dict, errors: dict | None):
        return self.async_show_form(step_id="zone", data_schema=self._schema(current), errors=errors or None)

    def _finish(self, title: str):
        cfg = keep_section(normalise(self.cfg), self.cfg)
        errors = validate(cfg)
        if errors:
            return self._form(self._current(None), {"base": errors[0].code})
        if self._saving:
            # Write the new lamp list and hours before the update listener runs.
            # A title-only update used to notify that listener while options still
            # held the previous lamps, so Submit reloaded the old config.
            self._write_options(title, cfg)
            return self.async_create_entry(title="", data={CONF_CONFIG: cfg})
        return self.async_create_entry(title=title, data={CONF_CONFIG: cfg})

    async def async_step_zone(self, user_input=None):
        if user_input is not None:
            parsed, errors = self._parse(user_input)
            if errors:
                return self._form(self._current(user_input), errors)
            title = self._store(parsed)
            return self._finish(title)
        return self._form(self._current(None), None)

    def _entry_config(self, entry) -> dict:
        options = getattr(entry, "options", None) or {}
        data = getattr(entry, "data", None) or {}
        raw = options.get(CONF_CONFIG) if isinstance(options, dict) else None
        if not isinstance(raw, dict) and isinstance(data, dict):
            raw = data.get(CONF_CONFIG)
        return raw if isinstance(raw, dict) else {}

    def _other_outdoor(self, part: str = "outdoor") -> bool:
        getter = getattr(self, "_async_current_entries", None)
        if not callable(getter):
            return False
        own = getattr(getattr(self, "config_entry", None), "entry_id", None)
        for entry in getter() or []:
            if own and getattr(entry, "entry_id", None) == own:
                continue
            if isinstance(self._entry_config(entry).get(part), dict):
                return True
        return False

    def _outdoor_current(self) -> dict:
        outdoor = self.cfg.get("outdoor") if isinstance(self.cfg, dict) else None
        if isinstance(outdoor, dict):
            return outdoor_block(outdoor)
        return {"radiation": "", "factor": 0.6}

    def _outdoor_schema(self, current: dict) -> vol.Schema:
        radiation, radiation_sel = self._optional(
            "radiation",
            sel.EntitySelector(sel.EntitySelectorConfig(domain="sensor", multiple=False)),
            current.get("radiation") or None,
        )
        factor, factor_sel = self._field(
            "factor",
            sel.NumberSelector(sel.NumberSelectorConfig(min=0, max=100, step=0.1, mode=sel.NumberSelectorMode.BOX)),
            current.get("factor", 0.6),
        )
        return vol.Schema({radiation: radiation_sel, factor: factor_sel})

    def _parse_outdoor(self, user_input: dict) -> tuple[dict | None, dict]:
        radiation = user_input.get("radiation") or ""
        if isinstance(radiation, list):
            radiation = radiation[0] if radiation else ""
        if not isinstance(radiation, str):
            radiation = ""
        errors: dict[str, str] = {}
        if radiation and not radiation.startswith("sensor."):
            errors["radiation"] = "bad_lux"
        factor = user_input.get("factor", 0.6)
        if factor in (None, ""):
            factor = 0.6
        if isinstance(factor, bool) or not isinstance(factor, (int, float)) or factor < 0:
            errors["factor"] = "bad_factor"
        if errors:
            return None, errors
        return outdoor_block({"radiation": radiation, "factor": factor}), {}

    def _finish_outdoor(self):
        cfg = {"version": 5, "zones": [], "outdoor": outdoor_block(self.cfg.get("outdoor") or {})}
        if self._saving:
            self._write_options("Outdoor", cfg)
            return self.async_create_entry(title="", data={CONF_CONFIG: cfg})
        return self.async_create_entry(title="Outdoor", data={CONF_CONFIG: cfg})

    async def async_step_outdoor(self, user_input=None):
        if not self._saving and self._other_outdoor():
            return self.async_abort(reason="already_configured")
        if user_input is not None:
            parsed, errors = self._parse_outdoor(user_input)
            if errors:
                return self.async_show_form(step_id="outdoor", data_schema=self._outdoor_schema(user_input), errors=errors)
            self.cfg = {"version": 5, "zones": [], "outdoor": parsed}
            return self._finish_outdoor()
        return self.async_show_form(step_id="outdoor", data_schema=self._outdoor_schema(self._outdoor_current()))


    def _away_schema(self, current: dict) -> vol.Schema:
        def lamps(multiple: bool):
            return sel.EntitySelector(sel.EntitySelectorConfig(domain="light", multiple=multiple))

        rows = [
            self._field("home", sel.EntitySelector(sel.EntitySelectorConfig(domain=list(AWAY_HOME), multiple=False)), current.get("home")),
            self._field("rooms", lamps(True), current.get("rooms")),
            self._optional("bedroom", lamps(False), current.get("bedroom")),
            self._optional("passage", lamps(False), current.get("passage")),
            self._optional("plant_lamps", lamps(True), current.get("plant_lamps")),
            self._optional(
                "door",
                sel.EntitySelector(sel.EntitySelectorConfig(domain="binary_sensor", device_class=["door", "opening"], multiple=False)),
                current.get("door"),
            ),
            self._field("from", sel.TimeSelector(), current.get("from") or AWAY_FROM),
            self._field("until", sel.TimeSelector(), current.get("until") or AWAY_UNTIL),
            self._field(
                "brightness",
                sel.NumberSelector(sel.NumberSelectorConfig(min=1, max=100, step=1, unit_of_measurement="%", mode=sel.NumberSelectorMode.SLIDER)),
                current.get("brightness") or AWAY_BRIGHTNESS,
            ),
        ]
        return vol.Schema(dict(rows))

    async def async_step_away(self, user_input=None):
        """The away light: one for the whole home."""
        if not self._saving and self._other_outdoor("away"):
            return self.async_abort(reason="away_configured")
        if user_input is None:
            return self.async_show_form(step_id="away", data_schema=self._away_schema(away_block(self.cfg.get("away") or {})))
        errors = {}
        saved = away_block({**user_input, "from": _hhmm(user_input.get("from")), "until": _hhmm(user_input.get("until"))})
        if not saved["home"]:
            errors["home"] = "need_home"
        if not saved["rooms"]:
            errors["rooms"] = "need_lamps"
        if errors:
            return self.async_show_form(step_id="away", data_schema=self._away_schema(user_input), errors=errors)
        cfg = {**empty_config(), "away": saved}
        if self._saving:
            self._write_options("Away Light", cfg)
            return self.async_create_entry(title="", data={CONF_CONFIG: cfg})
        return self.async_create_entry(title="Away Light", data={CONF_CONFIG: cfg})


class AdaptiveLightConfigFlow(_Fields, config_entries.ConfigFlow, domain=DOMAIN):
    """Create one zone. A second zone is a second entry, not a second step."""

    VERSION = 3
    _saving = False

    def __init__(self) -> None:
        self.cfg = empty_config()
        self._zone = ""

    async def async_step_user(self, user_input=None):
        return self.async_show_menu(step_id="user", menu_options=["zone", "away", "outdoor"])

    @staticmethod
    @callback
    def async_get_options_flow(entry):
        return AdaptiveLightOptionsFlow()


class AdaptiveLightOptionsFlow(_Fields, config_entries.OptionsFlow):
    """The zone form for this entry. Momentary actions stay in the saved config."""

    _saving = True

    def __init__(self) -> None:
        self._loaded = False
        self._zone = ""
        self._action_key: str | None = None
        self.cfg = empty_config()

    def _load(self) -> None:
        if self._loaded:
            return
        raw = self.config_entry.options.get(CONF_CONFIG) or self.config_entry.data.get(CONF_CONFIG) or {}
        self.cfg = copy.deepcopy(raw) if isinstance(raw, dict) else empty_config()
        zones = [zone for zone in self.cfg.get("zones") or [] if isinstance(zone, dict) and zone.get("key")]
        self._zone = zones[0]["key"] if zones else ""
        self._loaded = True

    def _zone_title(self) -> str:
        for zone in self.cfg.get("zones") or []:
            if zone.get("key") == self._zone and zone.get("name"):
                return str(zone["name"])
        return self._zone or "Adaptive Light"

    async def async_step_init(self, user_input=None):
        self._load()
        if isinstance(self.cfg.get("outdoor"), dict) and not self._zone:
            return await self.async_step_outdoor()
        if isinstance(self.cfg.get("away"), dict) and not self._zone:
            return await self.async_step_away()
        return await self.async_step_zone()

    async def async_step_momentary(self, user_input=None):
        self._load()
        actions = parse_actions(self.cfg)
        if len(actions) > 1 and self._action_key is None:
            if user_input is None or ("action" in user_input and "lamp" not in user_input):
                if user_input is not None:
                    choice = user_input.get("action")
                    self._action_key = "" if choice in (None, "new") else str(choice)
                else:
                    options = [action["key"] for action in actions] + ["new"]
                    schema = vol.Schema({
                        vol.Required("action"): sel.SelectSelector(sel.SelectSelectorConfig(
                            options=options, translation_key="momentary_action",
                        )),
                    })
                    return self.async_show_form(step_id="momentary", data_schema=schema)
        elif len(actions) == 1 and self._action_key is None:
            self._action_key = actions[0]["key"]
        if user_input is not None and "action" in user_input and "lamp" not in user_input:
            user_input = None
        return await self._save_momentary(user_input)

    async def _save_momentary(self, user_input):
        current = self._momentary_current()
        if user_input is None:
            return self.async_show_form(step_id="momentary", data_schema=self._momentary_schema(current))
        parsed, errors = self._parse_momentary(user_input)
        if errors:
            return self.async_show_form(
                step_id="momentary", data_schema=self._momentary_schema(self._momentary_submitted(user_input)), errors=errors,
            )
        write_action(self.cfg, self._action_key or None, parsed)
        return self._finish(self._zone_title())

    def _momentary_current(self) -> dict:
        for action in parse_actions(self.cfg):
            if action["key"] == self._action_key:
                return action
        return {"color": "white", "duration": 10, "return": "restore"}

    def _momentary_submitted(self, user_input: dict) -> dict:
        lamps = _as_list(user_input.get("lamp"))
        return {
            "lamp": lamps[0] if lamps else "",
            "color": user_input.get("color") or "",
            "duration": user_input.get("duration", 10),
            "return": user_input.get("return") or "restore",
        }

    def _momentary_schema(self, current: dict) -> vol.Schema:
        lamp, lamp_sel = self._named(
            "lamp",
            sel.EntitySelector(sel.EntitySelectorConfig(domain="light", multiple=False)),
            current.get("lamp") or None,
        )
        color, color_sel = self._named("color", sel.TextSelector(), current.get("color") or "white")
        duration, duration_sel = self._named(
            "duration",
            sel.NumberSelector(sel.NumberSelectorConfig(min=1, max=86400, step=1, unit_of_measurement="s", mode=sel.NumberSelectorMode.BOX)),
            current.get("duration", 10),
        )
        choice, choice_sel = self._named(
            "return",
            sel.SelectSelector(sel.SelectSelectorConfig(
                options=["restore", "off"], translation_key="return_mode",
            )),
            current.get("return") or "restore",
        )
        return vol.Schema({lamp: lamp_sel, color: color_sel, duration: duration_sel, choice: choice_sel})

    def _named(self, label: str, selector, value: Any):
        if value in (None, "", []):
            return vol.Required(label), selector
        return vol.Required(label, description={"suggested_value": value}), selector

    def _parse_momentary(self, user_input: dict) -> tuple[dict | None, dict]:
        lamps = _as_list(user_input.get("lamp"))
        color = str(user_input.get("color") or "").strip()
        duration = _timeout(user_input.get("duration"))
        mode = user_input.get("return")
        errors: dict[str, str] = {}
        if len(lamps) != 1 or not lamps[0].startswith("light."):
            errors["lamp"] = "bad_lamp"
        if not color:
            errors["color"] = "need_color"
        if duration is None or duration < 1:
            errors["duration"] = "bad_duration"
        if mode not in ("restore", "off"):
            errors["return"] = "bad_return"
        if errors:
            return None, errors
        return {"lamp": lamps[0], "color": color, "duration": duration, "return": mode}, {}
