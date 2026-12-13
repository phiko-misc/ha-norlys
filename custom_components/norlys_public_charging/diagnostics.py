"""Diagnostics without secrets, tokens, account identifiers or charging locations."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .archive import Archive
from .const import CONF_ACCOUNT_KEY, CONF_CLIENT_ID, CONF_CLIENT_SECRET
from .coordinator import NorlysConfigEntry
from .history import serialize_month

TO_REDACT = {CONF_CLIENT_ID, CONF_CLIENT_SECRET, CONF_ACCOUNT_KEY}
# Session identifiers are left out of month summaries as well.
MONTH_KEYS_TO_DROP = {"quota_crossed_charge_id"}


def _archive_info(archive: Archive) -> dict[str, Any]:
    windows = archive.windows()
    job_counts = archive.job_counts()
    return {
        "schema_version": archive.schema_version(),
        "counts": archive.counts(),
        "windows_total": len(windows),
        "windows_verified_closed": sum(1 for row in windows.values() if row.verified_closed),
        "windows_with_unreadable_items": sum(
            1 for row in windows.values() if row.unreadable_items
        ),
        "jobs": job_counts,
        "terms_periods": len(archive.list_terms()),
        "surcharge_months": len(archive.list_surcharges()),
        "month_extras": len(archive.list_month_extras()),
    }


def _month(data: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in data.items() if key not in MONTH_KEYS_TO_DROP}


def _jsonable(value: Any) -> Any:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: NorlysConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    runtime = entry.runtime_data
    data = runtime.coordinator.data
    status = runtime.engine.status
    tokens = runtime.client.tokens
    now = dt_util.utcnow()
    archive_info = await hass.async_add_executor_job(_archive_info, runtime.archive)
    progress = {key: _jsonable(value) for key, value in asdict(data.progress).items()}
    return {
        "entry": {
            "version": entry.version,
            "minor_version": entry.minor_version,
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": dict(entry.options),
        },
        "time_zone": str(runtime.tz),
        "tokens": {
            "present": tokens is not None,
            "access_token_valid": tokens.access_valid(now) if tokens else False,
            "refresh_token_valid": tokens.refresh_valid(now) if tokens else False,
            "token_requests": runtime.client.token_requests,
            "refresh_requests": runtime.client.refresh_requests,
        },
        "rate_limiter": runtime.limiter.as_dict(),
        "sync": {
            "stale": data.stale,
            "last_success": _jsonable(data.last_success),
            "last_attempt": _jsonable(status.last_attempt),
            "last_error": status.last_error,
            "last_error_at": _jsonable(status.last_error_at),
            "rate_limited_until": _jsonable(status.rate_limited_until),
            "background_running": status.background_running,
            "background_busy": status.background_busy,
            "auth_failed": status.auth_failed,
            "last_background_error": status.last_background_error,
            "rolling_stats": dict(status.rolling_stats),
            "requests_rolling": status.requests_rolling,
            "requests_background": status.requests_background,
        },
        "import": progress,
        "surcharge_import": (
            runtime.surcharge_importer.status.as_dict()
            if runtime.surcharge_importer is not None
            else None
        ),
        "archive": archive_info,
        "current_month": _month(serialize_month(data.snapshot.current)),
        "previous_month": _month(serialize_month(data.snapshot.previous)),
    }
