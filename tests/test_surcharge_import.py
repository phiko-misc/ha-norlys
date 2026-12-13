"""The daily import of the energy surcharge published on norlys.dk."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
import logging

from aiohttp import ClientConnectionError
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.norlys_public_charging import surcharge_import
from custom_components.norlys_public_charging.const import (
    CONF_FULL_CHECK_DAYS,
    CONF_REQUESTS_PER_MINUTE,
    CONF_SCAN_INTERVAL_MINUTES,
    CONF_STALE_AFTER_HOURS,
    CONF_SURCHARGE_IMPORT,
    DOMAIN,
)
from custom_components.norlys_public_charging.coordinator import NorlysRuntime
from custom_components.norlys_public_charging.norlys_page import SOURCE_URL
from custom_components.norlys_public_charging.surcharge_import import (
    ISSUE_FAILED,
    ISSUE_MISMATCH,
)

from .common import set_surcharge, setup_entry, wait_until
from .fake_monta import FakeMonta
from .norlys_pages import EXPECTED_2026, RATES_2026, page

pytestmark = pytest.mark.usefixtures("copenhagen", "fast_limiter")

NOW = "2026-12-13T10:00:00+00:00"


@pytest.fixture(autouse=True)
def _frozen(freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to(NOW)


async def _wait_attempts(hass: HomeAssistant, runtime: NorlysRuntime, count: int) -> None:
    importer = runtime.surcharge_importer
    assert importer is not None

    async def done() -> bool:
        return importer.status.attempts >= count

    await wait_until(hass, done)
    await runtime.coordinator.async_publish_now()
    await hass.async_block_till_done()


async def _setup_with_import(
    hass: HomeAssistant, entry: MockConfigEntry, server: FakeMonta, html: str | None = None
) -> NorlysRuntime:
    """Set up with the option left out, i.e. as a new user gets it."""
    server.norlys_page = page() if html is None else html
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, options={})
    runtime = await setup_entry(hass, entry)
    await _wait_attempts(hass, runtime, 1)
    return runtime


async def _surcharges(hass: HomeAssistant, runtime: NorlysRuntime) -> dict:
    return await hass.async_add_executor_job(runtime.archive.list_surcharges)


async def _sync_options(
    hass: HomeAssistant, entry: MockConfigEntry, enabled: bool
) -> None:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "sync"}
    )
    assert result["step_id"] == "sync"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_SCAN_INTERVAL_MINUTES: 15,
            CONF_REQUESTS_PER_MINUTE: 3,
            CONF_STALE_AFTER_HOURS: 3,
            CONF_FULL_CHECK_DAYS: 30,
            CONF_SURCHARGE_IMPORT: enabled,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


def _issue(hass: HomeAssistant, kind: str, entry: MockConfigEntry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{kind}_{entry.entry_id}")


async def test_published_rates_are_imported_by_default(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta
) -> None:
    runtime = await _setup_with_import(hass, config_entry, mock_session)
    assert mock_session.norlys_requests == 1
    stored = await _surcharges(hass, runtime)
    assert {month: format(item.rate_dkk_per_kwh, "f") for month, item in stored.items()} == (
        EXPECTED_2026
    )
    assert {(item.status, item.source, item.origin) for item in stored.values()} == {
        ("published", SOURCE_URL, "norlys")
    }
    # December is not published yet: it is not filled in from November.
    assert "2026-12" not in stored
    status = runtime.surcharge_importer.status
    assert status.enabled and status.failures == 0 and status.last_error is None
    assert status.months_published == 11 and status.latest_published_month == "2026-11"
    assert status.last_success == dt_util.parse_datetime(NOW)
    assert status.next_attempt == status.last_success + timedelta(hours=24)
    assert _issue(hass, ISSUE_MISMATCH, config_entry) is None
    assert _issue(hass, ISSUE_FAILED, config_entry) is None

    # The options form lists where the rates came from.
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "surcharge"}
    )
    known = result["description_placeholders"]["known"]
    assert "- 2026-11: 1.35 DKK/kWh (published, imported from norlys.dk)" in known
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_entered_rates_are_kept_and_differences_reported(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta
) -> None:
    mock_session.norlys_page = page()
    runtime = await setup_entry(hass, config_entry)  # the import is off
    assert mock_session.norlys_requests == 0
    await set_surcharge(hass, runtime, "2026-10", "0.60")  # differs from Norlys
    await set_surcharge(hass, runtime, "2026-09", "0.44")  # agrees
    await set_surcharge(hass, runtime, "2026-08", "0.50", status="budget")
    await set_surcharge(hass, runtime, "2026-12", "0.90", status="budget")  # not published

    await _sync_options(hass, config_entry, True)
    await _wait_attempts(hass, runtime, 1)
    assert mock_session.norlys_requests == 1
    stored = await _surcharges(hass, runtime)
    assert (stored["2026-10"].rate_dkk_per_kwh, stored["2026-10"].origin) == (
        Decimal("0.60"),
        "manual",
    )
    assert (stored["2026-09"].source, stored["2026-09"].origin) == ("test", "manual")
    assert (stored["2026-08"].rate_dkk_per_kwh, stored["2026-08"].status) == (
        Decimal("0.29"),
        "published",
    )
    assert stored["2026-08"].origin == "norlys"
    assert (stored["2026-12"].rate_dkk_per_kwh, stored["2026-12"].status) == (
        Decimal("0.90"),
        "budget",
    )
    assert runtime.surcharge_importer.status.mismatches == {"2026-10": ("0.60", "0.62")}
    issue = _issue(hass, ISSUE_MISMATCH, config_entry)
    assert issue is not None and issue.translation_key == ISSUE_MISMATCH
    assert issue.translation_placeholders["months"] == (
        "2026-10 (entered 0.60, Norlys 0.62 DKK/kWh)"
    )

    # Saving Norlys's rate in the form clears the notice without a request.
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "surcharge"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"month": "2026-10", "rate_dkk_per_kwh": "0,62", "rate_status": "published"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert _issue(hass, ISSUE_MISMATCH, config_entry) is None
    assert mock_session.norlys_requests == 1

    # Every change by the import is in the settings log.
    audit = await hass.async_add_executor_job(_import_audit, runtime)
    assert sorted(audit) == sorted(
        month for month in EXPECTED_2026 if month not in ("2026-10", "2026-09")
    )
    assert await hass.config_entries.async_unload(config_entry.entry_id)


def _import_audit(runtime: NorlysRuntime) -> list[str]:
    conn = runtime.archive._conn
    assert conn is not None
    return [
        row[0]
        for row in conn.execute(
            "SELECT item_key FROM settings_audit WHERE kind = 'energy_surcharge' "
            "AND new_value LIKE '%\"origin\": \"norlys\"%'"
        )
    ]


async def test_turning_the_import_off_stops_it_and_clears_notices(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta
) -> None:
    runtime = await _setup_with_import(
        hass, config_entry, mock_session, page(unit="Tallene er i kr./kWh ekskl. moms")
    )
    assert _issue(hass, ISSUE_FAILED, config_entry) is not None
    await _sync_options(hass, config_entry, False)
    assert config_entry.options[CONF_SURCHARGE_IMPORT] is False
    assert isinstance(config_entry.options[CONF_SCAN_INTERVAL_MINUTES], int)
    assert _issue(hass, ISSUE_FAILED, config_entry) is None
    importer = runtime.surcharge_importer
    # While off, a wake-up must leave the loop waiting, not spinning.
    waits = 0
    original_wait = importer._wait

    async def counting_wait(seconds: float | None) -> None:
        nonlocal waits
        waits += 1
        await original_wait(seconds)

    importer._wait = counting_wait
    importer.wake()
    for _ in range(20):
        await asyncio.sleep(0)
    assert waits == 1
    await hass.async_block_till_done()
    assert importer.status.attempts == 1
    assert mock_session.norlys_requests == 1
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_corrections_are_followed_and_old_months_kept(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta
) -> None:
    runtime = await _setup_with_import(hass, config_entry, mock_session)
    mock_session.norlys_page = page(
        [("Nov. 2026", "1,40 kr.")], latest=("November 2026", "1,40 kr./kWh")
    )
    runtime.surcharge_importer.wake()
    await _wait_attempts(hass, runtime, 2)
    stored = await _surcharges(hass, runtime)
    assert stored["2026-11"].rate_dkk_per_kwh == Decimal("1.40")
    assert stored["2026-10"].rate_dkk_per_kwh == Decimal("0.62")
    assert runtime.surcharge_importer.status.last_changed == ["2026-11"]
    # The same page again changes nothing.
    runtime.surcharge_importer.wake()
    await _wait_attempts(hass, runtime, 3)
    assert runtime.surcharge_importer.status.last_changed == []
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_a_page_that_cannot_be_read_changes_nothing(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_session: FakeMonta,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    bad = page([("Nov. 2026", "1,35 kr."), ("Sept. 2026", "0,44 kr."), ("Okt. 2026", "0,62 kr.")])
    runtime = await _setup_with_import(hass, config_entry, mock_session, bad)
    importer = runtime.surcharge_importer
    assert await _surcharges(hass, runtime) == {}
    assert (importer.status.failures, importer.status.last_error) == (1, "page:month_order")
    issue = _issue(hass, ISSUE_FAILED, config_entry)
    assert issue is not None and issue.translation_placeholders["reason"] == "page:month_order"
    importer.wake()
    await _wait_attempts(hass, runtime, 2)
    warnings = [
        r for r in caplog.records
        if r.levelno == logging.WARNING and "energy surcharge" in r.getMessage()
    ]
    assert len(warnings) == 1  # once per failure streak

    mock_session.norlys_page = page()
    importer.wake()
    await _wait_attempts(hass, runtime, 3)
    assert len(await _surcharges(hass, runtime)) == 11
    assert importer.status.failures == 0
    assert _issue(hass, ISSUE_FAILED, config_entry) is None
    assert "works again" in caplog.text
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize(
    ("arrange", "reason"),
    [
        (lambda s: setattr(s, "norlys_status", 503), "network:http_503"),
        (lambda s: setattr(s, "norlys_page", None), "network:http_404"),
        (
            lambda s: setattr(s, "norlys_url", "https://example.com/energitillaeg/"),
            "network:redirected",
        ),
        (
            lambda s: setattr(s, "norlys_url", "http://norlys.dk/kundeservice/"),
            "network:redirected",
        ),
        (
            # Even a redirect within norlys.dk is not followed.
            lambda s: setattr(s, "norlys_url", "https://norlys.dk/anden-side/"),
            "network:redirected",
        ),
        (
            lambda s: setattr(s, "norlys_exception", ClientConnectionError()),
            "network:ClientConnectionError",
        ),
        (lambda s: setattr(s, "norlys_exception", TimeoutError()), "network:timeout"),
    ],
)
async def test_fetch_problems_are_retried_with_a_growing_delay(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_session: FakeMonta,
    arrange: Callable[[FakeMonta], None],
    reason: str,
) -> None:
    mock_session.norlys_page = page()
    arrange(mock_session)
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(config_entry, options={})
    runtime = await setup_entry(hass, config_entry)
    await _wait_attempts(hass, runtime, 1)
    importer = runtime.surcharge_importer
    assert importer.status.last_error == reason
    assert await _surcharges(hass, runtime) == {}
    assert mock_session.norlys_redirects_followed == 0
    for attempt, delay in enumerate((1, 2, 4), start=1):

        async def scheduled() -> bool:
            return importer.status.next_attempt != importer.status.last_attempt

        await wait_until(hass, scheduled)
        assert importer.status.failures == attempt
        assert importer.status.next_attempt == importer.status.last_attempt + timedelta(
            hours=delay
        )
        # Network problems only become a repair issue when they last.
        assert _issue(hass, ISSUE_FAILED, config_entry) is None
        importer.wake()
        await _wait_attempts(hass, runtime, attempt + 1)
    assert importer.status.failures == 4
    assert _issue(hass, ISSUE_FAILED, config_entry) is not None
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_too_large_pages_are_refused(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_session: FakeMonta,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(surcharge_import, "MAX_PAGE_BYTES", 1000)
    runtime = await _setup_with_import(hass, config_entry, mock_session)
    assert runtime.surcharge_importer.status.last_error == "network:too_large"
    assert await _surcharges(hass, runtime) == {}
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_at_most_one_request_a_day_across_restarts(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_session: FakeMonta,
    freezer: FrozenDateTimeFactory,
) -> None:
    runtime = await _setup_with_import(hass, config_entry, mock_session)
    first = runtime.surcharge_importer.status.last_success
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    runtime = config_entry.runtime_data

    async def scheduled() -> bool:
        return runtime.surcharge_importer.status.next_attempt is not None

    await wait_until(hass, scheduled)
    assert runtime.surcharge_importer.status.next_attempt == first + timedelta(hours=24)
    assert mock_session.norlys_requests == 1

    freezer.tick(timedelta(hours=25))
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    await _wait_attempts(hass, config_entry.runtime_data, 1)
    assert mock_session.norlys_requests == 2
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_differences_are_reported_again_after_a_restart(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta
) -> None:
    mock_session.norlys_page = page()
    runtime = await setup_entry(hass, config_entry)
    await set_surcharge(hass, runtime, "2026-10", "0.60")  # differs from Norlys
    await _sync_options(hass, config_entry, True)
    await _wait_attempts(hass, runtime, 1)
    assert _issue(hass, ISSUE_MISMATCH, config_entry) is not None
    # A restart drops notices that are not persistent; the reload brings it back
    # from the stored rates, without a new request.
    ir.async_delete_issue(hass, DOMAIN, f"{ISSUE_MISMATCH}_{config_entry.entry_id}")
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    runtime = config_entry.runtime_data

    async def reported() -> bool:
        return _issue(hass, ISSUE_MISMATCH, config_entry) is not None

    await wait_until(hass, reported)
    assert runtime.surcharge_importer.status.mismatches == {"2026-10": ("0.60", "0.62")}
    assert mock_session.norlys_requests == 1
    # Saving Norlys's rate clears it, also after the reload.
    await set_surcharge(hass, runtime, "2026-10", "0.62")
    await runtime.surcharge_importer.async_recheck()
    assert _issue(hass, ISSUE_MISMATCH, config_entry) is None
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize(
    "html", [page(), page(unit="Tallene er i kr./kWh ekskl. moms")], ids=["good", "bad"]
)
async def test_turning_the_import_off_during_a_fetch_changes_nothing(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta, html: str
) -> None:
    runtime = await setup_entry(hass, config_entry)  # the import is off
    importer = runtime.surcharge_importer
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_fetch() -> str:
        started.set()
        await release.wait()
        return html

    importer._fetch = slow_fetch
    importer.set_enabled(True)
    await started.wait()
    importer.set_enabled(False)
    release.set()
    await _wait_attempts(hass, runtime, 1)
    assert await _surcharges(hass, runtime) == {}
    assert _issue(hass, ISSUE_FAILED, config_entry) is None
    assert importer.status.failures == 0
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_a_long_run_of_failures_keeps_a_daily_retry(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta
) -> None:
    runtime = await _setup_with_import(hass, config_entry, mock_session)
    status = runtime.surcharge_importer.status
    status.failures = 400  # more than a year of failed days
    status.last_attempt = dt_util.utcnow()
    assert runtime.surcharge_importer._seconds_until_due() == 24 * 3600
    status.failures = 0
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_removing_the_entry_removes_its_notices(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta
) -> None:
    runtime = await _setup_with_import(
        hass, config_entry, mock_session, page(heading="Energitillæg")
    )
    assert runtime.surcharge_importer.status.last_error == "page:heading_missing"
    assert _issue(hass, ISSUE_FAILED, config_entry) is not None
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    task = runtime.surcharge_task
    assert task is not None and task.done()
    await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass, ISSUE_FAILED, config_entry) is None


async def test_imported_rates_reach_the_month_calculation(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta
) -> None:
    from .helpers import november_payloads

    mock_session.add(*november_payloads())
    runtime = await _setup_with_import(hass, config_entry, mock_session)
    from custom_components.norlys_public_charging.history import month_detail

    detail = await hass.async_add_executor_job(
        lambda: month_detail(
            runtime.archive,
            "2026-11",
            tz=runtime.tz,
            now=dt_util.utcnow(),
            stale_after=timedelta(hours=3),
            offset=0,
            limit=10,
        )
    )
    month = detail["month"]
    assert month["surcharge_rate"] == "1.35"
    assert month["surcharge_origin"] == "norlys"
    assert month["surcharge_source"] == SOURCE_URL
    assert await hass.config_entries.async_unload(config_entry.entry_id)


def test_rates_listed_on_the_test_page_match_norlys() -> None:
    assert len(RATES_2026) == len(EXPECTED_2026) == 11
