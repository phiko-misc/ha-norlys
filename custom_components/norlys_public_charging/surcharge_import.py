"""Import the monthly energy surcharge published on norlys.dk.

Once a day (and right away when the option is turned on) the public page is
fetched, read strictly (see :mod:`.norlys_page`) and the rates are stored:

* a month without a rate, a budget estimate and a rate imported earlier get
  Norlys's published rate;
* a rate the user entered as published is never changed; if it differs from
  Norlys's, a repair issue says so;
* every rate stays tied to its own month: nothing is carried over to a month
  Norlys has not published yet.

A page that cannot be read safely changes nothing. Network problems are
retried after 1, 2, 4 ... at most 24 hours. Only the public page is
requested; nothing about the user or the Monta account is sent.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
import logging
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from aiohttp import ClientError, ClientTimeout
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from .archive import Archive, ArchiveClosedError
from .billing import month_of, surcharge_mismatches
from .const import DOMAIN
from .models import format_datetime, parse_datetime
from .norlys_page import (
    MAX_PAGE_BYTES,
    SOURCE_HOSTS,
    SOURCE_URL,
    NorlysPageError,
    parse_page,
)

_LOGGER = logging.getLogger(__name__)

IMPORT_INTERVAL = timedelta(hours=24)
RETRY_BASE = timedelta(hours=1)
RETRY_MAX = timedelta(hours=24)
FETCH_TIMEOUT = 30  # seconds
# Network failures in a row before a repair issue is raised (about 7 hours).
NETWORK_FAILURES_BEFORE_ISSUE = 4
META_LAST_SUCCESS = "surcharge_import_last_success"
# Norlys's rates from the last successful import, so that a difference to an
# entered rate is still reported after a restart.
META_PUBLISHED = "surcharge_import_published"
ISSUE_MISMATCH = "surcharge_mismatch"
ISSUE_FAILED = "surcharge_import_failed"


class NorlysFetchError(Exception):
    """The page could not be fetched. ``reason`` is a short code."""

    def __init__(self, reason: str) -> None:
        """Initialize with a reason code."""
        super().__init__(reason)
        self.reason = reason


async def async_fetch_page(session: Any) -> str:
    """Fetch the public surcharge page (at most MAX_PAGE_BYTES)."""
    try:
        async with session.request(
            "GET",
            SOURCE_URL,
            headers={"Accept": "text/html"},
            timeout=ClientTimeout(total=FETCH_TIMEOUT),
            # Never follow a redirect: the target would be contacted before
            # it could be checked.
            allow_redirects=False,
        ) as resp:
            if 300 <= resp.status < 400:
                raise NorlysFetchError("redirected")
            if resp.status != 200:
                raise NorlysFetchError(f"http_{resp.status}")
            final = urlparse(str(resp.url))
            if final.scheme != "https" or final.hostname not in SOURCE_HOSTS:
                raise NorlysFetchError("redirected")
            chunks: list[bytes] = []
            size = 0
            async for chunk in resp.content.iter_chunked(64 * 1024):
                size += len(chunk)
                if size > MAX_PAGE_BYTES:
                    raise NorlysFetchError("too_large")
                chunks.append(chunk)
            charset = resp.charset or "utf-8"
    except TimeoutError as err:
        raise NorlysFetchError("timeout") from err
    except ClientError as err:
        raise NorlysFetchError(type(err).__name__) from err
    try:
        return b"".join(chunks).decode(charset, errors="replace")
    except LookupError as err:
        raise NorlysFetchError("charset") from err


@dataclass(slots=True)
class SurchargeImportStatus:
    """What the import did last (for diagnostics)."""

    enabled: bool
    attempts: int = 0
    last_attempt: datetime | None = None
    last_success: datetime | None = None
    last_error: str | None = None
    failures: int = 0
    next_attempt: datetime | None = None
    months_published: int = 0
    latest_published_month: str | None = None
    last_changed: list[str] = field(default_factory=list)
    mismatches: dict[str, tuple[str, str]] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        """JSON-friendly copy."""
        return {
            "enabled": self.enabled,
            "source": SOURCE_URL,
            "attempts": self.attempts,
            "last_attempt": format_datetime(self.last_attempt),
            "last_success": format_datetime(self.last_success),
            "last_error": self.last_error,
            "failures": self.failures,
            "next_attempt": format_datetime(self.next_attempt),
            "months_published": self.months_published,
            "latest_published_month": self.latest_published_month,
            "last_changed": list(self.last_changed),
            "mismatches": {month: list(rates) for month, rates in self.mismatches.items()},
        }


def _text(value: Decimal) -> str:
    return format(value, "f")


class SurchargeImporter:
    """Daily import of published rates for one config entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        archive: Archive,
        tz: ZoneInfo,
        *,
        entry_id: str,
        entry_title: str,
        enabled: bool,
        fetch: Callable[[], Awaitable[str]],
        on_change: Callable[[], None],
    ) -> None:
        """Initialize."""
        self._hass = hass
        self._archive = archive
        self._tz = tz
        self._entry_id = entry_id
        self._entry_title = entry_title
        self._fetch = fetch
        self._on_change = on_change
        self._stopped = False
        self._run_now = False
        self._wake = asyncio.Event()
        self._published: dict[str, Decimal] | None = None
        self.status = SurchargeImportStatus(enabled=enabled)

    # -- control -------------------------------------------------------------------

    @callback
    def set_enabled(self, enabled: bool) -> None:
        """Turn the import on (runs right away) or off (clears its notices)."""
        if enabled == self.status.enabled:
            return
        self.status.enabled = enabled
        if enabled:
            self._run_now = True
        else:
            self.status.next_attempt = None
            self.status.mismatches = {}
            self._delete_issues()
        self._wake.set()

    @callback
    def stop(self) -> None:
        """Stop the loop (unload or shutdown)."""
        self._stopped = True
        self._wake.set()

    @callback
    def wake(self) -> None:
        """Run the next attempt now."""
        self._run_now = True
        self._wake.set()

    # -- loop ----------------------------------------------------------------------

    async def async_run(self) -> None:
        """Import once a day while enabled, until stopped."""
        try:
            stored = await self._hass.async_add_executor_job(
                self._archive.get_meta, META_LAST_SUCCESS
            )
        except ArchiveClosedError:
            return
        self.status.last_success = parse_datetime(stored)
        await self._async_restore_published()
        while not self._stopped:
            if not self.status.enabled:
                # A wake-up while off must not turn into a busy loop; turning
                # the import on asks for a run by itself.
                self._run_now = False
                await self._wait(None)
                continue
            delay = self._seconds_until_due()
            if delay > 0:
                await self._wait(delay)
                continue
            self._run_now = False
            try:
                await self._async_import_once()
            except ArchiveClosedError:
                if self._stopped:
                    return
                raise
            finally:
                self.status.attempts += 1

    async def _wait(self, seconds: float | None) -> None:
        self._wake.clear()
        if self._stopped or self._run_now:
            await asyncio.sleep(0)
            return
        try:
            async with asyncio.timeout(seconds):
                await self._wake.wait()
        except TimeoutError:
            pass

    def _seconds_until_due(self) -> float:
        now = dt_util.utcnow()
        if self._run_now:
            due = now
        elif self.status.failures:
            # Cap the exponent: after a month of failures 2**n would overflow.
            backoff = min(RETRY_BASE * 2 ** min(self.status.failures - 1, 6), RETRY_MAX)
            assert self.status.last_attempt is not None
            due = self.status.last_attempt + backoff
        elif self.status.last_success is not None:
            due = self.status.last_success + IMPORT_INTERVAL
        else:
            due = now
        self.status.next_attempt = max(due, now)
        return (due - now).total_seconds()

    async def _async_import_once(self) -> None:
        now = dt_util.utcnow()
        self.status.last_attempt = now
        try:
            html = await self._fetch()
            published = await self._hass.async_add_executor_job(
                lambda: parse_page(html, current_month=month_of(now, self._tz))
            )
            if not self.status.enabled or self._stopped:
                return  # turned off while the page was fetched: change nothing
            result = await self._hass.async_add_executor_job(
                self._archive.apply_published_surcharges, published.rates, SOURCE_URL, now
            )
            await self._hass.async_add_executor_job(
                self._archive.set_meta,
                {
                    META_LAST_SUCCESS: format_datetime(now),
                    META_PUBLISHED: {
                        month: str(rate) for month, rate in sorted(published.rates.items())
                    },
                },
            )
        except asyncio.CancelledError:
            raise
        except ArchiveClosedError:
            raise
        except NorlysPageError as err:
            self._failed(f"page:{err.reason}", page_error=True, detail=err.detail)
            return
        except NorlysFetchError as err:
            self._failed(f"network:{err.reason}", page_error=False)
            return
        except Exception:
            _LOGGER.exception("Could not import the energy surcharge from norlys.dk")
            self._failed("unexpected", page_error=False)
            return
        if self._stopped:
            return
        recovered = self.status.failures > 0
        self.status.failures = 0
        self.status.last_error = None
        self.status.last_success = now
        self.status.months_published = len(published.rates)
        self.status.latest_published_month = published.latest_month
        self.status.last_changed = list(result.changed)
        self._published = dict(published.rates)
        ir.async_delete_issue(self._hass, DOMAIN, self._issue_id(ISSUE_FAILED))
        self._report_mismatches(result.mismatches)
        if recovered:
            _LOGGER.info("The energy surcharge import from norlys.dk works again")
        if result.changed:
            _LOGGER.info(
                "Imported the energy surcharge from norlys.dk for %s", ", ".join(result.changed)
            )
            self._on_change()

    def _failed(self, reason: str, *, page_error: bool, detail: str = "") -> None:
        if self._stopped or not self.status.enabled:
            return
        self.status.failures += 1
        self.status.last_error = reason
        log = _LOGGER.warning if self.status.failures == 1 else _LOGGER.debug
        log(
            "Could not import the energy surcharge from norlys.dk (%s%s); nothing was "
            "changed and it is tried again later",
            reason,
            f": {detail}" if detail else "",
        )
        if page_error or self.status.failures >= NETWORK_FAILURES_BEFORE_ISSUE:
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                self._issue_id(ISSUE_FAILED),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_FAILED,
                translation_placeholders={
                    "title": self._entry_title,
                    "reason": reason,
                    "url": SOURCE_URL,
                },
            )

    # -- mismatches ----------------------------------------------------------------

    async def _async_restore_published(self) -> None:
        """Load Norlys's last rates and report differences again after a restart."""
        try:
            raw = await self._hass.async_add_executor_job(
                self._archive.get_meta, META_PUBLISHED
            )
        except ArchiveClosedError:
            return
        if not raw:
            return
        try:
            self._published = {month: Decimal(rate) for month, rate in raw.items()}
        except (ValueError, TypeError, AttributeError, ArithmeticError):
            _LOGGER.debug("Ignoring unreadable stored energy surcharge rates")
            return
        try:
            await self.async_recheck()
        except ArchiveClosedError:
            return

    async def async_recheck(self) -> None:
        """Compare the stored rates with the last published ones (no request)."""
        if not self.status.enabled or self._published is None:
            return
        stored = await self._hass.async_add_executor_job(self._archive.list_surcharges)
        self._report_mismatches(surcharge_mismatches(stored, self._published))

    @callback
    def _report_mismatches(self, mismatches: dict[str, tuple[Decimal, Decimal]]) -> None:
        self.status.mismatches = {
            month: (_text(entered), _text(norlys)) for month, (entered, norlys) in mismatches.items()
        }
        issue_id = self._issue_id(ISSUE_MISMATCH)
        if not mismatches or not self.status.enabled:
            ir.async_delete_issue(self._hass, DOMAIN, issue_id)
            return
        months = ", ".join(
            f"{month} (entered {_text(entered)}, Norlys {_text(norlys)} DKK/kWh)"
            for month, (entered, norlys) in mismatches.items()
        )
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_MISMATCH,
            translation_placeholders={"title": self._entry_title, "months": months},
        )

    # -- issues --------------------------------------------------------------------

    def _issue_id(self, kind: str) -> str:
        return f"{kind}_{self._entry_id}"

    @callback
    def _delete_issues(self) -> None:
        for kind in (ISSUE_MISMATCH, ISSUE_FAILED):
            ir.async_delete_issue(self._hass, DOMAIN, self._issue_id(kind))


@callback
def async_delete_import_issues(hass: HomeAssistant, entry_id: str) -> None:
    """Remove the import's repair issues of a deleted config entry."""
    for kind in (ISSUE_MISMATCH, ISSUE_FAILED):
        ir.async_delete_issue(hass, DOMAIN, f"{kind}_{entry_id}")
