"""A lamp somebody switched on stays on in a bright room. Leaving still turns it off."""
import types

from adaptive_light.const import DOMAIN
from adaptive_light.manager import AdaptiveLightManager
from adaptive_light.persistence import MemoryStore

from test_lux import raw
from test_presence import Home, run

ROOM = "sensor.room"
SENSOR = "binary_sensor.p"


class Room:
    """A zone with a lux threshold. Home Assistant answers every light call with a state event."""

    def __init__(self, presence="on", lux="80", store=None, lamps=("light.a",), states=None, **extra):
        self.home = Home()
        self.home.states.set(ROOM, lux)
        self.home.states.set(SENSOR, presence)
        for lamp in lamps:
            self.home.states.set(lamp, (states or {}).get(lamp, "off"))
        cfg = raw(lamps=lamps, timeout=180, lux=ROOM, threshold=50, window=1, **extra)
        self.mgr = AdaptiveLightManager(self.home, cfg, store=store, now=self.home.now)
        self.mgr._arm = lambda zone: None
        if store is not None:
            run(self.mgr.async_load())
        self.apply()

    def event(self, entity, state):
        old = self.home.states.get(entity)
        self.home.states.set(entity, state)
        new = self.home.states.get(entity)
        run(self.mgr._on_event(types.SimpleNamespace(data={"entity_id": entity, "old_state": old, "new_state": new})))
        self.answer()

    def answer(self):
        calls, self.home.services.calls = self.home.services.calls, []
        for domain, service, data in calls:
            if domain == "light":
                for entity in data["entity_id"]:
                    if self.lit(entity) != (service == "turn_on"):
                        self.event(entity, "on" if service == "turn_on" else "off")

    def apply(self):
        run(self.mgr.apply("hall"))
        self.answer()

    def after(self, seconds):
        self.home.t += seconds
        self.apply()

    def lit(self, lamp="light.a"):
        return self.home.states.get(lamp).state == "on"


def test_a_lamp_switched_on_in_a_bright_room_stays_on():
    room = Room()
    room.event("light.a", "on")
    for lux in ("81", "85", "79", "90"):
        room.home.t += 5
        room.event(ROOM, lux)
        assert room.lit()


def test_it_goes_off_after_everybody_left():
    room = Room()
    room.event("light.a", "on")
    room.home.t += 60
    room.event(SENSOR, "off")
    room.after(170)
    assert room.lit()
    room.after(11)
    assert not room.lit()


def test_a_lamp_the_zone_switched_on_still_goes_off_when_it_gets_bright():
    room = Room(lux="20")
    assert room.lit()
    room.home.t += 60
    room.event(ROOM, "95")
    room.after(60)
    assert not room.lit()


def test_only_the_lamp_switched_on_by_hand_stays():
    room = Room(lux="20", lamps=("light.a", "light.b"))
    assert room.lit("light.a") and room.lit("light.b")
    room.event("light.a", "off")
    room.event("light.a", "on")
    room.home.t += 60
    room.event(ROOM, "95")
    room.after(60)
    assert room.lit("light.a") and not room.lit("light.b")


def test_the_mark_ends_when_the_lamp_goes_off():
    room = Room()
    room.event("light.a", "on")
    room.event(SENSOR, "off")
    room.after(181)
    assert not room.lit()
    room.event(ROOM, "20")
    room.home.t += 120
    room.event(SENSOR, "on")
    assert room.lit()
    room.home.t += 60
    room.event(ROOM, "95")
    room.after(60)
    assert not room.lit()


def test_switched_off_by_hand_it_stays_off():
    room = Room()
    room.event("light.a", "on")
    room.home.t += 10
    room.event("light.a", "off")
    room.home.t += 60
    room.event(ROOM, "20")
    room.after(60)
    assert not room.lit()


def test_with_nobody_in_the_zone_it_stays_on_for_the_whole_timeout():
    room = Room()
    room.event(SENSOR, "off")
    room.after(181)
    room.home.t += 600
    room.event("light.a", "on")
    for _ in range(3):
        room.home.t += 50
        room.event(ROOM, str(80 + _))
        assert room.lit()
    room.after(31)
    assert not room.lit()


def test_a_short_blink_leaves_no_timeout_behind():
    room = Room()
    room.event(SENSOR, "off")
    room.after(181)
    room.event("light.a", "on")
    room.home.t += 1
    room.event("light.a", "off")
    assert not room.mgr.is_active("hall")


def test_a_restart_keeps_the_mark():
    store = MemoryStore()
    room = Room(store=store)
    room.event("light.a", "on")
    again = Room(store=store, states={"light.a": "on"})
    again.after(5)
    assert again.lit()


def test_a_lamp_found_lit_at_the_start_follows_the_threshold():
    room = Room(states={"light.a": "on"})
    room.after(5)
    assert not room.lit()


def test_two_entries_with_one_lamp_agree_who_switched_it_on():
    """The zone's own command must not look like a hand to the second entry."""
    home = Home()
    home.states.set(ROOM, "20")
    home.states.set(SENSOR, "on")
    home.states.set("light.a", "off")
    cfg = raw(lamps=("light.a",), timeout=180, lux=ROOM, threshold=50, window=1)
    first, second = (AdaptiveLightManager(home, cfg, now=home.now) for _ in range(2))
    home.data = {DOMAIN: {"first": first, "second": second}}
    for mgr in (first, second):
        mgr._arm = lambda zone: None

    def event(state):
        old = home.states.get("light.a")
        home.states.set("light.a", state)
        data = {"entity_id": "light.a", "old_state": old, "new_state": home.states.get("light.a")}
        for mgr in (first, second):
            run(mgr._on_event(types.SimpleNamespace(data=data)))

    run(first.apply("hall"))
    run(second.apply("hall"))
    assert [call[1] for call in home.services.calls] == ["turn_on"]
    event("on")
    assert first.by_hand == second.by_hand == set()
    home.t = 60
    event("off")
    home.t = 70
    event("on")
    assert first.by_hand == second.by_hand == {"light.a"}
    event("off")
    assert first.by_hand == second.by_hand == set()
