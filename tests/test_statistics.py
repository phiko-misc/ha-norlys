"""Long-term statistics: metadata reaches the recorder."""

from __future__ import annotations

from datetime import timedelta
import hashlib
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.norlys_public_charging import statistics
from custom_components.norlys_public_charging.statistics import (
    ENERGY_NAME,
    META_STATS_FINGERPRINT,
    PRICE_NAME,
    async_export_statistics,
    statistic_ids,
)

from .common import setup_entry, wait_for_import
from .fake_monta import FakeMonta, make_charge

pytestmark = pytest.mark.usefixtures("copenhagen")


async def test_new_names_are_written_without_new_charges(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None,
) -> None:
    """An archive exported by an earlier version gets the current names once."""
    start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=3)
    mock_session.add(
        make_charge(1, created_at=start, started_at=start, stopped_at=start + timedelta(hours=1))
    )
    runtime = await setup_entry(hass, config_entry)
    await wait_for_import(hass, runtime)
    archive = runtime.archive
    account_key = config_entry.unique_id
    totals = await hass.async_add_executor_job(archive.hourly_totals)
    assert totals
    # The fingerprint an earlier version stored: the same totals, no metadata.
    digest = hashlib.sha256()
    for hour, kwh, dkk in totals:
        digest.update(f"{hour}|{kwh}|{dkk};".encode())
    await hass.async_add_executor_job(
        archive.set_meta, {META_STATS_FINGERPRINT: digest.hexdigest()}
    )

    hass.config.components.add("recorder")
    try:
        with patch.object(statistics, "async_add_external_statistics") as add:
            assert await async_export_statistics(hass, archive, account_key)
            written = {call.args[1]["statistic_id"]: call.args[1] for call in add.call_args_list}
            energy_id, price_id = statistic_ids(account_key)
            assert set(written) == {energy_id, price_id}
            assert written[energy_id]["name"] == ENERGY_NAME
            assert written[price_id]["name"] == PRICE_NAME
            assert ENERGY_NAME == "Norlys Charging – energy (public charging)"
            assert PRICE_NAME == "Norlys Charging – recorded price"

            # Nothing changed since: no second write.
            add.reset_mock()
            assert not await async_export_statistics(hass, archive, account_key)
            add.assert_not_called()

            # A later name change is written once, even with unchanged totals.
            with patch.object(statistics, "ENERGY_NAME", "Renamed energy"):
                assert await async_export_statistics(hass, archive, account_key)
            assert add.call_args_list[0].args[1]["name"] == "Renamed energy"
    finally:
        hass.config.components.remove("recorder")
    assert await hass.config_entries.async_unload(config_entry.entry_id)
