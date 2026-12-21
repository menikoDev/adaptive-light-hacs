"""Logbook events for a zone: its inputs, its decisions, and the service calls it makes."""
from __future__ import annotations

from .control import weighted_average
from .events import emit


def _logged_number(value):
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


class DecisionLogMixin:
    """Emits an event only when a logged value changes. Used by the manager."""

    def _emit(self, zone: str, entity: str, old, new, reason: str, **facts) -> None:
        emit(zone, entity, old, new, reason, self.now(), **facts)

    def _service_facts(self, zone: str, entity: str, want: str, data: dict) -> dict:
        spec = self.cfg.zones.get(zone) or {}
        threshold = int(spec.get("threshold") or 0)
        window_min = int(spec.get("window") or 10)
        level = self.estimate(zone) if zone in self.cfg.zones else None
        average = (
            weighted_average(self._lux_samples.get(zone, []), self.now(), window_min * 60.0)
            if threshold > 0 else None
        )
        found = self._owner_of(entity)
        rgb = data.get("rgb_color")
        if isinstance(rgb, list):
            rgb = ",".join(str(part) for part in rgb)
        elif "color_name" in data:
            rgb = data["color_name"]
        return {
            "service": "turn_on" if want == "on" else "turn_off",
            "rgb": rgb,
            "kelvin": data.get("color_temp_kelvin"),
            "brightness": data.get("brightness"),
            "presence": "on" if zone in self.cfg.zones and self.occupied(zone) else "off",
            "estimate": _logged_number(level),
            "average": None if average is None else _logged_number(round(float(average), 2)),
            "threshold": threshold,
            "window": window_min,
            "owner": found[1] if found else None,
        }

    def _log_value(self, zone: str, kind: str, entity: str, new: str, reason: str) -> None:
        key = (zone, kind)
        if key in self._log_state and self._log_state[key] == new:
            return
        old = self._log_state.get(key, "-")
        self._log_state[key] = new
        self._emit(zone, entity, old, new, reason)

    def _log_enabled(self, zone: str) -> None:
        new = "on" if self.enabled.get(zone, True) else "off"
        self._log_value(zone, "enabled", f"switch.{zone}_enabled", new, "enabled")

    def _log_occupied(self, zone: str) -> None:
        new = "on" if self.occupied(zone) else "off"
        self._log_value(zone, "occupied", f"binary_sensor.{zone}_occupied", new, "occupied")

    def _log_estimate(self, zone: str, spec: dict, level: float | None) -> None:
        new = "-" if level is None else f"{float(level):g}"
        self._log_value(zone, "estimate", spec.get("lux") or "estimate", new, "estimate")

    def _log_thresholds(self, zone: str, threshold: float, window_min: float) -> None:
        self._log_value(zone, "thresholds", zone, f"threshold={threshold:g},window={window_min:g}", "thresholds")

    def _log_decision(self, zone: str, new: str, reason: str) -> None:
        if self._decision.get(zone) == new and self._decision_reason.get(zone) == reason:
            return
        old = self._decision.get(zone, "-")
        self._decision[zone] = new
        self._decision_reason[zone] = reason
        self._emit(zone, zone, old, new, reason)

    def _on_reason(self, zone: str, threshold: float, average: float | None) -> str:
        if zone in self._recheck:
            return "save-recheck"
        if threshold > 0 and average is not None and average < threshold:
            return "average-below"
        return "presence"
