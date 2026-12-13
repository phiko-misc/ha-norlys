"""Budget model for Norlys public charging.

IMPORTANT: this is a clearly labelled *budget model*, not Norlys' billing
algorithm. The rules implemented here are:

* Completed charging sessions are grouped by ``stoppedAt`` converted to the
  Home Assistant time zone (calendar month).
* The package kWh of the month are consumed chronologically by ``stoppedAt``
  (ties broken by the Monta charge id).
* A session that crosses the package limit is split proportionally by energy;
  the part above the package is priced at the same share of the session's
  recorded Monta ``price``.
* Energy surcharge = used package kWh x the month's rate.
* Extra cost = calculated overage price + energy surcharge (+ separately
  stated fees). Total estimate = subscription + extra cost.

Everything here uses :class:`decimal.Decimal`. Unknown inputs stay unknown
(``None``) and are never turned into 0.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
import re
from typing import Final
from zoneinfo import ZoneInfo

from .const import RATE_STATUS_PUBLISHED

CURRENCY_DKK: Final = "DKK"
ORE: Final = Decimal("0.01")
ZERO: Final = Decimal(0)

# Months a user (options, panel, export) can name. Strict: ASCII digits only
# (``\d`` would also match e.g. Arabic-Indic digits), no surrounding
# whitespace or trailing newline (``$`` would accept "2026-11\n").
MONTH_RE: Final = re.compile(r"^(20[0-9]{2})-(0[1-9]|1[0-2])\Z")
MIN_MONTH: Final = "2000-01"
# Month keys used internally (e.g. the month after 2099-12, or the month
# before 2000-01). The year range keeps date arithmetic inside datetime.
_MONTH_KEY_RE: Final = re.compile(r"^([0-9]{4})-(0[1-9]|1[0-2])\Z")
_MIN_KEY_YEAR: Final = 1000
_MAX_KEY_YEAR: Final = 9998

# Monta documents the states reserved, starting, charging, stopping, paused,
# scheduled, stopped and completed. Only "completed" is treated as final.
# Sessions in another state that already have a stoppedAt are still counted,
# but flagged as not final (price/energy may still change).
FINAL_STATE: Final = "completed"
TERMINAL_STATES: Final = frozenset({FINAL_STATE})

# Issue codes (stable identifiers, translated in the frontend)
ISSUE_NO_TERMS: Final = "no_terms"
ISSUE_ELIGIBILITY_NOT_CONFIRMED: Final = "eligibility_not_confirmed"
ISSUE_SURCHARGE_MISSING: Final = "surcharge_missing"
ISSUE_SURCHARGE_BUDGET: Final = "surcharge_budget"
ISSUE_UNKNOWN_ENERGY: Final = "unknown_energy"
ISSUE_MISSING_PRICE: Final = "missing_price"
ISSUE_MISSING_CURRENCY: Final = "missing_currency"
ISSUE_NON_DKK_CURRENCY: Final = "non_dkk_currency"
ISSUE_MISSING_STOP_TIME: Final = "missing_stop_time"
ISSUE_SESSION_NOT_FINAL: Final = "session_not_final"
ISSUE_PRICE_WITHOUT_ENERGY: Final = "price_without_energy"
ISSUE_NEGATIVE_VALUE: Final = "negative_value"
ISSUE_SYNC_INCOMPLETE: Final = "sync_incomplete"
ISSUE_OPEN_SESSIONS: Final = "open_sessions_pending"
ISSUE_MISSING_FROM_API: Final = "missing_from_api"
# Monta returned a charge without a usable id: it cannot be stored or counted.
ISSUE_UNREADABLE_ITEMS: Final = "unreadable_items"

STATUS_OK: Final = "ok"
STATUS_PROVISIONAL: Final = "provisional"
STATUS_UNDETERMINED: Final = "undetermined"
STATUS_NOT_CONFIGURED: Final = "not_configured"

ALLOC_INCLUDED: Final = "included"
ALLOC_SPLIT: Final = "split"
ALLOC_OVERAGE: Final = "overage"
ALLOC_ZERO: Final = "zero_energy"
ALLOC_UNDETERMINED: Final = "undetermined"
ALLOC_NO_TERMS: Final = "no_terms"
ALLOC_NOT_COVERED: Final = "not_covered"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def to_decimal(value: object) -> Decimal | None:
    """Convert API/user values to Decimal without float artefacts.

    Returns ``None`` for missing or non-numeric values (never 0).
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        # repr() gives the shortest round-tripping representation.
        result = Decimal(repr(value))
        return result if result.is_finite() else None
    if isinstance(value, str):
        text = value.strip().replace(" ", "")
        if not text:
            return None
        # Accept Danish decimal comma for user input ("1,35").
        if "," in text and "." not in text:
            text = text.replace(",", ".")
        try:
            result = Decimal(text)
        except InvalidOperation:
            return None
        return result if result.is_finite() else None
    return None


def round_money(value: Decimal) -> Decimal:
    """Round a DKK amount to 0.01 DKK (half up)."""
    return value.quantize(ORE, rounding=ROUND_HALF_UP)


def parse_month(value: str) -> tuple[int, int]:
    """Parse a ``YYYY-MM`` month key and return (year, month). Raises ValueError.

    The value is not stripped: callers normalise user input first, so a
    validated month can be used unchanged as a key. User input is checked
    with :func:`is_valid_month` (years 2000-2099); internal keys may lie
    outside that range.
    """
    match = _MONTH_KEY_RE.match(value) if isinstance(value, str) else None
    if not match or not _MIN_KEY_YEAR <= int(match.group(1)) <= _MAX_KEY_YEAR:
        raise ValueError(f"Invalid month: {value!r}")
    return int(match.group(1)), int(match.group(2))


def is_valid_month(value: object) -> bool:
    """Return True if value is a ``YYYY-MM`` string a user may enter (2000-2099)."""
    return isinstance(value, str) and MONTH_RE.match(value) is not None


def month_key(year: int, month: int) -> str:
    """Format a month key."""
    return f"{year:04d}-{month:02d}"


def add_months(month: str, delta: int) -> str:
    """Add ``delta`` calendar months to a month key."""
    year, mon = parse_month(month)
    index = year * 12 + (mon - 1) + delta
    return month_key(index // 12, index % 12 + 1)


def month_of(moment: datetime, tz: ZoneInfo) -> str:
    """Return the local calendar month of an aware datetime."""
    if moment.tzinfo is None:
        raise ValueError("Naive datetime")
    local = moment.astimezone(tz)
    return month_key(local.year, local.month)


def month_bounds_utc(month: str, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """Return [start, end) of a local calendar month as UTC datetimes.

    Local midnight on the 1st is unambiguous in Europe/Copenhagen (DST shifts
    happen at 02:00/03:00), so this handles DST and month changes correctly.
    """
    year, mon = parse_month(month)
    start_local = datetime(year, mon, 1, tzinfo=tz)
    next_year, next_mon = parse_month(add_months(month, 1))
    end_local = datetime(next_year, next_mon, 1, tzinfo=tz)
    return start_local.astimezone(UTC), end_local.astimezone(UTC)


def month_range(first: str, last: str) -> list[str]:
    """Inclusive list of month keys from first to last (ascending)."""
    result: list[str] = []
    current = first
    while current <= last:
        result.append(current)
        current = add_months(current, 1)
    return result


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


# Who set a month's energy surcharge rate.
ORIGIN_MANUAL: Final = "manual"
ORIGIN_NORLYS: Final = "norlys"


@dataclass(frozen=True, slots=True)
class BillingSession:
    """The subset of a charge record that the budget model uses."""

    charge_id: int
    stopped_at: datetime | None
    consumed_kwh: Decimal | None
    price: Decimal | None
    currency: str | None
    state: str | None
    started_at: datetime | None = None
    created_at: datetime | None = None
    # None: follows the month's terms; False: manually marked as not covered
    # by the package (e.g. third-party charger); True: explicitly covered.
    covered: bool | None = None


@dataclass(frozen=True, slots=True)
class PlanTerms:
    """Subscription terms valid for whole calendar months.

    ``valid_to`` is inclusive; ``None`` means open-ended.
    """

    valid_from: str
    valid_to: str | None
    plan_name: str
    included_kwh: Decimal
    subscription_dkk: Decimal
    eligibility_confirmed: bool
    monthly_fees_dkk: Decimal | None = None
    term_id: int | None = None
    note: str | None = None

    def covers(self, month: str) -> bool:
        """Return True if these terms apply to ``month``."""
        if month < self.valid_from:
            return False
        return self.valid_to is None or month <= self.valid_to


@dataclass(frozen=True, slots=True)
class EnergySurcharge:
    """Energy surcharge rate for exactly one month."""

    month: str
    rate_dkk_per_kwh: Decimal
    status: str  # "published" | "budget"
    source: str | None = None
    origin: str = ORIGIN_MANUAL  # who set the rate: the user or the import


def surcharge_mismatches(
    stored: Mapping[str, EnergySurcharge], published: Mapping[str, Decimal]
) -> dict[str, tuple[Decimal, Decimal]]:
    """Months whose rate entered as published differs from Norlys's.

    Returns ``{month: (entered rate, Norlys's rate)}``. Such rates are never
    overwritten by the import; they are only reported.
    """
    return {
        month: (item.rate_dkk_per_kwh, published[month])
        for month, item in sorted(stored.items())
        if month in published
        and item.origin == ORIGIN_MANUAL
        and item.status == RATE_STATUS_PUBLISHED
        and item.rate_dkk_per_kwh != published[month]
    }


@dataclass(frozen=True, slots=True)
class MonthExtras:
    """Manually stated invoice information for one month."""

    month: str
    fees_dkk: Decimal | None = None
    invoiced_dkk: Decimal | None = None
    invoice_confirmed: bool = False
    note: str | None = None


def terms_for_month(terms: Iterable[PlanTerms], month: str) -> PlanTerms | None:
    """Return the terms covering a month (latest valid_from wins)."""
    candidates = [term for term in terms if term.covers(month)]
    if not candidates:
        return None
    return max(candidates, key=lambda term: (term.valid_from, term.term_id or 0))


# ---------------------------------------------------------------------------
# Outputs
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class SessionAllocation:
    """Per-session result of the package allocation."""

    charge_id: int
    status: str
    included_kwh: Decimal | None
    overage_kwh: Decimal | None
    # Unrounded calculated overage price share; round only for display.
    overage_cost: Decimal | None


@dataclass(slots=True)
class MonthResult:
    """Calculated figures for one month. ``None`` means unknown."""

    month: str
    session_count: int = 0
    positive_count: int = 0
    zero_count: int = 0
    unknown_energy_count: int = 0
    not_final_count: int = 0
    energy_kwh: Decimal | None = ZERO
    energy_kwh_known: Decimal = ZERO
    recorded_price_dkk: Decimal | None = ZERO
    recorded_price_known_dkk: Decimal = ZERO
    terms: PlanTerms | None = None
    included_kwh: Decimal | None = None
    included_used_kwh: Decimal | None = None
    included_remaining_kwh: Decimal | None = None
    overage_kwh: Decimal | None = None
    overage_cost_dkk: Decimal | None = None
    not_covered_count: int = 0
    not_covered_kwh: Decimal | None = ZERO
    not_covered_cost_dkk: Decimal | None = ZERO
    surcharge: EnergySurcharge | None = None
    surcharge_dkk: Decimal | None = None
    subscription_dkk: Decimal | None = None
    fees_dkk: Decimal | None = None
    extra_cost_dkk: Decimal | None = None
    total_estimate_dkk: Decimal | None = None
    invoiced_dkk: Decimal | None = None
    invoice_confirmed: bool = False
    quota_crossed_charge_id: int | None = None
    quota_crossed_at: datetime | None = None
    issues: list[str] = field(default_factory=list)
    status: str = STATUS_OK
    allocations: dict[int, SessionAllocation] = field(default_factory=dict)

    def add_issue(self, issue: str) -> None:
        """Add an issue code once."""
        if issue not in self.issues:
            self.issues.append(issue)


# Issues that make the calculated amounts provisional but still computable.
# Data-quality problems are included: even when the total does not depend on
# the affected value, the month is not reported as "ok".
_PROVISIONAL_ISSUES: Final = frozenset(
    {
        ISSUE_SURCHARGE_BUDGET,
        ISSUE_SESSION_NOT_FINAL,
        ISSUE_PRICE_WITHOUT_ENERGY,
        ISSUE_SYNC_INCOMPLETE,
        ISSUE_UNREADABLE_ITEMS,
        ISSUE_OPEN_SESSIONS,
        ISSUE_MISSING_FROM_API,
        ISSUE_NEGATIVE_VALUE,
        ISSUE_UNKNOWN_ENERGY,
        ISSUE_MISSING_PRICE,
        ISSUE_MISSING_CURRENCY,
        ISSUE_NON_DKK_CURRENCY,
        ISSUE_MISSING_STOP_TIME,
    }
)


def _sort_key(session: BillingSession) -> tuple[datetime, int]:
    assert session.stopped_at is not None
    return (session.stopped_at, session.charge_id)


def calculate_month(
    month: str,
    sessions: Sequence[BillingSession],
    *,
    terms: Iterable[PlanTerms] = (),
    surcharges: Mapping[str, EnergySurcharge] | None = None,
    extras: Mapping[str, MonthExtras] | None = None,
    extra_issues: Iterable[str] = (),
) -> MonthResult:
    """Calculate the budget model for one month.

    ``sessions`` must already be the sessions attributed to ``month`` (by
    local stoppedAt). Sessions without stoppedAt that were attributed to the
    month by a fallback timestamp make the ordering, and therefore the
    allocation, undetermined.
    """
    result = MonthResult(month=month)
    for issue in extra_issues:
        result.add_issue(issue)

    timed = [s for s in sessions if s.stopped_at is not None]
    untimed = [s for s in sessions if s.stopped_at is None]
    ordered = sorted(timed, key=_sort_key)
    if untimed:
        result.add_issue(ISSUE_MISSING_STOP_TIME)

    # --- Recorded figures (independent of the subscription) ---------------
    energy_known = ZERO
    energy_complete = True
    price_known = ZERO
    price_complete = True
    for session in [*ordered, *untimed]:
        result.session_count += 1
        # An unknown state is not final (the archive treats it the same way).
        if session.state is None or session.state.lower() not in TERMINAL_STATES:
            result.not_final_count += 1
            result.add_issue(ISSUE_SESSION_NOT_FINAL)
        kwh = session.consumed_kwh
        if kwh is None:
            result.unknown_energy_count += 1
            energy_complete = False
            result.add_issue(ISSUE_UNKNOWN_ENERGY)
        elif kwh < 0:
            energy_complete = False
            result.add_issue(ISSUE_NEGATIVE_VALUE)
        elif kwh == 0:
            result.zero_count += 1
        else:
            result.positive_count += 1
            energy_known += kwh
        price = _dkk_price(session, result)
        if price is None:
            price_complete = False
        elif price < 0:
            price_complete = False
            result.add_issue(ISSUE_NEGATIVE_VALUE)
        else:
            price_known += price
            if price > 0 and kwh is not None and kwh == 0:
                result.add_issue(ISSUE_PRICE_WITHOUT_ENERGY)

    result.energy_kwh_known = energy_known
    result.energy_kwh = energy_known if energy_complete else None
    result.recorded_price_known_dkk = round_money(price_known)
    result.recorded_price_dkk = round_money(price_known) if price_complete else None

    # --- Sessions marked as not covered by the package --------------------
    # (e.g. third-party chargers or roaming). They use no package kWh and
    # their whole recorded price is counted as extra cost. These figures do
    # not depend on the subscription terms.
    excluded = [s for s in [*ordered, *untimed] if s.covered is False]
    not_covered_cost: Decimal | None = ZERO
    not_covered_kwh: Decimal | None = ZERO
    for session in excluded:
        price = _cost_price(session)
        kwh = session.consumed_kwh
        result.not_covered_count += 1
        if not_covered_cost is not None:
            not_covered_cost = None if price is None else not_covered_cost + price
        if not_covered_kwh is not None:
            not_covered_kwh = None if kwh is None or kwh < 0 else not_covered_kwh + kwh
    result.not_covered_kwh = not_covered_kwh
    result.not_covered_cost_dkk = (
        round_money(not_covered_cost) if not_covered_cost is not None else None
    )

    # --- Subscription terms -----------------------------------------------
    applicable = terms_for_month(terms, month)
    result.terms = applicable
    if applicable is None:
        result.add_issue(ISSUE_NO_TERMS)
        result.status = STATUS_NOT_CONFIGURED
        for session in [*ordered, *untimed]:
            result.allocations[session.charge_id] = SessionAllocation(
                session.charge_id, ALLOC_NO_TERMS, None, None, None
            )
        _apply_extras(result, extras)
        return result
    included = applicable.included_kwh
    result.included_kwh = included
    result.subscription_dkk = round_money(applicable.subscription_dkk)

    if not applicable.eligibility_confirmed:
        # Without an explicit confirmation that the sessions are covered by
        # the subscription, the model is not applied at all.
        result.add_issue(ISSUE_ELIGIBILITY_NOT_CONFIRMED)
        for session in [*ordered, *untimed]:
            result.allocations[session.charge_id] = SessionAllocation(
                session.charge_id, ALLOC_UNDETERMINED, None, None, None
            )
        _apply_extras(result, extras)
        result.status = STATUS_UNDETERMINED
        return result

    covered_ordered = [s for s in ordered if s.covered is not False]
    covered_untimed = [s for s in untimed if s.covered is not False]
    for session in excluded:
        result.allocations[session.charge_id] = SessionAllocation(
            session.charge_id, ALLOC_NOT_COVERED, ZERO, None, _cost_price(session)
        )

    covered_energy = ZERO
    covered_complete = True
    for session in [*covered_ordered, *covered_untimed]:
        kwh = session.consumed_kwh
        if kwh is None or kwh < 0:
            covered_complete = False
        else:
            covered_energy += kwh

    # --- Package usage (independent of ordering) --------------------------
    if covered_complete:
        used: Decimal | None = min(covered_energy, included)
        result.overage_kwh = max(covered_energy - included, ZERO)
    elif covered_energy >= included:
        # Even with sessions of unknown energy the package is used up.
        used = included
        result.overage_kwh = None
    else:
        used = None
        result.overage_kwh = None
    result.included_used_kwh = used
    result.included_remaining_kwh = (included - used) if used is not None else None

    # --- Chronological allocation (determines the overage price) ----------
    # Without a reliable order (a covered session lacks stoppedAt) the split
    # of the package between sessions, and thus the overage price, is
    # undetermined.
    remaining: Decimal | None = included if not covered_untimed else None
    overage_cost_total: Decimal | None = ZERO

    for session in covered_ordered:
        kwh = session.consumed_kwh
        price = _cost_price(session)
        if kwh is not None and kwh < 0:
            alloc = SessionAllocation(session.charge_id, ALLOC_UNDETERMINED, None, None, None)
            remaining = None
        elif kwh is None:
            if remaining is not None and remaining == 0:
                # Package already used up: the whole session is overage, so
                # its share of the price is the whole (known) price.
                alloc = SessionAllocation(session.charge_id, ALLOC_OVERAGE, ZERO, None, price)
            else:
                # Unknown energy changes the allocation of every later session.
                alloc = SessionAllocation(session.charge_id, ALLOC_UNDETERMINED, None, None, None)
                remaining = None
        elif kwh == 0:
            # Conservative: a price without energy is counted as extra cost.
            alloc = SessionAllocation(session.charge_id, ALLOC_ZERO, ZERO, ZERO, price)
        elif remaining is None:
            alloc = SessionAllocation(session.charge_id, ALLOC_UNDETERMINED, None, None, None)
        elif remaining >= kwh:
            alloc = SessionAllocation(session.charge_id, ALLOC_INCLUDED, kwh, ZERO, ZERO)
            remaining -= kwh
            if remaining == 0:
                result.quota_crossed_charge_id = session.charge_id
                result.quota_crossed_at = session.stopped_at
        elif remaining == 0:
            alloc = SessionAllocation(session.charge_id, ALLOC_OVERAGE, ZERO, kwh, price)
        else:
            over = kwh - remaining
            cost = (price * over / kwh) if price is not None else None
            alloc = SessionAllocation(session.charge_id, ALLOC_SPLIT, remaining, over, cost)
            result.quota_crossed_charge_id = session.charge_id
            result.quota_crossed_at = session.stopped_at
            remaining = ZERO

        if overage_cost_total is not None:
            if alloc.status == ALLOC_UNDETERMINED or alloc.overage_cost is None:
                overage_cost_total = None
            else:
                overage_cost_total += alloc.overage_cost
        result.allocations[session.charge_id] = alloc

    for session in covered_untimed:
        result.allocations[session.charge_id] = SessionAllocation(
            session.charge_id, ALLOC_UNDETERMINED, None, None, None
        )
        overage_cost_total = None

    result.overage_cost_dkk = (
        round_money(overage_cost_total) if overage_cost_total is not None else None
    )

    # --- Energy surcharge -------------------------------------------------
    surcharge = (surcharges or {}).get(month)
    result.surcharge = surcharge
    if surcharge is None:
        if used is not None and used == 0:
            # No package kWh used: the surcharge is 0 whatever the rate is.
            result.surcharge_dkk = ZERO
        else:
            result.add_issue(ISSUE_SURCHARGE_MISSING)
            result.surcharge_dkk = None
    else:
        if surcharge.status != "published":
            result.add_issue(ISSUE_SURCHARGE_BUDGET)
        result.surcharge_dkk = (
            round_money(used * surcharge.rate_dkk_per_kwh) if used is not None else None
        )

    _apply_extras(result, extras)

    # --- Totals (sum of rounded components) -------------------------------
    if (
        result.overage_cost_dkk is not None
        and result.surcharge_dkk is not None
        and result.not_covered_cost_dkk is not None
    ):
        extra = result.overage_cost_dkk + result.surcharge_dkk + result.not_covered_cost_dkk
        if result.fees_dkk is not None:
            extra += result.fees_dkk
        result.extra_cost_dkk = extra
        result.total_estimate_dkk = result.subscription_dkk + extra
    else:
        result.extra_cost_dkk = None
        result.total_estimate_dkk = None

    result.status = _status(result)
    return result


def _dkk_price(session: BillingSession, result: MonthResult | None) -> Decimal | None:
    """Return the session price if it is a DKK amount, else None."""
    if session.price is None:
        if result is not None:
            result.add_issue(ISSUE_MISSING_PRICE)
        return None
    if session.price == 0:
        # Zero is zero in every currency.
        return ZERO
    currency = (session.currency or "").strip().upper()
    if not currency:
        if result is not None:
            result.add_issue(ISSUE_MISSING_CURRENCY)
        return None
    if currency != CURRENCY_DKK:
        if result is not None:
            result.add_issue(ISSUE_NON_DKK_CURRENCY)
        return None
    return session.price


def _cost_price(session: BillingSession) -> Decimal | None:
    """DKK price usable in cost sums: a negative price counts as unknown."""
    price = _dkk_price(session, None)
    return None if price is not None and price < 0 else price


def _apply_extras(result: MonthResult, extras: Mapping[str, MonthExtras] | None) -> None:
    info = (extras or {}).get(result.month)
    fees: Decimal | None = None
    if result.terms is not None and result.terms.monthly_fees_dkk is not None:
        fees = result.terms.monthly_fees_dkk
    if info is not None and info.fees_dkk is not None:
        fees = (fees or ZERO) + info.fees_dkk
    # Fees are only included when separately stated; otherwise None ("before fees").
    result.fees_dkk = round_money(fees) if fees is not None else None
    if info is None:
        return
    result.invoiced_dkk = (
        round_money(info.invoiced_dkk) if info.invoiced_dkk is not None else None
    )
    result.invoice_confirmed = bool(info.invoice_confirmed and info.invoiced_dkk is not None)


def _status(result: MonthResult) -> str:
    if result.terms is None:
        return STATUS_NOT_CONFIGURED
    if result.total_estimate_dkk is None or ISSUE_ELIGIBILITY_NOT_CONFIRMED in result.issues:
        return STATUS_UNDETERMINED
    if any(issue in _PROVISIONAL_ISSUES for issue in result.issues):
        return STATUS_PROVISIONAL
    return STATUS_OK


def current_month(now: datetime, tz: ZoneInfo) -> str:
    """Return the current local month key."""
    return month_of(now, tz)


def first_day(month: str) -> date:
    """Return the first date of a month key."""
    year, mon = parse_month(month)
    return date(year, mon, 1)
