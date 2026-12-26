"""Somebody behind a closed door is still there. Leaving, a cat and a lost door sensor do not keep the light on."""
from adaptive_light import door
from adaptive_light.model import Config

from test_by_hand import SENSOR, Room
from test_lux import raw

DOOR = "binary_sensor.door"


def bathroom(state="on", presence="off", **extra):
    """A dark room with a timeout of 180 seconds. The door is open unless told otherwise."""
    room = Room(presence="off", lux="5", **extra)
    room.mgr.cfg.zones["hall"]["door"] = DOOR
    room.home.states.set(DOOR, state)
    room.apply()
    if presence == "on":
        room.event(SENSOR, "on")
        room.after(5)
    return room


def come_in(room):
    room.event(SENSOR, "on")
    room.after(3)
    room.event(DOOR, "off")
    room.after(2)


def test_the_field_is_read_and_a_wrong_one_is_dropped():
    assert Config.from_dict(raw(door=DOOR)).zones["hall"]["door"] == DOOR
    assert Config.from_dict(raw(door="light.a")).zones["hall"]["door"] == ""
    assert Config.from_dict(raw()).zones["hall"]["door"] == ""


def test_sitting_still_behind_the_door_keeps_the_light():
    room = bathroom()
    come_in(room)
    room.after(door.DOOR_SETTLE)
    room.event(SENSOR, "off")
    room.after(1500)
    assert room.lit() and room.mgr.occupied("hall")


def test_a_sensor_that_turns_on_after_the_closing_counts_at_once():
    room = bathroom()
    come_in(room)
    room.event(SENSOR, "off")
    room.after(5)
    room.event(SENSOR, "on")
    room.after(1)
    room.event(SENSOR, "off")
    room.after(1500)
    assert room.lit()


def test_opening_the_door_starts_the_usual_timeout():
    room = bathroom()
    come_in(room)
    room.after(door.DOOR_SETTLE)
    room.event(SENSOR, "off")
    room.after(600)
    room.event(DOOR, "on")
    room.after(170)
    assert room.lit()
    room.after(15)
    assert not room.lit()


def test_closing_the_door_from_outside_does_not_keep_the_light():
    room = bathroom(presence="on")
    room.event(DOOR, "off")
    room.after(20)
    room.event(SENSOR, "off")
    room.after(181)
    assert not room.lit() and not room.mgr.occupied("hall")


def test_a_locked_in_cat_gets_an_hour():
    room = bathroom()
    come_in(room)
    room.after(door.DOOR_SETTLE)
    room.event(SENSOR, "off")
    room.after(door.DOOR_LIMIT - 5)
    assert room.lit()
    room.after(10)
    room.after(181)
    assert not room.lit()


def test_every_sign_starts_the_hour_again():
    room = bathroom()
    come_in(room)
    room.after(door.DOOR_SETTLE)
    room.event(SENSOR, "off")
    room.after(3000)
    room.event(SENSOR, "on")
    room.after(2)
    room.event(SENSOR, "off")
    room.after(3000)
    assert room.lit()


def test_a_long_stay_in_sight_of_the_sensor_counts_from_its_end():
    room = bathroom()
    come_in(room)
    room.after(door.DOOR_LIMIT * 2)
    room.event(SENSOR, "off")
    room.after(1000)
    assert room.lit()


def test_a_door_without_data_leaves_the_zone_as_it_was():
    for lost in ("unavailable", "unknown"):
        room = bathroom()
        come_in(room)
        room.after(door.DOOR_SETTLE)
        room.event(SENSOR, "off")
        room.event(DOOR, lost)
        room.after(1)
        room.after(181)
        assert not room.lit()


def test_a_closed_empty_room_stays_dark():
    room = bathroom(state="off")
    room.after(1000)
    room.event(DOOR, "on")
    room.event(DOOR, "off")
    room.after(1000)
    assert not room.lit()


def test_the_timer_wakes_up_for_the_minute_and_for_the_hour():
    room = bathroom()
    come_in(room)
    # Two seconds after the closing the sensor is on: look again when the minute is over
    assert room.mgr._door_delay("hall") == [door.DOOR_SETTLE - 2]
    room.after(door.DOOR_SETTLE)
    room.event(SENSOR, "off")
    room.after(100)
    assert room.mgr._door_delay("hall") == [door.DOOR_LIMIT - 100]


def test_the_door_is_watched():
    assert DOOR in bathroom().mgr._watched()
