"""The away light: what an evening looks like, and which lamp is lit when."""
import asyncio
import random
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

from custom_components.adaptive_light.away import AwayLight, plan_evening
from custom_components.adaptive_light.model import Config, away_block

K, L, B, C = "light.kitchen", "light.living", "light.bedroom", "light.corridor"
HOME, DOOR = "input_boolean.home", "binary_sensor.door"
DUSK = datetime(2026, 12, 28, 16, 45, tzinfo=timezone.utc)
RAW = {"home": HOME, "rooms": [K, L], "bedroom": B, "passage": C, "plant_lamps": [L], "door": DOOR}


class States(dict):
    def get(self, key, default=None):
        value = super().get(key, default)
        return None if value is None else SimpleNamespace(state=value, attributes={"supported_color_modes": ["color_temp"]})


class Home:
    def __init__(self, **spec):
        self.states = States({HOME: "off", DOOR: "off", K: "off", L: "off", B: "off", C: "off"})
        self.data, self.calls, self.time = {}, [], DUSK - timedelta(hours=1)
        self.services = SimpleNamespace(async_call=self.call, has_service=lambda *_: False)
        self.away = AwayLight(self, away_block({**RAW, **spec}), "seed", clock=lambda: self.time, dusk=lambda _day: DUSK)
        self.away.on = True

    async def call(self, _domain, service, data, **_kw):
        ids = data["entity_id"]
        for lamp in [ids] if isinstance(ids, str) else ids:
            self.calls.append((service, lamp, data.get("brightness")))
            if self.states[lamp] in ("on", "off"):
                self.states[lamp] = service[5:]

    def lit(self):
        return [lamp for lamp in (K, L, B, C) if self.states[lamp] == "on"]

    def run(self, until, step=30):
        seen = []
        while self.time < until:
            asyncio.run(self.away.async_step())
            seen.append((self.time, self.lit()))
            self.time += timedelta(seconds=step)
        return seen


def test_a_thousand_evenings():
    rooms, used = [K, L], {}
    for seed in range(1000):
        end = DUSK + timedelta(minutes=random.Random(seed).uniform(15, 420))
        steps = plan_evening(random.Random(seed), DUSK, end, rooms, B, C)
        assert steps[0][0] == DUSK and all(b - a >= timedelta(minutes=2) for a, b, lamp in steps if lamp) and steps[-1][1] == end and steps[-1][2] == B
        assert all(a[1] == b[0] for a, b in zip(steps, steps[1:])) and all(a < b for a, b, _ in steps)
        lamps = [lamp for _a, _b, lamp in steps]
        assert all(x != y for x, y in zip(lamps, lamps[1:]))
        assert all(b - a <= timedelta(minutes=8.1) for a, b, lamp in steps if lamp == C)
        assert all(b - a <= timedelta(minutes=20) for a, b, lamp in steps if not lamp)
        for a, b, lamp in steps:
            used[lamp] = used.get(lamp, 0) + (b - a).total_seconds()
    dark = used[""] / sum(used.values())
    assert dark < 0.15 and used[K] > used[B] and used[L] > used[B]


def test_evenings_differ_and_a_restart_goes_on():
    first, again = Home(), Home()
    assert first.away.evening() == again.away.evening()
    first.time += timedelta(days=1)
    assert [row[2] for row in first.away.evening()] != [row[2] for row in again.away.evening()] or first.away.evening()[-1][1].time() != again.away.evening()[-1][1].time()


def test_a_whole_evening():
    home = Home()
    seen = home.run(DUSK + timedelta(hours=9))
    assert all(len(lamps) <= 1 for _t, lamps in seen)
    assert not any(lamps for t, lamps in seen if t < DUSK)
    end = max(t for t, lamps in seen if lamps)
    assert (22, 14) <= (end.hour, end.minute) <= (23, 30) and not home.lit() and not home.away.active
    assert all(43 * 2.55 - 90 < (b or 130) <= 255 for s, _l, b in home.calls)


def test_only_with_nobody_home_and_two_minutes_later():
    home = Home()
    home.states[HOME] = "on"
    home.time = DUSK + timedelta(hours=1)
    assert not any(lamps for _t, lamps in home.run(DUSK + timedelta(hours=2)))
    home.states[HOME] = "off"
    left = home.time
    seen = home.run(left + timedelta(hours=2))
    assert min(t for t, lamps in seen if lamps) - left >= timedelta(seconds=120)
    home.time = next(t for t, lamps in reversed(seen) if lamps)
    home.states[HOME] = "on"
    asyncio.run(home.away.async_step())
    assert home.lit() == [] and not home.away.active


def test_unknown_is_away():
    home = Home()
    for value, somebody in (("unknown", False), ("unavailable", False), ("off", False), ("not_home", False), ("0", False), ("2", True), ("home", True), ("on", True)):
        home.states[HOME] = value
        assert home.away.somebody_home() is somebody
    del home.states[HOME]
    assert home.away.somebody_home() is False


def test_a_visitor_gets_the_usual_light():
    home = Home()
    home.run(DUSK + timedelta(hours=2))
    assert home.away.active
    change = SimpleNamespace(data={"entity_id": DOOR, "old_state": SimpleNamespace(state="off"), "new_state": SimpleNamespace(state="on")})
    asyncio.run(home.away._on_change(change))
    came = home.time
    assert not home.away.active and home.lit() == []
    seen = home.run(came + timedelta(minutes=44))
    assert not any(lamps for _t, lamps in seen)
    home.run(came + timedelta(minutes=47))
    assert home.away.active


def test_a_lamp_without_power_is_replaced():
    home = Home()
    home.states[K] = home.states[C] = "unavailable"
    assert home.away.missing() == [K, C] and home.away.enough()
    seen = home.run(DUSK + timedelta(hours=7))
    dark = [t for t, lamps in seen if t > DUSK + timedelta(minutes=21) and t < DUSK + timedelta(hours=5) and not lamps]
    assert len(dark) / 2 < 90
    home.states[B] = "unavailable"
    assert not home.away.enough()


def test_the_plant_floor_waits():
    home = Home()
    spec = {"plant": True, "plant_start": "09:00", "plant_end": "19:00", "lamps": ["light.desk"]}
    mgr = SimpleNamespace(plant_on={"desk"}, enabled={}, cfg=SimpleNamespace(zones={"desk": spec}), _stopped=False, plant_now=lambda _z: True)
    home.data["adaptive_light"] = {"desk": mgr}
    for day in range(40):
        away = Home().away
        away.hass = home
        away.seed = str(day)
        assert all(start.hour >= 19 for start, _end, lamp in away.evening() if lamp == L)
        assert any(lamp == L for _s, _e, lamp in away.evening())


def test_a_white_night_and_a_late_dusk():
    home = Home()
    home.away._dusk = lambda _day: None
    assert home.away.evening() == [] and home.run(DUSK + timedelta(hours=8)) and not home.calls
    late = Home()
    late.away._dusk = lambda day: datetime(day.year, day.month, day.day, 21, 40, tzinfo=timezone.utc)
    assert late.away.evening()[-1][2] == B


def test_past_midnight():
    home = Home(**{"from": "23:30", "until": "01:00"})
    end = home.away.evening()[-1][1]
    assert end.date() in (date(2026, 12, 28), date(2026, 12, 29)) and end > DUSK + timedelta(hours=6)
    steps = home.away.evening()
    home.time = datetime(2026, 12, 29, 0, 20, tzinfo=timezone.utc)
    assert home.away.evening() == steps


def test_the_config_keeps_it():
    raw = {"version": 5, "zones": [], "away": {**RAW, "brightness": 500, "from": "bad"}}
    cfg = Config.from_dict(raw).to_dict()
    assert cfg["away"]["from"] == "22:15" and cfg["away"]["rooms"] == [K, L] and Config.from_dict(cfg).to_dict() == cfg
    assert "away" not in Config.from_dict({"version": 5, "zones": []}).to_dict()
