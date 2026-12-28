"""Plant light: the lamps shine inside the hours whatever the rest of the zone thinks, and the zone gets them back after."""
import types
from datetime import datetime, timedelta, timezone

from adaptive_light.manager import AdaptiveLightManager
from adaptive_light.persistence import MemoryStore
from adaptive_light.plant import CHECK_S, HAND_S, TRIES

from test_lux import raw
from test_presence import Home, run

ROOM, SENSOR, LAMP = "sensor.room", "binary_sensor.p", "light.a"
DAY = datetime(2026, 12, 28, tzinfo=timezone.utc)


class Ctx:
    def __init__(self, cid):
        self.id, self.parent_id = cid, None


class Desk:
    """A zone whose lamp answers every call with its real light, and a clock that runs with the time."""

    def __init__(self, at=8.0, presence="off", lamp="off", lux="5", store=None, on=True, deaf=False, start=0.0, **extra):
        self.home, self.deaf, self.sent = Home(), deaf, []
        self.home.t = start
        self.zero = DAY + timedelta(hours=at) - timedelta(seconds=start)
        self.home.states.set(ROOM, lux)
        self.home.states.set(SENSOR, presence)
        self.home.states.set(LAMP, lamp, {"brightness": 100, "color_temp_kelvin": 3000, "color_mode": "color_temp"} if lamp == "on" else {})
        self.home.services._available.add(("adaptive_lighting", "set_manual_control"))
        cfg = raw(lamps=(LAMP,), **{"timeout": 180, "lux": ROOM, "threshold": 50, "window": 1, "plant": True, **extra})
        self.mgr = AdaptiveLightManager(self.home, cfg, store=store, now=self.home.now, local_now=lambda: self.zero + timedelta(seconds=self.home.t))
        self.mgr._arm = lambda zone: None
        if store is not None:
            run(self.mgr.async_load())
        self.apply()
        if on:
            self.switch(True)

    def switch(self, on):
        run(self.mgr.set_plant("hall", on))
        self.answer()

    def event(self, entity, state, ctx=None, **attrs):
        old = self.home.states.get(entity)
        self.home.states.set(entity, state, attrs, ctx)
        new = self.home.states.get(entity)
        run(self.mgr._on_event(types.SimpleNamespace(data={"entity_id": entity, "old_state": old, "new_state": new})))
        self.answer()

    def answer(self):
        calls, self.home.services.calls = self.home.services.calls, []
        for domain, service, data in calls:
            if domain != "light":
                self.sent.append((service, data["manual_control"]))
                continue
            self.sent.append((service, data.get("brightness"), data.get("color_temp_kelvin")))
            if self.deaf or self.home.states.get(LAMP).state == "unavailable":
                continue
            was = self.home.states.get(LAMP).attributes
            self.mgr._own_contexts.add("own")
            light = {**{"brightness": 100, "color_mode": "color_temp", "color_temp_kelvin": 3000}, **was,
                     **{key: data[key] for key in ("brightness", "color_temp_kelvin") if key in data}}
            if service == "turn_on":
                self.event(LAMP, "on", Ctx("own"), **light)
            else:
                self.event(LAMP, "off", Ctx("own"))

    def hand(self, state, **attrs):
        self.mgr._asked["hand"] = None
        self.event(LAMP, state, Ctx("hand"), **attrs)

    def apply(self):
        run(self.mgr.apply("hall"))
        self.answer()

    def after(self, seconds):
        """Time runs in steps, as the timer of the zone does."""
        left = seconds
        while left > 0:
            delay = self.mgr._pending_delay("hall")
            step = min(left, delay) if delay else left
            self.home.t += step
            left -= step
            self.apply()

    def light(self):
        state = self.home.states.get(LAMP)
        return (state.attributes.get("brightness"), state.attributes.get("color_temp_kelvin")) if state.state == "on" else None


FULL = (255, 5000)


def test_a_whole_day_with_nobody_home():
    desk = Desk(at=8)
    desk.after(3590)
    assert desk.light() is None
    desk.after(11)
    assert desk.light() == FULL
    # Marked for Adaptive Lighting before the lamp turns on, so it never shines at another level.
    assert desk.sent[:2] == [("set_manual_control", True), ("turn_on", 255, 5000)]
    calls = len(desk.sent)
    desk.after(9.9 * 3600)
    assert desk.light() == FULL and len(desk.sent) == calls
    desk.after(0.1 * 3600 + 200)
    assert desk.light() is None
    desk.after(14 * 3600 - 300)
    assert desk.light() is None
    desk.after(300)
    assert desk.light() == FULL


def test_it_shines_in_a_bright_room_and_with_the_night_rules_on():
    desk = Desk(at=10, lux="900", presence="on", night=True, night_start="00:00", night_end="23:59", night_still=1)
    assert desk.light() == FULL
    for lux in ("950", "800"):
        desk.after(600)
        desk.event(ROOM, lux)
    desk.event(SENSOR, "off")
    desk.after(3600)
    assert desk.light() == FULL


def test_the_switch_off_changes_nothing():
    desk = Desk(at=10, on=False)
    desk.after(3600)
    assert desk.light() is None and desk.sent == []


def test_a_hand_lasts_five_minutes():
    desk = Desk(at=10)
    desk.hand("off")
    desk.after(HAND_S - 5)
    assert desk.light() is None
    desk.after(CHECK_S)
    assert desk.light() == FULL
    desk.hand("on", brightness=20, color_temp_kelvin=2500, color_mode="color_temp")
    desk.event(SENSOR, "on")
    assert desk.light() == (20, 2500)
    desk.after(HAND_S + CHECK_S)
    assert desk.light() == FULL
    assert not desk.mgr.manual_off and not desk.mgr._manual_light


def test_adaptive_lighting_does_not_get_five_minutes():
    desk = Desk(at=10)
    desk.event(LAMP, "on", Ctx("x:al:y"), brightness=90, color_temp_kelvin=5000, color_mode="color_temp")
    desk.after(CHECK_S)
    assert desk.light() == FULL


def test_power_back_gives_the_light_at_once():
    desk = Desk(at=10)
    desk.event(LAMP, "unavailable")
    desk.after(3600)
    desk.event(LAMP, "off")
    assert desk.light() == FULL
    desk.event(LAMP, "unavailable")
    desk.event(LAMP, "on", brightness=150, color_temp_kelvin=2700, color_mode="color_temp")
    assert desk.light() == FULL


def test_a_lost_command_is_repeated():
    desk = Desk(at=10, deaf=True)
    desk.after(5 * CHECK_S)
    assert len([call for call in desk.sent if call[0] == "turn_on"]) >= 5
    desk.deaf = False
    desk.after(CHECK_S)
    assert desk.light() == FULL


def test_a_lamp_that_cannot_show_the_light_is_left_after_a_few_tries():
    desk = Desk(at=10)
    desk.deaf = True
    desk.mgr._plant_forget([LAMP])
    desk.sent.clear()
    desk.event(LAMP, "on", brightness=255, color_temp_kelvin=4000, color_mode="color_temp")
    desk.after(20 * CHECK_S)
    turns = [call for call in desk.sent if call[0] == "turn_on"]
    assert len(turns) == TRIES and turns[-1] == ("turn_on", None, 5000)


def test_the_end_with_somebody_at_the_desk_keeps_the_light():
    desk = Desk(at=18.9, presence="on")
    assert desk.light() == FULL
    desk.sent.clear()
    desk.event(ROOM, "900")
    desk.after(1800)
    desk.event(ROOM, "880")
    assert desk.light() == FULL
    assert ("set_manual_control", False) in desk.sent
    desk.event(SENSOR, "off")
    desk.after(200)
    assert desk.light() is None


def test_switching_it_off_with_nobody_there_turns_the_lamp_off():
    desk = Desk(at=10)
    desk.switch(False)
    assert desk.light() is None


def test_it_works_outside_the_active_hours_and_ends_there():
    hours = {"active_hours": True, "active_windows": [{"start": "20:00", "end": "23:00"}]}
    desk = Desk(at=10, **hours)
    assert desk.light() == FULL
    desk.after(9 * 3600 + 400)
    assert desk.light() is None


def test_everything_off_and_the_zone_off_and_on_brings_it_back():
    # What "Lights: Off When Nobody Is Home" did before it knew the plant light.
    desk = Desk(at=10)
    desk.hand("off")
    desk.mgr.set_enabled("hall", False)
    desk.apply()
    assert desk.light() is None
    desk.mgr.set_enabled("hall", True)
    desk.apply()
    assert desk.light() == FULL


def test_a_restart_keeps_the_switch_and_finishes_a_missed_end():
    store = MemoryStore()
    Desk(at=10, store=store)
    again = Desk(at=11, store=MemoryStore(store.data), on=False, lamp="off")
    assert "hall" in again.mgr.plant_on and again.light() == FULL
    late = Desk(at=21, store=MemoryStore(store.data), on=False, lamp="on")
    late.after(200)
    assert late.light() is None


def test_the_option_off_drops_the_switch():
    store = MemoryStore()
    Desk(at=10, store=store)
    again = Desk(at=11, store=MemoryStore(store.data), on=False, plant=False)
    assert again.light() is None and not again.mgr.plant_on and again.mgr.plant_zones() == []


def test_the_plan_tells_when_it_ends():
    desk = Desk(at=10)
    plan = desk.mgr.plan("hall")
    assert plan["state"] == "plant" and plan["next"][0]["levels"] == {LAMP: 0}
    assert plan["next"][0]["at"].startswith(datetime.fromtimestamp(9 * 3600, tz=timezone.utc).strftime("%Y-%m-%dT%H"))
    assert desk.mgr.last_change["hall"]["reason"] == "plant"
