"""Shared helpers for the tests (synthetic data only)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from custom_components.norlys_public_charging.billing import (
    BillingSession,
    EnergySurcharge,
    PlanTerms,
)
from custom_components.norlys_public_charging.models import parse_datetime

from .fake_monta import make_charge

FIXTURES = Path(__file__).parent / "fixtures"
CPH = ZoneInfo("Europe/Copenhagen")
SYNTHETIC_ID_BASE = 900_000


def load_november() -> dict[str, Any]:
    """The November 2026 fixture (29 rows, no real identifiers)."""
    return json.loads((FIXTURES / "norlys_november_2026.json").read_text(encoding="utf-8"))


def november_sessions() -> list[BillingSession]:
    """Fixture rows as budget-model input with synthetic ids."""
    rows = load_november()["rows"]
    sessions = []
    for index, row in enumerate(rows):
        stopped = parse_datetime(row["stopped_at"])
        sessions.append(
            BillingSession(
                charge_id=SYNTHETIC_ID_BASE + index + 1,
                stopped_at=stopped,
                consumed_kwh=Decimal(row["consumed_kwh"]),
                price=Decimal(row["recorded_price_dkk"]),
                currency="DKK",
                state="completed",
            )
        )
    return sessions


def november_payloads() -> list[dict[str, Any]]:
    """Fixture rows as Monta ``Charge`` payloads with synthetic ids and times."""
    rows = load_november()["rows"]
    payloads = []
    for index, row in enumerate(rows):
        stopped = parse_datetime(row["stopped_at"])
        assert stopped is not None
        started = stopped - timedelta(minutes=75)
        payloads.append(
            make_charge(
                SYNTHETIC_ID_BASE + index + 1,
                created_at=started - timedelta(minutes=1),
                started_at=started,
                stopped_at=stopped,
                kwh=row["consumed_kwh"],
                price=row["recorded_price_dkk"],
            )
        )
    return payloads


def plan(
    included: str = "250",
    subscription: str = "499",
    *,
    valid_from: str = "2026-01",
    valid_to: str | None = None,
    confirmed: bool = True,
    name: str = "Oplad Ude 15",
    fees: str | None = None,
) -> PlanTerms:
    """Subscription terms for tests."""
    return PlanTerms(
        valid_from=valid_from,
        valid_to=valid_to,
        plan_name=name,
        included_kwh=Decimal(included),
        subscription_dkk=Decimal(subscription),
        eligibility_confirmed=confirmed,
        monthly_fees_dkk=Decimal(fees) if fees is not None else None,
    )


def surcharge(month: str, rate: str, status: str = "published") -> dict[str, EnergySurcharge]:
    """A surcharge mapping for one month."""
    return {month: EnergySurcharge(month=month, rate_dkk_per_kwh=Decimal(rate), status=status)}


def utc(*args: int) -> datetime:
    """Aware UTC datetime."""
    return datetime(*args, tzinfo=timezone.utc)


async def run_blocking(func: Callable[..., Any], *args: Any) -> Any:
    """Run blocking archive work in a worker thread (like Home Assistant does)."""
    return await asyncio.get_running_loop().run_in_executor(None, func, *args)


class FakeClock:
    """Controllable clock for sync/rate limiter tests."""

    def __init__(self, start: datetime) -> None:
        self.value = start

    def __call__(self) -> datetime:
        return self.value

    def advance(self, **kwargs: float) -> None:
        self.value += timedelta(**kwargs)
