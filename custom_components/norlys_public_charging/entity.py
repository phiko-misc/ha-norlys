"""Base entity for Norlys Opladning."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER, NAME
from .coordinator import NorlysCoordinator


class NorlysEntity(CoordinatorEntity[NorlysCoordinator]):
    """Entity bound to one Monta account (unique ids use the account key)."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: NorlysCoordinator, key: str) -> None:
        """Initialize."""
        super().__init__(coordinator)
        account_key = coordinator.config_entry.unique_id
        self._attr_unique_id = f"{account_key}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, str(account_key))},
            name=NAME,
            manufacturer=MANUFACTURER,
            model="Offentlig opladning (Monta Public API)",
            entry_type=DeviceEntryType.SERVICE,
        )
