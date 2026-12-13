"""Coordinator and runtime data for Norlys Charging.

One coordinator per config entry. It

* runs the bounded rolling sync every ``scan_interval`` (default 15 min),
* builds the entity snapshot from the local archive in an executor thread,
* publishes results of the background worker without resetting the poll
  schedule, and
* never turns a temporary network problem into an unavailable integration,
  a re-authentication or a history reset: the archive stays the source and
  the stale-data indicator shows that the data is not current.

No lock is held while a request waits for the rate limiter or a write waits
for a running backup: publishing, settings changes and unloading never wait
for the network. Unloading cancels the coordinator's own tasks and then
closes the archive, which also releases a writer that waits for a backup.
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
from .archive import Archive, ArchiveClosedError, CommitStats
from .const import DOMAIN
from .ratelimit import RateLimiter
from .snapshot import Snapshot, build_snapshot
from .sync import META_LAST_SUCCESS, ImportProgress, SyncEngine

if TYPE_CHECKING:
    from homeassistant.helpers.storage import Store

    from .surcharge_import import SurchargeImporter

_LOGGER = logging.getLogger(__name__)

# The first refresh runs during setup; do not let a slow API (or a request
# budget used up by a new login) delay startup. A sync cut short this way
# continues in the background right after setup, not at the next poll.
FIRST_REFRESH_SYNC_TIMEOUT = 20.0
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
    surcharge_importer: SurchargeImporter | None = None
    surcharge_task: asyncio.Task[None] | None = None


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
        limiter: RateLimiter,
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
        self.limiter = limiter
        self.stale_after = stale_after
        self._closing = False
        self._first_done = False
        self._resync_after_setup = False
        self._sync_tasks: set[asyncio.Task[None]] = set()
        self._stats_task: asyncio.Task[None] | None = None
        self._stats_rerun = False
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
            function=self._async_start_statistics_export,
        )

    # -- update --------------------------------------------------------------------

    async def async_config_entry_first_refresh(self) -> None:
        """Refresh during setup; continue a sync the setup timeout cut short."""
        await super().async_config_entry_first_refresh()
        if self._resync_after_setup and not self._closing:
            self._resync_after_setup = False
            # async_refresh runs inside this background task. Going through
            # async_request_refresh would start the refresh as an ordinary
            # task that Home Assistant's startup waits for.
            self.config_entry.async_create_background_task(
                self.hass, self.async_refresh(), f"{DOMAIN} sync after setup"
            )

    async def _async_sync_once(self) -> None:
        timeout = None if self._first_done else FIRST_REFRESH_SYNC_TIMEOUT
        async with asyncio.timeout(timeout):
            await self.engine.async_rolling_sync()

    def _current_or_fail(self) -> NorlysData:
        """Keep the last data while unloading (no error is logged for it)."""
        if self.data is not None:
            return self.data
        raise UpdateFailed("Norlys Charging is unloading")

    async def _async_update_data(self) -> NorlysData:
        """Run the rolling sync and rebuild the snapshot from the archive."""
        if self._closing:
            return self._current_or_fail()
        if (paused := self.limiter.paused_for) > 0:
            # Monta asked us to wait (HTTP 429): do not queue a request that
            # would only wait for the limiter; show the archive instead.
            _LOGGER.debug("Rate limited for %.0f s more; showing archived data", paused)
            self._first_done = True
        else:
            task = self.config_entry.async_create_background_task(
                self.hass, self._async_sync_once(), f"{DOMAIN} rolling sync"
            )
            self._sync_tasks.add(task)
            first = not self._first_done
            try:
                await asyncio.wait((task,))
            except asyncio.CancelledError:
                task.cancel()
                raise
            finally:
                self._sync_tasks.discard(task)
                self._first_done = True
            if task.cancelled() or self._closing:
                return self._current_or_fail()
            err = task.exception()
            if isinstance(err, MontaAuthError):
                raise ConfigEntryAuthFailed(
                    translation_domain=DOMAIN,
                    translation_key="auth_failed",
                ) from err
            if isinstance(err, TimeoutError):
                self.engine.status.last_error = "timeout"
                self._resync_after_setup = first
                _LOGGER.debug("Rolling sync timed out; showing archived data")
            elif isinstance(err, MontaError):
                # Network problems, rate limiting and API errors: keep showing
                # the archive; the stale indicator tells the user.
                _LOGGER.debug("Rolling sync failed (%s); showing archived data", err)
            elif err is not None:
                raise err
        try:
            return await self._async_build_data()
        except ArchiveClosedError:
            if self._closing:
                return self._current_or_fail()
            raise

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
        if self._closing:
            return
        try:
            data = await self._async_build_data()
        except ArchiveClosedError:
            if self._closing:
                return
            raise
        if self._closing:
            return
        # Do not call async_set_updated_data: it would reset the refresh
        # schedule and postpone the next rolling sync.
        self.data = data
        self.async_update_listeners()

    async def _async_start_statistics_export(self) -> None:
        """Export statistics in a tracked task (it may wait for a backup)."""
        if self._closing or self.on_statistics is None:
            return
        if self._stats_task is not None and not self._stats_task.done():
            self._stats_rerun = True
            return
        self._stats_task = self.config_entry.async_create_background_task(
            self.hass, self._async_export_statistics(), f"{DOMAIN} statistics export"
        )

    async def _async_export_statistics(self) -> None:
        while not self._closing and self.on_statistics is not None:
            self._stats_rerun = False
            try:
                await self.on_statistics()
            except asyncio.CancelledError:
                raise
            except ArchiveClosedError:
                if self._closing:
                    return
                _LOGGER.exception("Could not update long-term statistics")
            except Exception:
                _LOGGER.exception("Could not update long-term statistics")
            if not self._stats_rerun:
                return

    @callback
    def async_mark_statistics_dirty(self) -> None:
        """Re-export long-term statistics at the next opportunity."""
        self._stats_dirty = True
        self._stats_debouncer.async_schedule_call()

    # -- shutdown ------------------------------------------------------------------

    async def async_close(self) -> None:
        """Stop polling and cancel this coordinator's own tasks.

        Nothing here waits for the network or for a backup: a request that
        waits for the rate limiter is cancelled, and an archive write that
        waits for a backup is released when the archive is closed.
        """
        self._closing = True
        await self.async_shutdown()
        self._publish_debouncer.async_shutdown()
        self._stats_debouncer.async_shutdown()
        tasks: list[asyncio.Task[None]] = list(self._sync_tasks)
        if self._stats_task is not None:
            tasks.append(self._stats_task)
        for task in tasks:
            task.cancel()
        if tasks:
            # asyncio.wait does not re-raise the tasks' CancelledError.
            await asyncio.wait(tasks)
        for task in tasks:
            # Retrieve the result so a task that had already failed is not
            # reported as "exception was never retrieved".
            if task.cancelled() or (err := task.exception()) is None:
                continue
            if isinstance(err, (MontaError, TimeoutError)):
                # A sync that ended normally with a network or API error just
                # before the unload; _async_update_data had not seen it yet.
                _LOGGER.debug("Task %s ended with %r before unload", task.get_name(), err)
            else:
                _LOGGER.error("Task %s had stopped unexpectedly", task.get_name(), exc_info=err)
