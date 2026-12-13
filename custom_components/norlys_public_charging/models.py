"""Data models for Monta charge records (``Charge`` in the Monta Public API).

The parser is deliberately tolerant: missing or malformed fields become
``None`` (never 0) so the budget model can flag them as data limitations.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
import hashlib
import json
import re
from typing import Any

from .billing import FINAL_STATE, BillingSession, to_decimal


class InvalidChargeError(ValueError):
    """Raised when a charge payload cannot be identified."""


def account_key_for(user_id: int) -> str:
    """Stable account key derived from the Monta user id (a pseudonym).

    Used as config entry unique id and in the archive file name so the raw
    Monta account identifier does not appear in file names, entity ids or
    diagnostics. It is not a secret: a numeric user id could be recovered by
    trying candidate ids, so it must not be relied on for confidentiality.
    """
    digest = hashlib.sha256(f"norlys_public_charging:{int(user_id)}".encode()).hexdigest()
    return digest[:20]


# Timestamps outside [PLAUSIBLE_FROM, PLAUSIBLE_UNTIL) are treated as unknown
# (e.g. the sentinels 1970-01-01 and 9999-12-31). In every time zone the range
# lies inside the months that can be shown and entered (2000-01 to 2099-12), so
# a charge is never attributed to a month that cannot be shown; a charge whose
# stop time is unknown is attributed by its start time and flagged instead.
PLAUSIBLE_FROM = datetime(2000, 1, 2, tzinfo=UTC)
PLAUSIBLE_UNTIL = datetime(2099, 12, 31, tzinfo=UTC)


def parse_datetime(value: Any) -> datetime | None:
    """Parse an ISO 8601 timestamp into an aware UTC datetime."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        result = datetime.fromisoformat(text)
        if result.tzinfo is None:
            # Monta documents UTC timestamps; treat naive values as UTC.
            result = result.replace(tzinfo=UTC)
        result = result.astimezone(UTC)
    except (ValueError, OverflowError):
        # e.g. "0001-01-01T00:00:00+01:00" cannot be expressed in UTC.
        return None
    if not PLAUSIBLE_FROM <= result < PLAUSIBLE_UNTIL:
        return None
    return result


# For a charge without a usable id: it can still be billed in any later month.
UNREADABLE_OPEN = "open"


def unreadable_until(payload: Any) -> str | None:
    """The latest time a charge without a usable id can be billed at.

    Returns the time (ISO UTC) the billing model would attribute the charge
    by (stoppedAt, or startedAt/createdAt for a completed charge without
    one), UNREADABLE_OPEN while the charge can still stop later, or None if
    no time is known for a completed charge.
    """
    if not isinstance(payload, Mapping):
        return UNREADABLE_OPEN
    stopped = parse_datetime(payload.get("stoppedAt"))
    if stopped is not None:
        return format_datetime(stopped)
    state = payload.get("state")
    if not (isinstance(state, str) and state.strip().lower() == FINAL_STATE):
        # Normalised as in parse_charge: an unknown state is not final.
        return UNREADABLE_OPEN
    started = parse_datetime(payload.get("startedAt")) or parse_datetime(payload.get("createdAt"))
    return format_datetime(started)


def unreadable_from(payload: Any) -> str | None:
    """The earliest time a charge without a usable id can be billed at (ISO UTC).

    Its stop time if known; otherwise its start (or creation) time, which a
    completed charge without a stop time is billed by. A charge that is still
    open stops no earlier than that. None if no time is known.
    """
    if not isinstance(payload, Mapping):
        return None
    return format_datetime(
        parse_datetime(payload.get("stoppedAt"))
        or parse_datetime(payload.get("startedAt"))
        or parse_datetime(payload.get("createdAt"))
    )


def merge_unreadable_until(first: str | None, second: str | None) -> str | None:
    """The later of two unreadable_until values (open is the latest)."""
    if UNREADABLE_OPEN in (first, second):
        return UNREADABLE_OPEN
    if first is None or second is None:
        return first or second
    return max(first, second)  # same ISO UTC format: text order is time order


def merge_unreadable_from(first: str | None, second: str | None) -> str | None:
    """The earlier of two unreadable_from values (None: unknown, ignored)."""
    if first is None or second is None:
        return first or second
    return min(first, second)


def format_datetime(value: datetime | None) -> str | None:
    """Format an aware datetime as a sortable ISO 8601 UTC string."""
    if value is None:
        return None
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _currency(payload: Mapping[str, Any]) -> str | None:
    currency = payload.get("currency")
    if isinstance(currency, Mapping):
        for key in ("identifier", "code", "currency"):
            value = currency.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip().upper()
        return None
    if isinstance(currency, str) and currency.strip():
        return currency.strip().upper()
    for key in ("currencyIdentifier", "currencyCode"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().upper()
    return None


# Integers the archive can store (SQLite INTEGER is a signed 64-bit value).
_INT_MIN = -(2**63)
_INT_MAX = 2**63 - 1
# At most 19 digits: longer values are out of range anyway, and int() refuses
# strings over 4300 digits.
_ASCII_DIGITS_RE = re.compile(r"[0-9]{1,19}")


def _int_or_none(value: Any) -> int | None:
    """An integer, or None for anything else (never raises)."""
    result: int | None = None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        result = value
    elif isinstance(value, str) and _ASCII_DIGITS_RE.fullmatch(value.strip()):
        # ASCII only: str.isdigit() also accepts "²" or "①", which int() rejects.
        result = int(value.strip())
    elif (
        isinstance(value, Decimal)
        and value.is_finite()
        and value.adjusted() < 19  # no huge integers from e.g. "1E+999999"
        and value == value.to_integral_value()
    ):
        result = int(value)
    if result is None or not _INT_MIN <= result <= _INT_MAX:
        return None
    return result


def _short_text(value: Any, limit: int = 200) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()[:limit]
    return None


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        # Keep the exact textual value from the API.
        return str(value)
    raise TypeError(f"Unsupported type {type(value)!r}")


def dump_json(payload: Any) -> str:
    """Serialize a payload that may contain Decimal values."""
    return json.dumps(payload, default=_json_default, separators=(",", ":"), sort_keys=True)


def load_json(text: str) -> Any:
    """Deserialize JSON with exact decimals."""
    return json.loads(text, parse_float=Decimal)


@dataclass(frozen=True, slots=True)
class ChargeRecord:
    """A normalised Monta charge (one charging session)."""

    charge_id: int
    created_at: datetime | None
    updated_at: datetime | None
    started_at: datetime | None
    stopped_at: datetime | None
    state: str | None
    consumed_kwh: Decimal | None
    price: Decimal | None
    currency: str | None
    stop_reason: str | None
    failure_reason: str | None
    charge_point_id: int | None
    human_readable_id: str | None
    raw: Mapping[str, Any] = field(default_factory=dict, compare=False, repr=False)

    @property
    def duration_seconds(self) -> int | None:
        """Return the session duration in seconds when known."""
        if self.started_at is None or self.stopped_at is None:
            return None
        seconds = int((self.stopped_at - self.started_at).total_seconds())
        return seconds if seconds >= 0 else None

    def to_billing_session(self) -> BillingSession:
        """Return the subset used by the budget model."""
        return BillingSession(
            charge_id=self.charge_id,
            stopped_at=self.stopped_at,
            consumed_kwh=self.consumed_kwh,
            price=self.price,
            currency=self.currency,
            state=self.state,
            started_at=self.started_at,
            created_at=self.created_at,
        )


def parse_charge(payload: Mapping[str, Any]) -> ChargeRecord:
    """Parse one element of the ``data`` array returned by GET /charges."""
    if not isinstance(payload, Mapping):
        raise InvalidChargeError("Charge payload is not an object")
    charge_id = _int_or_none(payload.get("id"))
    if charge_id is None:
        raise InvalidChargeError("Charge payload has no numeric id")
    state = payload.get("state")
    return ChargeRecord(
        charge_id=charge_id,
        created_at=parse_datetime(payload.get("createdAt")),
        updated_at=parse_datetime(payload.get("updatedAt")),
        started_at=parse_datetime(payload.get("startedAt")),
        stopped_at=parse_datetime(payload.get("stoppedAt")),
        state=state.strip().lower() if isinstance(state, str) and state.strip() else None,
        consumed_kwh=to_decimal(payload.get("consumedKwh")),
        price=to_decimal(payload.get("price")),
        currency=_currency(payload),
        stop_reason=_short_text(payload.get("stopReason")),
        failure_reason=_short_text(payload.get("failureReason")),
        charge_point_id=_int_or_none(payload.get("chargePointId")),
        human_readable_id=_short_text(payload.get("humanReadableId"), 40),
        raw=dict(payload),
    )
