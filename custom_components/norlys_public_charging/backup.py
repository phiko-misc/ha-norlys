"""Backup platform: pause archive writes while Home Assistant makes a backup.

The archive (``<config>/norlys_public_charging/``) is part of normal Home
Assistant backups. Writes are paused so the SQLite file is consistent; reads
(sensors, panel) keep working.
"""

from __future__ import annotations

import logging

from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


async def async_pre_backup(hass: HomeAssistant) -> None:
    """Freeze archive writes of all loaded entries."""
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        await hass.async_add_executor_job(entry.runtime_data.archive.freeze_writes)
    _LOGGER.debug("Archive writes paused for backup")


async def async_post_backup(hass: HomeAssistant) -> None:
    """Allow archive writes again."""
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        entry.runtime_data.archive.thaw_writes()
    _LOGGER.debug("Archive writes resumed after backup")
