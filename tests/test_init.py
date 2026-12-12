"""Setup, unload, error handling and account identity in Home Assistant."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.norlys_public_charging import archive_path
from custom_components.norlys_public_charging.const import (
    CONF_REQUESTS_PER_MINUTE,
    CONF_SCAN_INTERVAL_MINUTES,
    DOMAIN,
    PANEL_URL_PATH,
)
from custom_components.norlys_public_charging.models import account_key_for

from .common import entity_id, set_surcharge, setup_entry, state_value, wait_for_import
from .conftest import entry_data
from .fake_monta import FakeMonta, MultiMonta, connection_error
from .helpers import november_payloads

pytestmark = pytest.mark.usefixtures("copenhagen")

DEC_12 = "2026-12-12T12:00:00+00:00"


async def test_setup_import_and_unload_leaves_nothing_running(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_session: FakeMonta,
    fast_limiter: None,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(DEC_12)
    mock_session.add(*november_payloads())
    runtime = await setup_entry(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    await wait_for_import(hass, runtime, freezer)
    await set_surcharge(hass, runtime, "2026-11", "1.35")

    counts = await hass.async_add_executor_job(runtime.archive.counts)
    assert counts["total"] == 29
    previous_total = entity_id(hass, "sensor", config_entry, "previous_month_total")
    assert state_value(hass, previous_total) == "1650.87"
    assert hass.states.get(previous_total).attributes["calculation_status"] == "ok"
    # The archive lives outside custom_components, named by the hashed account key.
    path = archive_path(hass, config_entry.unique_id)
    assert path.exists() and "custom_components" not in str(path)
    assert str(4242) not in path.name
    # Panel registered while loaded.
    assert PANEL_URL_PATH in hass.data.get("frontend_panels", {})

    task = runtime.background_task
    assert task is not None and not task.done()
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.NOT_LOADED
    assert task.done()
    assert not runtime.archive.is_open
    assert runtime.unsub_month_timer is None
    assert PANEL_URL_PATH not in hass.data.get("frontend_panels", {})


async def test_network_problem_keeps_entities_and_history(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_session: FakeMonta,
    fast_limiter: None,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(DEC_12)
    mock_session.add(*november_payloads())
    runtime = await setup_entry(hass, config_entry)
    await wait_for_import(hass, runtime, freezer)
    stale = entity_id(hass, "binary_sensor", config_entry, "stale_data")
    assert state_value(hass, stale) == "off"

    mock_session.inject("/charges", exception=connection_error(), times=50)
    freezer.tick(timedelta(hours=4))
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    assert state_value(hass, stale) == "on"
    month_energy = entity_id(hass, "sensor", config_entry, "month_energy")
    assert state_value(hass, month_energy) != STATE_UNAVAILABLE
    assert runtime.engine.status.last_error == "connection"
    # No re-authentication for a network problem, and nothing was lost.
    assert not [f for f in hass.config_entries.flow.async_progress() if f["handler"] == DOMAIN]
    counts = await hass.async_add_executor_job(runtime.archive.counts)
    assert counts["total"] == 29
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_rate_limit_is_not_an_auth_problem(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_session: FakeMonta,
    fast_limiter: None,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(DEC_12)
    runtime = await setup_entry(hass, config_entry)
    mock_session.inject("/charges", status=429, body={"message": "slow"},
                        headers={"Retry-After": "1"})
    await runtime.coordinator.async_refresh()
    assert config_entry.state is ConfigEntryState.LOADED
    assert runtime.engine.status.last_error == "rate_limited"
    assert not [f for f in hass.config_entries.flow.async_progress() if f["handler"] == DOMAIN]
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_auth_failure_starts_reauth(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_session: FakeMonta,
    fast_limiter: None,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(DEC_12)
    runtime = await setup_entry(hass, config_entry)
    mock_session.revoked = True
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    flows = [f for f in hass.config_entries.flow.async_progress() if f["handler"] == DOMAIN]
    assert flows and flows[0]["context"]["source"] == SOURCE_REAUTH
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_setup_refuses_credentials_of_another_account(
    hass: HomeAssistant, mock_session: FakeMonta, fast_limiter: None
) -> None:
    mock_session.user_id = 9999  # the API app belongs to another Monta user
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=account_key_for(4242), data=entry_data(), options={}
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert not archive_path(hass, entry.unique_id).exists()
    flows = [f for f in hass.config_entries.flow.async_progress() if f["handler"] == DOMAIN]
    assert flows and flows[0]["context"]["source"] == SOURCE_REAUTH


async def test_offline_first_setup_retries_then_works_offline_with_tokens(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_session: FakeMonta,
    fast_limiter: None,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(DEC_12)
    mock_session.inject("/auth/token", exception=connection_error())
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    await hass.config_entries.async_unload(config_entry.entry_id)

    # Online once: tokens are stored privately.
    runtime = await setup_entry(hass, config_entry)
    assert runtime.client.tokens is not None
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()

    # Offline restart with stored tokens: loads from the archive.
    mock_session.inject("/charges", exception=connection_error(), times=100)
    runtime = await setup_entry(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    assert runtime.engine.status.last_error == "connection"
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_tokens_of_other_client_id_are_discarded(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_session: FakeMonta,
    fast_limiter: None,
    hass_storage: dict,
) -> None:
    hass_storage[f"{DOMAIN}.tokens.{config_entry.entry_id}"] = {
        "version": 1,
        "key": f"{DOMAIN}.tokens.{config_entry.entry_id}",
        "data": {"client": "someone-else", "tokens": {"access_token": "x",
                                                       "access_expires": "2099-01-01T00:00:00+00:00"}},
    }
    runtime = await setup_entry(hass, config_entry)
    assert runtime.client.tokens is not None
    assert runtime.client.tokens.access_token != "x"
    assert mock_session.count("/auth/token") == 1
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_accounts_are_kept_separate(
    hass: HomeAssistant, fast_limiter: None, freezer: FrozenDateTimeFactory
) -> None:
    from unittest.mock import patch

    freezer.move_to(DEC_12)
    first = FakeMonta()
    second = FakeMonta(user_id=5555, client_id="client-2", client_secret="secret-2")
    first.add(*november_payloads()[:3])
    second.add(*november_payloads()[3:5])
    router = MultiMonta(first, second)
    entry_a = MockConfigEntry(domain=DOMAIN, unique_id=account_key_for(4242), data=entry_data())
    data_b = entry_data(user_id=5555)
    data_b["client_id"], data_b["client_secret"] = "client-2", "secret-2"
    entry_b = MockConfigEntry(domain=DOMAIN, unique_id=account_key_for(5555), data=data_b)
    with patch(
        "custom_components.norlys_public_charging.async_get_clientsession", return_value=router
    ):
        runtime_a = await setup_entry(hass, entry_a)
        runtime_b = await setup_entry(hass, entry_b)
        await wait_for_import(hass, runtime_a, freezer)
        await wait_for_import(hass, runtime_b, freezer)
        assert runtime_a.archive.path != runtime_b.archive.path
        counts_a = await hass.async_add_executor_job(runtime_a.archive.counts)
        counts_b = await hass.async_add_executor_job(runtime_b.archive.counts)
        assert (counts_a["total"], counts_b["total"]) == (3, 2)
        ids_a = {s.entity_id for s in hass.states.async_all() if entry_a.unique_id in (
            hass.data["entity_registry"].async_get(s.entity_id).unique_id
            if hass.data["entity_registry"].async_get(s.entity_id) else "")}
        assert ids_a
        assert await hass.config_entries.async_unload(entry_a.entry_id)
        # Unloading one account keeps the other running and the panel registered.
        assert entry_b.state is ConfigEntryState.LOADED
        assert PANEL_URL_PATH in hass.data.get("frontend_panels", {})
        assert await hass.config_entries.async_unload(entry_b.entry_id)


async def test_options_apply_without_reload(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None,
) -> None:
    runtime = await setup_entry(hass, config_entry)
    hass.config_entries.async_update_entry(
        config_entry, options={CONF_SCAN_INTERVAL_MINUTES: 30, CONF_REQUESTS_PER_MINUTE: 5}
    )
    await hass.async_block_till_done()
    assert config_entry.runtime_data is runtime  # not reloaded
    assert runtime.limiter.max_requests == 5
    assert runtime.coordinator.update_interval == timedelta(minutes=30)
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_month_rollover_refreshes_snapshot(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_session: FakeMonta,
    fast_limiter: None,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to("2026-11-30T22:58:00+00:00")  # 23:58 local time
    runtime = await setup_entry(hass, config_entry)
    assert runtime.coordinator.data.snapshot.month == "2026-11"
    freezer.move_to("2026-11-30T23:00:30+00:00")  # 00:00:30 local, 1 December
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    await runtime.coordinator.async_publish_now()
    assert runtime.coordinator.data.snapshot.month == "2026-12"
    assert runtime.unsub_month_timer is not None  # rescheduled for January
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_remove_entry_deletes_tokens_but_keeps_archive(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None, hass_storage: dict,
) -> None:
    await setup_entry(hass, config_entry)
    await hass.async_block_till_done()
    path: Path = archive_path(hass, config_entry.unique_id)
    assert await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()
    assert f"{DOMAIN}.tokens.{config_entry.entry_id}" not in hass_storage
    assert await hass.async_add_executor_job(path.exists)
