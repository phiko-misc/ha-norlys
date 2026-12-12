"""Authenticated CSV export (no files are written to www/ or disk).

The panel asks the WebSocket API for a short-lived signed URL
(``async_sign_path``, bound to the user's refresh token) and opens it. The
view still requires authentication and an administrator, and the response
is marked ``no-store``.
"""

from __future__ import annotations

from functools import partial
from http import HTTPStatus

from aiohttp import web

from homeassistant.components.http import KEY_HASS, KEY_HASS_USER, HomeAssistantView
from homeassistant.config_entries import ConfigEntryState
from homeassistant.util import dt as dt_util

from .billing import is_valid_month
from .const import DOMAIN, EXPORT_URL_TEMPLATE
from .coordinator import NorlysConfigEntry
from .history import DIALECT_STANDARD, DIALECTS, export_csv


class NorlysExportView(HomeAssistantView):
    """GET /api/norlys_public_charging/export/{entry_id}?month=YYYY-MM&dialect=..."""

    url = EXPORT_URL_TEMPLATE
    name = f"api:{DOMAIN}:export"
    requires_auth = True

    async def get(self, request: web.Request, entry_id: str) -> web.Response:
        """Return the CSV file."""
        hass = request.app[KEY_HASS]
        user = request.get(KEY_HASS_USER)
        if user is None or not user.is_admin:
            return self.json_message("Administrator access required", HTTPStatus.FORBIDDEN)
        entry: NorlysConfigEntry | None = hass.config_entries.async_get_entry(entry_id)
        if (
            entry is None
            or entry.domain != DOMAIN
            or entry.state is not ConfigEntryState.LOADED
        ):
            return self.json_message("Unknown or unloaded entry", HTTPStatus.NOT_FOUND)
        month = request.query.get("month") or None
        if month is not None and not is_valid_month(month):
            return self.json_message("Invalid month", HTTPStatus.BAD_REQUEST)
        dialect = request.query.get("dialect") or DIALECT_STANDARD
        if dialect not in DIALECTS:
            return self.json_message("Invalid dialect", HTTPStatus.BAD_REQUEST)
        runtime = entry.runtime_data
        filename, body = await hass.async_add_executor_job(
            partial(
                export_csv,
                runtime.archive,
                tz=runtime.tz,
                now=dt_util.utcnow(),
                stale_after=runtime.coordinator.stale_after,
                month=month,
                dialect=dialect,
            )
        )
        return web.Response(
            body=body,
            content_type="text/csv",
            charset="utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )
