"""Copy hourly charging totals into Home Assistant's long-term statistics.

The SQLite archive stays the source of truth. This module only writes a
derived, rebuildable copy through the recorder's public API
(``async_add_external_statistics``); it never touches recorder tables.

Two external statistics per account (hour of ``stoppedAt``):

* ``norlys_public_charging:energy_<key>`` – kWh (sum)
* ``norlys_public_charging:recorded_price_<key>`` – recorded price in DKK (sum)

Only sessions with known energy are counted; prices only when known and in
DKK. Unknown values cannot be represented in statistics, so the history panel
and the sensors remain the place where data limitations are shown.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
import hashlib
import logging
from typing import Any

from homeassistant.components.recorder.models import StatisticMeanType, StatisticMetaData
from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.core import HomeAssistant

from .archive import Archive
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

META_STATS_FINGERPRINT = "statistics_fingerprint"

ENERGY_NAME = "Norlys Charging – energy (public charging)"
PRICE_NAME = "Norlys Charging – recorded price"


def statistic_ids(account_key: str) -> tuple[str, str]:
    """Return the (energy, price) statistic ids of an account."""
    return f"{DOMAIN}:energy_{account_key}", f"{DOMAIN}:recorded_price_{account_key}"


def _prepare(archive: Archive) -> dict[str, Any] | None:
    """Compute rows to write (blocking). None when nothing changed."""
    totals = archive.hourly_totals()
    exported = archive.exported_stat_hours()
    digest = hashlib.sha256()
    # The metadata is part of the fingerprint, so a new name or unit is
    # written once even when the totals are unchanged.
    digest.update(f"meta:{ENERGY_NAME}|kWh|{PRICE_NAME}|DKK;".encode())
    for hour, kwh, dkk in totals:
        digest.update(f"{hour}|{kwh}|{dkk};".encode())
    fingerprint = digest.hexdigest()
    hours_with_data = {hour for hour, _, _ in totals}
    if archive.get_meta(META_STATS_FINGERPRINT) == fingerprint:
        return None
    by_hour = {hour: (kwh, dkk) for hour, kwh, dkk in totals}
    # Hours exported earlier but without data now (e.g. a corrected stop time)
    # are written again with zero so the cumulative sums stay correct.
    all_hours = sorted(hours_with_data | exported)
    energy_rows: list[dict[str, Any]] = []
    price_rows: list[dict[str, Any]] = []
    energy_sum = Decimal(0)
    price_sum = Decimal(0)
    for hour in all_hours:
        kwh, dkk = by_hour.get(hour, (Decimal(0), Decimal(0)))
        energy_sum += kwh
        price_sum += dkk
        start = datetime.fromtimestamp(hour, UTC)
        energy_rows.append({"start": start, "state": float(kwh), "sum": float(energy_sum)})
        price_rows.append({"start": start, "state": float(dkk), "sum": float(price_sum)})
    return {
        "fingerprint": fingerprint,
        "hours": set(all_hours),
        "energy": energy_rows,
        "price": price_rows,
    }


def _remember(archive: Archive, hours: set[float], fingerprint: str) -> None:
    # Every hour ever written stays in the set so it is rewritten (possibly
    # with zero) whenever earlier sums change.
    archive.set_exported_stat_hours(hours)
    archive.set_meta({META_STATS_FINGERPRINT: fingerprint})


async def async_export_statistics(
    hass: HomeAssistant, archive: Archive, account_key: str
) -> bool:
    """Write changed hourly totals to long-term statistics. Returns True if written."""
    if "recorder" not in hass.config.components:
        return False
    prepared = await hass.async_add_executor_job(_prepare, archive)
    if prepared is None or not prepared["energy"]:
        return False
    energy_id, price_id = statistic_ids(account_key)
    energy_meta: StatisticMetaData = {
        "mean_type": StatisticMeanType.NONE,
        "has_sum": True,
        "name": ENERGY_NAME,
        "source": DOMAIN,
        "statistic_id": energy_id,
        "unit_class": "energy",
        "unit_of_measurement": "kWh",
    }
    price_meta: StatisticMetaData = {
        "mean_type": StatisticMeanType.NONE,
        "has_sum": True,
        "name": PRICE_NAME,
        "source": DOMAIN,
        "statistic_id": price_id,
        "unit_class": None,
        "unit_of_measurement": "DKK",
    }
    async_add_external_statistics(hass, energy_meta, prepared["energy"])
    async_add_external_statistics(hass, price_meta, prepared["price"])
    await hass.async_add_executor_job(
        _remember, archive, prepared["hours"], prepared["fingerprint"]
    )
    _LOGGER.debug("Wrote %d hour(s) of long-term statistics", len(prepared["energy"]))
    return True
