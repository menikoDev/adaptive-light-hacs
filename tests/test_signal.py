"""A script that blinks a lamp is not a person switching it off."""
import asyncio
import types

import pytest

from adaptive_light.const import DOMAIN
from adaptive_light.manager import AdaptiveLightManager
from adaptive_light.momentary import MomentaryActions
from test_presence import Home, _saw, manager, run


def _dark_room(home):
    home.states.set("binary_sensor.p", "off")
    home.states.set("light.a", "off")
    home.states.set("light.b", "off")


def _blink(mgrs, home, entity="light.a", lit=0.5, gap=0.4, times=2):
    for _ in range(times):
        for state, wait in (("on", lit), ("off", gap)):
            home.states.set(entity, state)
            for mgr in mgrs:
                mgr.note_lamp_change(entity, state)
            home.t += wait


def test_a_blink_does_not_block_a_lamp_that_was_free():
    home = Home()
    _dark_room(home)
    mgr = manager(home, ["binary_sensor.p"])
    _blink([mgr], home)
    assert mgr.manual_off == set()
    home.states.set("binary_sensor.p", "on")
    assert run(mgr.apply("hall")) == "on"
    assert home.services.calls == [("light", "turn_on", {"entity_id": ["light.a", "light.b"]})]


def test_a_blink_keeps_a_real_hand_off():
    home = Home()
    _dark_room(home)
    mgr = manager(home, ["binary_sensor.p"])
    mgr.manual_off.add("light.a")
    _blink([mgr], home, times=3)
    assert mgr.manual_off == {"light.a"}


@pytest.mark.parametrize("blocked", [False, True])
def test_every_entry_sharing_the_lamp_agrees(blocked):
    home = Home()
    _dark_room(home)
    one, two = (manager(home, ["binary_sensor.p"]) for _ in range(2))
    home.data = {DOMAIN: {"one": one, "two": two}}
    if blocked:
        one._share_manual("light.a", True)
    _blink([one, two], home)
    expected = {"light.a"} if blocked else set()
    assert one.manual_off == expected and two.manual_off == expected


def test_a_lamp_left_on_longer_and_then_switched_off_is_a_hand_off():
    home = Home()
    _dark_room(home)
    mgr = manager(home, ["binary_sensor.p"])
    _blink([mgr], home, lit=3.1, times=1)
    assert mgr.manual_off == {"light.a"}


def test_a_long_switch_does_not_spoil_the_next_signal():
    home = Home()
    _dark_room(home)
    mgr = manager(home, ["binary_sensor.p"])
    _blink([mgr], home, lit=60, times=1)
    mgr.set_enabled("hall", False)
    mgr.set_enabled("hall", True)
    assert mgr.manual_off == set()
    _blink([mgr], home)
    assert mgr.manual_off == set()


def test_a_hand_off_right_after_the_zone_turned_the_lamp_on_still_counts():
    home = Home()
    _dark_room(home)
    mgr = manager(home, ["binary_sensor.p"])
    home.states.set("binary_sensor.p", "on")
    run(mgr.apply("hall"))
    _saw(mgr, home, "light.a", "on")
    home.t = 0.5
    _saw(mgr, home, "light.a", "off")
    assert mgr.manual_off == {"light.a"}


def test_a_blink_of_a_lit_lamp_that_ends_on_leaves_no_mark():
    home = Home()
    _dark_room(home)
    home.states.set("light.a", "on")
    mgr = manager(home, ["binary_sensor.p"])
    _saw(mgr, home, "light.a", "off")
    home.t = 0.5
    _saw(mgr, home, "light.a", "on")
    assert mgr.manual_off == set()


@pytest.mark.parametrize("blocked", [False, True])
def test_a_long_momentary_action_does_not_touch_the_mark(blocked, monkeypatch):
    """Its duration is configurable, so the call is recognised by context, not by time."""
    class Context:
        count = 0

        def __init__(self):
            Context.count += 1
            self.id = f"ctx{Context.count}"
            self.parent_id = None

    core = types.ModuleType("homeassistant.core")
    core.Context = Context
    monkeypatch.setitem(__import__("sys").modules, "homeassistant", types.ModuleType("homeassistant"))
    monkeypatch.setitem(__import__("sys").modules, "homeassistant.core", core)

    home = Home()
    _dark_room(home)
    mgr = manager(home, ["binary_sensor.p"])
    if blocked:
        mgr.manual_off.add("light.a")
    sent = []

    async def async_call(domain, service, data, **kwargs):
        sent.append(kwargs.get("context"))

    home.services.async_call = async_call
    jobs = []
    actions = MomentaryActions(home, {"momentary_actions": [{
        "key": "door", "lamp": "light.a", "color": "red", "duration": 10, "return": "off",
    }]}, call_later=lambda _hass, _delay, action: jobs.append(action) or (lambda: None))

    async def scenario():
        await actions.trigger("door")
        await _event(mgr, home, "on", sent[-1])
        home.t = 10
        await jobs[0](None)
        await _event(mgr, home, "off", sent[-1])

    asyncio.run(scenario())
    assert mgr.manual_off == ({"light.a"} if blocked else set())


async def _event(mgr, home, state, context):
    home.states.set("light.a", state, context=context)
    await mgr._on_event(types.SimpleNamespace(data={
        "entity_id": "light.a", "new_state": home.states.get("light.a"),
    }))
