"""A color or brightness set by hand on a held lamp is kept, and remembered if the zone says so."""
import types

from adaptive_light.manager import AdaptiveLightManager
from adaptive_light.model import Config

from test_presence import Home, _State, run

GREEN = {"rgb_color": (4, 255, 0), "color_mode": "hs", "brightness": 200}
RED = {"rgb_color": (255, 0, 0), "color_mode": "hs", "brightness": 120}


def _desk(home, **extra):
    zone = {
        "key": "desk", "name": "Desk", "lamps": ["light.desk"], "presence": ["binary_sensor.p"],
        "off_timeout": 30, "entry_delay": 0, "threshold": 0,
        "color": [0, 255, 0], "brightness": 200, "hold_color": True, "hold_brightness": True,
    }
    zone.update(extra)
    home.states.set("binary_sensor.p", "on")
    home.states.set("light.desk", "off")
    return AdaptiveLightManager(home, {"version": 5, "zones": [zone]}, now=home.now)


def _report(home, mgr, state, attrs=None, context=None):
    old = home.states.get("light.desk")
    home.states.set("light.desk", state, attrs or {}, context)
    run(mgr._on_event(types.SimpleNamespace(data={
        "entity_id": "light.desk", "old_state": old, "new_state": home.states.get("light.desk"),
    })))


def _turn_ons(home, start=0):
    return [call[2] for call in home.services.calls[start:] if call[:2] == ("light", "turn_on")]


def _lit(home, mgr):
    assert run(mgr.apply("desk")) == "on"
    _report(home, mgr, "on", GREEN)


def test_a_hand_color_stays_while_the_lamp_is_on():
    home = Home()
    mgr = _desk(home)
    _lit(home, mgr)
    assert _turn_ons(home)[0]["rgb_color"] == [0, 255, 0]
    home.t = 10
    mark = len(home.services.calls)
    _report(home, mgr, "on", RED)
    assert _turn_ons(home, mark) == []
    home.t = 20
    assert run(mgr.apply("desk")) == "on"
    assert _turn_ons(home, mark) == []


def test_the_lamp_settling_and_adaptive_lighting_do_not_count_as_a_hand_change():
    home = Home()
    mgr = _desk(home)
    assert run(mgr.apply("desk")) == "on"
    home.t = 1
    mark = len(home.services.calls)
    _report(home, mgr, "on", RED)
    assert _turn_ons(home, mark)[-1]["rgb_color"] == [0, 255, 0]
    _report(home, mgr, "on", GREEN)
    home.t = 20
    mark = len(home.services.calls)
    ctx = types.SimpleNamespace(id="01KABCDEFG:al:1a2b3c:srvc:0", parent_id=None, user_id=None)
    _report(home, mgr, "on", RED, ctx)
    assert _turn_ons(home, mark)[-1]["rgb_color"] == [0, 255, 0]


def test_a_close_report_is_not_a_hand_change_and_sends_nothing():
    home = Home()
    mgr = _desk(home)
    _lit(home, mgr)
    home.t = 10
    mark = len(home.services.calls)
    _report(home, mgr, "on", {"rgb_color": (0, 250, 6), "color_mode": "hs", "brightness": 201})
    assert _turn_ons(home, mark) == []
    assert mgr._manual_light == {}


def _off_then_on(home, mgr):
    home.t = 100
    home.states.set("binary_sensor.p", "off")
    run(mgr.apply("desk"))
    home.t = 200
    assert run(mgr.apply("desk")) == "off"
    _report(home, mgr, "off")
    home.t = 300
    home.states.set("binary_sensor.p", "on")
    mark = len(home.services.calls)
    assert run(mgr.apply("desk")) == "on"
    return _turn_ons(home, mark)


def test_a_remembered_hand_color_comes_back_after_the_zone_turned_the_lamp_off():
    home = Home()
    mgr = _desk(home)
    _lit(home, mgr)
    home.t = 10
    _report(home, mgr, "on", RED)
    sent = _off_then_on(home, mgr)
    assert sent and all(call.get("rgb_color") == [255, 0, 0] for call in sent)
    assert sent[0]["brightness"] == 120


def test_without_remembering_the_zone_color_comes_back_after_off():
    home = Home()
    mgr = _desk(home, remember_manual=False)
    _lit(home, mgr)
    home.t = 10
    _report(home, mgr, "on", RED)
    sent = _off_then_on(home, mgr)
    assert sent and all(call.get("rgb_color") == [0, 255, 0] for call in sent)


def test_with_keep_off_the_zone_paints_over_a_hand_color_at_once():
    home = Home()
    mgr = _desk(home, respect_manual=False)
    _lit(home, mgr)
    home.t = 10
    mark = len(home.services.calls)
    _report(home, mgr, "on", RED)
    assert _turn_ons(home, mark)[-1]["rgb_color"] == [0, 255, 0]


def test_switching_the_zone_off_and_on_forgets_the_hand_color():
    home = Home()
    mgr = _desk(home)
    _lit(home, mgr)
    home.t = 10
    _report(home, mgr, "on", RED)
    mgr.set_enabled("desk", False)
    mgr.set_enabled("desk", True)
    mark = len(home.services.calls)
    assert run(mgr.apply("desk")) == "on"
    assert _turn_ons(home, mark)[-1]["rgb_color"] == [0, 255, 0]


def test_the_start_of_active_hours_forgets_the_hand_color():
    from datetime import datetime

    clock = {"now": datetime(2026, 12, 20, 10, 0)}
    home = Home()
    home.states.set("binary_sensor.p", "on")
    home.states.set("light.desk", "off")
    mgr = AdaptiveLightManager(home, {"version": 5, "zones": [{
        "key": "desk", "name": "Desk", "lamps": ["light.desk"], "presence": ["binary_sensor.p"],
        "off_timeout": 30, "entry_delay": 0, "threshold": 0,
        "color": [0, 255, 0], "hold_color": True,
        "active_hours": True, "active_start": "09:00", "active_end": "17:00",
    }]}, now=home.now, local_now=lambda: clock["now"])
    assert run(mgr.apply("desk")) == "on"
    _report(home, mgr, "on", GREEN)
    home.t = 10
    _report(home, mgr, "on", RED)
    assert ("desk", "light.desk") in mgr._manual_light
    clock["now"] = datetime(2026, 12, 20, 18, 0)
    run(mgr.apply("desk"))
    assert ("desk", "light.desk") in mgr._manual_light
    clock["now"] = datetime(2026, 12, 21, 9, 0)
    run(mgr.apply("desk"))
    assert mgr._manual_light == {}


def test_a_hand_white_is_kept_as_kelvin():
    home = Home()
    mgr = _desk(home, hold_brightness=False)
    _lit(home, mgr)
    home.t = 10
    _report(home, mgr, "on", {"color_temp_kelvin": 2700, "rgb_color": (255, 167, 87), "color_mode": "color_temp", "brightness": 90})
    assert mgr._manual_light[("desk", "light.desk")] == {"color_temp_kelvin": 2700}
    sent = _off_then_on(home, mgr)
    assert sent and sent[-1].get("color_temp_kelvin") == 2700 and "rgb_color" not in sent[-1]


def test_a_zone_without_held_color_ignores_hand_changes():
    home = Home()
    mgr = _desk(home, hold_color=False, hold_brightness=False)
    _lit(home, mgr)
    home.t = 10
    _report(home, mgr, "on", RED)
    assert mgr._manual_light == {}


def test_both_options_default_to_on_and_can_be_turned_off():
    base = {"key": "z", "name": "Z", "lamps": ["light.a"], "presence": ["binary_sensor.p"], "off_timeout": 30}
    zone = Config.from_dict({"version": 5, "zones": [base]}).zones["z"]
    assert zone["respect_manual"] is True and zone["remember_manual"] is True
    off = Config.from_dict({"version": 5, "zones": [{**base, "respect_manual": False, "remember_manual": False}]}).zones["z"]
    assert off["respect_manual"] is False and off["remember_manual"] is False
