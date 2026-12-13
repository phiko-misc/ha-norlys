"""Lifecycle robustness: rate-limit pauses, backups, unload and credentials."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.auth.models import User
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, Unauthorized
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockUser

from custom_components.norlys_public_charging import (
    DATA_BACKUP_ACTIVE,
    DATA_SETUP_ARCHIVES,
    archive_path,
    client_fingerprint,
    token_store,
)
from custom_components.norlys_public_charging.api import MontaClient, MontaConnectionError
from custom_components.norlys_public_charging.archive import (
    FREEZE_ABSOLUTE_MAX_SECONDS,
    FREEZE_MAX_SECONDS,
    Archive,
)
from custom_components.norlys_public_charging.backup import (
    async_post_backup,
    async_pre_backup,
    backup_still_running,
)
from custom_components.norlys_public_charging.const import (
    ATTR_CONFIG_ENTRY_ID,
    CONF_SCAN_INTERVAL_MINUTES,
    DOMAIN,
    SERVICE_REQUEST_FULL_CHECK,
)
from custom_components.norlys_public_charging.sync import META_FULL_LAST, SyncEngine

from .common import entity_id, set_surcharge, setup_entry, wait_for_import
from .fake_monta import CLIENT_ID, USER_ID, FakeMonta

pytestmark = pytest.mark.usefixtures("copenhagen")

INTEGRATION = "custom_components.norlys_public_charging"
COORDINATOR = f"{INTEGRATION}.coordinator"


async def test_waiting_request_blocks_neither_publish_nor_unload(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None,
) -> None:
    runtime = await setup_entry(hass, config_entry)
    await wait_for_import(hass, runtime)
    gate = asyncio.Event()

    async def exhausted_budget() -> None:
        await gate.wait()  # like a request waiting for the next free slot

    runtime.limiter.acquire = exhausted_budget  # type: ignore[method-assign]
    refresh = asyncio.ensure_future(runtime.coordinator.async_refresh())
    await asyncio.sleep(0.05)
    assert not refresh.done()  # the rolling sync waits for the limiter
    # Panel/options writes and publishing do not wait for it ...
    await asyncio.wait_for(set_surcharge(hass, runtime, "2026-11", "1.35"), 5)
    # ... and neither does unloading.
    assert await asyncio.wait_for(hass.config_entries.async_unload(config_entry.entry_id), 5)
    await asyncio.wait_for(refresh, 5)
    assert not gate.is_set()


async def test_refresh_during_a_rate_limit_pause_sends_nothing(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None,
) -> None:
    runtime = await setup_entry(hass, config_entry)
    await wait_for_import(hass, runtime)
    runtime.limiter.pause(600)
    before = len(mock_session.requests)
    await asyncio.wait_for(runtime.coordinator.async_refresh(), 5)
    assert runtime.coordinator.last_update_success
    assert len(mock_session.requests) == before
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_rate_limit_pause_survives_reload_and_setup_retry(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None,
) -> None:
    runtime = await setup_entry(hass, config_entry)
    await wait_for_import(hass, runtime)
    runtime.limiter.pause(600)  # e.g. Retry-After from Monta
    before = len(mock_session.requests)
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    reloaded = config_entry.runtime_data
    assert reloaded is not runtime
    assert reloaded.limiter is runtime.limiter  # one budget per Monta account
    assert config_entry.state is ConfigEntryState.LOADED
    assert len(mock_session.requests) == before  # stored tokens, no request

    # Without stored tokens a login would be needed: wait instead of sending.
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await token_store(hass, config_entry.entry_id).async_remove()
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert len(mock_session.requests) == before


async def test_unload_during_backup_and_setup_waits_for_backup(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None,
) -> None:
    runtime = await setup_entry(hass, config_entry)
    await wait_for_import(hass, runtime)
    await async_pre_backup(hass)
    written = asyncio.Event()

    async def export_statistics() -> None:
        await hass.async_add_executor_job(runtime.archive.set_meta, {"probe": True})
        written.set()

    runtime.coordinator.on_statistics = export_statistics
    await runtime.coordinator._async_start_statistics_export()
    await asyncio.sleep(0.1)
    assert not written.is_set()  # the archive write waits for the backup
    # Unloading neither waits for the backup nor for the frozen write.
    assert await asyncio.wait_for(hass.config_entries.async_unload(config_entry.entry_id), 5)
    assert not written.is_set()

    # While the backup runs, the entry does not open its archive.
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY

    await async_post_backup(hass)
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    meta = await hass.async_add_executor_job(config_entry.runtime_data.archive.get_all_meta)
    assert "probe" not in meta  # the interrupted write was not applied half-way
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize(
    ("error", "state"),
    [
        (sqlite3.OperationalError("database is locked"), ConfigEntryState.SETUP_RETRY),
        (OSError(28, "No space left on device"), ConfigEntryState.SETUP_RETRY),
        (sqlite3.DatabaseError("file is not a database"), ConfigEntryState.SETUP_ERROR),
    ],
)
async def test_archive_open_errors(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None, error: Exception, state: ConfigEntryState,
) -> None:
    config_entry.add_to_hass(hass)
    with patch(
        "custom_components.norlys_public_charging.Archive.open", side_effect=error
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    assert config_entry.state is state


async def test_tokens_of_replaced_credentials_are_not_reused(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None, hass_storage: dict[str, Any],
) -> None:
    key = f"{DOMAIN}.tokens.{config_entry.entry_id}"
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            # Same client id, but obtained with a secret that was replaced.
            "client": client_fingerprint(CLIENT_ID, "replaced-secret"),
            "tokens": {
                "access_token": "old",
                "access_expires": "2099-01-01T00:00:00+00:00",
                "user_id": USER_ID,
            },
        },
    }
    runtime = await setup_entry(hass, config_entry)
    assert runtime.client.tokens is not None
    assert runtime.client.tokens.access_token != "old"
    assert mock_session.count("/auth/token") == 1
    assert "old" not in mock_session.bearers  # never even tried
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def _regular_user(hass: HomeAssistant) -> User:
    """A normal (non-admin) user: may control every entity, but is no admin."""
    group = await hass.auth.async_get_group(GROUP_ID_USER)
    return MockUser(groups=[group]).add_to_hass(hass)


async def test_full_check_service_is_for_administrators(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None,
) -> None:
    await setup_entry(hass, config_entry)
    user = await _regular_user(hass)
    assert not user.is_admin
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_REQUEST_FULL_CHECK,
            {ATTR_CONFIG_ENTRY_ID: config_entry.entry_id},
            blocking=True,
            context=Context(user_id=user.id),
        )
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_full_check_button_is_for_administrators(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None, hass_admin_user: User,
) -> None:
    runtime = await setup_entry(hass, config_entry)
    await wait_for_import(hass, runtime)
    button = entity_id(hass, "button", config_entry, "request_full_check")
    user = await _regular_user(hass)
    engine = runtime.engine
    with patch.object(
        engine, "async_request_full_check", wraps=engine.async_request_full_check
    ) as request:
        with pytest.raises(Unauthorized):
            await hass.services.async_call(
                "button", "press", {"entity_id": button}, blocking=True,
                context=Context(user_id=user.id),
            )
        request.assert_not_awaited()
        assert not (await engine.async_progress()).full_check_requested
        await hass.services.async_call(
            "button", "press", {"entity_id": button}, blocking=True,
            context=Context(user_id=hass_admin_user.id),
        )
        request.assert_awaited_once()
    # The background worker may already have started (or even finished) the
    # requested check by now.
    progress = await engine.async_progress()
    completed = await hass.async_add_executor_job(runtime.archive.get_meta, META_FULL_LAST)
    assert progress.full_check_requested or progress.full_check_running or completed
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_backup_that_starts_while_setup_waits_for_monta(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None,
) -> None:
    config_entry.add_to_hass(hass)
    gate = asyncio.Event()
    entered = asyncio.Event()
    original = MontaClient.async_get_user_id

    async def slow_login(self: MontaClient) -> int:
        entered.set()
        await gate.wait()
        return await original(self)

    path = archive_path(hass, config_entry.unique_id)
    with patch.object(MontaClient, "async_get_user_id", slow_login):
        setup = hass.async_create_task(hass.config_entries.async_setup(config_entry.entry_id))
        await asyncio.wait_for(entered.wait(), 5)
        await async_pre_backup(hass)  # Home Assistant starts a backup now
        gate.set()
        await setup
        await hass.async_block_till_done()
    # The archive was neither created nor written while it was being copied.
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert not path.exists()
    await async_post_backup(hass)
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    assert not hass.data.get(DATA_SETUP_ARCHIVES)
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize("moment", ["before_open", "after_open"])
async def test_backup_that_starts_while_the_archive_is_opened(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None, moment: str,
) -> None:
    runtime = await setup_entry(hass, config_entry)
    await wait_for_import(hass, runtime)
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    path = archive_path(hass, config_entry.unique_id)
    if moment == "before_open":
        # No archive yet: an open during the backup would create the file.
        path.unlink()
    original = Archive.open
    seen: dict[str, Any] = {}

    def open_during_backup(self: Archive) -> None:
        # Runs in the executor: the backup starts in the event loop meanwhile.
        if moment == "after_open":
            original(self)
        seen["registered"] = self in hass.data.get(DATA_SETUP_ARCHIVES, ())
        asyncio.run_coroutine_threadsafe(async_pre_backup(hass), hass.loop).result(5)
        seen["mtime"] = path.stat().st_mtime_ns if path.exists() else None
        if moment == "before_open":
            original(self)

    with patch.object(Archive, "open", open_during_backup):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    assert seen["registered"]  # the backup platform could pause this archive
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    # Untouched during the backup (and not created, if it did not exist).
    assert (path.stat().st_mtime_ns if path.exists() else None) == seen["mtime"]
    await async_post_backup(hass)
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_unreported_backup_end_does_not_block_setup_forever(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None, caplog: pytest.LogCaptureFixture,
) -> None:
    config_entry.add_to_hass(hass)
    hass.data[DATA_BACKUP_ACTIVE] = time.monotonic()
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    # post_backup never came (e.g. the backup crashed).
    hass.data[DATA_BACKUP_ACTIVE] = time.monotonic() - FREEZE_MAX_SECONDS - 1
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    assert DATA_BACKUP_ACTIVE not in hass.data
    assert "its end was not reported" in caplog.text
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_unload_during_a_refresh_logs_no_error(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None, caplog: pytest.LogCaptureFixture,
) -> None:
    runtime = await setup_entry(hass, config_entry)
    await wait_for_import(hass, runtime)
    gate = asyncio.Event()

    async def exhausted_budget() -> None:
        await gate.wait()

    runtime.limiter.acquire = exhausted_budget  # type: ignore[method-assign]
    caplog.clear()
    refresh = asyncio.ensure_future(runtime.coordinator.async_refresh())
    await asyncio.sleep(0.05)
    assert await asyncio.wait_for(hass.config_entries.async_unload(config_entry.entry_id), 5)
    await asyncio.wait_for(refresh, 5)
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors == []


async def test_new_scan_interval_applies_to_the_next_poll(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None,
) -> None:
    runtime = await setup_entry(hass, config_entry)
    coordinator = runtime.coordinator

    def next_poll_in() -> float:
        handle = coordinator._unsub_refresh.__self__  # type: ignore[union-attr]
        return handle.when() - hass.loop.time()

    assert next_poll_in() < 16 * 60
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, CONF_SCAN_INTERVAL_MINUTES: 120}
    )
    await hass.async_block_till_done()
    # (the coordinator adds a sub-second offset of its own)
    assert 119 * 60 < next_poll_in() <= 120 * 60 + 1
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_sync_cut_short_during_setup_continues_after_setup(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None,
) -> None:
    first_gate = asyncio.Event()
    follow_up_gate = asyncio.Event()
    original = SyncEngine.async_rolling_sync
    calls = 0

    async def slow_sync(self: SyncEngine) -> Any:
        nonlocal calls
        calls += 1
        # e.g. the request budget was used up by a new login
        await (first_gate if calls == 1 else follow_up_gate).wait()
        return await original(self)

    with (
        patch.object(SyncEngine, "async_rolling_sync", slow_sync),
        patch(f"{COORDINATOR}.FIRST_REFRESH_SYNC_TIMEOUT", 0.05),
    ):
        config_entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        assert config_entry.state is ConfigEntryState.LOADED  # setup did not wait
        runtime = config_entry.runtime_data
        # The follow-up sync is a background task: Home Assistant's startup
        # (which waits like async_block_till_done) does not wait for it.
        async with asyncio.timeout(5):
            await hass.async_block_till_done()
        assert calls == 2
        assert runtime.engine.status.last_success is None
        # The sync continues right away, not only at the next poll.
        follow_up_gate.set()
        for _ in range(200):
            if runtime.engine.status.last_success is not None:
                break
            await asyncio.sleep(0.01)
    assert calls == 2
    assert runtime.engine.status.last_success is not None
    assert mock_session.count("/charges") >= 1
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_long_backup_that_is_still_running_keeps_setup_waiting(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None,
) -> None:
    config_entry.add_to_hass(hass)
    # Started more than 30 minutes ago, but Home Assistant still creates it.
    hass.data[DATA_BACKUP_ACTIVE] = time.monotonic() - FREEZE_MAX_SECONDS - 1
    with patch(f"{INTEGRATION}.backup_still_running", return_value=True):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert not archive_path(hass, config_entry.unique_id).exists()
    assert DATA_BACKUP_ACTIVE in hass.data
    with patch(f"{INTEGRATION}.backup_still_running", return_value=False):
        assert await hass.config_entries.async_reload(config_entry.entry_id)
        await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_backup_that_never_ends_stops_blocking_setup_after_the_limit(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None, caplog: pytest.LogCaptureFixture,
) -> None:
    config_entry.add_to_hass(hass)
    # The backup manager keeps reporting a backup that started hours ago.
    hass.data[DATA_BACKUP_ACTIVE] = time.monotonic() - FREEZE_ABSOLUTE_MAX_SECONDS - 1
    with patch(f"{INTEGRATION}.backup_still_running", return_value=True):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    assert DATA_BACKUP_ACTIVE not in hass.data
    assert "has not ended; archive access resumes" in caplog.text
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize(
    ("manager", "expected"),
    [
        (SimpleNamespace(state="create_backup"), True),
        (SimpleNamespace(state="idle"), False),
        (HomeAssistantError("Backup integration is not available"), False),
    ],
)
async def test_backup_state_comes_from_the_backup_manager(
    hass: HomeAssistant, manager: Any, expected: bool,
) -> None:
    kwargs = {"side_effect": manager} if isinstance(manager, Exception) else {"return_value": manager}
    with patch("homeassistant.components.backup.async_get_manager", **kwargs):
        assert backup_still_running(hass) is expected


async def test_sync_that_just_failed_normally_is_not_an_error_at_unload(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None, caplog: pytest.LogCaptureFixture,
) -> None:
    runtime = await setup_entry(hass, config_entry)
    coordinator = runtime.coordinator

    async def fail(err: Exception) -> None:
        raise err

    # Sync tasks that ended just before the unload, before the coordinator
    # looked at them: two ordinary outcomes and one real crash.
    tasks = [
        hass.async_create_background_task(fail(err), f"sync {i}")
        for i, err in enumerate(
            (MontaConnectionError("offline"), TimeoutError(), RuntimeError("bug"))
        )
    ]
    await asyncio.wait(tasks)
    coordinator._sync_tasks.update(tasks)
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert [r.getMessage() for r in errors] == ["Task sync 2 had stopped unexpectedly"]


async def test_crashed_background_sync_is_reported_at_unload(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None, caplog: pytest.LogCaptureFixture,
) -> None:
    async def crash(self: SyncEngine) -> None:
        raise RuntimeError("disk I/O error")

    with patch.object(SyncEngine, "async_run_background", crash):
        await setup_entry(hass, config_entry)
        await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert any(
        "background sync had stopped unexpectedly" in r.getMessage() and r.exc_info
        for r in errors
    )
