"""Night light, steps up while somebody stays, wall switch = bright, and dimming before off."""
import types
from datetime import datetime

from adaptive_light.manager import AdaptiveLightManager
from adaptive_light.model import Config
from adaptive_light.night_light import dim_level, night_fields, wall_switch

from test_presence import Home, _State, run

AL = ("adaptive_lighting", "set_manual_control")


class Clock:
    """Wall time for the window, and seconds for timers."""

    def __init__(self, hour=0, minute=0):
        self.home = Home()
        self.home.services._available.add(AL)
        self.hour, self.minute = hour, minute

    def local(self):
        return datetime(2026, 12, 21, self.hour, self.minute)


def _kitchen(clock, lamps=("light.k",), **extra):
    zone = {
        "key": "kitchen", "name": "Kitchen", "lamps": list(lamps), "presence": ["binary_sensor.p"],
        "off_timeout": 60, "entry_delay": 0, "threshold": 0,
        "night_light": True, "night_light_start": "23:00", "night_light_end": "07:30",
    }
    zone.update(extra)
    clock.home.states.set("binary_sensor.p", "off")
    for lamp in lamps:
        clock.home.states.set(lamp, "off")
    mgr = AdaptiveLightManager(
        clock.home, {"version": 5, "zones": [zone]}, now=clock.home.now, local_now=clock.local,
    )
    # No Home Assistant timers here: the tests call apply at the times a timer would.
    mgr.armed = []
    mgr._arm = mgr.armed.append
    return mgr


def _calls(home, start=0):
    return home.services.calls[start:]


def _turn_ons(home, start=0):
    return [call[2] for call in home.services.calls[start:] if call[:2] == ("light", "turn_on")]


def _marks(home, start=0):
    return [call[2] for call in home.services.calls[start:] if call[:2] == AL]


def _report(home, mgr, entity, state, attrs=None, context=None):
    old = home.states.get(entity)
    home.states.set(entity, state, attrs or {}, context)
    run(mgr._on_event(types.SimpleNamespace(data={
        "entity_id": entity, "old_state": old, "new_state": home.states.get(entity),
    })))


def _enter(clock, mgr):
    clock.home.states.set("binary_sensor.p", "on")
    return run(mgr.apply("kitchen"))


# Night light


def test_at_night_the_first_turn_on_is_already_dim_and_warm():
    clock = Clock(1, 0)
    mgr = _kitchen(clock)
    # The lamp last showed day brightness. That level must never be sent at night.
    clock.home.states.set("light.k", "off", {"brightness": 255, "color_temp_kelvin": 4000, "color_mode": "color_temp"})
    assert _enter(clock, mgr) == "on"
    calls = _calls(clock.home)
    assert calls[0] == (*AL, {"lights": ["light.k"], "manual_control": True})
    assert calls[1] == ("light", "turn_on", {"entity_id": ["light.k"], "brightness": 76, "color_temp_kelvin": 2200})


def test_by_day_night_light_changes_nothing():
    clock = Clock(14, 0)
    mgr = _kitchen(clock)
    assert _enter(clock, mgr) == "on"
    assert _calls(clock.home) == [("light", "turn_on", {"entity_id": ["light.k"]})]


def test_the_window_crosses_midnight_and_ends_at_until():
    clock = Clock(23, 0)
    mgr = _kitchen(clock)
    _enter(clock, mgr)
    assert _turn_ons(clock.home)[0]["brightness"] == 76
    clock = Clock(7, 30)
    mgr = _kitchen(clock)
    _enter(clock, mgr)
    assert _turn_ons(clock.home)[0] == {"entity_id": ["light.k"]}


def test_brightness_and_color_come_from_the_zone():
    clock = Clock(2, 0)
    mgr = _kitchen(clock, night_light_brightness=10, night_light_color_temp=1800)
    _enter(clock, mgr)
    assert _turn_ons(clock.home)[0]["brightness"] == 26
    assert _turn_ons(clock.home)[0]["color_temp_kelvin"] == 1800


def test_a_lamp_lit_before_the_window_keeps_its_light():
    clock = Clock(22, 59)
    mgr = _kitchen(clock)
    _enter(clock, mgr)
    clock.home.states.set("light.k", "on", {"brightness": 200})
    clock.hour, clock.minute = 23, 5
    clock.home.t = 360
    mark = len(clock.home.services.calls)
    assert run(mgr.apply("kitchen")) == "on"
    assert _turn_ons(clock.home, mark) == []


def test_at_the_end_of_the_window_lit_lamps_go_back_to_adaptive_lighting():
    clock = Clock(7, 0)
    mgr = _kitchen(clock)
    _enter(clock, mgr)
    clock.home.states.set("light.k", "on", {"brightness": 76, "color_temp_kelvin": 2200, "color_mode": "color_temp"})
    clock.hour, clock.minute = 7, 30
    clock.home.t = 1800
    mark = len(clock.home.services.calls)
    run(mgr.apply("kitchen"))
    assert _marks(clock.home, mark) == [{"lights": ["light.k"], "manual_control": False}]
    assert _turn_ons(clock.home, mark) == []
    assert mgr._night == {}


def test_the_next_night_starts_again_after_the_lamps_went_off():
    clock = Clock(1, 0)
    mgr = _kitchen(clock)
    _enter(clock, mgr)
    assert "kitchen" in mgr._night
    _report(clock.home, mgr, "light.k", "off")
    assert mgr._night == {}


def test_a_level_set_by_hand_at_night_does_not_carry_into_the_next_night():
    clock = Clock(1, 0)
    mgr = _kitchen(clock)
    _enter(clock, mgr)
    _report(clock.home, mgr, "light.k", "on", {"brightness": 76, "color_temp_kelvin": 2200, "color_mode": "color_temp"})
    clock.home.t = 20
    _report(clock.home, mgr, "light.k", "on", {"brightness": 180, "color_temp_kelvin": 2200, "color_mode": "color_temp"})
    assert mgr._manual_light
    clock.home.t = 40
    clock.home.states.set("binary_sensor.p", "off")
    run(mgr.apply("kitchen"))
    clock.home.t = 100
    assert run(mgr.apply("kitchen")) == "off"
    _report(clock.home, mgr, "light.k", "off")
    assert mgr._manual_light == {}
    clock.home.t = 500
    mark = len(clock.home.services.calls)
    _enter(clock, mgr)
    assert _turn_ons(clock.home, mark)[0]["brightness"] == 76


# Steps up


def _lit_at_night(clock, mgr):
    assert _enter(clock, mgr) == "on"
    clock.home.states.set("light.k", "on", night_fields(mgr.cfg.zones["kitchen"], 0) | {"color_mode": "color_temp"})


def test_while_somebody_stays_each_interval_is_one_step_brighter_and_cooler():
    clock = Clock(1, 0)
    mgr = _kitchen(clock, steps=True, step_count=3, step_percent=15, step_interval=30)
    _lit_at_night(clock, mgr)
    sent = []
    for second in (30, 60, 90, 120, 150):
        clock.home.t = second
        mark = len(clock.home.services.calls)
        run(mgr.apply("kitchen"))
        for data in _turn_ons(clock.home, mark)[:1]:
            sent.append((second, data["brightness"], data["color_temp_kelvin"], data["transition"]))
            clock.home.states.set("light.k", "on", {
                "brightness": data["brightness"], "color_temp_kelvin": data["color_temp_kelvin"], "color_mode": "color_temp",
            })
    # 30 → 45 → 60 → 75 percent, 2200 → 2500 → 2800 → 3100 K, then it stays.
    assert sent == [(30, 115, 2500, 2), (60, 153, 2800, 2), (90, 191, 3100, 2)]


def test_a_step_waits_for_somebody_in_the_zone():
    clock = Clock(1, 0)
    mgr = _kitchen(clock, steps=True)
    _lit_at_night(clock, mgr)
    clock.home.states.set("binary_sensor.p", "off")
    clock.home.t = 40
    mark = len(clock.home.services.calls)
    run(mgr.apply("kitchen"))
    assert _turn_ons(clock.home, mark) == []
    assert mgr._night["kitchen"]["stage"] == 0
    clock.home.states.set("binary_sensor.p", "on")
    clock.home.t = 45
    run(mgr.apply("kitchen"))
    assert mgr._night["kitchen"]["stage"] == 1


def test_without_steps_the_night_light_stays_dim():
    clock = Clock(1, 0)
    mgr = _kitchen(clock)
    _lit_at_night(clock, mgr)
    clock.home.t = 600
    mark = len(clock.home.services.calls)
    run(mgr.apply("kitchen"))
    assert _turn_ons(clock.home, mark) == []


def test_the_timer_wakes_for_the_next_step():
    clock = Clock(1, 0)
    mgr = _kitchen(clock, steps=True, step_interval=30)
    _lit_at_night(clock, mgr)
    clock.home.t = 10
    assert mgr._pending_delay("kitchen") == 20


# Wall switch


def test_a_wall_switch_at_night_leaves_the_lamp_bright_and_tells_adaptive_lighting():
    clock = Clock(1, 0)
    mgr = _kitchen(clock)
    clock.home.states.set("binary_sensor.p", "on")
    _report(clock.home, mgr, "light.k", "on", {"brightness": 255, "color_temp_kelvin": 2702, "color_mode": "color_temp"})
    assert mgr._wall == {"light.k"}
    assert _marks(clock.home) == [{"lights": ["light.k"], "manual_control": True}]
    clock.home.t = 5
    mark = len(clock.home.services.calls)
    run(mgr.apply("kitchen"))
    assert _turn_ons(clock.home, mark) == []
    assert mgr._manual_light == {}


def test_a_lit_dim_lamp_that_jumps_to_full_is_a_wall_switch_too():
    clock = Clock(1, 0)
    mgr = _kitchen(clock)
    _lit_at_night(clock, mgr)
    clock.home.t = 20
    _report(clock.home, mgr, "light.k", "on", {"brightness": 254, "color_temp_kelvin": 2700, "color_mode": "color_temp"})
    assert mgr._wall == {"light.k"}


def test_the_wall_switch_mark_ends_when_the_lamp_goes_off():
    clock = Clock(1, 0)
    mgr = _kitchen(clock)
    _report(clock.home, mgr, "light.k", "on", {"brightness": 255})
    _report(clock.home, mgr, "light.k", "off")
    assert mgr._wall == set()
    clock.home.t = 10
    mark = len(clock.home.services.calls)
    _enter(clock, mgr)
    assert _turn_ons(clock.home, mark)[0]["brightness"] == 76


def test_full_brightness_by_day_is_not_a_wall_switch():
    clock = Clock(14, 0)
    mgr = _kitchen(clock)
    _report(clock.home, mgr, "light.k", "on", {"brightness": 255})
    assert mgr._wall == set()


def test_full_brightness_the_zone_just_sent_is_not_a_wall_switch():
    clock = Clock(1, 0)
    mgr = _kitchen(clock, night_light_brightness=100)
    _enter(clock, mgr)
    clock.home.t = 1
    _report(clock.home, mgr, "light.k", "on", {"brightness": 255})
    assert mgr._wall == set()


def test_adaptive_lighting_at_full_brightness_is_not_a_wall_switch():
    clock = Clock(1, 0)
    mgr = _kitchen(clock)
    ctx = types.SimpleNamespace(id="01KABCDEFG:al:1a2b3c:srvc:0", parent_id=None, user_id=None)
    _report(clock.home, mgr, "light.k", "on", {"brightness": 255}, ctx)
    assert mgr._wall == set()


def test_wall_switch_rule_by_itself():
    on = lambda level: _State("on", {"brightness": level})  # noqa: E731
    assert wall_switch(_State("off"), on(255))
    assert wall_switch(None, on(250))
    assert wall_switch(on(76), on(254))
    assert not wall_switch(_State("off"), on(249))
    assert not wall_switch(on(255), on(255))
    assert not wall_switch(_State("off"), _State("on"))


def test_a_wall_switch_with_nobody_seen_still_turns_off_after_the_timeout():
    clock = Clock(1, 0)
    mgr = _kitchen(clock)
    _report(clock.home, mgr, "light.k", "on", {"brightness": 255})
    assert mgr.armed == ["kitchen"]
    assert mgr._pending_delay("kitchen") == 60
    clock.home.t = 59
    assert run(mgr.apply("kitchen")) == "wait"
    clock.home.t = 60
    assert run(mgr.apply("kitchen")) == "off"
    assert _calls(clock.home)[-1] == ("light", "turn_off", {"entity_id": ["light.k"]})


def test_by_day_a_wall_switch_with_nobody_seen_also_starts_the_timeout():
    clock = Clock(14, 0)
    mgr = _kitchen(clock)
    _report(clock.home, mgr, "light.k", "on", {"brightness": 254})
    assert mgr._wall == set()
    assert mgr.armed == ["kitchen"]
    clock.home.t = 60
    assert run(mgr.apply("kitchen")) == "off"


def test_a_wall_switch_with_somebody_there_keeps_the_light_while_they_stay():
    clock = Clock(1, 0)
    mgr = _kitchen(clock)
    clock.home.states.set("binary_sensor.p", "on")
    _report(clock.home, mgr, "light.k", "on", {"brightness": 255})
    assert mgr.armed == []
    clock.home.t = 3600
    assert run(mgr.apply("kitchen")) == "on"
    assert [call for call in _calls(clock.home) if call[:2] == ("light", "turn_off")] == []


def test_a_dim_change_by_hand_does_not_start_the_timeout():
    clock = Clock(14, 0)
    mgr = _kitchen(clock)
    _report(clock.home, mgr, "light.k", "on", {"brightness": 120})
    assert mgr.armed == []


def test_the_wall_switch_mark_goes_when_the_power_is_cut():
    clock = Clock(1, 0)
    mgr = _kitchen(clock)
    clock.home.states.set("binary_sensor.p", "on")
    _report(clock.home, mgr, "light.k", "on", {"brightness": 255})
    _report(clock.home, mgr, "light.k", "unavailable")
    assert mgr._wall == set()
    # Power back by day: Adaptive Lighting and the zone treat it as an ordinary lamp.
    clock.hour = 9
    clock.home.t = 100
    _report(clock.home, mgr, "light.k", "on", {"brightness": 254})
    assert mgr._wall == set()


def test_the_wall_switch_mark_ends_with_the_night_window():
    clock = Clock(7, 0)
    mgr = _kitchen(clock)
    clock.home.states.set("binary_sensor.p", "on")
    _report(clock.home, mgr, "light.k", "on", {"brightness": 255})
    assert mgr._pending_delay("kitchen") == 30 * 60
    clock.hour, clock.minute = 7, 30
    clock.home.t = 1800
    mark = len(clock.home.services.calls)
    run(mgr.apply("kitchen"))
    assert mgr._wall == set()
    assert _marks(clock.home, mark) == [{"lights": ["light.k"], "manual_control": False}]


# Long mode after a wall switch


def _long(clock, **extra):
    return _kitchen(clock, wall_switch=True, wall_timeout=600, **extra)


def test_long_mode_counts_a_wall_switch_by_day_and_waits_the_long_timeout():
    clock = Clock(14, 0)
    mgr = _long(clock)
    _report(clock.home, mgr, "light.k", "on", {"brightness": 254})
    assert mgr._wall == {"light.k"}
    assert _marks(clock.home) == [{"lights": ["light.k"], "manual_control": True}]
    assert mgr._pending_delay("kitchen") == 600
    clock.home.t = 599
    assert run(mgr.apply("kitchen")) == "wait"
    clock.home.t = 600
    assert run(mgr.apply("kitchen")) == "off"
    assert _calls(clock.home)[-1] == ("light", "turn_off", {"entity_id": ["light.k"]})


def test_long_mode_every_presence_change_starts_the_wait_again():
    clock = Clock(14, 0)
    mgr = _long(clock)
    _report(clock.home, mgr, "light.k", "on", {"brightness": 254})
    clock.home.t = 500
    _report(clock.home, mgr, "binary_sensor.p", "on")
    clock.home.t = 900
    assert run(mgr.apply("kitchen")) == "on"
    # Nothing was sent: the lamp stays at the level the wall switch gave it.
    assert _turn_ons(clock.home) == []
    _report(clock.home, mgr, "binary_sensor.p", "off")
    assert mgr._pending_delay("kitchen") == 600
    clock.home.t = 1499
    assert run(mgr.apply("kitchen")) == "wait"
    clock.home.t = 1500
    assert run(mgr.apply("kitchen")) == "off"


def test_long_mode_a_change_at_the_lamp_by_hand_starts_the_wait_again():
    clock = Clock(14, 0)
    mgr = _long(clock)
    _report(clock.home, mgr, "light.k", "on", {"brightness": 254})
    clock.home.t = 400
    _report(clock.home, mgr, "light.k", "on", {"brightness": 180})
    assert mgr._wall == {"light.k"}
    assert mgr._pending_delay("kitchen") == 600
    clock.home.t = 999
    assert run(mgr.apply("kitchen")) == "wait"


def test_long_mode_room_light_does_not_turn_the_lamp_off():
    clock = Clock(14, 0)
    mgr = _long(clock, threshold=50, lux="sensor.lux")
    clock.home.states.set("sensor.lux", "400")
    clock.home.states.set("binary_sensor.p", "on")
    _report(clock.home, mgr, "light.k", "on", {"brightness": 254})
    clock.home.t = 60
    run(mgr.apply("kitchen"))
    assert [call for call in _calls(clock.home) if call[:2] == ("light", "turn_off")] == []


def test_long_mode_dims_with_steps_before_off():
    clock = Clock(14, 0)
    mgr = _long(clock, steps=True, step_count=2, step_percent=20, step_interval=30)
    _report(clock.home, mgr, "light.k", "on", {"brightness": 254})
    clock.home.t = 600
    assert run(mgr.apply("kitchen")) == "dim"
    assert _turn_ons(clock.home)[-1]["brightness"] == 203


def test_long_mode_keeps_the_mark_past_the_night_window():
    clock = Clock(7, 0)
    mgr = _long(clock)
    clock.home.states.set("binary_sensor.p", "on")
    _report(clock.home, mgr, "light.k", "on", {"brightness": 255})
    clock.hour, clock.minute = 7, 30
    clock.home.t = 1800
    mark = len(clock.home.services.calls)
    run(mgr.apply("kitchen"))
    assert mgr._wall == {"light.k"}
    assert _marks(clock.home, mark) == []


def test_without_long_mode_the_normal_timeout_still_applies():
    clock = Clock(1, 0)
    mgr = _kitchen(clock)
    _report(clock.home, mgr, "light.k", "on", {"brightness": 255})
    assert mgr._pending_delay("kitchen") == 60


def test_long_mode_ends_when_the_lamp_goes_off():
    clock = Clock(14, 0)
    mgr = _long(clock)
    _report(clock.home, mgr, "light.k", "on", {"brightness": 254})
    _report(clock.home, mgr, "light.k", "off")
    assert mgr._wall == set()
    clock.home.states.set("binary_sensor.p", "on")
    clock.home.t = 10
    run(mgr.apply("kitchen"))
    clock.home.states.set("binary_sensor.p", "off")
    clock.home.t = 20
    run(mgr.apply("kitchen"))
    assert mgr._pending_delay("kitchen") == 60


# Dimming before off


def _day_lit(clock, mgr, level=200):
    assert _enter(clock, mgr) == "on"
    clock.home.states.set("light.k", "on", {"brightness": level})


def _leave(clock, mgr, at=100):
    clock.home.t = at
    clock.home.states.set("binary_sensor.p", "off")
    run(mgr.apply("kitchen"))


def test_after_the_timeout_the_lamps_dim_step_by_step_and_then_turn_off():
    clock = Clock(14, 0)
    mgr = _kitchen(clock, steps=True, step_count=3, step_percent=15, step_interval=30)
    _day_lit(clock, mgr)
    _leave(clock, mgr)
    seen = []
    for second in (160, 170, 190, 220, 250):
        clock.home.t = second
        mark = len(clock.home.services.calls)
        result = run(mgr.apply("kitchen"))
        for domain, service, data in _calls(clock.home, mark):
            if domain == "light":
                seen.append((second, result, service, data.get("brightness"), data.get("transition")))
    # 200 → 162 → 124 → 85 (15 % of 255 is 38 per step), then off.
    assert seen == [
        (160, "dim", "turn_on", 162, 2),
        (190, "dim", "turn_on", 124, 2),
        (220, "dim", "turn_on", 85, 2),
        (250, "off", "turn_off", None, None),
    ]


def test_dimming_tells_adaptive_lighting_once_and_releases_after_off():
    clock = Clock(14, 0)
    mgr = _kitchen(clock, steps=True, step_count=1, step_interval=30)
    _day_lit(clock, mgr)
    _leave(clock, mgr)
    clock.home.t = 160
    mark = len(clock.home.services.calls)
    run(mgr.apply("kitchen"))
    assert _marks(clock.home, mark) == [{"lights": ["light.k"], "manual_control": "brightness"}]
    clock.home.t = 190
    mark = len(clock.home.services.calls)

    async def _off(domain, service, data, **kwargs):
        clock.home.services.calls.append((domain, service, dict(data)))
        if service == "turn_off":
            clock.home.states.set("light.k", "off")
    clock.home.services.async_call = _off
    assert run(mgr.apply("kitchen")) == "off"
    assert _marks(clock.home, mark) == [{"lights": ["light.k"], "manual_control": False}]


def test_dimming_never_goes_below_one():
    spec = {"step_percent": 40}
    assert dim_level(76, spec, 1) == 1
    assert dim_level(200, spec, 1) == 98


def test_coming_back_while_dimming_brings_the_light_back_at_once():
    clock = Clock(14, 0)
    # An entry delay does not hold the light back: the person never left the lamp's sight.
    mgr = _kitchen(clock, steps=True, entry_delay=5)
    assert _enter(clock, mgr) == "wait"
    clock.home.t = 10
    assert run(mgr.apply("kitchen")) == "on"
    clock.home.states.set("light.k", "on", {"brightness": 200})
    _leave(clock, mgr)
    clock.home.t = 160
    run(mgr.apply("kitchen"))
    clock.home.states.set("light.k", "on", {"brightness": 162})
    clock.home.t = 175
    clock.home.states.set("binary_sensor.p", "on")
    mark = len(clock.home.services.calls)
    assert run(mgr.apply("kitchen")) == "on"
    assert _turn_ons(clock.home, mark) == [{"entity_id": ["light.k"], "brightness": 200, "transition": 2}]
    # By day the lamp goes back to Adaptive Lighting.
    assert _marks(clock.home, mark) == [{"lights": ["light.k"], "manual_control": False}]
    assert mgr._soft == {}


def test_at_night_coming_back_restores_the_night_step():
    clock = Clock(1, 0)
    mgr = _kitchen(clock, steps=True, step_interval=30)
    _lit_at_night(clock, mgr)
    _leave(clock, mgr)
    clock.home.t = 160
    run(mgr.apply("kitchen"))
    clock.home.t = 170
    clock.home.states.set("binary_sensor.p", "on")
    mark = len(clock.home.services.calls)
    run(mgr.apply("kitchen"))
    data = _turn_ons(clock.home, mark)[0]
    assert (data["brightness"], data["color_temp_kelvin"]) == (76, 2200)
    assert _marks(clock.home, mark) == [{"lights": ["light.k"], "manual_control": True}]


def test_without_steps_the_timeout_turns_the_lamps_off_at_once():
    clock = Clock(14, 0)
    mgr = _kitchen(clock)
    _day_lit(clock, mgr)
    _leave(clock, mgr)
    clock.home.t = 160
    assert run(mgr.apply("kitchen")) == "off"


def test_the_timer_wakes_for_the_next_dimming_step():
    clock = Clock(14, 0)
    mgr = _kitchen(clock, steps=True, step_interval=30)
    _day_lit(clock, mgr)
    _leave(clock, mgr)
    clock.home.t = 160
    run(mgr.apply("kitchen"))
    clock.home.t = 175
    assert mgr._pending_delay("kitchen") == 15


# Settings


def test_defaults_and_limits():
    zone = {"key": "k", "name": "K", "lamps": ["light.k"], "presence": ["binary_sensor.p"], "off_timeout": 60}
    spec = Config.from_dict({"version": 5, "zones": [zone]}).zones["k"]
    assert (spec["night_light"], spec["night_light_start"], spec["night_light_end"]) == (False, "23:00", "07:30")
    assert (spec["night_light_brightness"], spec["night_light_color_temp"]) == (30, 2200)
    assert (spec["steps"], spec["step_count"], spec["step_percent"], spec["step_interval"]) == (False, 3, 15, 30)
    bad = dict(zone, night_light_brightness=0, step_count=99, step_percent=101, step_interval=0, night_light_color_temp=50)
    spec = Config.from_dict({"version": 5, "zones": [bad]}).zones["k"]
    assert (spec["night_light_brightness"], spec["step_count"], spec["step_percent"], spec["step_interval"]) == (30, 3, 15, 30)
    assert spec["night_light_color_temp"] == 2200


def test_night_steps_stop_at_full_brightness_and_6500_k():
    spec = {"night_light_brightness": 90, "night_light_color_temp": 6000, "step_percent": 20}
    assert night_fields(spec, 3) == {"brightness": 255, "color_temp_kelvin": 6500}


def test_a_dim_lamp_steps_down_evenly_and_not_to_almost_dark():
    spec = {"step_percent": 15, "step_count": 3}
    assert [dim_level(35, spec, index) for index in (1, 2, 3)] == [26, 18, 9]
    # A bright lamp keeps the chosen percent.
    assert [dim_level(200, spec, index) for index in (1, 2, 3)] == [162, 124, 85]


def test_after_dimming_to_off_the_lamp_comes_back_with_the_light_from_before_dimming():
    clock = Clock(17, 0)
    mgr = _kitchen(clock, steps=True, step_count=3, step_percent=15, step_interval=30)
    _enter(clock, mgr)
    # The night light would send its own level, so the lamp's level is what counts by day.
    _report(clock.home, mgr, "light.k", "on", {"brightness": 35})
    _leave(clock, mgr)
    for second in (160, 190, 220):
        clock.home.t = second
        mark = len(clock.home.services.calls)
        assert run(mgr.apply("kitchen")) == "dim"
        level = _turn_ons(clock.home, mark)[0]["brightness"]
        _report(clock.home, mgr, "light.k", "on", {"brightness": level})
    clock.home.t = 250
    assert run(mgr.apply("kitchen")) == "off"
    _report(clock.home, mgr, "light.k", "off", {"brightness": None})
    clock.home.t = 400
    clock.home.states.set("binary_sensor.p", "on")
    mark = len(clock.home.services.calls)
    assert run(mgr.apply("kitchen")) == "on"
    assert _turn_ons(clock.home, mark)[0]["brightness"] == 35
