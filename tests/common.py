"""Helpers for Home Assistant integration tests."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.norlys_public_charging.const import DOMAIN
from custom_components.norlys_public_charging.coordinator import NorlysRuntime
from custom_components.norlys_public_charging.sync import IMPORT_COMPLETE


async def setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> NorlysRuntime:
    """Add and set up a config entry."""
    if entry.entry_id not in {e.entry_id for e in hass.config_entries.async_entries(DOMAIN)}:
        entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry.runtime_data


async def wait_until(
    hass: HomeAssistant,
    predicate: Callable[[], Awaitable[bool]],
    freezer: FrozenDateTimeFactory | None = None,
    *,
    attempts: int = 400,
    step: timedelta = timedelta(seconds=1),
) -> None:
    """Poll an async predicate without relying on loop timers.

    The HA test clock is frozen (freezegun also freezes ``loop.time()``), so a
    plain ``asyncio.sleep`` would never return. Each attempt instead yields to
    the loop, lets pending executor work finish and, when a freezer is given,
    advances the frozen clock a little so the integration's own timers fire.
    """
    for _ in range(attempts):
        if await predicate():
            return
        if freezer is not None:
            freezer.tick(step)
            async_fire_time_changed(hass)
        await asyncio.sleep(0)
        await hass.async_add_executor_job(_noop)
    raise AssertionError("condition not reached in time")


def _noop() -> None:
    """Executor round trip used as a real-time yield."""


async def wait_for_import(
    hass: HomeAssistant, runtime: NorlysRuntime, freezer: FrozenDateTimeFactory | None = None
) -> None:
    """Wait until the background import is complete and no jobs are active."""

    async def done() -> bool:
        progress = await runtime.engine.async_progress()
        if progress.state != IMPORT_COMPLETE:
            return False
        jobs = await hass.async_add_executor_job(runtime.archive.active_jobs)
        return not jobs

    await wait_until(hass, done, freezer)
    await runtime.coordinator.async_publish_now()
    await hass.async_block_till_done()


def entity_id(hass: HomeAssistant, platform: str, entry: MockConfigEntry, key: str) -> str:
    """Entity id from the stable unique id."""
    registry = er.async_get(hass)
    value = registry.async_get_entity_id(platform, DOMAIN, f"{entry.unique_id}_{key}")
    assert value is not None, key
    return value


def state_value(hass: HomeAssistant, entity: str) -> str:
    """State string of an entity."""
    state = hass.states.get(entity)
    assert state is not None, entity
    return state.state


async def set_surcharge(hass: HomeAssistant, runtime: NorlysRuntime, month: str, rate: str,
                        status: str = "published") -> None:
    """Store an energy surcharge and republish."""
    from decimal import Decimal

    from homeassistant.util import dt as dt_util

    await hass.async_add_executor_job(
        runtime.archive.set_surcharge, month, Decimal(rate), status, "test", dt_util.utcnow()
    )
    await runtime.coordinator.async_publish_now()
    await hass.async_block_till_done()


