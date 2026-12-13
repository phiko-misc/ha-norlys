"""Fixtures for the Norlys Charging tests."""

from __future__ import annotations

from collections.abc import Generator
from typing import Any
from unittest.mock import patch

from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.norlys_public_charging import ratelimit
from custom_components.norlys_public_charging.const import (
    CONF_ACCOUNT_KEY,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_ELIGIBILITY_CONFIRMED,
    CONF_INCLUDED_KWH,
    CONF_INITIAL_TERMS,
    CONF_PLAN_NAME,
    CONF_SUBSCRIPTION_DKK,
    CONF_SURCHARGE_IMPORT,
    CONF_VALID_FROM,
    DOMAIN,
)
from custom_components.norlys_public_charging.models import account_key_for

from .fake_monta import CLIENT_ID, CLIENT_SECRET, USER_ID, FakeMonta


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: Any) -> None:
    """Load the integration from custom_components."""


@pytest.fixture
async def copenhagen(hass: HomeAssistant) -> None:
    """Run Home Assistant in Danish time (the test harness defaults to US/Pacific)."""
    await hass.config.async_set_time_zone("Europe/Copenhagen")


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir: str) -> str:
    """Use a temporary config dir so archives are written to tmp_path."""
    return hass_tmp_config_dir


@pytest.fixture
def fake_monta() -> FakeMonta:
    """A fresh fake Monta Public API."""
    return FakeMonta()


@pytest.fixture
def mock_session(fake_monta: FakeMonta) -> Generator[FakeMonta]:
    """Route the integration's HTTP calls to the fake server."""
    with (
        patch(
            "custom_components.norlys_public_charging.async_get_clientsession",
            return_value=fake_monta,
        ),
        patch(
            "custom_components.norlys_public_charging.config_flow.async_get_clientsession",
            return_value=fake_monta,
        ),
    ):
        yield fake_monta


@pytest.fixture
def fast_limiter() -> Generator[None]:
    """A generous request budget so background jobs finish quickly in tests."""

    class FastLimiter(ratelimit.RateLimiter):
        # The account's limiter is reused across reloads: record the budget
        # the integration asks for, but keep the real limit generous.
        requested: int | None = None

        def set_max_requests(self, max_requests: int) -> None:
            self.requested = max_requests

        @property
        def max_requests(self) -> int:
            return self.requested if self.requested is not None else super().max_requests

    def factory(max_requests: int, **kwargs: Any) -> ratelimit.RateLimiter:
        return FastLimiter(600, **kwargs)

    with patch("custom_components.norlys_public_charging.RateLimiter", side_effect=factory):
        yield


def entry_data(
    *, user_id: int = USER_ID, valid_from: str = "2026-01", confirmed: bool = True
) -> dict[str, Any]:
    """Config entry data like the config flow creates it."""
    return {
        CONF_CLIENT_ID: CLIENT_ID,
        CONF_CLIENT_SECRET: CLIENT_SECRET,
        CONF_ACCOUNT_KEY: account_key_for(user_id),
        CONF_INITIAL_TERMS: {
            CONF_PLAN_NAME: "Oplad Ude 15",
            CONF_INCLUDED_KWH: "250",
            CONF_SUBSCRIPTION_DKK: "499",
            CONF_VALID_FROM: valid_from,
            CONF_ELIGIBILITY_CONFIRMED: confirmed,
        },
    }


@pytest.fixture
def config_entry() -> MockConfigEntry:
    """A config entry for the fake account."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="Norlys Charging",
        unique_id=account_key_for(USER_ID),
        data=entry_data(),
        # The import from norlys.dk is on by default; tests that cover it
        # turn it on themselves.
        options={CONF_SURCHARGE_IMPORT: False},
    )


@pytest.fixture(autouse=True)
def no_archive_io_in_event_loop(caplog: pytest.LogCaptureFixture) -> Generator[None]:
    """Fail if archive I/O was ever attempted in the event loop (it raises and logs)."""
    yield
    assert "Blocking archive I/O was called from the event loop" not in caplog.text
