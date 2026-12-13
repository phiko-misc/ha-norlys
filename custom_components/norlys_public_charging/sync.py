"""Synchronisation engine: rolling updates and resumable background jobs.

* Rolling sync (called by the coordinator every 15 minutes): one bounded
  createdAt window (previous + current month), usually a single request.
* Background worker (one task per config entry) runs short, rate-limited,
  persisted jobs one request at a time:
    - initial import, newest month first, until the discovered total is
      reached (resumable after restart),
    - gap repair for months that were never verified after they ended
      (e.g. after long downtime),
    - targeted checks of old, unfinished sessions via GET /charges/{id},
    - a full check every N days or on request, one month per job.
* Every pagination job uses a fixed fromDate/toDate, validates meta data on
  every page, detects duplicate ids and only commits atomically when the
  staged item count equals ``totalItemCount``. Problems restart the job; the
  previous archive is kept untouched.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import logging
import math
from typing import Any, TypeVar
from zoneinfo import ZoneInfo

from .api import (
    ChargesPage,
    MontaApiError,
    MontaAuthError,
    MontaBadRequestError,
    MontaClient,
    MontaConnectionError,
    MontaError,
    MontaNotFoundError,
    MontaPermissionError,
    MontaRateLimitError,
    PageMeta,
)
from .archive import (
    KIND_DISCOVERY,
    KIND_FULL_CHECK,
    KIND_GAP,
    KIND_IMPORT,
    KIND_PROBE,
    PAGE_OK,
    Archive,
    CommitStats,
    JobRow,
    WindowSpec,
)
from .billing import add_months, month_bounds_utc, month_of, month_range, parse_month
from .const import (
    API_MAX_PER_PAGE,
    BACKGROUND_IDLE_SLEEP,
    IMPORT_FLOOR_YEAR,
    MAX_WINDOW_ATTEMPTS,
    OPEN_SESSION_CHECK_SCHEDULE,
    OPEN_SESSION_MAX_INTERVAL,
)
from .models import (
    InvalidChargeError,
    merge_unreadable_from,
    merge_unreadable_until,
    parse_charge,
    parse_datetime,
    unreadable_from,
    unreadable_until,
)

_LOGGER = logging.getLogger(__name__)

T = TypeVar("T")
RunBlocking = Callable[..., Awaitable[Any]]

IMPORT_PENDING = "pending"
IMPORT_RUNNING = "running"
IMPORT_COMPLETE = "complete"

ERROR_CONNECTION = "connection"
ERROR_RATE_LIMITED = "rate_limited"
ERROR_AUTH = "auth"
ERROR_API = "api"
ERROR_INCONSISTENT = "inconsistent_pages"

EMPTY_WINDOWS_BEFORE_PROBE = 12
STALE_RESUME_AFTER = timedelta(hours=1)
FAILED_WINDOW_COOLDOWN = timedelta(hours=24)
# Older creation months with charges without a usable id are read again this
# often, so a charge Monta has fixed is stored and the flags follow its state.
UNREADABLE_RECHECK_AFTER = timedelta(hours=24)
MAX_ROLLING_ATTEMPTS = 3
MAX_JOB_ERRORS = 8
# A failed discovery/import/probe job is retried after an escalating pause
# (1 h, 2 h, 4 h, ... at most 24 h) instead of immediately.
FAILED_JOB_LOOKBACK = timedelta(days=7)
FAILED_JOB_BASE_COOLDOWN = timedelta(hours=1)
FAILED_JOB_MAX_COOLDOWN = timedelta(hours=24)
# After this many failed jobs for the same month the import moves on; the
# month stays unverified and gap repair retries it later.
IMPORT_SKIP_AFTER_FAILED_JOBS = 3
# A full check with failed months is repeated after 1, 2, 4, ... days (at most
# the regular interval) instead of being reported as completed.
FULL_CHECK_RETRY_BASE = timedelta(days=1)
JOB_RETENTION = timedelta(days=30)
CLEANUP_INTERVAL = timedelta(days=1)
OPEN_CHECK_ERROR_BASE = timedelta(minutes=30)
OPEN_CHECK_ERROR_MAX = timedelta(hours=24)
# After an authentication failure the worker pauses (a re-authentication flow
# is started) and then tries again, so a misjudged temporary 401 cannot stop
# background work for good.
UNEXPECTED_ERROR_BASE_DELAY = timedelta(minutes=1)
UNEXPECTED_ERROR_MAX_DELAY = timedelta(hours=1)
AUTH_RETRY_AFTER = timedelta(minutes=30)

META_IMPORT_STATE = "import_state"
META_IMPORT_TOTAL = "import_total"
META_IMPORT_TO = "import_to"
META_IMPORT_NEXT = "import_next_window"
META_IMPORT_OLDEST = "import_oldest_window"
META_IMPORT_EMPTY = "import_empty_streak"
META_IMPORT_DONE_AT = "import_completed_at"
META_IMPORT_WINDOWS = "import_windows_done"
# Charges without a usable id met by the import: they count toward the total
# Monta reported, but can never be present in the archive.
META_IMPORT_UNREADABLE = "import_unreadable"
META_LAST_SUCCESS = "last_rolling_success"
META_FULL_RUN = "full_check_run_id"
META_FULL_TOTAL = "full_check_total"
META_FULL_LAST = "full_check_completed_at"
META_FULL_REQUESTED = "full_check_requested"
META_FULL_FAILED = "full_check_failed_windows"
META_FULL_FAILED_RUNS = "full_check_failed_runs"
META_FULL_RETRY_AT = "full_check_retry_at"
META_IMPORT_SKIPPED = "import_skipped_windows"


class PaginationError(MontaError):
    """The server's pages were not consistent (restartable)."""


def _seconds(value: datetime) -> datetime:
    """Truncate to whole seconds (the documented filter precision)."""
    return value.replace(microsecond=0)


# A charge without a usable id: (createdAt, unreadable_until, unreadable_from).
Unreadable = tuple[datetime | None, str | None, str | None]
# Per window: (count, latest billing time, earliest billing time).
UnreadableSummary = tuple[int, str | None, str | None]


def unreadable_summary(payload: Any) -> Unreadable:
    """What is kept of a charge that has no usable id."""
    created = (
        parse_datetime(payload.get("createdAt")) if isinstance(payload, Mapping) else None
    )
    return created, unreadable_until(payload), unreadable_from(payload)


def _unreadable_per_month(
    items: Sequence[Unreadable], months: Sequence[str], tz: ZoneInfo
) -> dict[str, UnreadableSummary]:
    """Summarise unreadable charges per creation month.

    A charge whose createdAt is unknown (or outside ``months``) is counted in
    every month: it could belong to any of them.
    """
    result: dict[str, UnreadableSummary] = dict.fromkeys(months, (0, None, None))
    for created, until, first in items:
        month = month_of(created, tz) if created is not None else None
        for key in [month] if month in result else list(result):
            count, latest, earliest = result[key]
            result[key] = (
                count + 1,
                merge_unreadable_until(latest, until),
                merge_unreadable_from(earliest, first),
            )
    return result


def check_page(
    meta: PageMeta,
    page: int,
    item_count: int,
    per_page: int,
    expected: tuple[int, int] | None,
) -> str | None:
    """Validate one page of a pagination pass. Returns a problem code or None."""
    if meta.current_page != page:
        return "current_page_mismatch"
    if meta.item_count != item_count:
        return "item_count_mismatch"
    if meta.per_page != per_page:
        return "per_page_mismatch"
    total, pages = meta.total_item_count, meta.total_page_count
    if total == 0:
        if pages not in (0, 1) or item_count != 0:
            return "empty_meta_mismatch"
    else:
        if pages != math.ceil(total / per_page):
            return "page_count_mismatch"
        if page >= pages:
            return "page_out_of_range"
        expected_items = per_page if page < pages - 1 else total - per_page * (pages - 1)
        if item_count != expected_items:
            return "page_size_mismatch"
    if expected is not None and expected != (total, pages):
        return "meta_changed"
    return None


@dataclass(slots=True)
class SyncStatus:
    """In-memory sync state (diagnostics, sensors)."""

    last_success: datetime | None = None
    last_attempt: datetime | None = None
    last_error: str | None = None
    last_error_at: datetime | None = None
    rate_limited_until: datetime | None = None
    background_running: bool = False
    background_busy: bool = False
    auth_failed: bool = False
    last_background_error: str | None = None
    rolling_stats: dict[str, int] = field(default_factory=dict)
    requests_rolling: int = 0
    requests_background: int = 0


@dataclass(frozen=True, slots=True)
class ImportProgress:
    """Persisted import/full-check progress."""

    state: str
    windows_done: int
    oldest_window: str | None
    next_window: str | None
    total: int | None
    completed_at: datetime | None
    full_check_running: bool
    full_check_total: int
    full_check_remaining: int
    full_check_last: datetime | None
    full_check_requested: bool
    failed_jobs: int
    full_check_failed_windows: tuple[str, ...] = ()
    full_check_retry_at: datetime | None = None
    import_skipped_windows: tuple[str, ...] = ()


class SyncEngine:
    """Owns all requests to Monta for one config entry."""

    def __init__(
        self,
        archive: Archive,
        client: MontaClient,
        tz: ZoneInfo,
        run_blocking: RunBlocking,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        full_check_days: int = 30,
        on_change: Callable[[CommitStats | None], None] | None = None,
        on_auth_failed: Callable[[], None] | None = None,
    ) -> None:
        """Initialize."""
        self.archive = archive
        self.client = client
        self.tz = tz
        self._run = run_blocking
        self._now = now
        self.full_check_days = full_check_days
        self._on_change = on_change
        self._on_auth_failed = on_auth_failed
        self.status = SyncStatus()
        self._wake = asyncio.Event()
        self._stopping = False
        self._rolling_lock = asyncio.Lock()
        self._open_check_errors: dict[int, int] = {}
        self._last_cleanup: datetime | None = None
        self._unexpected_errors = 0
        # Unreadable charges last reported per window (to log changes once).
        self._unreadable_logged: dict[str, int] = {}

    # -- helpers -----------------------------------------------------------------

    def _window_spec(
        self,
        month: str,
        *,
        upto: datetime | None = None,
        unreadable: UnreadableSummary = (0, None, None),
    ) -> WindowSpec:
        start, end = month_bounds_utc(month, self.tz)
        return WindowSpec(
            window_key=month,
            from_utc=start,
            to_utc=end,
            fully_covered=upto is None or upto >= end,
            unreadable_items=unreadable[0],
            unreadable_until=unreadable[1],
            unreadable_from=unreadable[2],
            covered_to=upto,
        )

    def _log_unreadable(self, stats: CommitStats) -> None:
        """Warn when a window's stored number of charges without a usable id changes."""
        for month, count in sorted(stats.unreadable_windows.items()):
            if self._unreadable_logged.get(month, 0) == count:
                continue
            self._unreadable_logged[month] = count
            if count:
                _LOGGER.warning(
                    "Monta returned %d charge(s) without a usable id among the charges for "
                    "%s (by creation month); they cannot be stored, and the months they can "
                    "be billed in are marked as provisional",
                    count,
                    month,
                )
            else:
                _LOGGER.info("All charges for %s have a usable id again", month)

    def _record_error(self, code: str, now: datetime) -> None:
        self.status.last_error = code
        self.status.last_error_at = now

    def _notify(self, stats: CommitStats | None) -> None:
        if self._on_change is not None:
            self._on_change(stats)

    def wake(self) -> None:
        """Wake the background worker (e.g. after a full-check request)."""
        self._wake.set()

    def stop(self) -> None:
        """Ask the background worker to stop (the task is also cancelled)."""
        self._stopping = True
        self._wake.set()

    async def _fetch_all_pages(
        self, from_utc: datetime, to_utc: datetime
    ) -> tuple[list[Mapping[str, Any]], PageMeta, list[Unreadable]]:
        """Fetch a complete, consistent window in one go (rolling sync).

        Also returns what is kept of each charge that had no usable id (see
        unreadable_summary): such charges cannot be stored, but they count
        toward the page and total checks.
        """
        last_problem = "unknown"
        for _attempt in range(MAX_ROLLING_ATTEMPTS):
            items: list[Mapping[str, Any]] = []
            unreadable: list[Unreadable] = []
            seen: set[int] = set()
            expected: tuple[int, int] | None = None
            first_meta: PageMeta | None = None
            page = 0
            problem: str | None = None
            while True:
                result: ChargesPage = await self.client.async_get_charges(
                    from_utc=from_utc, to_utc=to_utc, page=page, per_page=API_MAX_PER_PAGE
                )
                self.status.requests_rolling += 1
                problem = check_page(
                    result.meta, page, len(result.items), API_MAX_PER_PAGE, expected
                )
                if problem:
                    break
                if first_meta is None:
                    first_meta = result.meta
                    expected = (result.meta.total_item_count, result.meta.total_page_count)
                for payload in result.items:
                    try:
                        charge_id = parse_charge(payload).charge_id
                    except InvalidChargeError:
                        unreadable.append(unreadable_summary(payload))
                        continue
                    if charge_id in seen:
                        problem = "duplicate_id"
                        break
                    seen.add(charge_id)
                    items.append(payload)
                if problem:
                    break
                page += 1
                if page >= max(result.meta.total_page_count, 1):
                    break
            if problem is None and first_meta is not None:
                if len(items) + len(unreadable) != first_meta.total_item_count:
                    problem = "count_mismatch"
                else:
                    return items, first_meta, unreadable
            last_problem = problem or "unknown"
            _LOGGER.debug("Inconsistent pages (%s); restarting rolling window", last_problem)
        raise PaginationError(last_problem)

    # -- rolling sync ------------------------------------------------------------

    async def async_rolling_sync(self) -> CommitStats:
        """Refetch the previous and current month (by createdAt).

        Raises MontaAuthError for definite authentication problems; every
        other failure is recorded in ``status`` and re-raised as MontaError.
        """
        async with self._rolling_lock:
            now = _seconds(self._now())
            self.status.last_attempt = now
            current = month_of(now, self.tz)
            previous = add_months(current, -1)
            from_utc = month_bounds_utc(previous, self.tz)[0]
            try:
                items, _meta, unreadable = await self._fetch_all_pages(from_utc, now)
            except MontaRateLimitError as err:
                self.status.rate_limited_until = now + timedelta(seconds=err.retry_after)
                self._record_error(ERROR_RATE_LIMITED, now)
                raise
            except MontaAuthError:
                self.status.auth_failed = True
                self._record_error(ERROR_AUTH, now)
                raise
            except MontaConnectionError:
                self._record_error(ERROR_CONNECTION, now)
                raise
            except PaginationError:
                self._record_error(ERROR_INCONSISTENT, now)
                raise
            except MontaError:
                self._record_error(ERROR_API, now)
                raise
            counts = _unreadable_per_month(unreadable, (previous, current), self.tz)
            stats: CommitStats = await self._run(
                lambda: self.archive.commit_fetched(
                    items,
                    now,
                    now,
                    # With unreadable charges, absence cannot be concluded.
                    verified_range=None if unreadable else (from_utc, now),
                    windows=[
                        self._window_spec(previous, unreadable=counts[previous]),
                        self._window_spec(current, upto=now, unreadable=counts[current]),
                    ],
                    meta={META_LAST_SUCCESS: now.isoformat()},
                )
            )
            stats.invalid += len(unreadable)
            self._log_unreadable(stats)
            self.status.last_success = now
            self.status.last_error = None
            self.status.rate_limited_until = None
            self.status.auth_failed = False
            self.status.rolling_stats = {
                "received": stats.received,
                "inserted": stats.inserted,
                "updated": stats.updated,
                "stale": stats.stale,
                "missing_marked": stats.missing_marked,
            }
            if stats.changed:
                self._notify(stats)
            return stats

    # -- progress ----------------------------------------------------------------

    async def async_progress(self) -> ImportProgress:
        """Return persisted import/full-check progress."""
        meta: dict[str, Any] = await self._run(self.archive.get_all_meta)
        full_jobs = await self._run(self.archive.active_jobs, KIND_FULL_CHECK)
        counts = await self._run(self.archive.job_counts)
        failed = sum(kinds.get("failed", 0) for kinds in counts.values())
        completed = meta.get(META_IMPORT_DONE_AT)
        full_last = meta.get(META_FULL_LAST)
        retry_at = meta.get(META_FULL_RETRY_AT)
        return ImportProgress(
            state=meta.get(META_IMPORT_STATE, IMPORT_PENDING),
            windows_done=int(meta.get(META_IMPORT_WINDOWS, 0)),
            oldest_window=meta.get(META_IMPORT_OLDEST),
            next_window=meta.get(META_IMPORT_NEXT),
            total=meta.get(META_IMPORT_TOTAL),
            completed_at=datetime.fromisoformat(completed) if completed else None,
            full_check_running=meta.get(META_FULL_RUN) is not None,
            full_check_total=int(meta.get(META_FULL_TOTAL) or 0),
            full_check_remaining=len(full_jobs),
            full_check_last=datetime.fromisoformat(full_last) if full_last else None,
            full_check_requested=bool(meta.get(META_FULL_REQUESTED)),
            failed_jobs=failed,
            full_check_failed_windows=tuple(meta.get(META_FULL_FAILED) or ()),
            full_check_retry_at=datetime.fromisoformat(retry_at) if retry_at else None,
            import_skipped_windows=tuple(meta.get(META_IMPORT_SKIPPED) or ()),
        )

    async def async_request_full_check(self) -> bool:
        """Request a full check (runs as background jobs).

        Returns False if a full check is already running: the request is then
        covered by that run and nothing is queued.
        """

        def request() -> bool:
            if self.archive.get_meta(META_FULL_RUN) is not None:
                return False
            self.archive.set_meta({META_FULL_REQUESTED: True})
            return True

        accepted: bool = await self._run(request)
        if accepted:
            self.wake()
        else:
            _LOGGER.info("A full check is already running; it covers this request")
        return accepted

    # -- background worker ---------------------------------------------------------

    async def async_run_background(self) -> None:
        """Process background jobs until stopped or cancelled."""
        self.status.background_running = True
        try:
            while not self._stopping:
                try:
                    worked = await self._step()
                    if not worked:
                        await self._idle_wait()
                except MontaAuthError:
                    self.status.auth_failed = True
                    self._record_error(ERROR_AUTH, self._now())
                    self.status.last_background_error = ERROR_AUTH
                    if self._on_auth_failed is not None:
                        try:
                            self._on_auth_failed()
                        except Exception:
                            _LOGGER.exception("Could not start re-authentication")
                    await self._wait(AUTH_RETRY_AFTER.total_seconds())
                    continue
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # Never let the worker die silently; back off so a
                    # persistent fault (e.g. a disk error) does not spin.
                    self._unexpected_errors += 1
                    delay = min(
                        UNEXPECTED_ERROR_MAX_DELAY.total_seconds(),
                        UNEXPECTED_ERROR_BASE_DELAY.total_seconds()
                        * 2 ** min(self._unexpected_errors - 1, 10),
                    )
                    _LOGGER.exception(
                        "Unexpected error in background sync; trying again in %.0f s", delay
                    )
                    self.status.last_background_error = "unexpected"
                    await self._wait(delay)
                    continue
                self._unexpected_errors = 0
        finally:
            self.status.background_running = False
            self.status.background_busy = False

    async def _idle_wait(self) -> None:
        now = self._now()
        timeout = BACKGROUND_IDLE_SLEEP.total_seconds()
        earliest = await self._run(self.archive.earliest_not_before)
        if earliest is not None:
            timeout = min(timeout, max(1.0, (earliest - now).total_seconds()))
        await self._wait(timeout)

    async def _wait(self, seconds: float) -> None:
        """Sleep until woken (new request, options changed, stop) or ``seconds`` passed."""
        self.status.background_busy = False
        if self._stopping:
            return
        try:
            async with asyncio.timeout(seconds):
                await self._wake.wait()
        except TimeoutError:
            pass
        self._wake.clear()

    async def _step(self) -> bool:
        """Do at most one API request. Returns True if work was done."""
        now = _seconds(self._now())
        await self._cleanup(now)
        await self._ensure_jobs(now)
        job = await self._run(self.archive.next_job, now)
        if job is not None and job.kind in (KIND_DISCOVERY, KIND_IMPORT, KIND_PROBE):
            return await self._run_job(job, now)
        if await self._check_one_open_session(now):
            return True
        if job is not None:
            return await self._run_job(job, now)
        return False

    async def _cleanup(self, now: datetime) -> None:
        """Delete finished jobs older than JOB_RETENTION (at most once a day)."""
        if self._last_cleanup is not None and now - self._last_cleanup < CLEANUP_INTERVAL:
            return
        self._last_cleanup = now
        running = await self._run(lambda: self.archive.get_meta(META_FULL_RUN))
        removed = await self._run(
            lambda: self.archive.cleanup_jobs(now - JOB_RETENTION, keep_run_id=running)
        )
        if removed:
            _LOGGER.debug("Removed %d finished background job(s)", removed)

    async def _failure_backoff(
        self, kind: str, window_key: str | None, now: datetime
    ) -> tuple[int, datetime | None]:
        """Recent failures of a job and until when a new attempt must wait."""
        count, last = await self._run(
            lambda: self.archive.recent_failures(kind, window_key, now - FAILED_JOB_LOOKBACK)
        )
        if not count or last is None:
            return count, None
        delay = min(
            FAILED_JOB_MAX_COOLDOWN, FAILED_JOB_BASE_COOLDOWN * 2 ** min(count - 1, 10)
        )
        until = last + delay
        return count, until if until > now else None

    async def _ensure_jobs(self, now: datetime) -> None:
        """Create the next background jobs from persisted state (no requests)."""
        meta: dict[str, Any] = await self._run(self.archive.get_all_meta)
        state = meta.get(META_IMPORT_STATE, IMPORT_PENDING)
        if state == IMPORT_PENDING:
            _count, not_before = await self._failure_backoff(KIND_DISCOVERY, None, now)
            await self._run(
                lambda: self.archive.create_job(
                    KIND_DISCOVERY,
                    now,
                    from_utc=datetime(IMPORT_FLOOR_YEAR, 1, 1, tzinfo=UTC),
                    to_utc=now,
                    not_before=not_before,
                )
            )
            return
        if state == IMPORT_RUNNING:
            next_window = meta.get(META_IMPORT_NEXT)
            import_to = datetime.fromisoformat(meta[META_IMPORT_TO])
            if next_window and meta.get(META_IMPORT_EMPTY, 0) < EMPTY_WINDOWS_BEFORE_PROBE:
                failures, not_before = await self._failure_backoff(
                    KIND_IMPORT, next_window, now
                )
                if failures >= IMPORT_SKIP_AFTER_FAILED_JOBS:
                    await self._skip_import_window(meta, next_window, now)
                    return
                start, end = month_bounds_utc(next_window, self.tz)
                await self._run(
                    lambda: self.archive.create_job(
                        KIND_IMPORT,
                        now,
                        window_key=next_window,
                        from_utc=start,
                        to_utc=min(end, import_to),
                        not_before=not_before,
                    )
                )
            elif next_window:
                # Many empty months in a row: ask whether anything older exists.
                _count, not_before = await self._failure_backoff(KIND_PROBE, next_window, now)
                start = month_bounds_utc(add_months(next_window, 1), self.tz)[0]
                await self._run(
                    lambda: self.archive.create_job(
                        KIND_PROBE,
                        now,
                        window_key=next_window,
                        from_utc=datetime(IMPORT_FLOOR_YEAR, 1, 1, tzinfo=UTC),
                        to_utc=start,
                        not_before=not_before,
                    )
                )
            return

        # Import complete: gap repair, then the periodic full check.
        current = month_of(now, self.tz)
        oldest = meta.get(META_IMPORT_OLDEST) or current
        windows = await self._run(self.archive.windows)
        active = await self._run(self.archive.active_jobs)
        skipped = [str(month) for month in meta.get(META_IMPORT_SKIPPED) or []]
        unverified = [
            month
            for month in skipped
            if (row := windows.get(month)) is None or not row.verified_closed
        ]
        if unverified != skipped:
            # Gap repair (or the rolling sync) has read these months since.
            await self._run(
                lambda: self.archive.set_meta({META_IMPORT_SKIPPED: unverified or None})
            )
            self._notify(None)
        if not any(job.kind == KIND_GAP for job in active):
            failed_recently = await self._run(
                lambda: self.archive.failed_job_windows(KIND_GAP, now - FAILED_WINDOW_COOLDOWN)
            )
            # The previous month is verified by the rolling sync.
            last_gap = add_months(current, -2)
            months = [
                month
                for month in month_range(oldest, last_gap)
                if (row := windows.get(month)) is None or not row.verified_closed
            ]
            # Charges without a usable id: read their creation months again
            # (also any before the import's oldest month), so a charge Monta
            # has fixed is stored and the flagged months follow its state.
            months += [
                key
                for key, row in sorted(windows.items())
                if row.unreadable_items > 0
                and key <= last_gap
                and key not in months
                and (row.verified_at is None or now - row.verified_at >= UNREADABLE_RECHECK_AFTER)
            ]
            for month in months:
                if month in failed_recently:
                    continue
                start, end = month_bounds_utc(month, self.tz)
                await self._run(
                    lambda month=month, start=start, end=end: self.archive.create_job(
                        KIND_GAP, now, window_key=month, from_utc=start, to_utc=end
                    )
                )
                break

        run_id = meta.get(META_FULL_RUN)
        if run_id is None:
            retry_at = meta.get(META_FULL_RETRY_AT)
            if retry_at:
                # The last run had failed months: retry on its own schedule.
                due = now >= datetime.fromisoformat(retry_at)
            else:
                last = meta.get(META_FULL_LAST) or meta.get(META_IMPORT_DONE_AT)
                due = last is None or now - datetime.fromisoformat(last) >= timedelta(
                    days=self.full_check_days
                )
            if meta.get(META_FULL_REQUESTED) or due:
                await self._start_full_check(now, oldest, current)
        elif not any(job.kind == KIND_FULL_CHECK for job in active):
            await self._finish_full_check(meta, run_id, now)

    async def _start_full_check(self, now: datetime, oldest: str, current: str) -> None:
        run_id = now.isoformat()
        months = month_range(oldest, current)

        def create() -> None:
            for month in months:
                start, end = month_bounds_utc(month, self.tz)
                self.archive.create_job(
                    KIND_FULL_CHECK,
                    now,
                    window_key=month,
                    from_utc=start,
                    to_utc=min(end, now),
                    run_id=run_id,
                )
            self.archive.set_meta(
                {
                    META_FULL_RUN: run_id,
                    META_FULL_TOTAL: len(months),
                    META_FULL_REQUESTED: None,
                    META_FULL_RETRY_AT: None,
                }
            )

        await self._run(create)
        _LOGGER.info("Started full check of %d month(s) of charging history", len(months))

    async def _finish_full_check(self, meta: dict[str, Any], run_id: str, now: datetime) -> None:
        failed: list[str] = await self._run(lambda: self.archive.failed_jobs_in_run(run_id))
        update: dict[str, Any] = {META_FULL_RUN: None}
        if failed:
            runs = int(meta.get(META_FULL_FAILED_RUNS) or 0) + 1
            delay = min(
                timedelta(days=self.full_check_days),
                FULL_CHECK_RETRY_BASE * 2 ** min(runs - 1, 8),
            )
            update |= {
                META_FULL_FAILED: failed,
                META_FULL_FAILED_RUNS: runs,
                META_FULL_RETRY_AT: (now + delay).isoformat(),
            }
            _LOGGER.warning(
                "Full check finished, but %d month(s) could not be read consistently "
                "and were not re-checked; trying again in %s",
                len(failed),
                delay,
            )
        else:
            update |= {
                META_FULL_LAST: now.isoformat(),
                META_FULL_FAILED: None,
                META_FULL_FAILED_RUNS: None,
                META_FULL_RETRY_AT: None,
            }
            _LOGGER.info("Full check of the charging archive completed")
        await self._run(lambda: self.archive.set_meta(update))
        self._notify(None)

    async def _skip_import_window(
        self, meta: dict[str, Any], window: str, now: datetime
    ) -> None:
        """Move the import past a month that could not be read consistently."""
        skipped = [str(month) for month in meta.get(META_IMPORT_SKIPPED) or []]
        if window not in skipped:
            skipped.append(window)
        year, _ = parse_month(window)
        update: dict[str, Any] = {
            META_IMPORT_SKIPPED: skipped,
            META_IMPORT_WINDOWS: int(meta.get(META_IMPORT_WINDOWS, 0)) + 1,
            META_IMPORT_OLDEST: window,
        }
        if year <= IMPORT_FLOOR_YEAR:
            update |= {
                META_IMPORT_STATE: IMPORT_COMPLETE,
                META_IMPORT_NEXT: None,
                META_IMPORT_DONE_AT: now.isoformat(),
            }
        else:
            update[META_IMPORT_NEXT] = add_months(window, -1)
        await self._run(lambda: self.archive.set_meta(update))
        _LOGGER.warning(
            "History import could not read month %s consistently after %d attempts; "
            "continuing with older months. The month stays unverified and is "
            "retried later by gap repair",
            window,
            IMPORT_SKIP_AFTER_FAILED_JOBS,
        )

    # -- one job step --------------------------------------------------------------

    async def _run_job(self, job: JobRow, now: datetime) -> bool:
        self.status.background_busy = True
        if job.next_page > 0 and now - job.updated_at > STALE_RESUME_AFTER:
            # Resuming long after the last page: the server data may have
            # moved; start the window again for a consistent pass.
            await self._run(
                lambda: self.archive.restart_job(
                    job.job_id, "stale_resume", now, max_attempts=MAX_WINDOW_ATTEMPTS + 1
                )
            )
            return True
        per_page = 1 if job.kind in (KIND_DISCOVERY, KIND_PROBE) else API_MAX_PER_PAGE
        try:
            result = await self.client.async_get_charges(
                from_utc=job.from_utc, to_utc=job.to_utc, page=job.next_page, per_page=per_page
            )
            self.status.requests_background += 1
        except MontaAuthError:
            raise
        except MontaRateLimitError as err:
            self.status.rate_limited_until = now + timedelta(seconds=err.retry_after)
            await self._defer(job, ERROR_RATE_LIMITED, now, err.retry_after)
            return True
        except MontaBadRequestError as err:
            await self._defer(job, f"{ERROR_API}:{err.status}", now, 3600)
            return True
        except (MontaConnectionError, MontaApiError) as err:
            backoff = min(1800.0, 60.0 * 2 ** min(job.errors, 5))
            code = ERROR_CONNECTION if isinstance(err, MontaConnectionError) else ERROR_API
            await self._defer(job, code, now, backoff)
            return True

        expected = (
            (job.expected_total, job.expected_pages)
            if job.expected_total is not None and job.expected_pages is not None
            else None
        )
        problem = check_page(result.meta, job.next_page, len(result.items), per_page, expected)
        if job.kind in (KIND_DISCOVERY, KIND_PROBE):
            if problem:
                await self._restart(job, problem, now)
                return True
            await self._finish_counter_job(job, result.meta.total_item_count, now)
            return True
        if problem:
            await self._restart(job, problem, now)
            return True

        outcome = await self._run(
            lambda: self.archive.stage_page_checked(
                job.job_id,
                job.next_page,
                total_items=result.meta.total_item_count,
                total_pages=result.meta.total_page_count,
                per_page=per_page,
                payloads=result.items,
                fetched_at=now,
                now=now,
            )
        )
        if outcome.status != PAGE_OK:
            await self._restart(job, outcome.detail or outcome.status, now)
            return True
        if not outcome.done and result.meta.total_item_count > 0:
            return True
        if outcome.staged_total != result.meta.total_item_count:
            await self._restart(job, "count_mismatch", now)
            return True
        await self._commit_window_job(job, now)
        return True

    async def _defer(self, job: JobRow, code: str, now: datetime, seconds: float) -> None:
        self._record_error(code, now)
        self.status.last_background_error = code
        if job.errors + 1 >= MAX_JOB_ERRORS and code.startswith(ERROR_API):
            await self._run(
                lambda: self.archive.finish_job(job.job_id, now, status="failed", error=code)
            )
            return
        await self._run(
            lambda: self.archive.defer_job(
                job.job_id, code, now + timedelta(seconds=seconds), now
            )
        )

    async def _restart(self, job: JobRow, reason: str, now: datetime) -> None:
        _LOGGER.debug("Restarting %s job for %s: %s", job.kind, job.window_key, reason)
        self.status.last_background_error = f"{ERROR_INCONSISTENT}:{reason}"
        alive = await self._run(
            lambda: self.archive.restart_job(
                job.job_id,
                reason,
                now,
                max_attempts=MAX_WINDOW_ATTEMPTS,
                not_before=now + timedelta(seconds=30),
            )
        )
        if not alive:
            _LOGGER.warning(
                "Giving up on %s job for %s after %d inconsistent attempts (%s); "
                "the month stays marked as incomplete",
                job.kind,
                job.window_key,
                MAX_WINDOW_ATTEMPTS,
                reason,
            )

    async def _finish_counter_job(self, job: JobRow, total: int, now: datetime) -> None:
        if job.kind == KIND_DISCOVERY:
            assert job.to_utc is not None
            current = month_of(job.to_utc, self.tz)
            meta: dict[str, Any] = {
                META_IMPORT_TOTAL: total,
                META_IMPORT_TO: job.to_utc.isoformat(),
                META_IMPORT_EMPTY: 0,
                META_IMPORT_WINDOWS: 0,
                META_IMPORT_UNREADABLE: 0,
            }
            if total == 0:
                meta |= {
                    META_IMPORT_STATE: IMPORT_COMPLETE,
                    META_IMPORT_OLDEST: current,
                    META_IMPORT_NEXT: None,
                    META_IMPORT_DONE_AT: now.isoformat(),
                }
            else:
                meta |= {META_IMPORT_STATE: IMPORT_RUNNING, META_IMPORT_NEXT: current}
            await self._run(lambda: self.archive.finish_job(job.job_id, now, meta=meta))
            _LOGGER.info("Monta reports %d charge(s); starting history import", total)
            return
        # Probe: is there anything older than the window we stopped at?
        assert job.window_key is not None
        if total == 0:
            meta = {
                META_IMPORT_STATE: IMPORT_COMPLETE,
                META_IMPORT_OLDEST: add_months(job.window_key, 1),
                META_IMPORT_NEXT: None,
                META_IMPORT_DONE_AT: now.isoformat(),
            }
        else:
            meta = {META_IMPORT_EMPTY: 0}
        await self._run(lambda: self.archive.finish_job(job.job_id, now, meta=meta))
        if total == 0:
            _LOGGER.info(
                "History import complete (Monta has no charges created before %s)",
                add_months(job.window_key, 1),
            )
            self._notify(None)

    async def _commit_window_job(self, job: JobRow, now: datetime) -> None:
        assert job.window_key is not None
        spec = self._window_spec(job.window_key, upto=job.to_utc)
        stats: CommitStats = await self._run(
            lambda: self.archive.commit_job(
                job.job_id, now, windows=[spec], mark_missing=True
            )
        )
        self._log_unreadable(stats)
        if job.kind == KIND_IMPORT:
            await self._advance_import(job, stats, now)
        self._notify(stats)

    async def _advance_import(self, job: JobRow, stats: CommitStats, now: datetime) -> None:
        assert job.window_key is not None and job.from_utc is not None
        meta: dict[str, Any] = await self._run(self.archive.get_all_meta)
        total = int(meta.get(META_IMPORT_TOTAL) or 0)
        import_to = datetime.fromisoformat(meta[META_IMPORT_TO])
        present = await self._run(
            lambda: self.archive.count_present_created_between(job.from_utc, import_to)
        )
        # Charges without a usable id seen by the import so far. Only a hint:
        # one may since have been stored (and be in ``present`` too), or lie
        # on a month boundary and be seen twice.
        unreadable = int(meta.get(META_IMPORT_UNREADABLE, 0)) + stats.invalid
        empty = (
            0 if stats.received or stats.invalid else int(meta.get(META_IMPORT_EMPTY, 0)) + 1
        )
        windows_done = int(meta.get(META_IMPORT_WINDOWS, 0)) + 1
        year, _ = parse_month(job.window_key)
        update: dict[str, Any] = {
            META_IMPORT_WINDOWS: windows_done,
            META_IMPORT_EMPTY: empty,
            META_IMPORT_UNREADABLE: unreadable,
        }
        if present >= total or year <= IMPORT_FLOOR_YEAR:
            update |= {
                META_IMPORT_STATE: IMPORT_COMPLETE,
                META_IMPORT_OLDEST: job.window_key,
                META_IMPORT_NEXT: None,
                META_IMPORT_DONE_AT: now.isoformat(),
            }
            _LOGGER.info("History import complete (%d month window(s))", windows_done)
        else:
            update[META_IMPORT_NEXT] = add_months(job.window_key, -1)
            update[META_IMPORT_OLDEST] = job.window_key
            if present + unreadable >= total and empty == 0:
                # The charges without a usable id may account for the rest.
                # Ask Monta whether anything older exists (the probe) rather
                # than conclude it: a wrong guess would skip old months. Only
                # after a month with charges: if the probe found older ones,
                # the empty months before them follow the usual rule.
                update[META_IMPORT_EMPTY] = EMPTY_WINDOWS_BEFORE_PROBE
        await self._run(lambda: self.archive.set_meta(update))

    # -- old open sessions ---------------------------------------------------------

    async def _check_one_open_session(self, now: datetime) -> bool:
        """Check one not-final session created before the rolling window."""
        rolling_from = month_bounds_utc(add_months(month_of(now, self.tz), -1), self.tz)[0]
        candidates = await self._run(
            lambda: self.archive.open_check_candidates(rolling_from, now, 1)
        )
        if not candidates:
            return False
        stored = candidates[0]
        charge_id = stored.record.charge_id
        self.status.background_busy = True
        try:
            payload = await self.client.async_get_charge(charge_id)
            self.status.requests_background += 1
        except MontaNotFoundError:
            await self._run(lambda: self.archive.mark_missing(charge_id, now))
            payload = None
        except MontaRateLimitError as err:
            retry_at = now + timedelta(seconds=err.retry_after)
            self.status.rate_limited_until = retry_at
            self._record_error(ERROR_RATE_LIMITED, now)
            await self._run(
                lambda: self.archive.schedule_open_check(charge_id, retry_at, checked=False)
            )
            return True
        except (MontaConnectionError, MontaApiError, MontaPermissionError) as err:
            # A failed check does not advance the session's check schedule;
            # repeated errors back off (30 min, 1 h, 2 h, ... at most 24 h).
            # A 403 for a single charge is not treated as an expired login:
            # the rolling sync would detect a real permission problem.
            self._record_error(
                ERROR_CONNECTION if isinstance(err, MontaConnectionError) else ERROR_API, now
            )
            errors = self._open_check_errors.get(charge_id, 0) + 1
            self._open_check_errors[charge_id] = errors
            retry_at = now + min(
                OPEN_CHECK_ERROR_MAX, OPEN_CHECK_ERROR_BASE * 2 ** min(errors - 1, 10)
            )
            await self._run(
                lambda: self.archive.schedule_open_check(charge_id, retry_at, checked=False)
            )
            return True
        self._open_check_errors.pop(charge_id, None)
        if payload is not None:
            try:
                record = parse_charge(payload)
            except InvalidChargeError:
                record = None
            if record is not None and record.charge_id == charge_id:
                stats: CommitStats = await self._run(
                    lambda: self.archive.commit_fetched([payload], now, now)
                )
                if stats.changed:
                    self._notify(stats)
        index = min(stored.open_checks, len(OPEN_SESSION_CHECK_SCHEDULE) - 1)
        delay = (
            OPEN_SESSION_CHECK_SCHEDULE[index]
            if stored.open_checks < len(OPEN_SESSION_CHECK_SCHEDULE)
            else OPEN_SESSION_MAX_INTERVAL
        )
        await self._run(lambda: self.archive.schedule_open_check(charge_id, now + delay))
        return True
