"""Backup platform: pause archive writes while Home Assistant makes a backup.

The archive (``<config>/norlys_public_charging/``) is part of normal Home
Assistant backups. Writes are paused so the SQLite file is consistent; reads
(sensors, panel) keep working.
"""

from __future__ import annotations

from collections.abc import Callable
import logging
import time

from homeassistant.core import HomeAssistant

from .archive import Archive
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# BackupManagerState.CREATE_BACKUP (compared as text: the enum is not exported).
CREATE_BACKUP_STATE = "create_backup"


async def async_pre_backup(hass: HomeAssistant) -> None:
    """Freeze archive writes of all entries that have an open archive."""
    from . import DATA_BACKUP_ACTIVE

    # Entries that start while the backup runs wait (ConfigEntryNotReady).
    hass.data[DATA_BACKUP_ACTIVE] = time.monotonic()
    still_running = _state_reader(hass)
    for archive in _archives(hass):
        await hass.async_add_executor_job(archive.freeze_writes, still_running)
    _LOGGER.debug("Archive writes paused for backup")


def backup_still_running(hass: HomeAssistant) -> bool:
    """Return True if Home Assistant's backup manager is creating a backup.

    Used only after FREEZE_MAX_SECONDS, to tell a long backup from one whose
    end was never reported. Without the backup manager the answer is False.
    """
    reader = _state_reader(hass)
    return reader is not None and reader()


def _state_reader(hass: HomeAssistant) -> Callable[[], bool] | None:
    """A thread-safe check of the backup manager's state, if it is available."""
    try:
        # Imported lazily: the backup integration is optional.
        from homeassistant.components.backup import async_get_manager

        manager = async_get_manager(hass)
    except Exception:  # backup integration missing or not loaded
        return None

    def creating() -> bool:
        # A plain attribute read: safe from the executor threads that write.
        return str(manager.state) == CREATE_BACKUP_STATE

    return creating


async def async_post_backup(hass: HomeAssistant) -> None:
    """Allow archive writes again (also for entries unloaded meanwhile)."""
    from . import DATA_BACKUP_ACTIVE

    hass.data.pop(DATA_BACKUP_ACTIVE, None)
    for archive in _archives(hass):
        archive.thaw_writes()
    _LOGGER.debug("Archive writes resumed after backup")


def _archives(hass: HomeAssistant) -> list[Archive]:
    """Archives of every entry that has runtime data (loaded or not).

    Also the archives of entries that are being set up right now.
    """
    from . import DATA_SETUP_ARCHIVES

    archives: list[Archive] = list(hass.data.get(DATA_SETUP_ARCHIVES, ()))
    for entry in hass.config_entries.async_entries(DOMAIN):
        runtime = getattr(entry, "runtime_data", None)
        archive = getattr(runtime, "archive", None)
        if isinstance(archive, Archive) and archive not in archives:
            archives.append(archive)
    return archives
