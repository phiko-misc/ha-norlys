"""Button: request a full check of the archive."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import Unauthorized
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
        """Request the full check (administrators and automations only).

        Like the ``request_full_check`` service: a full check spends the
        account's request budget for a long time.
        """
        context = self._context
        if context is not None and context.user_id is not None:
            user = await self.hass.auth.async_get_user(context.user_id)
            if user is None or not user.is_admin:
                raise Unauthorized(context=context, entity_id=self.entity_id)
        await self.coordinator.engine.async_request_full_check()
        self.coordinator.async_schedule_publish()
