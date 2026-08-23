"""The DOBISS SX Evolution integration."""

from __future__ import annotations

import logging
from collections.abc import Callable, Coroutine
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState, ConfigSubentry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import (
    CONF_CONNECTION_TYPE,
    CONF_DEVICE,
    CONF_HOST,
    CONF_INTERFACE,
    CONF_MASTER_DEVICE,
    CONF_MAX200_HOST,
    CONF_MODULE,
    CONF_PORT,
    DOMAIN,
    SUBENTRY_TYPE_MODULE,
)
from .coordinator import DobissConfigEntry, DobissCoordinator, parse_output_lists

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.COVER,
    Platform.LIGHT,
    Platform.SCENE,
    Platform.SENSOR,
    Platform.SWITCH,
]

_SERVICE_REFRESH = "refresh"
_SERVICE_SYNC_CLOCK = "sync_clock"


async def _async_handle_refresh(call: ServiceCall) -> None:
    """Handle the dobiss_sx_evolution.refresh service call."""
    hass = call.hass
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is not ConfigEntryState.LOADED:
            continue
        coordinator: DobissCoordinator = entry.runtime_data
        try:
            await coordinator.controller.async_request_dump()
        except Exception:  # noqa: BLE001
            _LOGGER.warning(
                "Failed to send refresh request for entry %s",
                entry.entry_id,
                exc_info=True,
            )


async def _async_handle_sync_clock(call: ServiceCall) -> None:
    """Handle the dobiss_sx_evolution.sync_clock service call."""
    hass = call.hass
    coordinators: list[DobissCoordinator] = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is not ConfigEntryState.LOADED:
            continue
        coordinator: DobissCoordinator = entry.runtime_data
        if coordinator.tcp_client is not None or coordinator.serial_client is not None:
            coordinators.append(coordinator)

    if not coordinators:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="no_clock_link"
        )

    for coordinator in coordinators:
        try:
            await coordinator.async_sync_clock()
        except ConnectionError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="clock_sync_failed"
            ) from err


async def async_setup_entry(hass: HomeAssistant, entry: DobissConfigEntry) -> bool:
    """Set up DOBISS SX Evolution from a config entry."""
    coordinator = DobissCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    device_registry = dr.async_get(hass)

    # Hub as SERVICE device so per-module `via_device` links resolve.
    device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
        manufacturer="DOBISS",
        model="Max200",
        name="Max200",
        entry_type=dr.DeviceEntryType.SERVICE,
    )

    # Register module devices before platform setup so via_device resolves
    # when entities register.
    for sub in entry.subentries.values():
        if sub.subentry_type != SUBENTRY_TYPE_MODULE:
            continue
        device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            config_subentry_id=sub.subentry_id,
            identifiers={(DOMAIN, f"{entry.entry_id}_module_{sub.data['module']}")},
            manufacturer="DOBISS",
            model="SX Evolution module",
            name=sub.title,
            via_device=(DOMAIN, entry.entry_id),
        )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(entry.add_update_listener(_make_reload_listener(entry)))

    if not hass.services.has_service(DOMAIN, _SERVICE_REFRESH):
        hass.services.async_register(
            DOMAIN, _SERVICE_REFRESH, _async_handle_refresh, schema=vol.Schema({})
        )

    if not hass.services.has_service(DOMAIN, _SERVICE_SYNC_CLOCK):
        hass.services.async_register(
            DOMAIN,
            _SERVICE_SYNC_CLOCK,
            _async_handle_sync_clock,
            schema=vol.Schema({}),
        )

    return True


type _ConnectionKey = tuple[
    str | None,
    str | None,
    int | None,
    str | None,
    str | None,
    str | None,
    str | None,
]


def _connection_key(entry: DobissConfigEntry) -> _ConnectionKey:
    """Return the parts of entry.data that identify the CAN connection."""
    return (
        entry.data.get(CONF_CONNECTION_TYPE),
        entry.data.get(CONF_HOST),
        entry.data.get(CONF_PORT),
        entry.data.get(CONF_INTERFACE),
        entry.data.get(CONF_DEVICE),
        entry.data.get(CONF_MASTER_DEVICE),
        entry.data.get(CONF_MAX200_HOST),
    )


def _module_config(entry: DobissConfigEntry) -> frozenset[tuple[str, bool]]:
    """Return (module letter, dimmable) pairs; both trigger a full reload on change."""
    return frozenset(
        (sub.data[CONF_MODULE], bool(sub.data.get("dimmable", False)))
        for sub in entry.subentries.values()
        if sub.subentry_type == SUBENTRY_TYPE_MODULE
    )


def _expected_unique_ids(subentry: ConfigSubentry) -> set[str]:
    """Return unique_ids the platforms will create.

    MUST mirror light/switch/cover platform_key formats.
    """
    expected: set[str] = set()
    for output_str, cfg in subentry.data.get("outputs", {}).items():
        kind = cfg.get("type")
        if kind == "light":
            expected.add(f"{subentry.subentry_id}-light_{output_str}")
        elif kind == "switch":
            expected.add(f"{subentry.subentry_id}-switch_{output_str}")
        elif kind == "shutter":
            expected.add(f"{subentry.subentry_id}-cover_{output_str}")
    return expected


def _prune_stale_entities(
    hass: HomeAssistant, updated_entry: DobissConfigEntry
) -> None:
    """Remove registry entities for outputs removed or retyped (type-scoped id)."""
    entity_registry = er.async_get(hass)
    module_sub_ids = {
        sub.subentry_id
        for sub in updated_entry.subentries.values()
        if sub.subentry_type == SUBENTRY_TYPE_MODULE
    }
    expected: set[str] = set()
    for sub in updated_entry.subentries.values():
        if sub.subentry_type == SUBENTRY_TYPE_MODULE:
            expected |= _expected_unique_ids(sub)
    for reg_entry in er.async_entries_for_config_entry(
        entity_registry, updated_entry.entry_id
    ):
        if (
            reg_entry.config_subentry_id in module_sub_ids
            and reg_entry.unique_id not in expected
        ):
            entity_registry.async_remove(reg_entry.entity_id)


def _make_reload_listener(
    entry: DobissConfigEntry,
) -> Callable[[HomeAssistant, DobissConfigEntry], Coroutine[Any, Any, None]]:
    """Update-listener that picks full reload vs platform-only reload.

    Full reload on connection or module topology change (bus reconnect or
    controller output-list rebuild). Platform-only reload on output-level
    edits, so no bus reconnect is needed.
    """
    prev_conn: _ConnectionKey = _connection_key(entry)
    prev_modules: frozenset[tuple[str, bool]] = _module_config(entry)

    async def _listener(hass: HomeAssistant, updated_entry: DobissConfigEntry) -> None:
        nonlocal prev_conn, prev_modules

        new_conn = _connection_key(updated_entry)
        new_modules = _module_config(updated_entry)

        coordinator: DobissCoordinator | None = getattr(
            updated_entry, "runtime_data", None
        )

        if coordinator is None or new_conn != prev_conn or new_modules != prev_modules:
            _LOGGER.debug(
                "Subentry change requires full reload "
                "(coordinator missing: %s, connection changed: %s, "
                "modules changed: %s)",
                coordinator is None,
                new_conn != prev_conn,
                new_modules != prev_modules,
            )
            prev_conn = new_conn
            prev_modules = new_modules
            # Prune before reload: a module removal can carry output changes too.
            _prune_stale_entities(hass, updated_entry)
            await hass.config_entries.async_reload(updated_entry.entry_id)
            return

        _LOGGER.debug(
            "Subentry change is output-only, reloading platforms without bus reconnect"
        )
        prev_modules = new_modules

        lights, dimmers, shutters, switches = parse_output_lists(updated_entry)

        ctrl = coordinator.controller
        ctrl.lights = lights
        ctrl.dimmers = dimmers
        ctrl.shutters = shutters
        ctrl.switches = switches
        ctrl.modules = sorted(
            {m for m, _ in (*lights, *dimmers, *switches)}
            | {s.module for s in shutters}
        )

        device_registry = dr.async_get(hass)
        for sub in updated_entry.subentries.values():
            if sub.subentry_type != SUBENTRY_TYPE_MODULE:
                continue
            identifier = (
                DOMAIN,
                f"{updated_entry.entry_id}_module_{sub.data[CONF_MODULE]}",
            )
            device = device_registry.async_get_device(identifiers={identifier})
            if device is not None and device.name != sub.title:
                device_registry.async_update_device(device.id, name=sub.title)

        # Prune retyped outputs before re-forwarding so the old unique_id
        # is free for a different platform.
        _prune_stale_entities(hass, updated_entry)

        await hass.config_entries.async_unload_platforms(updated_entry, PLATFORMS)
        await hass.config_entries.async_forward_entry_setups(updated_entry, PLATFORMS)

        # Settle the response burst so new entities render with real state,
        # not the default off.
        try:
            await ctrl.async_refresh_and_settle()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Post-reload state refresh failed", exc_info=True)

        coordinator.async_set_updated_data(dict(ctrl.states))

    return _listener


async def async_unload_entry(hass: HomeAssistant, entry: DobissConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_shutdown()
        remaining = hass.config_entries.async_entries(DOMAIN)
        # Current entry still in the list until unload completes, exclude it.
        if not any(e.entry_id != entry.entry_id for e in remaining):
            hass.services.async_remove(DOMAIN, _SERVICE_REFRESH)
            hass.services.async_remove(DOMAIN, _SERVICE_SYNC_CLOCK)
    return unloaded


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    entry: DobissConfigEntry,
    device_entry: dr.DeviceEntry,
) -> bool:
    """Allow removal of orphaned module devices, but never the hub device."""
    hub_identifier = (DOMAIN, entry.entry_id)
    return hub_identifier not in device_entry.identifiers
