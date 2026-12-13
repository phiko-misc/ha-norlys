"""History WebSocket API and the authenticated CSV export."""

from __future__ import annotations

import csv
import io

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.typing import (
    ClientSessionGenerator,
    WebSocketGenerator,
)

from custom_components.norlys_public_charging.const import DOMAIN

from .common import set_surcharge, setup_entry, wait_for_import
from .fake_monta import FakeMonta
from .helpers import november_payloads

pytestmark = pytest.mark.usefixtures("copenhagen")

DEC_12 = "2026-12-12T12:00:00+00:00"
SESSION_KEYS = {
    "id", "created_at", "started_at", "stopped_at", "updated_at", "duration_seconds",
    "consumed_kwh", "price", "currency", "state", "stop_reason", "covered", "coverage_note",
    "missing_since", "revisions", "allocation",
}


@pytest.fixture
async def loaded(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_session: FakeMonta,
    fast_limiter: None,
    freezer: FrozenDateTimeFactory,
) -> MockConfigEntry:
    """A loaded entry with the November fixture imported and the surcharge set."""
    freezer.move_to(DEC_12)
    mock_session.add(*november_payloads())
    runtime = await setup_entry(hass, config_entry)
    await wait_for_import(hass, runtime, freezer)
    await set_surcharge(hass, runtime, "2026-11", "1.35")
    return config_entry


async def _call(client, **msg) -> dict:
    await client.send_json_auto_id(msg)
    return await client.receive_json()


async def test_months_and_sessions_are_bounded(
    hass: HomeAssistant, loaded: MockConfigEntry, hass_ws_client: WebSocketGenerator
) -> None:
    client = await hass_ws_client(hass)
    entry_id = loaded.entry_id

    result = await _call(client, type=f"{DOMAIN}/entries")
    assert result["success"]
    assert result["result"]["entries"][0]["entry_id"] == entry_id
    assert result["result"]["entries"][0]["time_zone"] == "Europe/Copenhagen"

    result = await _call(client, type=f"{DOMAIN}/months", entry_id=entry_id, limit=13)
    assert not result["success"] and result["error"]["code"] == "invalid_format"
    result = await _call(client, type=f"{DOMAIN}/months", entry_id=entry_id)
    months = result["result"]
    assert months["total"] == 2 and months["limit"] == 12
    assert [m["month"] for m in months["months"]] == ["2026-12", "2026-11"]
    november = months["months"][1]
    assert november["total_estimate_dkk"] == "1650.87"
    assert november["extra_cost_dkk"] == "1151.87"
    assert november["recorded_price_dkk"] == "1692.30"
    assert november["energy_kwh"] == "482.72"
    assert november["status"] == "ok"

    result = await _call(
        client, type=f"{DOMAIN}/sessions", entry_id=entry_id, month="2026-11", limit=51
    )
    assert not result["success"] and result["error"]["code"] == "invalid_format"
    result = await _call(
        client, type=f"{DOMAIN}/sessions", entry_id=entry_id, month="2026-13"
    )
    assert not result["success"]
    result = await _call(client, type=f"{DOMAIN}/sessions", entry_id=entry_id, month="2026-11")
    detail = result["result"]
    assert detail["total_sessions"] == 29 and len(detail["sessions"]) == 29
    assert detail["next_month"] == "2026-12" and detail["previous_month"] == "2026-10"
    assert set(detail["sessions"][0]) == SESSION_KEYS
    stops = [s["stopped_at"] for s in detail["sessions"]]
    assert stops == sorted(stops, reverse=True)
    result = await _call(
        client, type=f"{DOMAIN}/sessions", entry_id=entry_id, month="2026-11",
        offset=20, limit=10, newest_first=False,
    )
    assert len(result["result"]["sessions"]) == 9

    result = await _call(client, type=f"{DOMAIN}/overview", entry_id=entry_id)
    overview = result["result"]
    assert overview["previous"]["total_estimate_dkk"] == "1650.87"
    assert overview["settings"]["terms"][0]["included_kwh"] == "250"
    assert overview["settings"]["surcharges"][0]["status"] == "published"
    assert overview["limits"] == {"months_page": 12, "sessions_page": 50}
    assert overview["unplaced_charges"] == 0  # every fixture charge has a month

    result = await _call(client, type=f"{DOMAIN}/overview", entry_id="does-not-exist")
    assert result["error"]["code"] == "not_found"
    assert await hass.config_entries.async_unload(entry_id)


async def test_session_coverage_override_and_audit(
    hass: HomeAssistant, loaded: MockConfigEntry, hass_ws_client: WebSocketGenerator
) -> None:
    client = await hass_ws_client(hass)
    entry_id = loaded.entry_id
    # The oldest session of the month used package kWh.
    detail = (await _call(
        client, type=f"{DOMAIN}/sessions", entry_id=entry_id, month="2026-11", limit=1,
        newest_first=False,
    ))["result"]
    session = detail["sessions"][0]
    assert session["allocation"]["status"] == "included"
    charge_id = session["id"]

    result = await _call(
        client, type=f"{DOMAIN}/set_session_coverage", entry_id=entry_id,
        charge_id=charge_id, covered=False, note="Fremmed ladestander",
    )
    assert result["success"]
    months = (await _call(client, type=f"{DOMAIN}/months", entry_id=entry_id))["result"]
    november = months["months"][1]
    assert november["not_covered_count"] == 1
    # Its whole recorded price becomes extra cost and the package moves to later sessions.
    assert november["not_covered_cost_dkk"] == session["price"]
    assert november["total_estimate_dkk"] != "1650.87"

    result = await _call(
        client, type=f"{DOMAIN}/set_session_coverage", entry_id=entry_id,
        charge_id=charge_id, covered=None,
    )
    assert result["success"]
    months = (await _call(client, type=f"{DOMAIN}/months", entry_id=entry_id))["result"]
    assert months["months"][1]["total_estimate_dkk"] == "1650.87"

    overview = (await _call(client, type=f"{DOMAIN}/overview", entry_id=entry_id))["result"]
    kinds = [item["kind"] for item in overview["settings"]["audit"]]
    assert kinds.count("session_coverage") == 2

    result = await _call(
        client, type=f"{DOMAIN}/set_session_coverage", entry_id=entry_id,
        charge_id=123, covered=True,
    )
    assert result["error"]["code"] == "not_found"
    assert await hass.config_entries.async_unload(entry_id)


async def test_non_admin_is_refused(
    hass: HomeAssistant,
    loaded: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
    hass_read_only_access_token: str,
) -> None:
    client = await hass_ws_client(hass, hass_read_only_access_token)
    for msg in (
        {"type": f"{DOMAIN}/entries"},
        {"type": f"{DOMAIN}/overview", "entry_id": loaded.entry_id},
        {"type": f"{DOMAIN}/sessions", "entry_id": loaded.entry_id, "month": "2026-11"},
        {"type": f"{DOMAIN}/export_url", "entry_id": loaded.entry_id},
    ):
        result = await _call(client, **msg)
        assert not result["success"]
        assert result["error"]["code"] == "unauthorized"
    assert await hass.config_entries.async_unload(loaded.entry_id)


async def test_csv_export_via_signed_url(
    hass: HomeAssistant,
    loaded: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    client = await hass_ws_client(hass)
    entry_id = loaded.entry_id
    detail = (await _call(
        client, type=f"{DOMAIN}/sessions", entry_id=entry_id, month="2026-11", limit=1
    ))["result"]
    charge_id = detail["sessions"][0]["id"]
    # A note that a spreadsheet would execute as a formula.
    await _call(
        client, type=f"{DOMAIN}/set_session_coverage", entry_id=entry_id,
        charge_id=charge_id, covered=True, note="=HYPERLINK(\"http://x\")",
    )

    http = await hass_client_no_auth()
    unsigned = await http.get(f"/api/{DOMAIN}/export/{entry_id}?month=2026-11")
    assert unsigned.status == 401

    url = (await _call(
        client, type=f"{DOMAIN}/export_url", entry_id=entry_id, month="2026-11"
    ))["result"]["url"]
    assert "authSig=" in url
    response = await http.get(url)
    assert response.status == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert "norlys_opladning_2026-11.csv" in response.headers["Content-Disposition"]
    rows = list(csv.reader(io.StringIO(await response.text())))
    assert rows[0][0] == "charge_id" and len(rows) == 30
    header = rows[0]
    by_id = {row[0]: dict(zip(header, row, strict=True)) for row in rows[1:]}
    assert by_id[str(charge_id)]["coverage_note"].startswith("'=")
    assert not any("charge_point" in column or "address" in column for column in header)
    # The signed URL is bound to its query: changing the month invalidates it.
    tampered = await http.get(url.replace("2026-11", "2026-10"))
    assert tampered.status == 401

    url = (await _call(
        client, type=f"{DOMAIN}/export_url", entry_id=entry_id, dialect="danish"
    ))["result"]["url"]
    response = await http.get(url)
    body = await response.read()
    assert body.startswith("﻿".encode())
    text = body.decode("utf-8-sig")
    assert text.splitlines()[0].startswith("charge_id;billing_month;")
    assert len(text.splitlines()) == 30  # all months: 29 sessions + header

    result = await _call(client, type=f"{DOMAIN}/export_url", entry_id=entry_id, dialect="xlsx")
    assert result["error"]["code"] == "invalid_format"
    assert await hass.config_entries.async_unload(entry_id)


async def test_csv_export_refuses_non_admin_and_bad_input(
    hass: HomeAssistant,
    loaded: MockConfigEntry,
    hass_client: ClientSessionGenerator,
    hass_read_only_access_token: str,
) -> None:
    admin = await hass_client()
    response = await admin.get(f"/api/{DOMAIN}/export/{loaded.entry_id}?month=2026-1")
    assert response.status == 400
    response = await admin.get(f"/api/{DOMAIN}/export/{loaded.entry_id}?dialect=x")
    assert response.status == 400
    response = await admin.get(f"/api/{DOMAIN}/export/unknown")
    assert response.status == 404
    response = await admin.get(f"/api/{DOMAIN}/export/{loaded.entry_id}?month=2026-11")
    assert response.status == 200

    reader = await hass_client(hass_read_only_access_token)
    response = await reader.get(f"/api/{DOMAIN}/export/{loaded.entry_id}?month=2026-11")
    assert response.status == 403
    assert await hass.config_entries.async_unload(loaded.entry_id)
    response = await admin.get(f"/api/{DOMAIN}/export/{loaded.entry_id}?month=2026-11")
    assert response.status == 404


async def test_months_at_the_edges_of_the_accepted_range(
    hass: HomeAssistant, loaded: MockConfigEntry, hass_ws_client: WebSocketGenerator,
    hass_client: ClientSessionGenerator,
) -> None:
    client = await hass_ws_client(hass)
    admin = await hass_client()
    for month in ("2000-01", "2099-12"):
        result = await _call(
            client, type=f"{DOMAIN}/sessions", entry_id=loaded.entry_id, month=month
        )
        assert result["success"], result
        assert result["result"]["total_sessions"] == 0
        response = await admin.get(f"/api/{DOMAIN}/export/{loaded.entry_id}?month={month}")
        assert response.status == 200
    first = (await _call(
        client, type=f"{DOMAIN}/sessions", entry_id=loaded.entry_id, month="2000-01"
    ))["result"]
    assert first["previous_month"] is None  # nothing before 2000 can be opened
    result = await _call(client, type=f"{DOMAIN}/sessions", entry_id=loaded.entry_id, month="2100-01")
    assert not result["success"]
    assert await hass.config_entries.async_unload(loaded.entry_id)
