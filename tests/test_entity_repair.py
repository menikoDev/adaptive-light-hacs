"""With Home Assistant: a registry rename rewrites the entry, and a lost entity raises a repair."""
import importlib.util
import os
import sys

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

import conftest  # noqa: E402

from homeassistant.core import callback  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402
from homeassistant.helpers import issue_registry as ir  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "adaptive_light.__setup__",
    os.path.join(conftest.ROOT, "custom_components", "adaptive_light", "__init__.py"),
    submodule_search_locations=None,
)
setup = importlib.util.module_from_spec(_spec)
setup.__package__ = "adaptive_light"
sys.modules["adaptive_light.__setup__"] = setup
_spec.loader.exec_module(setup)

from adaptive_light.const import CONF_CONFIG, DOMAIN  # noqa: E402

RAW = {
    "version": 1,
    "zones": [{
        "key": "entry_zone", "name": "Entry Zone", "lamps": ["light.hall"],
        "presence": ["binary_sensor.pir_old"], "lux": "", "off_timeout": 30,
    }],
}


def _entry(hass, where="options"):
    entry = MockConfigEntry(
        domain=DOMAIN, title="Entry Zone",
        data={CONF_CONFIG: RAW} if where == "data" else {CONF_CONFIG: {"version": 1, "zones": []}},
        options={CONF_CONFIG: RAW} if where == "options" else {},
    )
    entry.add_to_hass(hass)
    return entry


@pytest.mark.parametrize("where", ["options", "data"])
async def test_rename_in_the_registry_rewrites_the_saved_zone(hass, where):
    entry = _entry(hass, where)
    reg = er.async_get(hass)
    reg.async_get_or_create("binary_sensor", "zha", "pir-1", suggested_object_id="pir_old")
    hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, callback(lambda e: setup._registry_changed(hass, entry, e)))
    reg.async_update_entity("binary_sensor.pir_old", new_entity_id="binary_sensor.entry_pir")
    await hass.async_block_till_done()
    saved = setup.entry_config(entry)
    assert saved["zones"][0]["presence"] == ["binary_sensor.entry_pir"]
    assert getattr(entry, where)[CONF_CONFIG]["zones"][0]["presence"] == ["binary_sensor.entry_pir"]


async def test_lost_entity_raises_a_repair_and_it_clears_when_back(hass):
    entry = _entry(hass)
    hass.states.async_set("light.hall", "off")
    setup._check_entities(hass, entry)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"missing_entities_{entry.entry_id}")
    assert issue is not None and issue.translation_key == "missing_entities"
    assert "binary_sensor.pir_old" in issue.translation_placeholders["items"]
    assert issue.translation_placeholders["title"] == "Entry Zone"
    hass.states.async_set("binary_sensor.pir_old", "off")
    setup._check_entities(hass, entry)
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"missing_entities_{entry.entry_id}") is None


async def test_registry_entity_without_state_counts_as_present(hass):
    entry = _entry(hass)
    reg = er.async_get(hass)
    reg.async_get_or_create("light", "matter", "hall", suggested_object_id="hall")
    reg.async_get_or_create("binary_sensor", "zha", "pir", suggested_object_id="pir_old")
    setup._check_entities(hass, entry)
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"missing_entities_{entry.entry_id}") is None
