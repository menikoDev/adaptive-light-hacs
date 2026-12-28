"""Color and brightness: what a lamp reports, what a zone sends, and when the two are close."""
from __future__ import annotations

from typing import Any


def _color_matches(hass, entity: str, fields: dict) -> bool:
    """True when the lamp already shows the color and brightness we would send."""
    state = hass.states.get(entity)
    attrs = getattr(state, "attributes", None) or {}
    if "color_temp_kelvin" in fields:
        current = attrs.get("color_temp_kelvin")
        if not isinstance(current, (int, float)) or isinstance(current, bool):
            return False
        if int(current) != int(fields["color_temp_kelvin"]):
            return False
    if "rgb_color" in fields:
        current = attrs.get("rgb_color")
        if tuple(current or ()) != tuple(fields["rgb_color"]):
            return False
    if "color_name" in fields:
        return False
    if "brightness" in fields:
        current = attrs.get("brightness")
        if not isinstance(current, (int, float)) or isinstance(current, bool):
            return False
        if int(current) != int(fields["brightness"]):
            return False
    return True


_COLOR_KEYS = (
    "rgb_color", "rgbw_color", "rgbww_color", "hs_color", "xy_color", "color_temp_kelvin", "color_name",
)
_MODE_COLOR = {
    "rgb": "rgb_color",
    "rgbw": "rgbw_color",
    "rgbww": "rgbww_color",
    "hs": "hs_color",
    "xy": "xy_color",
    "color_temp": "color_temp_kelvin",
    "white": "color_temp_kelvin",
}


def _reported_light(state) -> dict[str, Any]:
    """Color and brightness still on a lamp state. One color, matching its color mode."""
    attrs = getattr(state, "attributes", None) or {}
    data: dict[str, Any] = {}
    brightness = _brightness_value(attrs.get("brightness"))
    if brightness is not None:
        data["brightness"] = brightness
    mode = attrs.get("color_mode")
    preferred = _MODE_COLOR.get(mode) if isinstance(mode, str) else None
    order = (preferred,) if preferred else _COLOR_KEYS
    seen = set()
    for key in (*order, *_COLOR_KEYS):
        if key in seen or key is None:
            continue
        seen.add(key)
        value = _color_value(key, attrs.get(key))
        if value is not None:
            data[key] = value
            break
    return data


def _brightness_value(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    number = int(value)
    if number < 1 or number > 255:
        return None
    return number


def _color_value(key: str, value: Any) -> Any:
    if key == "color_name":
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None
    if key == "color_temp_kelvin":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if isinstance(value, float) and not value.is_integer():
            return None
        number = int(value)
        if number < 1000 or number > 10000:
            return None
        return number
    size = {"rgb_color": 3, "rgbw_color": 4, "rgbww_color": 5, "hs_color": 2, "xy_color": 2}.get(key)
    if size is None or not isinstance(value, (list, tuple)) or len(value) != size:
        return None
    numbers = []
    for part in value:
        if isinstance(part, bool) or not isinstance(part, (int, float)):
            return None
        numbers.append(part)
    if key in ("rgb_color", "rgbw_color", "rgbww_color"):
        if any((isinstance(part, float) and not part.is_integer()) or not (0 <= int(part) <= 255) for part in numbers):
            return None
        return [int(part) for part in numbers]
    if key == "hs_color":
        hue, sat = numbers
        if not 0 <= float(hue) <= 360 or not 0 <= float(sat) <= 100:
            return None
        return [float(hue), float(sat)]
    x_value, y_value = numbers
    if not 0 <= float(x_value) <= 1 or not 0 <= float(y_value) <= 1:
        return None
    return [float(x_value), float(y_value)]


def _with_lamp_light(zone_fields: dict, lamp_fields: dict) -> dict:
    """Zone color and brightness win. The lamp fills whichever of the two the zone left out."""
    data = dict(zone_fields)
    zone_color = any(key in data for key in _COLOR_KEYS)
    if "brightness" not in data and "brightness" in lamp_fields:
        data["brightness"] = lamp_fields["brightness"]
    if not zone_color:
        for key in _COLOR_KEYS:
            if key in lamp_fields:
                data[key] = lamp_fields[key]
                break
    return data


def _group_lamps(planned: list[tuple[str, dict]]) -> list[tuple[dict, list[str]]]:
    """Lamps that share one color and brightness go in one call. Others stay apart."""
    groups: list[tuple[dict, list[str]]] = []
    index: dict[tuple, int] = {}
    for entity, fields in planned:
        key = _payload_key(fields)
        slot = index.get(key)
        if slot is None:
            index[key] = len(groups)
            groups.append((fields, [entity]))
        else:
            groups[slot][1].append(entity)
    return groups


def _payload_key(fields: dict) -> tuple:
    items = []
    for key in sorted(fields):
        value = fields[key]
        if isinstance(value, list):
            value = tuple(value)
        items.append((key, value))
    return tuple(items)


def _service_color(spec: dict) -> dict[str, Any]:
    """Held color and brightness for turn_on. RGB wins. Kelvin is used when RGB is empty."""
    data: dict[str, Any] = {}
    if spec.get("hold_color") is True:
        # A chosen RGB is the color. Kelvin is only used when red, green, and blue are all empty.
        chosen = _color_data(spec.get("color"))
        if chosen:
            data.update(chosen)
        else:
            kelvin = spec.get("color_temp")
            if isinstance(kelvin, int) and not isinstance(kelvin, bool):
                data["color_temp_kelvin"] = kelvin
    if spec.get("hold_brightness") is True:
        bright = spec.get("brightness")
        if isinstance(bright, int) and not isinstance(bright, bool):
            data["brightness"] = bright
    return data


def _has_color(fields: dict | None) -> bool:
    """True when turn_on fields carry an RGB, a color name, or kelvin."""
    return bool(fields) and any(key in fields for key in ("rgb_color", "color_name", "color_temp_kelvin"))


def _manual_control(fields: dict) -> bool | str | None:
    """Adaptive Lighting ``manual_control`` value for the fields we actually send.

    One call has to carry every mark: a later call replaces the earlier one.
    True marks both color and brightness. An empty held color adds no field and
    does not ask Adaptive Lighting to do anything.
    """
    color = any(key in fields for key in ("color_temp_kelvin", "rgb_color", "color_name"))
    bright = "brightness" in fields
    if color and bright:
        return True
    if color:
        return "color"
    if bright:
        return "brightness"
    return None


def _color_data(color: Any) -> dict[str, Any]:
    """Service fields for a chosen color. Empty sends nothing, so Adaptive Lighting keeps the lamp."""
    if isinstance(color, str) and color.strip():
        return {"color_name": color.strip()}
    if (
        isinstance(color, list)
        and len(color) == 3
        and all(isinstance(part, int) and not isinstance(part, bool) and 0 <= part <= 255 for part in color)
    ):
        return {"rgb_color": list(color)}
    return {}


def _adaptive_lighting_context(state) -> bool:
    """Adaptive Lighting puts ``:al:`` in the id of every context it creates."""
    ctx = getattr(state, "context", None)
    for value in (getattr(ctx, "id", None), getattr(ctx, "parent_id", None)):
        if isinstance(value, str) and ":al:" in value:
            return True
    return False


def _held_part(state, held: dict) -> dict:
    """The lamp's color and brightness, only for the parts the zone holds."""
    attrs = getattr(state, "attributes", None) or {}
    data: dict[str, Any] = {}
    if any(key in held for key in _COLOR_KEYS):
        kelvin = _color_value("color_temp_kelvin", attrs.get("color_temp_kelvin"))
        rgb = _color_value("rgb_color", attrs.get("rgb_color"))
        if attrs.get("color_mode") in ("color_temp", "white") and kelvin is not None:
            data["color_temp_kelvin"] = kelvin
        elif rgb is not None:
            data["rgb_color"] = rgb
        elif kelvin is not None:
            data["color_temp_kelvin"] = kelvin
    if "brightness" in held:
        bright = _brightness_value(attrs.get("brightness"))
        if bright is not None:
            data["brightness"] = bright
    return data


def _light_close(state, fields: dict) -> bool:
    """True when the lamp shows about the color and brightness in ``fields``.

    Lamps report a little off what they were sent: green 0,255,0 comes back as 4,255,0.
    """
    if state is None or getattr(state, "state", None) != "on":
        return False
    attrs = getattr(state, "attributes", None) or {}
    if "brightness" in fields:
        bright = _brightness_value(attrs.get("brightness"))
        if bright is None or abs(bright - int(fields["brightness"])) > 3:
            return False
    if "color_temp_kelvin" in fields:
        want = int(fields["color_temp_kelvin"])
        kelvin = _color_value("color_temp_kelvin", attrs.get("color_temp_kelvin"))
        if kelvin is None or attrs.get("color_mode") not in (None, "color_temp", "white"):
            return False
        if abs(kelvin - want) > max(60, want * 0.03):
            return False
    if "rgb_color" in fields:
        rgb = _color_value("rgb_color", attrs.get("rgb_color"))
        if rgb is None or attrs.get("color_mode") in ("color_temp", "white"):
            return False
        if max(abs(a - int(b)) for a, b in zip(rgb, fields["rgb_color"])) > 16:
            return False
    if any(key in fields for key in _COLOR_KEYS if key not in ("rgb_color", "color_temp_kelvin")):
        return False
    return True


async def mark_adaptive_lighting(hass, lamps: list[str], manual: bool | str) -> None:
    """Ask Adaptive Lighting not to adapt one attribute, or to take the lamp back.

    ``manual`` is ``"color"``, ``"brightness"``, or True for both. False clears
    every mark. A held color that is empty does not reach this method: there is
    nothing to protect, and the call would force Adaptive Lighting to adapt.
    Clearing happens only after the lamp is already off, so that service cannot
    turn it back on. The switch's own settings are left alone.
    """
    if not lamps:
        return
    services = getattr(hass, "services", None)
    has = getattr(services, "has_service", None)
    if not callable(has) or not has("adaptive_lighting", "set_manual_control"):
        return
    try:
        await services.async_call(
            "adaptive_lighting",
            "set_manual_control",
            {"lights": list(lamps), "manual_control": manual},
        )
    except Exception:
        return
