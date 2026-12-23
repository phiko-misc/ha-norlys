"""The panel tests in tests/panel use answers recorded from the real WebSocket API.

This test fails when the API changes, so that the panel is never tested against
answers that Home Assistant no longer sends. To record them again:

    UPDATE_PANEL_DATA=1 pytest tests/test_panel_data.py
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.typing import WebSocketGenerator

from custom_components.norlys_public_charging.const import DOMAIN

from .common import set_surcharge, setup_entry, wait_for_import
from .fake_monta import FakeMonta
from .helpers import november_payloads

pytestmark = pytest.mark.usefixtures("copenhagen")

DATA = Path(__file__).parent / "panel" / "data.json"


def _shape(value: Any) -> Any:
    """Keys only: the overview contains times that depend on the test run."""
    if isinstance(value, dict):
        return {key: _shape(item) for key, item in value.items()}
    return None


@pytest.fixture
async def loaded(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_session: FakeMonta,
    fast_limiter: None,
    freezer: FrozenDateTimeFactory,
) -> MockConfigEntry:
    """The November fixture imported; the clock is set before the client logs in."""
    freezer.move_to("2026-12-12T12:00:00+00:00")
    mock_session.add(*november_payloads())
    runtime = await setup_entry(hass, config_entry)
    await wait_for_import(hass, runtime, freezer)
    await set_surcharge(hass, runtime, "2026-11", "1.35")
    return config_entry


async def test_recorded_answers_match_the_api(
    hass: HomeAssistant, loaded: MockConfigEntry, hass_ws_client: WebSocketGenerator
) -> None:
    client = await hass_ws_client(hass)

    async def call(command: str, **params: Any) -> Any:
        await client.send_json_auto_id({"type": f"{DOMAIN}/{command}", **params})
        answer = await client.receive_json()
        assert answer["success"], answer
        return answer["result"]

    entry = {"entry_id": loaded.entry_id}
    actual = {
        "entries": await call("entries"),
        "overview": await call("overview", **entry),
        "months": await call("months", **entry),
        "sessions": await call("sessions", month="2026-11", **entry),
        "request_full_check": await call("request_full_check", **entry),
    }
    actual = json.loads(json.dumps(actual).replace(loaded.entry_id, "entry-1"))
    if os.environ.get("UPDATE_PANEL_DATA"):
        DATA.write_text(json.dumps(actual, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")

    recorded = json.loads(DATA.read_text(encoding="utf-8"))
    assert _shape(actual) == _shape(recorded)
    for key in ("entries", "months", "sessions"):
        assert actual[key] == recorded[key], key
