"""Norlys Charging – unofficial Home Assistant integration.

Reads public charging sessions from the documented Monta Public API
(``GET /charges``), keeps a local SQLite archive and calculates a budget
estimate for Norlys "Oplad Ude" subscriptions. Not affiliated with Norlys or
Monta.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import hashlib
import logging
from pathlib import Path
import sqlite3
import time
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.components import frontend, panel_custom
from homeassistant.components.http import StaticPathConfig
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .api import MontaAuthError, MontaClient, MontaError, TokenState
from .archive import (
    FREEZE_ABSOLUTE_MAX_SECONDS,
    FREEZE_MAX_SECONDS,
    Archive,
    ArchiveAccountMismatchError,
    ArchiveError,
    ArchiveFrozenError,
    ArchiveVersionError,
    CommitStats,
)
from .backup import backup_still_running
from .billing import add_months, month_bounds_utc, month_of, to_decimal
from .const import (
    ARCHIVE_DIR_NAME,
    ARCHIVE_FILE_TEMPLATE,
    CONF_ACCOUNT_KEY,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_ELIGIBILITY_CONFIRMED,
    CONF_FULL_CHECK_DAYS,
    CONF_INCLUDED_KWH,
    CONF_INITIAL_TERMS,
    CONF_PLAN_NAME,
    CONF_REQUESTS_PER_MINUTE,
    CONF_SCAN_INTERVAL_MINUTES,
    CONF_STALE_AFTER_HOURS,
    CONF_SUBSCRIPTION_DKK,
    CONF_SURCHARGE_IMPORT,
    CONF_VALID_FROM,
    DEFAULT_FULL_CHECK_DAYS,
    DEFAULT_REQUESTS_PER_MINUTE,
    DEFAULT_SCAN_INTERVAL_MINUTES,
    DEFAULT_STALE_AFTER_HOURS,
    DEFAULT_SURCHARGE_IMPORT,
    DOMAIN,
    MAX_REQUESTS_PER_MINUTE,
    MAX_SCAN_INTERVAL_MINUTES,
    MIN_REQUESTS_PER_MINUTE,
    MIN_SCAN_INTERVAL_MINUTES,
    NAME,
    PANEL_COMPONENT_NAME,
    PANEL_ICON,
    PANEL_JS_FILE,
    PANEL_URL_PATH,
    STATIC_URL_PREFIX,
    TOKEN_STORE_KEY_TEMPLATE,
    TOKEN_STORE_VERSION,
)
from .coordinator import NorlysConfigEntry, NorlysCoordinator, NorlysRuntime
from .export import NorlysExportView
from .models import account_key_for
from .ratelimit import RateLimiter
from .services import async_setup_services
from .statistics import async_export_statistics
from .surcharge_import import (
    SurchargeImporter,
    async_delete_import_issues,
    async_fetch_page,
)
from .sync import SyncEngine
from .websocket import async_register_websocket_commands

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

DATA_PANEL_REGISTERED: HassKey[bool] = HassKey(f"{DOMAIN}_panel_registered")
# One request budget per Monta account, kept across reloads and setup
# retries so a server-imposed pause (HTTP 429 / Retry-After) is respected.
DATA_LIMITERS: HassKey[dict[str, RateLimiter]] = HassKey(f"{DOMAIN}_limiters")
# Monotonic start time of a running Home Assistant backup (see backup.py).
DATA_BACKUP_ACTIVE: HassKey[float] = HassKey(f"{DOMAIN}_backup_active")
# Archives of entries that are being set up (not yet in runtime_data), so a
# backup that starts meanwhile can pause their writes too.
DATA_SETUP_ARCHIVES: HassKey[set[Archive]] = HassKey(f"{DOMAIN}_setup_archives")
MONTH_ROLLOVER_DELAY = timedelta(seconds=5)


def archive_path(hass: HomeAssistant, account_key: str) -> Path:
    """Path of an account's archive (outside custom_components)."""
    return Path(hass.config.path(ARCHIVE_DIR_NAME)) / ARCHIVE_FILE_TEMPLATE.format(
        account_key=account_key
    )


def client_fingerprint(client_id: str, client_secret: str) -> str:
    """Short hash of the credentials, used to discard tokens of old credentials.

    Tokens obtained with other (e.g. replaced or renewed) credentials are
    never reused after re-authentication or reconfiguration.
    """
    material = f"{DOMAIN}\n{client_id}\n{client_secret}".encode()
    return hashlib.sha256(material).hexdigest()[:16]


@callback
def backup_active(hass: HomeAssistant) -> bool:
    """Return True while Home Assistant makes a backup.

    If the end of a backup is never reported, the flag expires after the same
    time after which archive writes resume on their own: after
    FREEZE_MAX_SECONDS unless the backup manager still reports that it is
    creating a backup, and after FREEZE_ABSOLUTE_MAX_SECONDS in any case.
    """
    started = hass.data.get(DATA_BACKUP_ACTIVE)
    if started is None:
        return False
    elapsed = time.monotonic() - started
    if elapsed < FREEZE_MAX_SECONDS:
        return True
    if elapsed < FREEZE_ABSOLUTE_MAX_SECONDS and backup_still_running(hass):
        return True
    if elapsed >= FREEZE_ABSOLUTE_MAX_SECONDS:
        _LOGGER.warning(
            "A backup started more than %d hours ago and has not ended; "
            "archive access resumes",
            FREEZE_ABSOLUTE_MAX_SECONDS // 3600,
        )
    else:
        _LOGGER.warning(
            "A backup started more than %d minutes ago and its end was not reported; "
            "archive access resumes",
            FREEZE_MAX_SECONDS // 60,
        )
    hass.data.pop(DATA_BACKUP_ACTIVE, None)
    return False


@callback
def account_limiter(hass: HomeAssistant, account_key: str, max_requests: int) -> RateLimiter:
    """The shared request budget of one Monta account."""
    limiters = hass.data.setdefault(DATA_LIMITERS, {})
    limiter = limiters.get(account_key)
    if limiter is None:
        limiter = limiters[account_key] = RateLimiter(max_requests)
    else:
        limiter.set_max_requests(max_requests)
    return limiter


def token_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """The private token store of a config entry."""
    return Store(
        hass,
        TOKEN_STORE_VERSION,
        TOKEN_STORE_KEY_TEMPLATE.format(entry_id=entry_id),
        private=True,
    )


def _clamp(value: Any, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def options_scan_interval(options: dict[str, Any]) -> timedelta:
    """Polling interval from the options."""
    return timedelta(
        minutes=_clamp(
            options.get(CONF_SCAN_INTERVAL_MINUTES),
            MIN_SCAN_INTERVAL_MINUTES,
            MAX_SCAN_INTERVAL_MINUTES,
            DEFAULT_SCAN_INTERVAL_MINUTES,
        )
    )


def options_requests_per_minute(options: dict[str, Any]) -> int:
    """Own request budget per minute from the options."""
    return _clamp(
        options.get(CONF_REQUESTS_PER_MINUTE),
        MIN_REQUESTS_PER_MINUTE,
        MAX_REQUESTS_PER_MINUTE,
        DEFAULT_REQUESTS_PER_MINUTE,
    )


def options_stale_after(options: dict[str, Any]) -> timedelta:
    """Age after which data is shown as stale."""
    return timedelta(
        hours=_clamp(options.get(CONF_STALE_AFTER_HOURS), 1, 72, DEFAULT_STALE_AFTER_HOURS)
    )


def options_full_check_days(options: dict[str, Any]) -> int:
    """Days between automatic full checks."""
    return _clamp(options.get(CONF_FULL_CHECK_DAYS), 7, 365, DEFAULT_FULL_CHECK_DAYS)


def options_surcharge_import(options: dict[str, Any]) -> bool:
    """Whether the energy surcharge is imported from norlys.dk."""
    value = options.get(CONF_SURCHARGE_IMPORT, DEFAULT_SURCHARGE_IMPORT)
    return value if isinstance(value, bool) else DEFAULT_SURCHARGE_IMPORT


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up shared parts: services, WebSocket commands, export view, panel files."""
    async_setup_services(hass)
    async_register_websocket_commands(hass)
    hass.http.register_view(NorlysExportView())
    await hass.http.async_register_static_paths(
        [
            StaticPathConfig(
                STATIC_URL_PREFIX,
                str(Path(__file__).parent / "frontend"),
                cache_headers=False,
            )
        ]
    )
    return True


def _seed_terms(archive: Archive, initial: dict[str, Any]) -> None:
    """Store the terms entered in the config flow if the archive has none."""
    if archive.has_terms():
        return
    included = to_decimal(initial.get(CONF_INCLUDED_KWH))
    subscription = to_decimal(initial.get(CONF_SUBSCRIPTION_DKK))
    valid_from = initial.get(CONF_VALID_FROM)
    if included is None or subscription is None or not isinstance(valid_from, str):
        _LOGGER.warning("Ignoring incomplete initial subscription terms")
        return
    archive.add_terms(
        valid_from=valid_from,
        plan_name=str(initial.get(CONF_PLAN_NAME) or ""),
        included_kwh=included,
        subscription_dkk=subscription,
        eligibility_confirmed=bool(initial.get(CONF_ELIGIBILITY_CONFIRMED)),
        now=dt_util.utcnow(),
        note="Created during setup",
    )


async def async_setup_entry(hass: HomeAssistant, entry: NorlysConfigEntry) -> bool:
    """Set up one Monta account."""
    account_key: str = entry.unique_id or entry.data[CONF_ACCOUNT_KEY]
    options = dict(entry.options)
    tz = dt_util.get_default_time_zone()

    if backup_active(hass):
        # Do not open (and possibly write) the archive while it is copied.
        raise ConfigEntryNotReady(translation_domain=DOMAIN, translation_key="backup_in_progress")

    store = token_store(hass, entry.entry_id)
    fingerprint = client_fingerprint(entry.data[CONF_CLIENT_ID], entry.data[CONF_CLIENT_SECRET])
    stored = await store.async_load()
    tokens: TokenState | None = None
    if isinstance(stored, dict) and stored.get("client") == fingerprint:
        tokens = TokenState.from_storage(stored.get("tokens"))

    async def _save_tokens(state: TokenState | None) -> None:
        if state is None:
            await store.async_remove()
        else:
            await store.async_save({"client": fingerprint, "tokens": state.as_storage()})

    limiter = account_limiter(hass, account_key, options_requests_per_minute(options))
    client = MontaClient(
        async_get_clientsession(hass),
        entry.data[CONF_CLIENT_ID],
        entry.data[CONF_CLIENT_SECRET],
        limiter,
        tokens=tokens,
        on_tokens_updated=_save_tokens,
    )

    # Make sure the credentials still belong to the account of this entry
    # before anything is written to its archive.
    user_id = client.user_id
    if user_id is None:
        if limiter.paused_for > 0:
            raise ConfigEntryNotReady(translation_domain=DOMAIN, translation_key="rate_limited")
        try:
            user_id = await client.async_get_user_id()
        except MontaAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="auth_failed"
            ) from err
        except MontaError as err:
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN, translation_key="cannot_connect"
            ) from err
    if account_key_for(user_id) != account_key:
        raise ConfigEntryAuthFailed(translation_domain=DOMAIN, translation_key="wrong_account")

    archive = Archive(archive_path(hass, account_key), account_key)
    # A backup may have started while we waited for Monta. From here on the
    # archive is visible to the backup platform, which pauses its writes.
    setup_archives = hass.data.setdefault(DATA_SETUP_ARCHIVES, set())
    setup_archives.add(archive)
    try:
        await _async_open_archive(hass, archive)
        return await _async_setup_with_archive(
            hass, entry, account_key, options, tz, archive, client, limiter, store
        )
    finally:
        setup_archives.discard(archive)


async def _async_open_archive(hass: HomeAssistant, archive: Archive) -> None:
    """Open the archive, or explain why it cannot be opened now."""
    if backup_active(hass):
        raise ConfigEntryNotReady(translation_domain=DOMAIN, translation_key="backup_in_progress")
    try:
        await hass.async_add_executor_job(archive.open)
    except ArchiveFrozenError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN, translation_key="backup_in_progress"
        ) from err
    except ArchiveVersionError as err:
        raise ConfigEntryError(
            translation_domain=DOMAIN, translation_key="archive_newer"
        ) from err
    except ArchiveAccountMismatchError as err:
        raise ConfigEntryError(
            translation_domain=DOMAIN, translation_key="archive_wrong_account"
        ) from err
    except (sqlite3.OperationalError, OSError) as err:
        # Locked database, full disk, temporary I/O problem: try again later.
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="archive_busy",
            translation_placeholders={"error": type(err).__name__},
        ) from err
    except (ArchiveError, sqlite3.Error) as err:
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="archive_unreadable",
            translation_placeholders={"error": type(err).__name__},
        ) from err
    if backup_active(hass):
        # The backup started while the archive was opened (opening may have
        # created or migrated it before the backup paused writes).
        await hass.async_add_executor_job(archive.close)
        raise ConfigEntryNotReady(translation_domain=DOMAIN, translation_key="backup_in_progress")


async def _async_setup_with_archive(
    hass: HomeAssistant,
    entry: NorlysConfigEntry,
    account_key: str,
    options: dict[str, Any],
    tz: ZoneInfo,
    archive: Archive,
    client: MontaClient,
    limiter: RateLimiter,
    store: Store[dict[str, Any]],
) -> bool:
    """Finish the setup of an entry whose archive is open."""
    coordinator: NorlysCoordinator | None = None
    try:
        initial = entry.data.get(CONF_INITIAL_TERMS)
        if isinstance(initial, dict):
            await hass.async_add_executor_job(_seed_terms, archive, initial)

        @callback
        def _on_auth_failed() -> None:
            entry.async_start_reauth(hass)

        @callback
        def _on_change(stats: CommitStats | None) -> None:
            if coordinator is not None:
                coordinator.async_on_archive_change(stats)

        engine = SyncEngine(
            archive,
            client,
            tz,
            hass.async_add_executor_job,
            full_check_days=options_full_check_days(options),
            on_change=_on_change,
            on_auth_failed=_on_auth_failed,
        )
        coordinator = NorlysCoordinator(
            hass,
            entry,
            archive,
            engine,
            tz,
            limiter=limiter,
            scan_interval=options_scan_interval(options),
            stale_after=options_stale_after(options),
        )

        async def _export_statistics() -> None:
            await async_export_statistics(hass, archive, account_key)

        coordinator.on_statistics = _export_statistics
        importer = SurchargeImporter(
            hass,
            archive,
            tz,
            entry_id=entry.entry_id,
            entry_title=entry.title,
            enabled=options_surcharge_import(options),
            fetch=lambda: async_fetch_page(async_get_clientsession(hass)),
            on_change=coordinator.async_schedule_publish,
        )
        entry.runtime_data = NorlysRuntime(
            archive=archive,
            client=client,
            limiter=limiter,
            engine=engine,
            coordinator=coordinator,
            token_store=store,
            tz=tz,
            surcharge_importer=importer,
        )
        await coordinator.async_config_entry_first_refresh()
    except BaseException:
        if coordinator is not None:
            await coordinator.async_close()
        await hass.async_add_executor_job(archive.close)
        raise

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    runtime = entry.runtime_data
    runtime.background_task = entry.async_create_background_task(
        hass, engine.async_run_background(), f"{DOMAIN} background sync"
    )
    runtime.surcharge_task = entry.async_create_background_task(
        hass, importer.async_run(), f"{DOMAIN} surcharge import"
    )
    _schedule_month_rollover(hass, entry)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    @callback
    def _on_stop(_event: Event) -> None:
        # Do not start new requests while Home Assistant shuts down; every
        # archive commit is atomic, so a stop at any point is safe.
        engine.stop()
        importer.stop()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_stop))
    await _async_register_panel(hass)
    return True


@callback
def _schedule_month_rollover(hass: HomeAssistant, entry: NorlysConfigEntry) -> None:
    """Refresh right after the local month changes (DST-safe, local midnight)."""
    runtime = entry.runtime_data
    month = month_of(dt_util.utcnow(), runtime.tz)
    next_start = month_bounds_utc(add_months(month, 1), runtime.tz)[0]

    @callback
    def _rollover(_now: Any) -> None:
        runtime.unsub_month_timer = None
        runtime.coordinator.async_schedule_publish()
        entry.async_create_background_task(
            hass, runtime.coordinator.async_request_refresh(), f"{DOMAIN} month rollover"
        )
        _schedule_month_rollover(hass, entry)

    runtime.unsub_month_timer = async_track_point_in_utc_time(
        hass, _rollover, next_start + MONTH_ROLLOVER_DELAY
    )


async def _async_update_listener(hass: HomeAssistant, entry: NorlysConfigEntry) -> None:
    """Apply changed options without reloading (history and jobs keep running)."""
    runtime = entry.runtime_data
    options = dict(entry.options)
    runtime.limiter.set_max_requests(options_requests_per_minute(options))
    interval = options_scan_interval(options)
    interval_changed = runtime.coordinator.update_interval != interval
    runtime.coordinator.update_interval = interval
    runtime.coordinator.stale_after = options_stale_after(options)
    runtime.engine.full_check_days = options_full_check_days(options)
    runtime.engine.wake()
    if runtime.surcharge_importer is not None:
        runtime.surcharge_importer.set_enabled(options_surcharge_import(options))
    runtime.coordinator.async_schedule_publish()
    if interval_changed:
        # The next poll was scheduled with the old interval; a refresh now
        # reschedules it with the new one.
        await runtime.coordinator.async_request_refresh()


async def _async_register_panel(hass: HomeAssistant) -> None:
    if hass.data.get(DATA_PANEL_REGISTERED):
        return
    integration = await async_get_integration(hass, DOMAIN)
    await panel_custom.async_register_panel(
        hass,
        frontend_url_path=PANEL_URL_PATH,
        webcomponent_name=PANEL_COMPONENT_NAME,
        sidebar_title=NAME,
        sidebar_icon=PANEL_ICON,
        module_url=f"{STATIC_URL_PREFIX}/{PANEL_JS_FILE}?v={integration.version}",
        require_admin=True,
        config={"domain": DOMAIN},
    )
    hass.data[DATA_PANEL_REGISTERED] = True


async def async_unload_entry(hass: HomeAssistant, entry: NorlysConfigEntry) -> bool:
    """Unload a config entry and stop all of its background work."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    runtime = entry.runtime_data
    if runtime.unsub_month_timer is not None:
        runtime.unsub_month_timer()
        runtime.unsub_month_timer = None
    runtime.engine.stop()
    if runtime.surcharge_importer is not None:
        runtime.surcharge_importer.stop()
    for task, name in (
        (runtime.background_task, "background sync"),
        (runtime.surcharge_task, "energy surcharge import"),
    ):
        if task is None:
            continue
        if not task.done():
            task.cancel()
            # asyncio.wait does not re-raise the task's CancelledError, so our
            # own cancellation (if any) is not swallowed.
            await asyncio.wait((task,))
        if not task.cancelled() and (err := task.exception()) is not None:
            _LOGGER.error("The %s had stopped unexpectedly", name, exc_info=err)
    await runtime.coordinator.async_close()
    # Executor jobs still running hold the archive lock; close() waits for them.
    await hass.async_add_executor_job(runtime.archive.close)
    if not hass.config_entries.async_loaded_entries(DOMAIN):
        frontend.async_remove_panel(hass, PANEL_URL_PATH, warn_if_unknown=False)
        hass.data.pop(DATA_PANEL_REGISTERED, None)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: NorlysConfigEntry) -> None:
    """Delete stored tokens. The charging archive is kept on purpose (see README)."""
    await token_store(hass, entry.entry_id).async_remove()
    async_delete_import_issues(hass, entry.entry_id)

