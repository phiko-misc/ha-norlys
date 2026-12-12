"""Coordinator and runtime data for Norlys Opladning.

One coordinator per config entry. It

* runs the bounded rolling sync every ``scan_interval`` (default 15 min),
* builds the entity snapshot from the local archive in an executor thread,
* publishes results of the background worker without resetting the poll
  schedule, and
* never turns a temporary network problem into an unavailable integration,
  a re-authentication or a history reset: the archive stays the source and
  the stale-data indicator shows that the data is not current.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import MontaAuthError, MontaClient, MontaError
from .archive import Archive, CommitStats
from .const import DOMAIN
from .ratelimit import RateLimiter
from .snapshot import Snapshot, build_snapshot
from .sync import META_LAST_SUCCESS, ImportProgress, SyncEngine

if TYPE_CHECKING:
    from homeassistant.helpers.storage import Store

_LOGGER = logging.getLogger(__name__)

# The first refresh runs during setup; do not let a slow API delay startup.
FIRST_REFRESH_SYNC_TIMEOUT = 60.0
PUBLISH_COOLDOWN = 5.0
STATISTICS_COOLDOWN = 300.0

type NorlysConfigEntry = ConfigEntry[NorlysRuntime]


@dataclass(frozen=True, slots=True)
class NorlysData:
    """Data shared by all entities of one config entry."""

    snapshot: Snapshot
    progress: ImportProgress
    stale: bool
    last_success: datetime | None


@dataclass(slots=True)
class NorlysRuntime:
    """Objects owned by one loaded config entry."""

    archive: Archive
    client: MontaClient
    limiter: RateLimiter
    engine: SyncEngine
    coordinator: NorlysCoordinator
    token_store: Store[dict[str, Any]]
    tz: ZoneInfo
    background_task: asyncio.Task[None] | None = None
    unsub_month_timer: Callable[[], None] | None = None


def compute_stale(
    meta: dict[str, Any], now: datetime, stale_after: timedelta
) -> tuple[bool, datetime | None]:
    """Return (stale, last successful rolling sync) from persisted meta data."""
    raw = meta.get(META_LAST_SUCCESS)
    last = datetime.fromisoformat(raw) if raw else None
    return (last is None or now - last > stale_after), last


class NorlysCoordinator(DataUpdateCoordinator[NorlysData]):
    """Rolling sync plus snapshot publishing for one Monta account."""

    config_entry: NorlysConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: NorlysConfigEntry,
        archive: Archive,
        engine: SyncEngine,
        tz: ZoneInfo,
        *,
        scan_interval: timedelta,
        stale_after: timedelta,
    ) -> None:
        """Initialize."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=scan_interval,
            always_update=True,
        )
        self.archive = archive
        self.engine = engine
        self.tz = tz
        self.stale_after = stale_after
        self._update_lock = asyncio.Lock()
        self._closing = False
        self._first_done = False
        self._sync_task: asyncio.Task[None] | None = None
        self._stats_dirty = True
        self.on_statistics: Callable[[], Awaitable[None]] | None = None
        self._publish_debouncer: Debouncer[Any] = Debouncer(
            hass,
            _LOGGER,
            cooldown=PUBLISH_COOLDOWN,
            immediate=False,
            function=self._async_publish_now,
        )
        self._stats_debouncer: Debouncer[Any] = Debouncer(
            hass,
            _LOGGER,
            cooldown=STATISTICS_COOLDOWN,
            immediate=True,
            function=self._async_export_statistics,
        )

    # -- update --------------------------------------------------------------------

    async def _async_sync_once(self) -> None:
        timeout = None if self._first_done else FIRST_REFRESH_SYNC_TIMEOUT
        async with asyncio.timeout(timeout):
            await self.engine.async_rolling_sync()

    async def _async_update_data(self) -> NorlysData:
        """Run the rolling sync and rebuild the snapshot from the archive."""
        async with self._update_lock:
            if self._closing:
                raise UpdateFailed("Norlys Opladning is unloading")
            task = self.config_entry.async_create_background_task(
                self.hass, self._async_sync_once(), f"{DOMAIN} rolling sync"
            )
            self._sync_task = task
            try:
                await asyncio.wait((task,))
            except asyncio.CancelledError:
                task.cancel()
                raise
            finally:
                self._sync_task = None
                self._first_done = True
            if task.cancelled() or self._closing:
                raise UpdateFailed("Norlys Opladning is unloading")
            err = task.exception()
            if isinstance(err, MontaAuthError):
                raise ConfigEntryAuthFailed(
                    translation_domain=DOMAIN,
                    translation_key="auth_failed",
                ) from err
            if isinstance(err, TimeoutError):
                self.engine.status.last_error = "timeout"
                _LOGGER.debug("Rolling sync timed out; showing archived data")
            elif isinstance(err, MontaError):
                # Network problems, rate limiting and API errors: keep showing
                # the archive; the stale indicator tells the user.
                _LOGGER.debug("Rolling sync failed (%s); showing archived data", err)
            elif err is not None:
                raise err
            return await self._async_build_data()

    async def _async_build_data(self) -> NorlysData:
        now = dt_util.utcnow()
        snapshot: Snapshot = await self.hass.async_add_executor_job(
            build_snapshot, self.archive, self.tz, now, self.stale_after
        )
        progress = await self.engine.async_progress()
        stale, last_success = compute_stale(snapshot.meta, now, self.stale_after)
        if self._stats_dirty:
            self._stats_dirty = False
            self._stats_debouncer.async_schedule_call()
        return NorlysData(
            snapshot=snapshot, progress=progress, stale=stale, last_success=last_success
        )

    # -- background results ----------------------------------------------------------

    @callback
    def async_on_archive_change(self, stats: CommitStats | None) -> None:
        """Called by the sync engine (in the event loop) after a commit."""
        self._stats_dirty = True
        self.async_schedule_publish()

    @callback
    def async_schedule_publish(self) -> None:
        """Rebuild the snapshot soon (debounced) without touching the poll timer."""
        if not self._closing:
            self._publish_debouncer.async_schedule_call()

    async def async_publish_now(self) -> None:
        """Rebuild the snapshot immediately (settings changed by the user)."""
        await self._async_publish_now()

    async def _async_publish_now(self) -> None:
        async with self._update_lock:
            if self._closing:
                return
            data = await self._async_build_data()
            # Do not call async_set_updated_data: it would reset the refresh
            # schedule and postpone the next rolling sync.
            self.data = data
            self.async_update_listeners()

    async def _async_export_statistics(self) -> None:
        async with self._update_lock:
            if self._closing or self.on_statistics is None:
                return
            try:
                await self.on_statistics()
            except Exception:  # noqa: BLE001 - statistics are a convenience copy
                _LOGGER.exception("Could not update long-term statistics")

    @callback
    def async_mark_statistics_dirty(self) -> None:
        """Re-export long-term statistics at the next opportunity."""
        self._stats_dirty = True
        self._stats_debouncer.async_schedule_call()

    # -- shutdown ------------------------------------------------------------------

    async def async_close(self) -> None:
        """Stop polling and wait until no update uses the archive any more."""
        self._closing = True
        await self.async_shutdown()
        self._publish_debouncer.async_shutdown()
        self._stats_debouncer.async_shutdown()
        if self._sync_task is not None:
            self._sync_task.cancel()
        async with self._update_lock:
            pass
