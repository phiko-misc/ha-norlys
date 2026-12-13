"""Combine the archive, sync state and the budget model (blocking helpers).

Every function here reads the archive and must run in an executor thread.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .archive import Archive, StoredCharge, WindowRow
from .billing import (
    ISSUE_MISSING_FROM_API,
    ISSUE_OPEN_SESSIONS,
    ISSUE_SYNC_INCOMPLETE,
    ISSUE_UNREADABLE_ITEMS,
    MIN_MONTH,
    BillingSession,
    EnergySurcharge,
    MonthExtras,
    MonthResult,
    PlanTerms,
    add_months,
    calculate_month,
    month_bounds_utc,
    month_of,
    terms_for_month,
)
from .models import UNREADABLE_OPEN, parse_datetime
from .sync import IMPORT_COMPLETE, META_IMPORT_OLDEST, META_IMPORT_STATE, META_LAST_SUCCESS

OPEN_SESSION_LOOKBACK = timedelta(days=31)


@dataclass(slots=True)
class BillingSettings:
    """All billing settings of an account (read once per calculation)."""

    terms: list[PlanTerms]
    surcharges: dict[str, EnergySurcharge]
    extras: dict[str, MonthExtras]

    @classmethod
    def load(cls, archive: Archive) -> BillingSettings:
        """Read settings from the archive (blocking)."""
        return cls(
            terms=archive.list_terms(),
            surcharges=archive.list_surcharges(),
            extras=archive.list_month_extras(),
        )


def to_billing_session(stored: StoredCharge) -> BillingSession:
    """Convert a stored charge into the budget model's input."""
    record = stored.record
    return BillingSession(
        charge_id=record.charge_id,
        stopped_at=record.stopped_at,
        consumed_kwh=record.consumed_kwh,
        price=record.price,
        currency=record.currency,
        state=record.state,
        started_at=record.started_at,
        created_at=record.created_at,
        covered=stored.covered,
    )


def month_sync_issues(
    month: str,
    *,
    now: datetime,
    tz: ZoneInfo,
    windows: Mapping[str, WindowRow],
    meta: Mapping[str, Any],
    stale_after: timedelta,
) -> list[str]:
    """Return sync-related issues that make a month incomplete.

    A finished month is only complete when the createdAt windows of the month
    and the month before were both verified after they ended (sessions can
    start in one month and stop in the next). A charge without a usable id
    concerns every month it can be billed in: see ``unreadable_months``.
    """
    current = month_of(now, tz)
    if month > current:
        return []
    issues = _sync_completeness_issues(month, current, now, windows, meta, stale_after)
    if any(
        first <= month <= last
        for first, last in unreadable_months(windows, tz=tz, current=current)
    ):
        issues.append(ISSUE_UNREADABLE_ITEMS)
    return issues


def unreadable_months(
    windows: Mapping[str, WindowRow], *, tz: ZoneInfo, current: str
) -> list[tuple[str, str]]:
    """Month ranges that charges without a usable id can be billed in.

    For a window (creation month) M with such charges: from M, or the month of
    the earliest known billing time if that is earlier (a charge reported after
    it stopped), to the month after M (the stop time may be unknown), the
    month of the latest known billing time, or the current month while one
    can still stop, whichever is latest.
    """
    ranges: list[tuple[str, str]] = []
    for key, row in windows.items():
        if row.unreadable_items <= 0:
            continue
        first = key
        if row.unreadable_from is not None and (
            earliest := parse_datetime(row.unreadable_from)
        ) is not None:
            first = min(first, month_of(earliest, tz))
        last = add_months(key, 1)
        if row.unreadable_until == UNREADABLE_OPEN:
            last = max(last, current)
        elif row.unreadable_until is not None and (
            until := parse_datetime(row.unreadable_until)
        ) is not None:
            last = max(last, month_of(until, tz))
        ranges.append((first, last))
    return ranges


def _sync_completeness_issues(
    month: str,
    current: str,
    now: datetime,
    windows: Mapping[str, WindowRow],
    meta: Mapping[str, Any],
    stale_after: timedelta,
) -> list[str]:
    import_complete = meta.get(META_IMPORT_STATE) == IMPORT_COMPLETE
    oldest = meta.get(META_IMPORT_OLDEST)
    if month < current:
        for key in (add_months(month, -1), month):
            if import_complete and oldest and key < oldest:
                continue  # the import showed that nothing older exists
            row = windows.get(key)
            if row is None or not row.verified_closed:
                return [ISSUE_SYNC_INCOMPLETE]
        return []
    last = meta.get(META_LAST_SUCCESS)
    if last is None or now - datetime.fromisoformat(last) > stale_after:
        return [ISSUE_SYNC_INCOMPLETE]
    return []


@dataclass(slots=True)
class MonthComputation:
    """A month's budget result plus the charges it is based on."""

    result: MonthResult
    charges: list[StoredCharge]


def compute_month(
    archive: Archive,
    month: str,
    *,
    tz: ZoneInfo,
    now: datetime,
    settings: BillingSettings,
    windows: Mapping[str, WindowRow],
    meta: Mapping[str, Any],
    stale_after: timedelta,
) -> MonthComputation:
    """Calculate one month (blocking)."""
    start, end = month_bounds_utc(month, tz)
    charges = archive.month_charges(start, end)
    issues = month_sync_issues(
        month, now=now, tz=tz, windows=windows, meta=meta, stale_after=stale_after
    )
    if month < month_of(now, tz) and archive.open_charges_created_between(
        start - OPEN_SESSION_LOOKBACK, end
    ):
        issues.append(ISSUE_OPEN_SESSIONS)
    if any(charge.missing_since is not None for charge in charges):
        issues.append(ISSUE_MISSING_FROM_API)
    result = calculate_month(
        month,
        [to_billing_session(charge) for charge in charges],
        terms=settings.terms,
        surcharges=settings.surcharges,
        extras=settings.extras,
        extra_issues=issues,
    )
    return MonthComputation(result=result, charges=charges)


@dataclass(slots=True)
class Snapshot:
    """Everything the entities need, computed from the archive."""

    generated_at: datetime
    month: str
    current: MonthResult
    previous_month: str
    previous: MonthResult
    last_charge: StoredCharge | None
    active_charges: int
    meta: dict[str, Any]
    counts: dict[str, int]
    current_terms: PlanTerms | None
    has_terms: bool
    month_start: datetime
    surcharge_months: list[str] = field(default_factory=list)
    # Charges that belong to no month that can be shown (no usable time, or a
    # time after the current month).
    unplaced_charges: int = 0


def build_snapshot(
    archive: Archive, tz: ZoneInfo, now: datetime, stale_after: timedelta
) -> Snapshot:
    """Build the coordinator snapshot (blocking)."""
    settings = BillingSettings.load(archive)
    windows = archive.windows()
    meta = archive.get_all_meta()
    month = month_of(now, tz)
    previous_month = add_months(month, -1)
    current = compute_month(
        archive, month, tz=tz, now=now, settings=settings, windows=windows, meta=meta,
        stale_after=stale_after,
    )
    previous = compute_month(
        archive, previous_month, tz=tz, now=now, settings=settings, windows=windows,
        meta=meta, stale_after=stale_after,
    )
    month_start, month_end = month_bounds_utc(month, tz)
    return Snapshot(
        generated_at=now,
        month=month,
        current=current.result,
        previous_month=previous_month,
        previous=previous.result,
        last_charge=archive.latest_stopped_charge(before=month_end),
        active_charges=len(archive.active_charges()),
        meta=meta,
        counts=archive.counts(),
        current_terms=terms_for_month(settings.terms, month),
        has_terms=bool(settings.terms),
        month_start=month_start,
        surcharge_months=sorted(settings.surcharges),
        unplaced_charges=archive.unplaced_count(month_bounds_utc(MIN_MONTH, tz)[0], month_end),
    )
