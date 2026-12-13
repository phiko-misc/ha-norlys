"""Sensor values from the November 2026 fixture, end to end through Home Assistant."""

from __future__ import annotations

from decimal import Decimal

from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.norlys_public_charging.const import DOMAIN

from .common import entity_id, set_surcharge, setup_entry, state_value, wait_for_import
from .fake_monta import FakeMonta
from .helpers import load_november, november_payloads

pytestmark = pytest.mark.usefixtures("copenhagen")

# 23:30 local time on 30 November: every fixture session has stopped, the month is open.
NOV_30_EVENING = "2026-11-30T22:30:00+00:00"
DEC_12 = "2026-12-12T12:00:00+00:00"


def _dec(hass: HomeAssistant, entry: MockConfigEntry, key: str) -> Decimal:
    return Decimal(state_value(hass, entity_id(hass, "sensor", entry, key)))


async def test_november_values(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_session: FakeMonta,
    fast_limiter: None,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(NOV_30_EVENING)
    mock_session.add(*november_payloads())
    runtime = await setup_entry(hass, config_entry)
    await wait_for_import(hass, runtime, freezer)
    await set_surcharge(hass, runtime, "2026-11", "1.35")

    summary = load_november()["summary"]
    assert _dec(hass, config_entry, "month_energy") == Decimal("482.72")
    assert _dec(hass, config_entry, "package_used") == Decimal("250")
    assert _dec(hass, config_entry, "package_remaining") == Decimal("0")
    assert _dec(hass, config_entry, "overage_energy") == Decimal("232.72")
    assert _dec(hass, config_entry, "recorded_price") == Decimal("1692.30")
    assert _dec(hass, config_entry, "overage_price") == Decimal("814.37")
    assert _dec(hass, config_entry, "energy_surcharge") == Decimal("337.50")
    assert _dec(hass, config_entry, "energy_surcharge_rate") == Decimal("1.35")
    assert _dec(hass, config_entry, "subscription") == Decimal("499")
    assert _dec(hass, config_entry, "extra_cost") == Decimal("1151.87")
    assert _dec(hass, config_entry, "total_estimate") == Decimal("1650.87")
    assert Decimal(str(summary["consumed_kwh"])) == Decimal("482.72")

    energy = hass.states.get(entity_id(hass, "sensor", config_entry, "month_energy"))
    assert energy.attributes["sessions"] == 29
    assert energy.attributes["sessions_with_energy"] == 23
    assert energy.attributes["sessions_zero_kwh"] == 6
    assert energy.attributes["unit_of_measurement"] == "kWh"
    assert energy.attributes["state_class"] == "total"
    assert energy.attributes["last_reset"] == "2026-10-31T23:00:00+00:00"  # local midnight

    surcharge = hass.states.get(entity_id(hass, "sensor", config_entry, "energy_surcharge"))
    assert surcharge.attributes["rate_status"] == "published"
    latest = hass.states.get(entity_id(hass, "sensor", config_entry, "latest_charge"))
    assert latest.state == "2026-11-30T06:57:33+00:00"
    assert state_value(hass, entity_id(hass, "sensor", config_entry, "import_status")) == "complete"

    # No sensor per session, and no attributes that identify chargers or places.
    registry = er.async_get(hass)
    entries = er.async_entries_for_config_entry(registry, config_entry.entry_id)
    assert len(entries) == 18  # 16 sensors, 1 binary sensor, 1 button
    for entry in entries:
        state = hass.states.get(entry.entity_id)
        text = str(state.attributes).lower()
        for word in ("charge_point", "chargepoint", "address", "latitude", "location", "site"):
            assert word not in text, (entry.entity_id, word)
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_missing_surcharge_is_unknown_not_zero(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_session: FakeMonta,
    fast_limiter: None,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(NOV_30_EVENING)
    mock_session.add(*november_payloads())
    runtime = await setup_entry(hass, config_entry)
    await wait_for_import(hass, runtime, freezer)

    # Known parts stay visible, everything depending on the surcharge is unknown.
    assert _dec(hass, config_entry, "overage_price") == Decimal("814.37")
    for key in ("energy_surcharge", "energy_surcharge_rate", "extra_cost", "total_estimate"):
        assert state_value(hass, entity_id(hass, "sensor", config_entry, key)) == STATE_UNKNOWN, key
    status = entity_id(hass, "sensor", config_entry, "calculation_status")
    assert state_value(hass, status) == "undetermined"
    assert "surcharge_missing" in hass.states.get(status).attributes["issues"]
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_new_month_never_reuses_last_months_rate(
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
    await set_surcharge(hass, runtime, "2026-11", "1.35")

    # December: no sessions yet, a known 0 kWh, but no surcharge rate for December.
    # The November rate is not reused: the rate stays unknown. With 0 package
    # kWh used the surcharge is 0 whatever the rate is, so the total is known.
    assert _dec(hass, config_entry, "month_energy") == Decimal("0")
    assert _dec(hass, config_entry, "package_remaining") == Decimal("250")
    rate = entity_id(hass, "sensor", config_entry, "energy_surcharge_rate")
    assert state_value(hass, rate) == STATE_UNKNOWN
    assert _dec(hass, config_entry, "energy_surcharge") == Decimal("0")
    assert _dec(hass, config_entry, "total_estimate") == Decimal("499")
    status = hass.states.get(entity_id(hass, "sensor", config_entry, "calculation_status"))
    assert "surcharge_missing" not in status.attributes["issues"]
    # November is still available as the previous month.
    assert _dec(hass, config_entry, "previous_month_total") == Decimal("1650.87")

    # A budget estimate for December is used and marked as such.
    await set_surcharge(hass, runtime, "2026-12", "1.40", status="budget")
    assert _dec(hass, config_entry, "total_estimate") == Decimal("499")
    surcharge = hass.states.get(entity_id(hass, "sensor", config_entry, "energy_surcharge"))
    assert surcharge.attributes["rate_status"] == "budget"
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_unique_ids_are_stable_and_hashed(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None,
) -> None:
    await setup_entry(hass, config_entry)
    registry = er.async_get(hass)
    unique_ids = {
        e.unique_id for e in er.async_entries_for_config_entry(registry, config_entry.entry_id)
    }
    assert all(uid.startswith(f"{config_entry.unique_id}_") for uid in unique_ids)
    assert not any("4242" in uid for uid in unique_ids)
    assert all(e.platform == DOMAIN for e in registry.entities.values())
    assert await hass.config_entries.async_unload(config_entry.entry_id)
