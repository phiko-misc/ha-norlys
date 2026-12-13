"""WebSocket API for the history panel (administrators only).

Every response is bounded: at most 12 months or 50 sessions. Every command
names one config entry; data of other entries is never returned.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta
from functools import partial
from typing import Any
from urllib.parse import urlencode

from homeassistant.components import websocket_api
from homeassistant.components.http.auth import async_sign_path
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util
import voluptuous as vol

from .archive import Archive
from .billing import MONTH_RE
from .const import (
    DOMAIN,
    EXPORT_SIGN_SECONDS,
    EXPORT_URL_TEMPLATE,
    MAX_MONTHS_PAGE_SIZE,
    MAX_SESSIONS_PAGE_SIZE,
)
from .coordinator import NorlysConfigEntry, NorlysRuntime
from .history import DIALECT_STANDARD, DIALECTS, dec, list_months, month_detail, serialize_month

PREFIX = DOMAIN
ERR_NOT_LOADED = "not_loaded"

MONTH = vol.All(str, vol.Match(MONTH_RE))
ENTRY_ID = vol.All(str, vol.Length(min=1, max=64))


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


@callback
def _runtime(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> NorlysRuntime | None:
    entry: NorlysConfigEntry | None = hass.config_entries.async_get_entry(msg["entry_id"])
    if entry is None or entry.domain != DOMAIN:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "Unknown entry")
        return None
    if entry.state is not ConfigEntryState.LOADED:
        connection.send_error(msg["id"], ERR_NOT_LOADED, "Entry is not loaded")
        return None
    return entry.runtime_data


@callback
def async_register_websocket_commands(hass: HomeAssistant) -> None:
    """Register all commands."""
    for command in (
        ws_entries,
        ws_overview,
        ws_months,
        ws_sessions,
        ws_set_session_coverage,
        ws_export_url,
        ws_request_full_check,
    ):
        websocket_api.async_register_command(hass, command)


@websocket_api.websocket_command({vol.Required("type"): f"{PREFIX}/entries"})
@websocket_api.require_admin
@callback
def ws_entries(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """List the integration's config entries."""
    entries = [
        {
            "entry_id": entry.entry_id,
            "title": entry.title,
            "loaded": entry.state is ConfigEntryState.LOADED,
            "time_zone": str(entry.runtime_data.tz)
            if entry.state is ConfigEntryState.LOADED
            else None,
        }
        for entry in hass.config_entries.async_entries(DOMAIN)
    ]
    connection.send_result(msg["id"], {"entries": entries})


def _settings(archive: Archive) -> dict[str, Any]:
    """Billing settings for display (blocking)."""
    return {
        "terms": [
            {
                "term_id": term.term_id,
                "valid_from": term.valid_from,
                "valid_to": term.valid_to,
                "plan_name": term.plan_name,
                "included_kwh": dec(term.included_kwh),
                "subscription_dkk": dec(term.subscription_dkk),
                "monthly_fees_dkk": dec(term.monthly_fees_dkk),
                "eligibility_confirmed": term.eligibility_confirmed,
                "note": term.note,
            }
            for term in archive.list_terms()
        ],
        "surcharges": [
            {
                "month": item.month,
                "rate_dkk_per_kwh": dec(item.rate_dkk_per_kwh),
                "status": item.status,
                "source": item.source,
                "origin": item.origin,
            }
            for item in sorted(archive.list_surcharges().values(), key=lambda s: s.month)[-24:]
        ],
        "month_extras": [
            {
                "month": item.month,
                "fees_dkk": dec(item.fees_dkk),
                "invoiced_dkk": dec(item.invoiced_dkk),
                "invoice_confirmed": item.invoice_confirmed,
                "note": item.note,
            }
            for item in sorted(archive.list_month_extras().values(), key=lambda s: s.month)[
                -24:
            ]
        ],
        "audit": [
            {
                "changed_at": _iso(item.changed_at),
                "kind": item.kind,
                "item_key": item.item_key,
                "old_value": item.old_value,
                "new_value": item.new_value,
            }
            for item in archive.audit_entries(20)
        ],
    }


@websocket_api.websocket_command(
    {vol.Required("type"): f"{PREFIX}/overview", vol.Required("entry_id"): ENTRY_ID}
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_overview(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Current state of one account: months, sync and import progress, settings."""
    runtime = _runtime(hass, connection, msg)
    if runtime is None:
        return
    data = runtime.coordinator.data
    status = runtime.engine.status
    settings = await hass.async_add_executor_job(_settings, runtime.archive)
    progress = asdict(data.progress)
    for key in ("completed_at", "full_check_last", "full_check_retry_at"):
        progress[key] = _iso(progress[key])
    connection.send_result(
        msg["id"],
        {
            "time_zone": str(runtime.tz),
            "generated_at": _iso(data.snapshot.generated_at),
            "current": serialize_month(data.snapshot.current),
            "previous": serialize_month(data.snapshot.previous),
            "active_charges": data.snapshot.active_charges,
            "unplaced_charges": data.snapshot.unplaced_charges,
            "sync": {
                "stale": data.stale,
                "last_success": _iso(data.last_success),
                "last_error": status.last_error,
                "last_error_at": _iso(status.last_error_at),
                "rate_limited_until": _iso(status.rate_limited_until),
                "background_running": status.background_running,
                "auth_failed": status.auth_failed,
            },
            "progress": progress,
            "settings": settings,
            "limits": {
                "months_page": MAX_MONTHS_PAGE_SIZE,
                "sessions_page": MAX_SESSIONS_PAGE_SIZE,
            },
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{PREFIX}/months",
        vol.Required("entry_id"): ENTRY_ID,
        vol.Optional("offset", default=0): vol.All(int, vol.Range(min=0, max=100000)),
        vol.Optional("limit", default=MAX_MONTHS_PAGE_SIZE): vol.All(
            int, vol.Range(min=1, max=MAX_MONTHS_PAGE_SIZE)
        ),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_months(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """A page of month summaries (newest first, at most 12)."""
    runtime = _runtime(hass, connection, msg)
    if runtime is None:
        return
    result = await hass.async_add_executor_job(
        partial(
            list_months,
            runtime.archive,
            tz=runtime.tz,
            now=dt_util.utcnow(),
            stale_after=runtime.coordinator.stale_after,
            offset=msg["offset"],
            limit=msg["limit"],
        )
    )
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{PREFIX}/sessions",
        vol.Required("entry_id"): ENTRY_ID,
        vol.Required("month"): MONTH,
        vol.Optional("offset", default=0): vol.All(int, vol.Range(min=0, max=100000)),
        vol.Optional("limit", default=MAX_SESSIONS_PAGE_SIZE): vol.All(
            int, vol.Range(min=1, max=MAX_SESSIONS_PAGE_SIZE)
        ),
        vol.Optional("newest_first", default=True): bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_sessions(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """One month with a page of its sessions (at most 50)."""
    runtime = _runtime(hass, connection, msg)
    if runtime is None:
        return
    result = await hass.async_add_executor_job(
        partial(
            month_detail,
            runtime.archive,
            msg["month"],
            tz=runtime.tz,
            now=dt_util.utcnow(),
            stale_after=runtime.coordinator.stale_after,
            offset=msg["offset"],
            limit=msg["limit"],
            newest_first=msg["newest_first"],
        )
    )
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{PREFIX}/set_session_coverage",
        vol.Required("entry_id"): ENTRY_ID,
        vol.Required("charge_id"): vol.All(int, vol.Range(min=1)),
        vol.Required("covered"): vol.Any(None, bool),
        vol.Optional("note"): vol.Any(None, vol.All(str, vol.Length(max=200))),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_set_session_coverage(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Mark a session as (not) covered by the package, or reset to automatic."""
    runtime = _runtime(hass, connection, msg)
    if runtime is None:
        return
    note = (msg.get("note") or "").strip() or None
    changed = await hass.async_add_executor_job(
        runtime.archive.set_coverage,
        msg["charge_id"],
        msg["covered"],
        note,
        dt_util.utcnow(),
    )
    if not changed:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "Unknown session")
        return
    await runtime.coordinator.async_publish_now()
    connection.send_result(msg["id"], {"ok": True})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{PREFIX}/export_url",
        vol.Required("entry_id"): ENTRY_ID,
        vol.Optional("month"): vol.Any(None, MONTH),
        vol.Optional("dialect", default=DIALECT_STANDARD): vol.In(DIALECTS),
    }
)
@websocket_api.require_admin
@callback
def ws_export_url(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Return a short-lived signed URL for the CSV export."""
    if _runtime(hass, connection, msg) is None:
        return
    query: dict[str, str] = {"dialect": msg["dialect"]}
    if msg.get("month"):
        query["month"] = msg["month"]
    path = EXPORT_URL_TEMPLATE.format(entry_id=msg["entry_id"]) + "?" + urlencode(query)
    url = async_sign_path(
        hass,
        path,
        timedelta(seconds=EXPORT_SIGN_SECONDS),
        refresh_token_id=connection.refresh_token_id,
    )
    connection.send_result(msg["id"], {"url": url})


@websocket_api.websocket_command(
    {vol.Required("type"): f"{PREFIX}/request_full_check", vol.Required("entry_id"): ENTRY_ID}
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_request_full_check(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Request a full check of the archive (runs in the background)."""
    runtime = _runtime(hass, connection, msg)
    if runtime is None:
        return
    accepted = await runtime.engine.async_request_full_check()
    runtime.coordinator.async_schedule_publish()
    # accepted is False when a full check is already running (it covers this).
    connection.send_result(msg["id"], {"ok": True, "accepted": accepted})
