"""Button: request a full check of the archive."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import NorlysConfigEntry, NorlysCoordinator
from .entity import NorlysEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NorlysConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the button."""
    async_add_entities([NorlysFullCheckButton(entry.runtime_data.coordinator)])


class NorlysFullCheckButton(NorlysEntity, ButtonEntity):
    """Start a full check (runs as short, rate-limited background jobs)."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: NorlysCoordinator) -> None:
        """Initialize."""
        super().__init__(coordinator, "request_full_check")

    async def async_press(self) -> None:
        """Request the full check."""
        await self.coordinator.engine.async_request_full_check()
        self.coordinator.async_schedule_publish()
