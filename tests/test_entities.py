"""A renamed sensor follows into the zone settings; a lost one is reported."""
import conftest  # noqa: F401

from adaptive_light.entities import describe, missing, rename

RAW = {
    "version": 1,
    "zones": [
        {
            "key": "entry_zone", "name": "Entry Zone",
            "lamps": ["light.hall"], "presence": ["binary_sensor.pir_old"], "lux": "sensor.lux_old",
        },
        {"key": "bath", "name": "Bath", "lamps": ["light.bath"], "presence": ["binary_sensor.door"], "lux": ""},
    ],
    "outdoor": {"radiation": "sensor.sun", "factor": 0.6},
}


def test_rename_changes_every_copy_and_leaves_the_original_alone():
    out, changed = rename(RAW, "binary_sensor.pir_old", "binary_sensor.pir")
    assert changed
    assert out["zones"][0]["presence"] == ["binary_sensor.pir"]
    assert RAW["zones"][0]["presence"] == ["binary_sensor.pir_old"]
    out, changed = rename(RAW, "sensor.lux_old", "sensor.lux")
    assert changed and out["zones"][0]["lux"] == "sensor.lux"


def test_rename_of_an_unused_entity_changes_nothing():
    out, changed = rename(RAW, "light.other", "light.new")
    assert not changed and out == RAW


def test_rename_does_not_touch_a_longer_id_that_starts_the_same():
    raw = {"zones": [{"presence": ["binary_sensor.pir_old_2"]}]}
    out, changed = rename(raw, "binary_sensor.pir_old", "binary_sensor.pir")
    assert not changed and out == raw


def test_missing_lists_lamps_sensors_and_outdoor_that_are_gone():
    have = {"light.hall", "light.bath", "binary_sensor.door"}
    gone = missing(RAW, have.__contains__)
    assert gone == [
        ("Entry Zone", "presence", "binary_sensor.pir_old"),
        ("Entry Zone", "lux", "sensor.lux_old"),
        ("outdoor", "radiation", "sensor.sun"),
    ]
    assert describe(gone).splitlines()[0] == "- Entry Zone, presence: `binary_sensor.pir_old`"


def test_missing_is_empty_when_everything_exists_and_ignores_bad_shapes():
    assert missing(RAW, lambda _e: True) == []
    assert missing(None, lambda _e: False) == []
    assert missing({"zones": ["x", {"name": "A", "lux": 5}]}, lambda _e: False) == []
