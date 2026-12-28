"""Two entries as at home: a small zone by the fridge and the whole room. The room is still in use when the fridge zone is done."""
import pytest

from adaptive_light.const import DOMAIN
from adaptive_light.manager import AdaptiveLightManager

from test_events import _logger, _stop
from test_presence import Home, run
from test_priority import _fridge, _room


@pytest.mark.parametrize("fridge_rank,room_rank", [(10, 0), (0, 0), (0, 10)])
@pytest.mark.parametrize("room_on", [True, False])
def test_the_room_keeps_the_lamp(fridge_rank, room_rank, room_on):
    home = Home()
    home.states.set("binary_sensor.room", "on"); home.states.set("binary_sensor.door", "off")
    for lamp in ("light.ceiling", "light.fridge"):
        home.states.set(lamp, "on")
    fridge = AdaptiveLightManager(home, {"version": 5, "zones": [_fridge(priority=fridge_rank, off_timeout=60)]}, now=home.now)
    room = AdaptiveLightManager(home, {"version": 5, "zones": [_room(priority=room_rank, off_timeout=120)]}, now=home.now)
    home.data = {DOMAIN: {"a": fridge, "b": room}}
    room.enabled["living_room"] = room_on
    both = lambda: (run(room.apply("living_room")), run(fridge.apply("fridge")))
    home.states.set("binary_sensor.door", "on"); both()
    home.t += 5; home.states.set("binary_sensor.door", "off"); both()
    home.services.calls.clear(); home.t += 61; both(); both()
    off = [c for c in home.services.calls if c[1] == "turn_off" and "light.fridge" in c[2]["entity_id"]]
    assert bool(off) is (not room_on)
