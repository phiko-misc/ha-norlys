"""Binary sensors: stale-data indicator."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import NorlysConfigEntry, NorlysCoordinator
from .entity import NorlysEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NorlysConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up binary sensors."""
    async_add_entities([NorlysStaleSensor(entry.runtime_data.coordinator)])


class NorlysStaleSensor(NorlysEntity, BinarySensorEntity):
    """On when the last successful sync is older than the configured limit."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: NorlysCoordinator) -> None:
        """Initialize."""
        super().__init__(coordinator, "stale_data")

    @property
    def is_on(self) -> bool:
        """Return True if the data is stale."""
        return self.coordinator.data.stale

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Sync details (codes only, no identifiers)."""
        status = self.coordinator.engine.status
        data = self.coordinator.data
        return {
            "last_success": data.last_success.isoformat() if data.last_success else None,
            "last_error": status.last_error,
            "last_error_at": status.last_error_at.isoformat() if status.last_error_at else None,
            "rate_limited_until": status.rate_limited_until.isoformat()
            if status.rate_limited_until
            else None,
            "background_running": status.background_running,
        }
