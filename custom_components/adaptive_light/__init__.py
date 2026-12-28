"""Adaptive Light turns lamps on and off from presence. Brightness and color belong to another integration."""
from __future__ import annotations

import logging

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, ServiceCall, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.start import async_at_started

from .away import AwayLight
from .bus import shared_bus
from .const import CONF_CONFIG, DOMAIN, PLATFORMS
from .entities import describe, missing, rename
from .manager import AdaptiveLightManager
from .model import Config
from .momentary import DATA_MOMENTARY, SERVICE_MOMENTARY, MomentaryActions
from .persistence import HassStateStore


_LOGGER = logging.getLogger(__name__)


def entry_config(entry: ConfigEntry) -> dict:
    return entry.options.get(CONF_CONFIG) or entry.data[CONF_CONFIG]


def _runtimes(hass: HomeAssistant) -> dict:
    return hass.data.setdefault(DATA_MOMENTARY, {})


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    raw = entry_config(entry)
    mgr = AdaptiveLightManager(hass, raw, store=HassStateStore(hass, entry.entry_id))
    if mgr.cfg.away is not None:
        mgr.away = AwayLight(hass, mgr.cfg.away, entry.entry_id)
    actions = MomentaryActions(hass, raw)
    await mgr.async_load()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = mgr
    _runtimes(hass)[entry.entry_id] = actions
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await mgr.async_start()
    await actions.async_start()
    _ensure_service(hass)
    entry.async_on_unload(entry.add_update_listener(_updated))

    # Plain callbacks: Home Assistant runs them in the event loop, not in a thread.
    @callback
    def _on_registry(event: Event) -> None:
        _registry_changed(hass, entry, event)

    @callback
    def _on_started(_hass: HomeAssistant) -> None:
        _check_entities(hass, entry)

    entry.async_on_unload(hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, _on_registry))
    entry.async_on_unload(async_at_started(hass, _on_started))
    return True


def _issue_id(entry: ConfigEntry) -> str:
    return f"missing_entities_{entry.entry_id}"


@callback
def _registry_changed(hass: HomeAssistant, entry: ConfigEntry, event: Event) -> None:
    """Follow a renamed entity, then check again what is gone."""
    data = event.data
    old = data.get("old_entity_id")
    new = data.get("entity_id")
    if data.get("action") == "update" and old and new and old != new:
        raw, changed = rename(entry_config(entry), old, new)
        if changed:
            mgr = hass.data.get(DOMAIN, {}).get(entry.entry_id)
            if mgr is not None:
                mgr.rename_choice(old, new)
            _LOGGER.warning("%s: %s was renamed to %s; the zone settings now use the new id", entry.title, old, new)
            if entry.options.get(CONF_CONFIG):
                hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_CONFIG: raw})
            else:
                hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_CONFIG: raw})
            return
    if hass.is_running:
        _check_entities(hass, entry)


@callback
def _check_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Raise a repair when a saved lamp or sensor no longer exists, and clear it once all are back."""
    registry = er.async_get(hass)

    def exists(entity: str) -> bool:
        return registry.async_get(entity) is not None or hass.states.get(entity) is not None

    gone = missing(entry_config(entry), exists)
    if not gone:
        ir.async_delete_issue(hass, DOMAIN, _issue_id(entry))
        return
    _LOGGER.warning("%s: these entities no longer exist: %s", entry.title, ", ".join(e for _z, _f, e in gone))
    ir.async_create_issue(
        hass,
        DOMAIN,
        _issue_id(entry),
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="missing_entities",
        translation_placeholders={"title": entry.title, "items": describe(gone)},
    )


def _ensure_service(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_MOMENTARY):
        return

    async def _handle(call: ServiceCall) -> None:
        key = call.data["action"]
        for actions in _runtimes(hass).values():
            if key in actions.actions:
                await actions.trigger(key)
                return

    hass.services.async_register(
        DOMAIN,
        SERVICE_MOMENTARY,
        _handle,
        schema=vol.Schema({vol.Required("action"): cv.string}),
    )


async def _updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    raw = entry_config(entry)
    mgr = hass.data[DOMAIN].get(entry.entry_id)
    actions = _runtimes(hass).get(entry.entry_id)
    zones_same = mgr is not None and Config.from_dict(raw).to_dict() == mgr.cfg.to_dict()
    actions_same = actions is not None and actions.same(raw)
    if zones_same and actions_same:
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    # Lamps left out here belong to the other zones again.
    chosen = Config.from_dict(entry_config(entry))
    for spec in chosen.zones.values():
        if spec.get("lamp_choice") is True:
            shared_bus(hass).get("left_out", set()).difference_update(spec["lamps"])
    ir.async_delete_issue(hass, DOMAIN, _issue_id(entry))


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    mgr = hass.data[DOMAIN][entry.entry_id]
    actions = _runtimes(hass).pop(entry.entry_id, None)
    # Options are already the saved config. Lamps that left this entry must
    # move now; the manager that used to own them is about to disappear.
    saved = Config.from_dict(entry_config(entry))
    coming = {entity for spec in saved.zones.values() for entity in spec["lamps"]}
    removed = set(mgr._lamps) - coming
    if mgr.cfg.zones and not any(zone in saved.zones for zone in mgr.cfg.zones):
        removed = set(mgr._lamps)
    mgr.async_stop()
    if mgr.away is not None:
        mgr.away.async_stop()
    await mgr.reassign(removed)
    if actions is not None:
        actions.async_stop()
    await mgr.async_flush()
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        if not _runtimes(hass):
            hass.services.async_remove(DOMAIN, SERVICE_MOMENTARY)
    else:
        if actions is not None:
            _runtimes(hass)[entry.entry_id] = actions
    return ok
