"""Config flow, reauth, reconfigure and options flow."""

from __future__ import annotations

from collections.abc import Generator
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.norlys_public_charging import DATA_LIMITERS, archive_path
from custom_components.norlys_public_charging.archive import Archive
from custom_components.norlys_public_charging.const import (
    CONF_ACCOUNT_KEY,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_CONFIRM_PAST_MONTH,
    CONF_ELIGIBILITY_CONFIRMED,
    CONF_FEES_DKK,
    CONF_FULL_CHECK_DAYS,
    CONF_INCLUDED_KWH,
    CONF_INITIAL_TERMS,
    CONF_INVOICE_CONFIRMED,
    CONF_INVOICED_DKK,
    CONF_MONTH,
    CONF_PLAN_NAME,
    CONF_RATE,
    CONF_RATE_STATUS,
    CONF_REMOVE,
    CONF_REQUESTS_PER_MINUTE,
    CONF_SCAN_INTERVAL_MINUTES,
    CONF_STALE_AFTER_HOURS,
    CONF_SUBSCRIPTION_DKK,
    CONF_VALID_FROM,
    DOMAIN,
)
from custom_components.norlys_public_charging.models import account_key_for
from custom_components.norlys_public_charging.ratelimit import RateLimiter

from .common import setup_entry
from .fake_monta import CLIENT_ID, CLIENT_SECRET, USER_ID, FakeMonta, connection_error

pytestmark = pytest.mark.usefixtures("copenhagen")

CREDENTIALS = {CONF_CLIENT_ID: CLIENT_ID, CONF_CLIENT_SECRET: CLIENT_SECRET}
TERMS = {
    CONF_PLAN_NAME: "Oplad Ude 15",
    CONF_INCLUDED_KWH: "250",
    CONF_SUBSCRIPTION_DKK: "499",
    CONF_VALID_FROM: "2026-11",
    CONF_ELIGIBILITY_CONFIRMED: True,
}
DEC_12 = "2026-12-12T12:00:00+00:00"


@pytest.fixture
def no_setup() -> Generator[AsyncMock]:
    """Do not set the entry up after the flow (only the flow is under test)."""
    with (
        patch(
            "custom_components.norlys_public_charging.async_setup_entry", return_value=True
        ) as mock,
        patch(
            "custom_components.norlys_public_charging.async_unload_entry", return_value=True
        ),
    ):
        yield mock


async def _start(hass: HomeAssistant) -> dict:
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )


async def test_user_flow_creates_entry(
    hass: HomeAssistant, mock_session: FakeMonta, no_setup: AsyncMock
) -> None:
    result = await _start(hass)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CLIENT_ID: f"  {CLIENT_ID} ", CONF_CLIENT_SECRET: CLIENT_SECRET}
    )
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "terms"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], TERMS)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.unique_id == account_key_for(USER_ID)
    # The Monta user id itself is never stored, only its hash.
    assert str(USER_ID) not in str(entry.data)
    assert entry.data[CONF_CLIENT_ID] == CLIENT_ID  # whitespace stripped
    assert entry.data[CONF_ACCOUNT_KEY] == account_key_for(USER_ID)
    assert entry.data[CONF_INITIAL_TERMS][CONF_INCLUDED_KWH] == "250"
    assert entry.options[CONF_REQUESTS_PER_MINUTE] == 3
    # Validation used only the documented endpoints and one small charges page.
    assert mock_session.count("/auth/token") == 1
    # GET /auth/me is only needed when the token response lacks the user id.
    assert mock_session.count("/auth/me") <= 1
    assert [p for m, path, p in mock_session.requests if path == "/charges"] == [
        {"page": 0, "perPage": 1}
    ]
    assert no_setup.called


@pytest.mark.parametrize(
    ("setup_fake", "error"),
    [
        (lambda fake: setattr(fake, "client_secret", "other"), "invalid_auth"),
        (lambda fake: setattr(fake, "scopes", []), "missing_scope"),
        (lambda fake: fake.inject("/auth/token", exception=connection_error()), "cannot_connect"),
        (lambda fake: fake.inject("/auth/token", status=503, body={}), "cannot_connect"),
        (
            lambda fake: fake.inject(
                "/auth/token", status=429, body={"message": "slow"}, headers={"Retry-After": "30"}
            ),
            "rate_limited",
        ),
        (lambda fake: fake.inject("/charges", status=400, body={"message": "?"}), "unknown"),
    ],
)
async def test_user_flow_errors_then_recovers(
    hass: HomeAssistant, mock_session: FakeMonta, no_setup: AsyncMock, setup_fake, error: str
) -> None:
    original_secret = mock_session.client_secret
    setup_fake(mock_session)
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDENTIALS)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}
    # The client id is offered again, the secret is not echoed back.
    suggested = {
        str(key): (key.description or {}).get("suggested_value")
        for key in result["data_schema"].schema
    }
    assert suggested[CONF_CLIENT_ID] == CLIENT_ID
    assert suggested[CONF_CLIENT_SECRET] is None
    mock_session.client_secret = original_secret
    mock_session.scopes = ["charge-transactions"]
    mock_session.injected.clear()
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDENTIALS)
    assert result["step_id"] == "terms"


async def test_duplicate_account_is_refused(
    hass: HomeAssistant, mock_session: FakeMonta, no_setup: AsyncMock
) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id=account_key_for(USER_ID), data={}).add_to_hass(hass)
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDENTIALS)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_invalid_terms_are_rejected(
    hass: HomeAssistant, mock_session: FakeMonta, no_setup: AsyncMock
) -> None:
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDENTIALS)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {**TERMS, CONF_INCLUDED_KWH: "mange", CONF_SUBSCRIPTION_DKK: "-1", CONF_VALID_FROM: "11-2026"},
    )
    assert result["errors"] == {
        CONF_INCLUDED_KWH: "invalid_number",
        CONF_SUBSCRIPTION_DKK: "invalid_number",
        CONF_VALID_FROM: "invalid_month",
    }
    # A Danish decimal comma is accepted.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**TERMS, CONF_INCLUDED_KWH: "250,5"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_INITIAL_TERMS][CONF_INCLUDED_KWH] == "250.5"


async def test_existing_archive_is_reused_without_new_terms(
    hass: HomeAssistant, mock_session: FakeMonta, no_setup: AsyncMock
) -> None:
    key = account_key_for(USER_ID)
    path = archive_path(hass, key)

    def create() -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        archive = Archive(path, key)
        archive.open()
        archive.add_terms(
            valid_from="2026-01", plan_name="Oplad Ude 15", included_kwh=Decimal(250),
            subscription_dkk=Decimal(499), eligibility_confirmed=True, now=dt_util.utcnow(),
        )
        archive.close()

    await hass.async_add_executor_job(create)
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDENTIALS)
    assert result["step_id"] == "existing_archive"
    assert result["description_placeholders"] == {"sessions": "0"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert CONF_INITIAL_TERMS not in result["data"]


async def test_reauth_with_renewed_secret_keeps_entry(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    no_setup: AsyncMock,
) -> None:
    config_entry.add_to_hass(hass)
    result = await config_entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    mock_session.client_secret = "renewed-secret"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CLIENT_ID: CLIENT_ID, CONF_CLIENT_SECRET: "wrong"}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CLIENT_ID: CLIENT_ID, CONF_CLIENT_SECRET: "renewed-secret"}
    )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_successful"
    assert config_entry.data[CONF_CLIENT_SECRET] == "renewed-secret"
    # Same entry, same unique id: history and entity ids stay attached.
    assert config_entry.unique_id == account_key_for(USER_ID)
    assert config_entry.data[CONF_INITIAL_TERMS][CONF_INCLUDED_KWH] == "250"


async def test_reauth_respects_the_accounts_rate_limit_pause(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    no_setup: AsyncMock,
) -> None:
    config_entry.add_to_hass(hass)
    limiter = RateLimiter(3)
    hass.data[DATA_LIMITERS] = {config_entry.unique_id: limiter}
    limiter.pause(120)
    result = await config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDENTIALS)
    assert result["errors"] == {"base": "rate_limited"}
    assert mock_session.requests == []  # nothing was sent during Monta's pause

    # A new HTTP 429 during validation pauses the running entry's budget too.
    limiter = RateLimiter(3)
    hass.data[DATA_LIMITERS][config_entry.unique_id] = limiter
    mock_session.inject(
        "/auth/token", status=429, body={"message": "slow"}, headers={"Retry-After": "90"}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDENTIALS)
    assert result["errors"] == {"base": "rate_limited"}
    assert 0 < limiter.paused_for <= 90


async def test_reauth_with_other_account_is_refused(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    no_setup: AsyncMock,
) -> None:
    config_entry.add_to_hass(hass)
    result = await config_entry.start_reauth_flow(hass)
    mock_session.user_id = 9999
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDENTIALS)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "wrong_account"
    assert config_entry.data[CONF_CLIENT_SECRET] == CLIENT_SECRET


async def test_reconfigure_replaces_credentials_of_same_account(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    no_setup: AsyncMock,
) -> None:
    config_entry.add_to_hass(hass)
    result = await config_entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"
    mock_session.client_id = "new-app"
    mock_session.client_secret = "new-secret"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CLIENT_ID: "new-app", CONF_CLIENT_SECRET: "new-secret"}
    )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    assert config_entry.data[CONF_CLIENT_ID] == "new-app"

    result = await config_entry.start_reconfigure_flow(hass)
    mock_session.user_id = 9999
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CLIENT_ID: "new-app", CONF_CLIENT_SECRET: "new-secret"}
    )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "wrong_account"


# -- options flow (needs a loaded entry) -----------------------------------------------------


async def _options(hass: HomeAssistant, entry: MockConfigEntry, step: str) -> dict:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": step}
    )


async def test_options_abort_when_not_loaded(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    config_entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "not_loaded"


async def test_options_terms_need_confirmation_for_past_months(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None, freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(DEC_12)
    runtime = await setup_entry(hass, config_entry)
    result = await _options(hass, config_entry, "terms")
    assert result["step_id"] == "terms"
    assert "2026-01" in result["description_placeholders"]["periods"]
    new_terms = {**TERMS, CONF_PLAN_NAME: "Oplad Ude 25", CONF_INCLUDED_KWH: "400",
                 CONF_SUBSCRIPTION_DKK: "699", CONF_VALID_FROM: "2026-11"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**new_terms, CONF_CONFIRM_PAST_MONTH: False}
    )
    assert result["errors"] == {CONF_CONFIRM_PAST_MONTH: "confirm_past_month"}
    terms = await hass.async_add_executor_job(runtime.archive.list_terms)
    assert len(terms) == 1  # nothing stored without confirmation

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**new_terms, CONF_VALID_FROM: "2027-01", CONF_CONFIRM_PAST_MONTH: False}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    terms = await hass.async_add_executor_job(runtime.archive.list_terms)
    assert [(t.valid_from, t.valid_to) for t in terms] == [("2026-01", "2026-12"), ("2027-01", None)]
    assert config_entry.runtime_data is runtime  # no reload
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_options_surcharge_set_and_remove(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None, freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(DEC_12)
    runtime = await setup_entry(hass, config_entry)
    result = await _options(hass, config_entry, "surcharge")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_MONTH: "2026-12", CONF_RATE: "abc", CONF_RATE_STATUS: "budget", CONF_REMOVE: False},
    )
    assert result["errors"] == {CONF_RATE: "invalid_number"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_MONTH: "2026-12", CONF_RATE: "1,40", CONF_RATE_STATUS: "budget", CONF_REMOVE: False},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    surcharges = await hass.async_add_executor_job(runtime.archive.list_surcharges)
    assert surcharges["2026-12"].rate_dkk_per_kwh == Decimal("1.40")
    assert surcharges["2026-12"].status == "budget"
    assert runtime.coordinator.data.snapshot.current.surcharge.status == "budget"

    result = await _options(hass, config_entry, "surcharge")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_MONTH: "2026-12", CONF_RATE_STATUS: "published", CONF_REMOVE: True},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    surcharges = await hass.async_add_executor_job(runtime.archive.list_surcharges)
    assert "2026-12" not in surcharges
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_options_month_extras(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None, freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(DEC_12)
    runtime = await setup_entry(hass, config_entry)
    result = await _options(hass, config_entry, "month_extras")
    base = {CONF_MONTH: "2026-11", CONF_REMOVE: False}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**base, CONF_INVOICE_CONFIRMED: True}
    )
    assert result["errors"] == {CONF_INVOICED_DKK: "invoice_amount_required"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**base, CONF_INVOICE_CONFIRMED: False}
    )
    assert result["errors"] == {"base": "nothing_to_store"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {**base, CONF_FEES_DKK: "0", CONF_INVOICED_DKK: "1650,87", CONF_INVOICE_CONFIRMED: True},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    extras = await hass.async_add_executor_job(runtime.archive.list_month_extras)
    assert extras["2026-11"].invoiced_dkk == Decimal("1650.87")
    assert extras["2026-11"].fees_dkk == Decimal(0)
    assert extras["2026-11"].invoice_confirmed
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_options_sync_settings_apply_live(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_session: FakeMonta,
    fast_limiter: None, freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(DEC_12)
    runtime = await setup_entry(hass, config_entry)
    result = await _options(hass, config_entry, "sync")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_SCAN_INTERVAL_MINUTES: 20.0,
            CONF_REQUESTS_PER_MINUTE: 4.0,
            CONF_STALE_AFTER_HOURS: 6.0,
            CONF_FULL_CHECK_DAYS: 14.0,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert config_entry.options[CONF_REQUESTS_PER_MINUTE] == 4
    assert runtime.limiter.max_requests == 4
    assert runtime.engine.full_check_days == 14
    assert config_entry.state is ConfigEntryState.LOADED
    assert await hass.config_entries.async_unload(config_entry.entry_id)
