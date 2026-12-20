"""A zone wakes at the edge of its active hours instead of waiting for a sensor event."""
import asyncio
import sys
import types
from datetime import datetime, timedelta

import pytest

from adaptive_light.const import DOMAIN
from adaptive_light.manager import AdaptiveLightManager
from test_presence import Home

START = datetime(2026, 12, 20, 14, 50, 20)


class Clock:
    """Runs timers in order and moves both clocks to each one."""

    def __init__(self, home, start=START):
        self.home, self.start, self.timers = home, start, []

    def local(self):
        return self.start + timedelta(seconds=self.home.t)

    def call_later(self, _hass, delay, action):
        item = (self.home.t + delay, len(self.timers), action)
        self.timers.append(item)
        return lambda: self.timers.remove(item) if item in self.timers else None

    async def run_until(self, when):
        end = (when - self.start).total_seconds()
        for _ in range(500):
            due = [item for item in self.timers if item[0] <= end]
            if not due:
                self.home.t = end
                return
            item = min(due)
            self.timers.remove(item)
            self.home.t = max(self.home.t, item[0])
            await item[2](None)
        raise AssertionError("the timers never settle")


@pytest.fixture
def clock(monkeypatch):
    home = Home()
    made = Clock(home)
    event = types.ModuleType("homeassistant.helpers.event")
    event.async_call_later = made.call_later
    event.async_track_state_change_event = lambda *_args: lambda: None
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.event", event)
    for name in ("homeassistant", "homeassistant.helpers"):
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    return made


def _zone(**extra):
    zone = {
        "key": "desk", "name": "Desk", "lamps": ["light.desk"], "presence": ["binary_sensor.p"],
        "off_timeout": 30, "entry_delay": 2, "threshold": 0, "active_hours": True,
        "active_windows": [{"start": "15:00", "end": "10:00"}],
    }
    zone.update(extra)
    return zone


def _mgr(clock, **extra):
    return AdaptiveLightManager(
        clock.home, {"version": 5, "zones": [_zone(**extra)]}, now=clock.home.now, local_now=clock.local,
    )


def _room(clock, presence="on", lamp="off"):
    clock.home.states.set("binary_sensor.p", presence)
    clock.home.states.set("light.desk", lamp)


def _at(hour, minute, second=0, day=20):
    return datetime(2026, 12, day, hour, minute, second)


def _turned_on(clock):
    return [call for call in clock.home.services.calls if call[:2] == ("light", "turn_on")]


@pytest.mark.parametrize("light", [{}, {"threshold": 20, "lux": "sensor.lux"}])
def test_the_lamp_turns_on_when_the_hours_start_without_any_event(clock, light):
    _room(clock)
    clock.home.states.set("sensor.lux", "5")
    mgr = _mgr(clock, **light)

    async def go():
        await mgr.async_start()
        await clock.run_until(_at(14, 59, 59))
        assert _turned_on(clock) == []
        await clock.run_until(_at(15, 0, 1))
        assert len(_turned_on(clock)) == 1

    asyncio.run(go())


def test_an_empty_room_stays_dark_when_the_hours_start(clock):
    _room(clock, presence="off")
    mgr = _mgr(clock)

    async def go():
        await mgr.async_start()
        await clock.run_until(_at(15, 5))

    asyncio.run(go())
    assert clock.home.services.calls == []


def test_a_bright_room_stays_dark_when_the_hours_start(clock):
    _room(clock)
    clock.home.states.set("sensor.lux", "500")
    mgr = _mgr(clock, threshold=20, lux="sensor.lux")

    async def go():
        await mgr.async_start()
        await clock.run_until(_at(15, 5))

    asyncio.run(go())
    assert _turned_on(clock) == []


def test_a_lamp_switched_off_by_hand_stays_off_when_the_hours_start(clock):
    _room(clock)
    mgr = _mgr(clock)
    mgr.manual_off.add("light.desk")

    async def go():
        await mgr.async_start()
        await clock.run_until(_at(15, 5))

    asyncio.run(go())
    assert clock.home.services.calls == []


def test_every_window_and_the_next_day_wake_the_zone(clock):
    _room(clock)
    mgr = _mgr(clock, active_windows=[{"start": "15:00", "end": "16:00"}, {"start": "20:30", "end": "21:00"}])

    async def go():
        await mgr.async_start()
        for when in (_at(15, 0, 1), _at(20, 30, 1), _at(15, 0, 1, day=21)):
            await clock.run_until(when - timedelta(seconds=2))
            clock.home.states.set("light.desk", "off")
            clock.home.services.calls.clear()
            await clock.run_until(when)
            assert len(_turned_on(clock)) == 1, when

    asyncio.run(go())


def test_a_shared_lamp_goes_to_the_other_zone_when_the_hours_end(clock):
    _room(clock, lamp="on")
    clock.home.states.set("binary_sensor.q", "on")
    desk = _mgr(clock, priority=5, active_windows=[{"start": "09:00", "end": "15:00"}])
    room = _mgr(clock, key="room", name="Room", presence=["binary_sensor.q"], active_hours=False)
    clock.home.data = {DOMAIN: {"desk": desk, "room": room}}

    async def go():
        await desk.async_start()
        await room.async_start()
        owners = desk._bus()["owners"]
        assert owners["light.desk"][1] == "desk"
        await clock.run_until(_at(15, 0, 1))
        assert owners["light.desk"][1] == "room"

    asyncio.run(go())


def test_a_paused_or_stopped_zone_sets_no_timer(clock):
    _room(clock)
    mgr = _mgr(clock)

    async def go():
        mgr.set_enabled("desk", False)
        await mgr.async_start()
        assert clock.timers == []
        mgr.set_enabled("desk", True)
        mgr._arm("desk")
        assert len(clock.timers) == 1
        mgr.async_stop()
        mgr._arm("desk")
        assert clock.timers == []

    asyncio.run(go())


@pytest.mark.parametrize("hours", [
    {"active_hours": False},
    {"active_windows": []},
])
def test_a_zone_that_is_always_active_sets_no_timer(clock, hours):
    _room(clock, presence="off")
    mgr = _mgr(clock, **hours)
    assert mgr._pending_delay("desk") is None
