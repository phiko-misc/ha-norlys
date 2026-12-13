"""Diagnostics redaction, the full-check button and service."""

from __future__ import annotations

import json

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN, SERVICE_PRESS
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.norlys_public_charging.const import DOMAIN
from custom_components.norlys_public_charging.sync import META_FULL_REQUESTED

from .common import entity_id, set_surcharge, setup_entry, wait_for_import, wait_until
from .fake_monta import CLIENT_ID, CLIENT_SECRET, USER_ID, FakeMonta
from .helpers import november_payloads

pytestmark = pytest.mark.usefixtures("copenhagen")

DEC_12 = "2026-12-12T12:00:00+00:00"


@pytest.fixture
def at_dec_12(freezer: FrozenDateTimeFactory) -> FrozenDateTimeFactory:
    """Freeze the clock before HTTP auth tokens are issued (they must not be from the future)."""
    freezer.move_to(DEC_12)
    return freezer


async def test_diagnostics_contain_no_secrets_ids_or_places(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_session: FakeMonta,
    fast_limiter: None,
    at_dec_12: FrozenDateTimeFactory,
    hass_client: ClientSessionGenerator,
) -> None:
    freezer = at_dec_12
    payloads = november_payloads()
    mock_session.add(*payloads)
    runtime = await setup_entry(hass, config_entry)
    await wait_for_import(hass, runtime, freezer)
    await set_surcharge(hass, runtime, "2026-11", "1.35")

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, config_entry)
    text = json.dumps(diagnostics)

    # Secrets, tokens and identifiers are absent.
    assert CLIENT_SECRET not in text
    assert CLIENT_ID not in text
    assert config_entry.unique_id not in text
    assert str(USER_ID) not in text
    for token in [*mock_session.access_tokens, *mock_session.refresh_tokens]:
        assert token not in text
    for charge in payloads:
        assert f'"{charge["id"]}"' not in text and f": {charge['id']}" not in text
        for key in ("chargePointId", "siteId", "teamId"):
            if charge.get(key) is not None:
                assert str(charge[key]) not in text
    for word in ("address", "latitude", "longitude", "chargePoint", "location"):
        assert word not in text
    assert diagnostics["entry"]["data"]["client_secret"] == "**REDACTED**"

    # What is useful for support is there.
    assert diagnostics["tokens"]["present"] is True
    assert diagnostics["archive"]["counts"]["total"] == 29
    assert diagnostics["import"]["state"] == "complete"
    assert diagnostics["previous_month"]["total_estimate_dkk"] == "1650.87"
    assert "quota_crossed_charge_id" not in diagnostics["previous_month"]
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_full_check_button_and_service(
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
    before = mock_session.count("/charges")

    button = entity_id(hass, "button", config_entry, "request_full_check")
    await hass.services.async_call(
        BUTTON_DOMAIN, SERVICE_PRESS, {ATTR_ENTITY_ID: button}, blocking=True
    )

    async def full_check_done() -> bool:
        meta = await hass.async_add_executor_job(runtime.archive.get_all_meta)
        progress = await runtime.engine.async_progress()
        return not meta.get(META_FULL_REQUESTED) and not progress.full_check_running

    await wait_until(hass, full_check_done, freezer)
    assert mock_session.count("/charges") > before
    progress = await runtime.engine.async_progress()
    assert progress.full_check_last is not None
    counts = await hass.async_add_executor_job(runtime.archive.counts)
    assert counts["total"] == 29  # nothing duplicated or lost

    before = mock_session.count("/charges")
    await hass.services.async_call(
        DOMAIN, "request_full_check", {"config_entry_id": config_entry.entry_id}, blocking=True
    )

    # The request wakes the sync, which may already have started the full check
    # (and cleared the flag) by the time the archive is read.
    async def requested_or_started() -> bool:
        meta = await hass.async_add_executor_job(runtime.archive.get_all_meta)
        return bool(meta.get(META_FULL_REQUESTED)) or mock_session.count("/charges") > before

    await wait_until(hass, requested_or_started, freezer)

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "request_full_check", {"config_entry_id": "nope"}, blocking=True
        )
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "request_full_check", {"config_entry_id": config_entry.entry_id},
            blocking=True,
        )
