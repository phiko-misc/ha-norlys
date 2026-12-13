"""History view and CSV export helpers (blocking; run in an executor thread).

Payloads are bounded: at most ``MAX_MONTHS_PAGE_SIZE`` months and
``MAX_SESSIONS_PAGE_SIZE`` sessions per response, so the frontend never
receives the whole archive.
"""

from __future__ import annotations

import csv
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import io
import re
from typing import Any
from zoneinfo import ZoneInfo

from .archive import Archive, StoredCharge
from .billing import (
    MIN_MONTH,
    ORE,
    MonthResult,
    SessionAllocation,
    add_months,
    month_bounds_utc,
    month_of,
    month_range,
    round_money,
)
from .const import MAX_MONTHS_PAGE_SIZE, MAX_SESSIONS_PAGE_SIZE
from .models import format_datetime
from .snapshot import BillingSettings, compute_month, unreadable_months

DIALECT_STANDARD = "standard"
DIALECT_DANISH = "danish"
DIALECTS = (DIALECT_STANDARD, DIALECT_DANISH)

# Cells starting with these characters can be interpreted as formulas by
# spreadsheet programs (CSV injection).
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")
# A file in one dialect may be opened with the other delimiter (or a program
# may split on tabs/newlines), so a formula can also start after any of these
# separators inside a cell.
_EMBEDDED_FORMULA = re.compile(r"([,;\t\r\n]\s*)([=+\-@])")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def dec(value: Decimal | None) -> str | None:
    """Serialize a Decimal exactly (None stays None)."""
    return None if value is None else format(value, "f")


def money(value: Decimal | None) -> str | None:
    """Serialize an amount rounded to 0.01 DKK."""
    return None if value is None else format(round_money(value), "f")


def _attribution_time(charge: StoredCharge) -> datetime | None:
    record = charge.record
    return record.stopped_at or record.started_at or record.created_at


def serialize_month(result: MonthResult) -> dict[str, Any]:
    """Month summary for the frontend (amounts as exact decimal strings)."""
    terms = result.terms
    surcharge = result.surcharge
    return {
        "month": result.month,
        "status": result.status,
        "issues": list(result.issues),
        "session_count": result.session_count,
        "positive_count": result.positive_count,
        "zero_count": result.zero_count,
        "unknown_energy_count": result.unknown_energy_count,
        "not_final_count": result.not_final_count,
        "energy_kwh": dec(result.energy_kwh),
        "energy_kwh_known": dec(result.energy_kwh_known),
        "recorded_price_dkk": money(result.recorded_price_dkk),
        "recorded_price_known_dkk": money(result.recorded_price_known_dkk),
        "plan_name": terms.plan_name if terms else None,
        "eligibility_confirmed": terms.eligibility_confirmed if terms else None,
        "included_kwh": dec(result.included_kwh),
        "included_used_kwh": dec(result.included_used_kwh),
        "included_remaining_kwh": dec(result.included_remaining_kwh),
        "overage_kwh": dec(result.overage_kwh),
        "overage_cost_dkk": money(result.overage_cost_dkk),
        "not_covered_count": result.not_covered_count,
        "not_covered_kwh": dec(result.not_covered_kwh),
        "not_covered_cost_dkk": money(result.not_covered_cost_dkk),
        "surcharge_rate": dec(surcharge.rate_dkk_per_kwh) if surcharge else None,
        "surcharge_status": surcharge.status if surcharge else None,
        "surcharge_source": surcharge.source if surcharge else None,
        "surcharge_origin": surcharge.origin if surcharge else None,
        "surcharge_dkk": money(result.surcharge_dkk),
        "subscription_dkk": money(result.subscription_dkk),
        "fees_dkk": money(result.fees_dkk),
        "extra_cost_dkk": money(result.extra_cost_dkk),
        "total_estimate_dkk": money(result.total_estimate_dkk),
        "invoiced_dkk": money(result.invoiced_dkk),
        "invoice_confirmed": result.invoice_confirmed,
        "quota_crossed_at": format_datetime(result.quota_crossed_at),
        "quota_crossed_charge_id": result.quota_crossed_charge_id,
    }


def serialize_session(
    charge: StoredCharge, allocation: SessionAllocation | None, revisions: int
) -> dict[str, Any]:
    """One session row for the frontend (no charge point or location data)."""
    record = charge.record
    return {
        "id": record.charge_id,
        "created_at": format_datetime(record.created_at),
        "started_at": format_datetime(record.started_at),
        "stopped_at": format_datetime(record.stopped_at),
        "updated_at": format_datetime(record.updated_at),
        "duration_seconds": record.duration_seconds,
        "consumed_kwh": dec(record.consumed_kwh),
        "price": dec(record.price),
        "currency": record.currency,
        "state": record.state,
        "stop_reason": record.stop_reason,
        "covered": charge.covered,
        "coverage_note": charge.coverage_note,
        "missing_since": format_datetime(charge.missing_since),
        "revisions": revisions,
        "allocation": None
        if allocation is None
        else {
            "status": allocation.status,
            "included_kwh": dec(allocation.included_kwh),
            "overage_kwh": dec(allocation.overage_kwh),
            "overage_cost": money(allocation.overage_cost),
        },
    }


def available_months(archive: Archive, tz: ZoneInfo, now: datetime) -> list[str]:
    """All months from the oldest stored session to the current month (newest first).

    Sessions dated before 2000 (implausible timestamps) do not stretch the
    list; they stay in the archive but belong to no month that can be shown.
    Months that charges without a usable id can be billed in are included, so
    their warning is visible even before the oldest stored session.
    """
    current = month_of(now, tz)
    first, _last = archive.stopped_span(not_before=month_bounds_utc(MIN_MONTH, tz)[0])
    oldest = min(month_of(first, tz), current) if first is not None else current
    for flagged, _ in unreadable_months(archive.windows(), tz=tz, current=current):
        oldest = max(MIN_MONTH, min(oldest, flagged))
    return list(reversed(month_range(oldest, current)))


def list_months(
    archive: Archive,
    *,
    tz: ZoneInfo,
    now: datetime,
    stale_after: timedelta,
    offset: int,
    limit: int,
) -> dict[str, Any]:
    """A page of month summaries, newest first (blocking)."""
    limit = max(1, min(limit, MAX_MONTHS_PAGE_SIZE))
    offset = max(0, offset)
    months = available_months(archive, tz, now)
    page = months[offset : offset + limit]
    settings = BillingSettings.load(archive)
    windows = archive.windows()
    meta = archive.get_all_meta()
    items = [
        serialize_month(
            compute_month(
                archive,
                month,
                tz=tz,
                now=now,
                settings=settings,
                windows=windows,
                meta=meta,
                stale_after=stale_after,
            ).result
        )
        for month in page
    ]
    return {"total": len(months), "offset": offset, "limit": limit, "months": items}


def month_detail(
    archive: Archive,
    month: str,
    *,
    tz: ZoneInfo,
    now: datetime,
    stale_after: timedelta,
    offset: int,
    limit: int,
    newest_first: bool = True,
) -> dict[str, Any]:
    """One month's summary plus a page of its sessions (blocking)."""
    limit = max(1, min(limit, MAX_SESSIONS_PAGE_SIZE))
    offset = max(0, offset)
    settings = BillingSettings.load(archive)
    computation = compute_month(
        archive,
        month,
        tz=tz,
        now=now,
        settings=settings,
        windows=archive.windows(),
        meta=archive.get_all_meta(),
        stale_after=stale_after,
    )
    charges = sorted(
        computation.charges,
        key=lambda c: (_attribution_time(c) or _EPOCH, c.record.charge_id),
        reverse=newest_first,
    )
    page = charges[offset : offset + limit]
    revisions = archive.revisions_for([c.record.charge_id for c in page])
    allocations = computation.result.allocations
    return {
        "month": serialize_month(computation.result),
        "total_sessions": len(charges),
        "offset": offset,
        "limit": limit,
        "previous_month": add_months(month, -1) if month > MIN_MONTH else None,
        "next_month": add_months(month, 1) if month < month_of(now, tz) else None,
        "sessions": [
            serialize_session(
                charge,
                allocations.get(charge.record.charge_id),
                revisions.get(charge.record.charge_id, 0),
            )
            for charge in page
        ],
    }


# ---------------------------------------------------------------------------
# CSV export
# ---------------------------------------------------------------------------

CSV_COLUMNS = (
    "charge_id",
    "billing_month",
    "created_at",
    "started_at",
    "stopped_at",
    "duration_minutes",
    "consumed_kwh",
    "recorded_price",
    "currency",
    "state",
    "stop_reason",
    "covered_override",
    "coverage_note",
    "missing_from_api_since",
    "allocation",
    "package_kwh",
    "overage_kwh",
    "calculated_overage_price_dkk",
)


def _safe_text(value: str | None) -> str:
    """Neutralize spreadsheet formulas in free text."""
    if not value:
        return ""
    value = _EMBEDDED_FORMULA.sub(r"\1'\2", value)
    if value.lstrip(" ").startswith(_FORMULA_PREFIXES):
        return "'" + value
    return value


def _number(value: Decimal | None, danish: bool, quantum: Decimal | None = None) -> str:
    if value is None:
        return ""
    if quantum is not None:
        value = round_money(value) if quantum == ORE else value.quantize(quantum)
    text = format(value, "f")
    return text.replace(".", ",") if danish else text


def _local(value: datetime | None, tz: ZoneInfo) -> str:
    if value is None:
        return ""
    try:
        return value.astimezone(tz).isoformat(timespec="seconds")
    except OverflowError:
        return ""


def export_csv(
    archive: Archive,
    *,
    tz: ZoneInfo,
    now: datetime,
    stale_after: timedelta,
    month: str | None,
    dialect: str,
) -> tuple[str, bytes]:
    """Build a CSV export (blocking). Returns (filename, UTF-8 bytes)."""
    danish = dialect == DIALECT_DANISH
    months = [month] if month else list(reversed(available_months(archive, tz, now)))
    settings = BillingSettings.load(archive)
    windows = archive.windows()
    meta = archive.get_all_meta()

    buffer = io.StringIO()
    writer = csv.writer(
        buffer, delimiter=";" if danish else ",", quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n"
    )
    writer.writerow(CSV_COLUMNS)
    for key in months:
        computation = compute_month(
            archive,
            key,
            tz=tz,
            now=now,
            settings=settings,
            windows=windows,
            meta=meta,
            stale_after=stale_after,
        )
        charges = sorted(
            computation.charges,
            key=lambda c: (_attribution_time(c) or _EPOCH, c.record.charge_id),
        )
        for charge in charges:
            record = charge.record
            alloc = computation.result.allocations.get(record.charge_id)
            duration = record.duration_seconds
            writer.writerow(
                (
                    record.charge_id,
                    key,
                    _local(record.created_at, tz),
                    _local(record.started_at, tz),
                    _local(record.stopped_at, tz),
                    _number(Decimal(duration) / 60, danish, Decimal("0.1"))
                    if duration is not None
                    else "",
                    _number(record.consumed_kwh, danish),
                    _number(record.price, danish),
                    _safe_text(record.currency),
                    _safe_text(record.state),
                    _safe_text(record.stop_reason),
                    "" if charge.covered is None else ("1" if charge.covered else "0"),
                    _safe_text(charge.coverage_note),
                    _local(charge.missing_since, tz),
                    alloc.status if alloc else "",
                    _number(alloc.included_kwh, danish) if alloc else "",
                    _number(alloc.overage_kwh, danish) if alloc else "",
                    _number(alloc.overage_cost, danish, ORE) if alloc else "",
                )
            )
    suffix = month or "all"
    filename = f"norlys_charging_{suffix}.csv"
    text = buffer.getvalue()
    # A byte order mark makes Excel detect UTF-8 (Danish letters in notes).
    data = ("﻿" + text).encode("utf-8") if danish else text.encode("utf-8")
    return filename, data
