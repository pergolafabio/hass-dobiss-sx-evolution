"""Light platform for DOBISS SX Evolution."""

from __future__ import annotations

from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ColorMode,
    LightEntity,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import MAX_CAN_BRIGHTNESS_TX, SUBENTRY_TYPE_MODULE
from .controller import OutputKey
from .coordinator import DobissConfigEntry, DobissCoordinator
from .entity import DobissEntity
from .protocol import can_to_ha_brightness, can_tx_to_rx, ha_to_can_brightness

# Writes go straight to the CAN bus; no shared resource to serialise.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DobissConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up DOBISS lights from module config subentries."""
    coordinator = entry.runtime_data
    for subentry_id, subentry in entry.subentries.items():
        if subentry.subentry_type != SUBENTRY_TYPE_MODULE:
            continue
        module: str = subentry.data["module"]
        dimmable: bool = subentry.data.get("dimmable", False)
        entities: list[DobissLight] = []
        for output_str, cfg in subentry.data.get("outputs", {}).items():
            if cfg.get("type") != "light":
                continue
            output = int(output_str)
            entity_name: str = cfg.get("name") or f"{module}{output}"
            entities.append(
                DobissLight(
                    coordinator=coordinator,
                    module_subentry_id=subentry_id,
                    key=(module, output),
                    entity_name=entity_name,
                    dimmable=dimmable,
                )
            )
        if entities:
            async_add_entities(entities, config_subentry_id=subentry_id)


class DobissLight(DobissEntity, LightEntity):
    """A light controlled via the DOBISS CAN bus."""

    def __init__(
        self,
        coordinator: DobissCoordinator,
        module_subentry_id: str,
        key: OutputKey,
        entity_name: str,
        dimmable: bool,
    ) -> None:
        """Initialize the light."""
        module, output = key
        super().__init__(
            coordinator,
            subentry_id=module_subentry_id,
            platform_key=f"light_{output}",
            entity_name=entity_name,
            module=module,
            output=output,
        )
        self._key = key
        # Last CAN value we wrote; used to detect external (wall-switch) changes.
        self._optimistic_can_value: int | None = None
        if dimmable:
            self._attr_color_mode = ColorMode.BRIGHTNESS
            self._attr_supported_color_modes = {ColorMode.BRIGHTNESS}
        else:
            self._attr_color_mode = ColorMode.ONOFF
            self._attr_supported_color_modes = {ColorMode.ONOFF}

    @callback
    def _handle_coordinator_update(self) -> None:
        """Drop optimistic brightness when the CAN echo differs from what we sent."""
        if self._optimistic_can_value is not None:
            current_can = self.coordinator.controller.states.get(self._key, 0)
            if current_can != self._optimistic_can_value:
                self._attr_brightness = None
                self._optimistic_can_value = None
        super()._handle_coordinator_update()

    @property
    def is_on(self) -> bool:
        """Return whether the light is on."""
        return self.coordinator.controller.states.get(self._key, 0) > 0

    @property
    def brightness(self) -> int | None:
        """Return brightness 0-255, or None for non-dimmable.

        Optimistic value wins until an external change lands.
        """
        if not self.coordinator.controller.dimmable(self._key):
            return None
        if self._attr_brightness is not None:
            return self._attr_brightness
        return can_to_ha_brightness(
            self.coordinator.controller.states.get(self._key, 0)
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the light on, optionally with a brightness."""
        ha_brightness: int | None = kwargs.get(ATTR_BRIGHTNESS)
        if self.coordinator.controller.dimmable(self._key):
            if ha_brightness is not None:
                # Keep HA-native brightness so the slider doesn't snap to the
                # quantised round-trip value while the echo is in flight.
                self._attr_brightness = ha_brightness
                self._optimistic_can_value = can_tx_to_rx(
                    ha_to_can_brightness(ha_brightness)
                )
            else:
                # Bare on: send MAX_CAN_BRIGHTNESS_TX. can_to_ha_brightness
                # would overflow past 255 on TX-scale input.
                self._attr_brightness = 255
                self._optimistic_can_value = can_tx_to_rx(MAX_CAN_BRIGHTNESS_TX)
        try:
            await self.coordinator.controller.async_turn_on(
                self._key, brightness=ha_brightness
            )
        except Exception as err:
            self._attr_brightness = None
            self._optimistic_can_value = None
            raise HomeAssistantError(
                translation_domain="dobiss_sx_evolution",
                translation_key="cannot_send",
            ) from err

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the light off."""
        self._attr_brightness = None
        self._optimistic_can_value = None
        async with self._bus_call():
            await self.coordinator.controller.async_turn_off(self._key)
