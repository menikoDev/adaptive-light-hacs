"""The plan says what really happens: every announced step is compared with what the zone does at that time."""
from datetime import datetime

from adaptive_light.const import DOMAIN
from adaptive_light.manager import AdaptiveLightManager
from adaptive_light.plan import OPTIONS

from test_by_hand import ROOM, SENSOR, Room
from test_lux import raw
from test_presence import run

STEPS = {"steps": True, "step_count": 3, "step_percent": 20, "step_interval": 30}


def seconds(room, plan):
    return [round(datetime.fromisoformat(step["at"]).timestamp() - room.home.t) for step in plan["next"]]


def levels(steps, lamp="light.a"):
    return [step["levels"][lamp] for step in steps]


def test_present_then_leaving_then_off():
    room = Room(lux="5")
    plan = room.mgr.plan("hall")
    assert plan["state"] == "present" and plan["next"] == []
    assert plan["leaving"] == [{"after": 180, "levels": {"light.a": 0}}]
    room.event(SENSOR, "off")
    room.after(60)
    plan = room.mgr.plan("hall")
    assert plan["state"] == "leaving" and seconds(room, plan) == [120] and levels(plan["next"]) == [0]
    room.after(119)
    assert room.lit()
    room.after(1)
    assert not room.lit() and room.mgr.plan("hall") == {"state": "idle", "lamps": [], "next": [], "leaving": []}


def test_steps_are_announced_and_happen():
    room = Room(lux="5", **STEPS)
    room.mgr._lamp_light["light.a"] = {"brightness": 255}
    announced = room.mgr.plan("hall")["leaving"]
    assert [step["after"] for step in announced] == [180, 210, 240, 270] and levels(announced) == [80, 60, 40, 0]
    room.event(SENSOR, "off")
    plan = room.mgr.plan("hall")
    assert seconds(room, plan) == [180, 210, 240, 270] and levels(plan["next"]) == levels(announced)
    sent = []
    send = room.mgr._send_light

    async def spy(zone, per_lamp, reason):
        sent.append(round(per_lamp["light.a"]["brightness"] / 2.55))
        await send(zone, per_lamp, reason)

    room.mgr._send_light = spy
    room.after(180)
    plan = room.mgr.plan("hall")
    assert sent == [80] and plan["state"] == "dimming" and seconds(room, plan) == [30, 60, 90] and levels(plan["next"]) == [60, 40, 0]
    room.after(30)
    room.after(30)
    assert sent == [80, 60, 40] and levels(room.mgr.plan("hall")["next"]) == [0]
    room.after(30)
    assert not room.lit() and room.mgr.plan("hall")["state"] == "idle"


def test_somebody_comes_back_while_it_dims():
    room = Room(lux="5", **STEPS)
    room.event(SENSOR, "off")
    room.after(180)
    room.event(SENSOR, "on")
    assert room.mgr.plan("hall")["state"] == "present"


def test_lamps_that_are_off():
    assert Room(lux="80").mgr.plan("hall")["state"] == "bright"
    room = Room(lux="5")
    room.event("light.a", "off")
    assert room.mgr.plan("hall")["state"] == "kept_off"
    room.mgr.set_enabled("hall", False)
    assert room.mgr.plan("hall")["state"] == "disabled"


def test_a_lamp_lit_by_hand_with_nobody_there():
    room = Room(presence="off", lux="80")
    room.after(181)
    room.event("light.a", "on")
    plan = room.mgr.plan("hall")
    assert plan["state"] in ("leaving", "stays_on")
    if plan["state"] == "leaving":
        room.after(seconds(room, plan)[-1])
        assert not room.lit()
    else:
        room.after(400)
        assert room.lit()


def test_reading_the_plan_changes_nothing():
    room = Room(lux="5", **STEPS)
    room.event(SENSOR, "off")
    for wait in (10, 170, 30, 30, 30):
        room.after(wait)
        before = repr((room.mgr._soft, room.mgr._off_since, room.mgr._lamp_light, room.mgr._released, room.mgr.manual_off))
        assert room.mgr.plan("hall")["state"] in OPTIONS
        assert before == repr((room.mgr._soft, room.mgr._off_since, room.mgr._lamp_light, room.mgr._released, room.mgr.manual_off))


class Two(Room):
    """A second entry with the same lamp and its own sensor. It waits longer and dims in steps."""

    def __init__(self, timeout=300, **extra):
        super().__init__(lux="5")
        cfg = raw(lamps=("light.a",), presence=("binary_sensor.q",), timeout=timeout, lux=ROOM, threshold=50, window=1, **extra)
        self.other = AdaptiveLightManager(self.home, {**cfg, "zones": [{**cfg["zones"][0], "key": "desk"}]}, now=self.home.now)
        self.other._arm = lambda zone: None
        self.home.data = {DOMAIN: {"a": self.mgr, "b": self.other}}
        self.sent = []
        for mgr in (self.mgr, self.other):
            send = mgr._send_light

            async def spy(zone, per_lamp, reason, send=send):
                self.sent.append((zone, round(per_lamp["light.a"]["brightness"] / 2.55)))
                await send(zone, per_lamp, reason)

            mgr._send_light = spy
        self.sensors("on", "on")

    def both(self):
        run(self.mgr.apply("hall"))
        run(self.other.apply("desk"))
        self.answer()

    def sensors(self, hall, desk):
        self.home.states.set(SENSOR, hall)
        self.home.states.set("binary_sensor.q", desk)
        self.both()

    def plans(self):
        return self.mgr.plan("hall"), self.other.plan("desk")

    def owner(self):
        return next(plan for plan in self.plans() if plan["lamps"])


def test_two_zones_with_one_lamp_the_last_one_decides():
    two = Two(**STEPS)
    assert [step["after"] for step in two.owner()["leaving"]] == [300, 330, 360, 390]
    two.sensors("off", "on")
    assert not any(plan["next"] for plan in two.plans())
    two.home.t += 10
    two.sensors("off", "off")
    plan = two.owner()
    assert plan["state"] == "leaving" and seconds(two, plan) == [300, 330, 360, 390]
    promised = levels(plan["next"])
    two.home.t += 200
    two.both()
    for wait in (100, 30, 30):
        two.home.t += wait
        two.both()
        assert two.lit()
    assert [level for _zone, level in two.sent] == promised[:3] and {zone for zone, _level in two.sent} == {"desk"}
    two.home.t += 30
    two.both()
    assert not two.lit()


def test_both_zones_time_out_at_the_same_moment():
    """The other zone is still waiting when this one checks, and has timed out a moment later. The lamp used to stay on."""
    two = Two(timeout=180)
    two.sensors("off", "off")
    two.home.t += 180
    pending, asked = two.other._timeout_pending, []

    def late(zone):
        asked.append(zone)
        return True if len(asked) < 3 else pending(zone)

    two.other._timeout_pending = late
    run(two.mgr.apply("hall"))
    two.answer()
    two.other._timeout_pending = pending
    run(two.other.apply("desk"))
    two.answer()
    assert not two.lit()
