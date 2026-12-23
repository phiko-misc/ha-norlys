"""The package usage blueprint, run by Home Assistant's own automation engine."""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components import automation
from homeassistant.components.blueprint import models
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CoreState, HomeAssistant, State
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.template import Template
from homeassistant.setup import async_setup_component
from homeassistant.util import yaml as yaml_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockModule,
    mock_integration,
    mock_platform,
    mock_restore_cache,
)
import voluptuous as vol

from .common import entity_id, setup_entry, wait_for_import
from .fake_monta import FakeMonta
from .helpers import november_payloads

pytestmark = pytest.mark.usefixtures("copenhagen")

BLUEPRINT = (
    Path(__file__).parent.parent
    / "blueprints/automation/norlys_public_charging/package_usage.yaml"
)
PATH = "norlys_public_charging/package_usage.yaml"
SENSOR = "sensor.package_kwh_remaining"
AUTOMATION = "automation.package"
# The fields of the mobile app's notify action. The real integration needs
# packages that are not part of the test requirements.
NOTIFY_SCHEMA = cv.DEVICE_ACTION_BASE_SCHEMA.extend(
    {
        vol.Required("type"): "notify",
        vol.Required("message"): cv.template,
        vol.Optional("title"): cv.template,
        vol.Optional("data"): cv.template_complex,
    }
)


def _phone(hass: HomeAssistant) -> str:
    """Id of a device that belongs to the mobile app."""
    entry = hass.config_entries.async_entry_for_domain_unique_id("mobile_app", "phone")
    if entry is None:
        entry = MockConfigEntry(domain="mobile_app", unique_id="phone")
        entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("mobile_app", "phone")}
    )
    return device.id


@pytest.fixture
def sent(hass: HomeAssistant) -> Iterator[list[tuple[str, str]]]:
    """Title and message of every notification, rendered like the mobile app does."""
    messages: list[tuple[str, str]] = []

    async def notify(hass, config, variables, context) -> None:
        def text(key: str) -> str:
            value = config[key]
            if isinstance(value, Template):
                return value.async_render(variables, parse_result=False)
            return value

        assert config["device_id"] == _phone(hass)
        messages.append((text("title"), text("message")))

    load = models.DomainBlueprints._load_blueprint

    def load_blueprint(self: models.DomainBlueprints, path: str) -> models.Blueprint:
        if path != PATH:
            return load(self, path)
        return models.Blueprint(
            yaml_util.load_yaml_dict(BLUEPRINT),
            expected_domain=self.domain,
            path=path,
            schema=automation.config.AUTOMATION_BLUEPRINT_SCHEMA,
        )

    mock_integration(hass, MockModule("mobile_app"))
    mock_platform(
        hass,
        "mobile_app.device_action",
        Mock(
            spec_set=["ACTION_SCHEMA", "async_call_action_from_config"],
            ACTION_SCHEMA=NOTIFY_SCHEMA,
            async_call_action_from_config=notify,
        ),
    )
    with patch.object(models.DomainBlueprints, "_load_blueprint", load_blueprint):
        yield messages


async def _automation(hass: HomeAssistant, sensor: str = SENSOR, **inputs: object) -> None:
    config = {
        "alias": "package",
        "use_blueprint": {
            "path": PATH,
            "input": {"package_remaining": sensor, "notify_device": _phone(hass), **inputs},
        },
    }
    assert await async_setup_component(hass, "automation", {"automation": config})
    await hass.async_block_till_done()
    state = hass.states.get(AUTOMATION)
    assert state is not None and state.state == "on"


async def _set(hass: HomeAssistant, remaining: str, included: str | None = "250") -> None:
    hass.states.async_set(SENSOR, remaining, {"included_kwh": included})
    await hass.async_block_till_done()


async def test_notifies_once_when_the_limit_is_reached(
    hass: HomeAssistant, sent: list[tuple[str, str]]
) -> None:
    await _set(hass, "250")
    await _automation(hass)
    await _set(hass, "50.01")
    assert sent == []
    await _set(hass, "50")
    assert sent == [
        ("Norlys Charging", "80 % of this month's charging package is used (200.0 of 250.0 kWh).")
    ]
    # More charging and a correction below and above the limit: still one message.
    for value in ("20", "120", "10", "0"):
        await _set(hass, value)
    assert len(sent) == 1


async def test_full_package_needs_the_last_kwh(
    hass: HomeAssistant, sent: list[tuple[str, str]]
) -> None:
    await _set(hass, "250")
    await _automation(hass, limit=100, message_text="{{ used_percent }}/{{ remaining_kwh }}")
    await _set(hass, "0.4")
    assert sent == []
    await _set(hass, "0")
    assert sent == [("Norlys Charging", "100/0.0")]


async def test_a_new_month_notifies_again(
    hass: HomeAssistant, sent: list[tuple[str, str]], freezer: FrozenDateTimeFactory
) -> None:
    # 00:30 on 1 November in Copenhagen is still October in UTC.
    freezer.move_to("2026-10-31T23:30:00+00:00")
    await _set(hass, "250")
    await _automation(hass)
    await _set(hass, "0")
    freezer.move_to("2026-11-30T22:30:00+00:00")
    await _set(hass, "1")
    assert len(sent) == 1
    freezer.move_to("2026-11-30T23:30:00+00:00")
    await _set(hass, "250")
    assert len(sent) == 1
    await _set(hass, "40")
    assert len(sent) == 2


@pytest.mark.parametrize(
    ("remaining", "included"),
    [
        (STATE_UNKNOWN, "250"),
        (STATE_UNAVAILABLE, None),
        ("0", None),
        ("0", "0"),
        ("0", "nan"),
    ],
)
async def test_unknown_usage_never_notifies(
    hass: HomeAssistant, sent: list[tuple[str, str]], remaining: str, included: str | None
) -> None:
    await _set(hass, "250")
    await _automation(hass)
    await _set(hass, remaining, included)
    assert sent == []


@pytest.mark.parametrize(("last", "expected"), [("2026-11-10", 0), ("2026-10-10", 1)])
async def test_restart(
    hass: HomeAssistant,
    sent: list[tuple[str, str]],
    freezer: FrozenDateTimeFactory,
    last: str,
    expected: int,
) -> None:
    """A limit passed before the start is caught, but never reported twice."""
    freezer.move_to("2026-11-15T12:00:00+00:00")
    mock_restore_cache(
        hass, [State(AUTOMATION, "on", {"last_triggered": f"{last}T12:00:00+00:00"})]
    )
    hass.set_state(CoreState.not_running)
    await _set(hass, "10")
    await _automation(hass)
    assert sent == []
    await hass.async_start()
    await hass.async_block_till_done()
    assert len(sent) == expected
    await _set(hass, STATE_UNAVAILABLE, None)
    await _set(hass, "10")
    assert len(sent) == expected


async def test_extra_actions_run(hass: HomeAssistant, sent: list[tuple[str, str]]) -> None:
    events: list[object] = []
    hass.bus.async_listen("package_used", events.append)
    await _set(hass, "250")
    await _automation(hass, extra_actions=[{"event": "package_used"}])
    await _set(hass, "0")
    assert (len(sent), len(events)) == (1, 1)


async def test_works_with_the_real_sensor(
    hass: HomeAssistant,
    sent: list[tuple[str, str]],
    config_entry: MockConfigEntry,
    mock_session: FakeMonta,
    fast_limiter: None,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to("2026-11-30T22:30:00+00:00")
    mock_session.add(*november_payloads())
    sensor = "sensor.norlys_charging_package_kwh_remaining"
    await _automation(hass, sensor, limit=100)
    runtime = await setup_entry(hass, config_entry)
    assert entity_id(hass, "sensor", config_entry, "package_remaining") == sensor
    await wait_for_import(hass, runtime, freezer)
    state = hass.states.get(sensor)
    assert Decimal(state.state) == 0 and state.attributes["included_kwh"] == "250"
    assert [message for _, message in sent] == [
        "100 % of this month's charging package is used (250.0 of 250.0 kWh)."
    ]
