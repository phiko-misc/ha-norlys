"""Lifecycle robustness: rate-limit pauses, backups, unload and credentials."""

from __future__ import annotations

import asyncio
import sqlite3
from typing import Any
from unittest.mock import patch

from homeassistant.auth.models import User
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import Unauthorized
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.norlys_public_charging import client_fingerprint, token_store
from custom_components.norlys_public_charging.backup import (
    async_post_backup,
    async_pre_backup,
)
from custom_components.norlys_public_charging.const import (
    ATTR_CONFIG_ENTRY_ID,
    DOMAIN,
    SERVICE_REQUEST_FULL_CHECK,
)

from .common import set_surcharge, setup_entry, wait_for_import
from .fake_monta import CLIENT_ID, USER_ID, FakeMonta

pytestmark = pytest.mark.usefixtures("copenhagen")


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
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_full_check_service_is_for_administrators(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None, hass_read_only_user: User,
) -> None:
    await setup_entry(hass, config_entry)
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_REQUEST_FULL_CHECK,
            {ATTR_CONFIG_ENTRY_ID: config_entry.entry_id},
            blocking=True,
            context=Context(user_id=hass_read_only_user.id),
        )
    assert await hass.config_entries.async_unload(config_entry.entry_id)
