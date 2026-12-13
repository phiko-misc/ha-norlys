"""Long-term statistics against a real recorder database."""

from __future__ import annotations

from datetime import timedelta
import hashlib
from typing import Any
from unittest.mock import patch

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import get_metadata
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.norlys_public_charging import statistics
from custom_components.norlys_public_charging.statistics import (
    META_STATS_FINGERPRINT,
    async_export_statistics,
    statistic_ids,
)

from .common import setup_entry, wait_for_import
from .fake_monta import FakeMonta, make_charge

pytestmark = pytest.mark.usefixtures("copenhagen")

OLD_ENERGY_NAME = "Norlys Opladning – energi (offentlig opladning)"
OLD_PRICE_NAME = "Norlys Opladning – registreret pris"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(
    recorder_mock: Any, enable_custom_integrations: Any
) -> None:
    """Start the recorder before Home Assistant (overrides the conftest fixture)."""


async def _stored_names(hass: HomeAssistant, ids: tuple[str, str]) -> dict[str, str]:
    metadata = await get_instance(hass).async_add_executor_job(get_metadata, hass)
    return {key: value[1]["name"] for key, value in metadata.items() if key in ids}


async def test_existing_statistics_get_the_new_names(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None,
) -> None:
    """Statistics written by an earlier version are renamed without new charges."""
    start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=3)
    mock_session.add(
        make_charge(1, created_at=start, started_at=start, stopped_at=start + timedelta(hours=1))
    )
    ids = statistic_ids(config_entry.unique_id)
    # Written by the earlier version: old names, fingerprint over the totals only.
    with (
        patch.object(statistics, "ENERGY_NAME", OLD_ENERGY_NAME),
        patch.object(statistics, "PRICE_NAME", OLD_PRICE_NAME),
    ):
        runtime = await setup_entry(hass, config_entry)
        await wait_for_import(hass, runtime)
        await async_export_statistics(hass, runtime.archive, config_entry.unique_id)
        await async_wait_recording_done(hass)
    assert await _stored_names(hass, ids) == {ids[0]: OLD_ENERGY_NAME, ids[1]: OLD_PRICE_NAME}
    archive = runtime.archive
    digest = hashlib.sha256()
    for hour, kwh, dkk in await hass.async_add_executor_job(archive.hourly_totals):
        digest.update(f"{hour}|{kwh}|{dkk};".encode())
    await hass.async_add_executor_job(
        archive.set_meta, {META_STATS_FINGERPRINT: digest.hexdigest()}
    )

    assert await async_export_statistics(hass, archive, config_entry.unique_id)
    await async_wait_recording_done(hass)
    assert await _stored_names(hass, ids) == {
        ids[0]: "Norlys Charging – energy (public charging)",
        ids[1]: "Norlys Charging – recorded price",
    }
    assert await hass.config_entries.async_unload(config_entry.entry_id)
