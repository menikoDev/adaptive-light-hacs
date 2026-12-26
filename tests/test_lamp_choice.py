"""Lamps left out of the choice stay off in every zone; the last one cannot be left out."""
import pytest
from test_presence import Home, run

from adaptive_light.lamp_choice import LastLampError
from adaptive_light.manager import AdaptiveLightManager
from adaptive_light.persistence import MemoryStore

SOFA, TABLE, FRIDGE = "light.sofa", "light.table", "light.fridge"


class Room:
    """The room zone with the choice, and a fridge zone that shares one lamp and wins."""

    def __init__(self, store=None, lit=(), home=None):
        self.home = home or Home()
        self.home.data = {"adaptive_light": {}}
        self.store = store or MemoryStore()
        for lamp in (SOFA, TABLE, FRIDGE):
            self.home.states.set(lamp, "on" if lamp in lit else "off", {"brightness": 90} if lamp in lit else {})
        for sensor in ("binary_sensor.room", "binary_sensor.fridge"):
            self.home.states.set(sensor, "off")
        self.room = self.manager("room", [SOFA, TABLE, FRIDGE], self.store, lamp_choice=True)
        self.fridge = self.manager("fridge", [FRIDGE], None, priority=5)
        self.home.data["adaptive_light"].update(a=self.room, b=self.fridge)
        run(self.room.async_load())

        async def call(domain, service, data, **kwargs):
            self.home.services.calls.append((domain, service, dict(data)))
            for lamp in data["entity_id"]:
                state = service[5:]
                self.home.states.set(lamp, state, {"brightness": data.get("brightness", 200)} if state == "on" else {})
                for mgr in (self.room, self.fridge):
                    mgr.note_lamp_change(lamp, state)
        self.home.services.async_call = call

    def manager(self, key, lamps, store, **extra):
        raw = {"version": 5, "zones": [{
            "key": key, "name": key, "lamps": lamps, "presence": [f"binary_sensor.{key}"],
            "off_timeout": 30, "entry_delay": 0, "threshold": 0, **extra,
        }]}
        return AdaptiveLightManager(self.home, raw, store=store, now=self.home.now)

    def on(self):
        return {lamp for lamp in (SOFA, TABLE, FRIDGE) if self.home.states.get(lamp).state == "on"}

    def presence(self, key, state):
        self.home.states.set(f"binary_sensor.{key}", state)
        run(getattr(self, key).apply(key))


def test_only_the_chosen_lamps_come_on():
    r = Room()
    run(r.room.set_in_use("room", TABLE, False))
    r.presence("room", "on")
    assert r.on() == {SOFA, FRIDGE}


def test_another_zone_does_not_light_a_lamp_that_is_left_out():
    r = Room()
    run(r.room.set_in_use("room", FRIDGE, False))
    r.presence("fridge", "on")
    assert r.on() == set()
    run(r.room.set_in_use("room", FRIDGE, True))
    assert r.on() == {FRIDGE}


def test_leaving_out_switches_off_at_once_and_is_not_a_hand_switch():
    r = Room()
    r.presence("room", "on")
    run(r.room.set_in_use("room", SOFA, False))
    assert r.on() == {TABLE, FRIDGE} and not r.room.manual_off
    run(r.room.set_in_use("room", SOFA, True))
    assert r.on() == {SOFA, TABLE, FRIDGE}


def test_every_pair_and_every_single_lamp_but_never_none():
    r = Room()
    run(r.room.set_in_use("room", SOFA, False))
    run(r.room.set_in_use("room", TABLE, False))
    with pytest.raises(LastLampError):
        run(r.room.set_in_use("room", FRIDGE, False))
    assert r.room.in_use(FRIDGE)
    run(r.room.set_in_use("room", SOFA, True))
    run(r.room.set_in_use("room", FRIDGE, False))
    r.presence("room", "on")
    assert r.on() == {SOFA}


def test_a_lamp_comes_back_with_the_light_of_the_room_when_zones_are_paused():
    r = Room(lit=(SOFA,))
    r.room.enabled["room"] = r.fridge.enabled["fridge"] = False
    run(r.room.set_in_use("room", TABLE, False))
    run(r.room.set_in_use("room", TABLE, True))
    assert r.on() == {SOFA, TABLE}
    assert r.home.services.calls[-1][2]["brightness"] == 90


def test_a_dark_room_stays_dark():
    r = Room()
    run(r.room.set_in_use("room", TABLE, False))
    run(r.room.set_in_use("room", TABLE, True))
    assert r.on() == set() and r.home.services.calls == []


def test_the_choice_survives_a_restart_and_lamps_lit_meanwhile_go_off():
    r = Room()
    run(r.room.set_in_use("room", TABLE, False))
    again = Room(store=MemoryStore(r.store.data), lit=(SOFA, TABLE))
    assert not again.room.in_use(TABLE)
    run(again.room._drop_left_out([TABLE]))
    assert again.on() == {SOFA}


def test_a_saved_choice_without_any_lamp_starts_clean():
    r = Room(store=MemoryStore({"left_out": [SOFA, TABLE, FRIDGE, "light.gone"]}))
    assert all(r.room.in_use(lamp) for lamp in (SOFA, TABLE, FRIDGE)) and r.room.left_out == set()


def test_option_off_gives_the_lamps_back():
    r = Room()
    run(r.room.set_in_use("room", TABLE, False))
    r.room.cfg.zones["room"]["lamp_choice"] = False
    r.room.load_choice({TABLE})
    assert r.room.in_use(TABLE) and r.room.choice_lamps() == []


def test_a_lamp_switched_on_by_hand_is_left_alone_and_goes_off_with_the_zone():
    r = Room()
    run(r.room.set_in_use("room", TABLE, False))
    r.presence("room", "on")
    r.home.states.set(TABLE, "on", {"brightness": 40})
    r.room.note_lamp_change(TABLE, "on")
    run(r.room.apply("room"))
    assert TABLE in r.on()
    r.presence("room", "off")
    r.home.t += 31
    run(r.room.apply("room"))
    assert TABLE not in r.on() and SOFA not in r.on()


class _Event:
    def __init__(self, lamp, old, new):
        self.data = {"entity_id": lamp, "old_state": old, "new_state": new}


def test_power_back_does_not_light_a_lamp_that_is_left_out():
    r = Room()
    run(r.room.set_in_use("room", TABLE, False))
    r.home.states.set(TABLE, "unavailable")
    old = r.home.states.get(TABLE)
    r.home.states.set(TABLE, "on", {"brightness": 254})
    run(r.room._on_event(_Event(TABLE, old, r.home.states.get(TABLE))))
    assert r.on() == set()


def test_a_renamed_lamp_stays_left_out():
    r = Room()
    run(r.room.set_in_use("room", TABLE, False))
    r.room.rename_choice(TABLE, "light.desk")
    assert not r.room.in_use("light.desk") and r.store.data["left_out"] == ["light.desk"]
