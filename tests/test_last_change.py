"""The sensor tells why a lamp went on or off. One record for one real change, also for a shared lamp."""
from adaptive_light.last_change import OPTIONS, WORDS

from test_by_hand import SENSOR, Room


def last(room):
    change = room.mgr.last_change.get("hall") or {}
    return change.get("reason"), change.get("turned"), change.get("lamps")


def test_presence_and_the_timeout():
    room = Room(presence="off", lux="5")
    room.event(SENSOR, "on")
    room.after(5)
    assert last(room)[1:] == ("on", ["light.a"]) and last(room)[0] in ("presence", "dark")
    room.event(SENSOR, "off")
    room.after(181)
    assert last(room) == ("nobody", "off", ["light.a"])


def test_a_hand_on_and_off_is_told_apart_from_the_zone():
    room = Room()
    room.event("light.a", "on")
    assert last(room) == ("by_hand", "on", ["light.a"])
    room.after(9)
    room.event("light.a", "off")
    assert last(room) == ("by_hand", "off", ["light.a"])


def test_a_lamp_switched_off_by_hand_is_reported_as_kept_off():
    room = Room(presence="on", lux="5")
    room.after(5)
    assert room.lit()
    room.event("light.a", "off")
    room.event(SENSOR, "off")
    room.after(181)
    room.event(SENSOR, "on")
    room.after(5)
    assert not room.lit() and last(room) == ("kept_off", "off", ["light.a"])


def test_power_that_comes_back_and_a_lamp_without_power():
    room = Room(presence="off", lux="5")
    room.event("light.a", "unavailable")
    before = last(room)
    room.event("light.a", "on")
    assert before == (None, None, None) and last(room) == ("power", "on", ["light.a"])


def test_the_same_light_again_is_no_change():
    room = Room(presence="on", lux="5")
    room.after(5)
    at = room.mgr.last_change["hall"]["at"]
    for _ in range(5):
        room.after(30)
    assert room.mgr.last_change["hall"]["at"] == at


def test_every_reason_is_an_option():
    assert set(WORDS.values()) <= set(OPTIONS)
