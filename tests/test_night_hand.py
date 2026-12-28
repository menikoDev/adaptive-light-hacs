"""Night auto-off counts a hand on a lamp as a sign of somebody awake."""
import types

from adaptive_light.manager import AdaptiveLightManager
from adaptive_light.persistence import MemoryStore

from test_presence import Clock, Home, run, zone

HOUR = 3600


class Bedtime:
    """One zone, three lamps, one sensor that stays on. The clock starts at 03:00."""

    def __init__(self, **extra):
        self.home, self.clock = Home(), Clock()
        self.home.states.set("binary_sensor.p", "on")
        raw = zone(["binary_sensor.p"], lamps=["light.a", "light.b"])
        raw["zones"][0].update(night=True, night_start="02:00", night_end="06:00", night_still=60, **extra)
        self.raw, self.armed = raw, []
        for lamp in ("light.a", "light.b"):
            self.home.states.set(lamp, "off")
        self.store = MemoryStore()
        self.start()

    def start(self):
        self.mgr = AdaptiveLightManager(
            self.home, self.raw, store=self.store, now=self.clock.now, local_now=self.clock.local)
        self.mgr._arm = self.armed.append
        run(self.mgr.async_load())
        self.tick()

    def lamp(self, entity, state, attrs=None, call=None, context=None):
        """A lamp reports. ``call``: the id of a light.turn_on with a brightness that caused it."""
        if call:
            self.mgr._note_light_call(types.SimpleNamespace(
                data={"domain": "light", "service": "turn_on", "service_data": {"brightness": 1}},
                context=types.SimpleNamespace(id=call)))
            context = types.SimpleNamespace(id=call, parent_id=None)
        old = self.home.states.get(entity)
        self.home.states.set(entity, state, attrs or {}, context)
        run(self.mgr._on_event(types.SimpleNamespace(data={
            "entity_id": entity, "old_state": old, "new_state": self.home.states.get(entity)})))
        self.answer()

    def answer(self):
        calls, self.home.services.calls = self.home.services.calls, []
        for _domain, service, data in calls:
            for entity in data["entity_id"]:
                want = "on" if service == "turn_on" else "off"
                if self.home.states.get(entity).state != want:
                    self.lamp(entity, want)

    def tick(self, seconds=0):
        self.clock.t += seconds
        run(self.mgr.apply("hall"))
        self.answer()

    def lit(self):
        return [lamp for lamp in ("light.a", "light.b") if self.home.states.get(lamp).state == "on"]

    def held(self):
        self.tick(HOUR)
        assert self.lit() == [] and "hall" in self.mgr._night_hold
        return self


def test_a_lamp_lit_by_hand_in_a_held_zone_stays_on():
    """28.12.2026 01:46: the cube lit the lamps, a second later the zone turned them off."""
    night = Bedtime().held()
    night.lamp("light.a", "on", {"brightness": 40}, call="cube")
    night.tick(1)
    night.tick(59 * 60)
    assert night.lit() == ["light.a"]


def test_the_other_lamps_stay_off():
    night = Bedtime().held()
    night.lamp("light.a", "on", {"brightness": 40}, call="cube")
    for _ in range(5):
        night.tick(60)
    assert night.lit() == ["light.a"]
    assert "hall" in night.mgr._night_hold


def test_it_goes_off_after_the_still_period():
    night = Bedtime().held()
    night.lamp("light.a", "on")
    assert "hall" in night.armed
    assert night.mgr._pending_delay("hall") == HOUR
    night.tick(HOUR)
    assert night.lit() == []


def test_turning_the_brightness_starts_the_period_again():
    night = Bedtime().held()
    night.lamp("light.a", "on", {"brightness": 40}, call="one")
    night.tick(50 * 60)
    night.lamp("light.a", "on", {"brightness": 90}, call="two")
    night.tick(50 * 60)
    assert night.lit() == ["light.a"]
    night.tick(10 * 60)
    assert night.lit() == []


def test_a_change_before_the_hold_moves_it():
    night = Bedtime()
    night.tick(50 * 60)
    night.lamp("light.a", "on", {"brightness": 90}, call="cube")
    night.tick(20 * 60)
    assert night.lit() == ["light.a", "light.b"]
    night.tick(40 * 60)
    assert night.lit() == []


def test_adaptive_lighting_and_plain_reports_do_not_count():
    night = Bedtime()
    night.tick(50 * 60)
    al = types.SimpleNamespace(id="01ABC:al:adapt", parent_id=None)
    night.lamp("light.a", "on", {"brightness": 90}, context=al)
    night.lamp("light.a", "on", {"brightness": 88})
    night.tick(10 * 60)
    assert night.lit() == []


def test_the_zones_own_turn_on_does_not_count():
    night = Bedtime()
    assert night.lit() == ["light.a", "light.b"]
    night.tick(HOUR)
    assert night.lit() == []


def test_a_sensor_change_still_brings_all_lamps_back():
    night = Bedtime().held()
    night.lamp("light.a", "on")
    night.home.states.set("binary_sensor.p", "off")
    night.tick(5)
    night.home.states.set("binary_sensor.p", "on")
    night.tick(5)
    night.tick(5)
    assert night.lit() == ["light.a", "light.b"]


def test_an_old_hand_does_not_reach_into_the_next_hold():
    night = Bedtime().held()
    night.lamp("light.a", "on")
    night.home.states.set("binary_sensor.p", "off")
    night.tick(5)
    night.home.states.set("binary_sensor.p", "on")
    night.tick(5)
    night.tick(HOUR)
    assert night.lit() == [] and night.mgr._night_hand == {}


def test_a_lamp_lit_by_hand_survives_a_restart():
    night = Bedtime().held()
    run(night.mgr.async_flush())
    night.lamp("light.a", "on")
    run(night.mgr.async_flush())
    night.start()
    assert "hall" in night.mgr._night_hold
    night.tick(60)
    assert night.lit() == ["light.a"]
    night.tick(HOUR)
    assert night.lit() == []


def test_next_steps_tell_when_the_lamp_goes_off():
    night = Bedtime().held()
    assert night.mgr.plan("hall")["state"] == "night_off"
    night.lamp("light.a", "on")
    plan = night.mgr.plan("hall")
    assert plan["state"] == "present" and plan["lamps"] == ["light.a"]
    assert [step["levels"] if "levels" in step else step for step in plan["next"]]
    assert len(plan["next"]) == 1


def test_a_zone_without_night_auto_off_is_left_alone():
    night = Bedtime()
    night.mgr.cfg.zones["hall"]["night"] = False
    before = dict(night.mgr._last_motion)
    night.clock.t += 60
    night.lamp("light.a", "on", {"brightness": 90}, call="cube")
    assert night.mgr._last_motion == before and night.mgr._night_hand == {}


def _sensor(night, state):
    night.home.states.set("binary_sensor.p", state)
    night.tick(3)


def test_a_sensor_coming_back_after_a_restart_is_not_a_movement():
    """28.12.2026 02:19: Home Assistant restarted at night and the Sofa lamp came on by itself."""
    for missing in ("unavailable", "unknown"):
        night = Bedtime().held()
        run(night.mgr.async_flush())
        night.home.states.set("binary_sensor.p", missing)
        night.start()
        _sensor(night, "on")
        night.tick(10)
        assert night.lit() == [] and "hall" in night.mgr._night_hold


def test_a_real_movement_after_the_restart_still_counts():
    night = Bedtime().held()
    run(night.mgr.async_flush())
    night.home.states.set("binary_sensor.p", "unavailable")
    night.start()
    _sensor(night, "on")
    _sensor(night, "off")
    _sensor(night, "on")
    night.tick(5)
    assert night.lit() == ["light.a", "light.b"]


def test_a_sensor_losing_its_connection_is_not_a_movement():
    night = Bedtime().held()
    for state in ("unavailable", "on", "unknown", "on"):
        _sensor(night, state)
    assert night.lit() == [] and "hall" in night.mgr._night_hold


def test_somebody_who_came_while_the_sensor_was_away_counts():
    night = Bedtime()
    _sensor(night, "off")
    before = night.mgr._last_motion["hall"]
    _sensor(night, "unavailable")
    assert night.mgr._last_motion["hall"] == before
    _sensor(night, "on")
    assert night.mgr._last_motion["hall"] > before
