"""Services of Norlys Opladning (registered once in async_setup)."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service
import voluptuous as vol

from .const import ATTR_CONFIG_ENTRY_ID, DOMAIN, SERVICE_REQUEST_FULL_CHECK
from .coordinator import NorlysConfigEntry

SERVICE_SCHEMA = vol.Schema({vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string})


def loaded_entry(hass: HomeAssistant, entry_id: str) -> NorlysConfigEntry:
    """Return a loaded config entry of this integration or raise."""
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="entry_not_found"
        )
    if entry.state is not ConfigEntryState.LOADED:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="entry_not_loaded"
        )
    return entry


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the integration's services."""

    async def _request_full_check(call: ServiceCall) -> None:
        entry = loaded_entry(hass, call.data[ATTR_CONFIG_ENTRY_ID])
        await entry.runtime_data.engine.async_request_full_check()
        entry.runtime_data.coordinator.async_schedule_publish()

    # Administrators only: a full check uses the account's request budget.
    async_register_admin_service(
        hass, DOMAIN, SERVICE_REQUEST_FULL_CHECK, _request_full_check, schema=SERVICE_SCHEMA
    )
