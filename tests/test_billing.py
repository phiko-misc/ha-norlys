"""Budget model tests (pure Decimal arithmetic, no Home Assistant)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from custom_components.norlys_public_charging.billing import (
    ALLOC_INCLUDED,
    ALLOC_NOT_COVERED,
    ALLOC_OVERAGE,
    ALLOC_SPLIT,
    ALLOC_UNDETERMINED,
    ALLOC_ZERO,
    ISSUE_ELIGIBILITY_NOT_CONFIRMED,
    ISSUE_MISSING_CURRENCY,
    ISSUE_MISSING_PRICE,
    ISSUE_MISSING_STOP_TIME,
    ISSUE_NEGATIVE_VALUE,
    ISSUE_NO_TERMS,
    ISSUE_NON_DKK_CURRENCY,
    ISSUE_SESSION_NOT_FINAL,
    ISSUE_SURCHARGE_BUDGET,
    ISSUE_SURCHARGE_MISSING,
    ISSUE_UNKNOWN_ENERGY,
    ISSUE_UNREADABLE_ITEMS,
    STATUS_NOT_CONFIGURED,
    STATUS_OK,
    STATUS_PROVISIONAL,
    STATUS_UNDETERMINED,
    BillingSession,
    MonthExtras,
    add_months,
    calculate_month,
    is_valid_month,
    month_bounds_utc,
    month_of,
    month_range,
    round_money,
    terms_for_month,
    to_decimal,
)
from custom_components.norlys_public_charging.history import _safe_text
from custom_components.norlys_public_charging.models import (
    UNREADABLE_OPEN,
    InvalidChargeError,
    merge_unreadable_from,
    merge_unreadable_until,
    parse_charge,
    parse_datetime,
    unreadable_from,
    unreadable_until,
)

from .fake_monta import make_charge
from .helpers import CPH, load_november, november_sessions, plan, surcharge, utc


def _session(charge_id: int, stopped: datetime | None, kwh: str | None, price: str | None,
             **kwargs: object) -> BillingSession:
    return BillingSession(
        charge_id=charge_id,
        stopped_at=stopped,
        consumed_kwh=None if kwh is None else Decimal(kwh),
        price=None if price is None else Decimal(price),
        currency=kwargs.pop("currency", "DKK"),  # type: ignore[arg-type]
        state=kwargs.pop("state", "completed"),  # type: ignore[arg-type]
        **kwargs,  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# November 2026 regression (fixture with synthetic ids)
# ---------------------------------------------------------------------------


def test_november_fixture_summary() -> None:
    """29 rows, 23 positive, 6 zero, 482.72 kWh and 1692.30 DKK recorded."""
    result = calculate_month(
        "2026-11", november_sessions(), terms=[plan()], surcharges=surcharge("2026-11", "1.35")
    )
    assert result.session_count == 29
    assert result.positive_count == 23
    assert result.zero_count == 6
    assert result.energy_kwh == Decimal("482.72")
    assert result.recorded_price_dkk == Decimal("1692.30")


def test_november_oplad_ude_15() -> None:
    """Overage 232.72 kWh, 814.37 DKK, surcharge 337.50, extra 1151.87, total 1650.87."""
    result = calculate_month(
        "2026-11", november_sessions(), terms=[plan()], surcharges=surcharge("2026-11", "1.35")
    )
    assert result.included_used_kwh == Decimal("250")
    assert result.included_remaining_kwh == Decimal("0")
    assert result.overage_kwh == Decimal("232.72")
    assert result.overage_cost_dkk == Decimal("814.37")
    assert result.surcharge_dkk == Decimal("337.50")
    assert result.subscription_dkk == Decimal("499.00")
    assert result.fees_dkk is None
    assert result.extra_cost_dkk == Decimal("1151.87")
    assert result.total_estimate_dkk == Decimal("1650.87")
    assert result.quota_crossed_at == datetime(2026, 11, 19, 13, 47, 27, tzinfo=UTC)
    assert result.status == STATUS_OK
    assert result.issues == []


def test_november_matches_fixture_scenarios() -> None:
    """Both scenarios stated in the fixture are reproduced exactly."""
    fixture = load_november()
    for scenario in fixture["scenarios"]:
        result = calculate_month(
            "2026-11",
            november_sessions(),
            terms=[plan(str(scenario["included_kwh"]), str(scenario["subscription_dkk"]))],
            surcharges=surcharge("2026-11", fixture["energy_surcharge"]["dkk_per_used_included_kwh"]),
        )
        assert result.overage_kwh == Decimal(str(scenario["overage_kwh"]))
        assert result.overage_cost_dkk == round_money(Decimal(str(scenario["overage_estimate_dkk"])))
        assert result.surcharge_dkk == round_money(Decimal(str(scenario["energy_surcharge_dkk"])))
        assert result.extra_cost_dkk == round_money(Decimal(str(scenario["extra_estimate_dkk"])))
        assert result.total_estimate_dkk == round_money(Decimal(str(scenario["total_estimate_dkk"])))
        crossed = scenario["quota_crossed_session_stopped_at"]
        assert result.quota_crossed_at is not None
        assert result.quota_crossed_at.strftime("%Y-%m-%dT%H:%M:%SZ") == crossed


def test_november_split_session_and_allocations() -> None:
    """The session crossing the limit is split proportionally; later ones are overage."""
    result = calculate_month(
        "2026-11", november_sessions(), terms=[plan()], surcharges=surcharge("2026-11", "1.35")
    )
    statuses = [alloc.status for alloc in result.allocations.values()]
    assert statuses.count(ALLOC_SPLIT) == 1
    assert statuses.count(ALLOC_ZERO) == 6
    split = next(a for a in result.allocations.values() if a.status == ALLOC_SPLIT)
    assert split.included_kwh is not None and split.overage_kwh is not None
    included_sum = sum(
        (a.included_kwh for a in result.allocations.values() if a.included_kwh is not None),
        Decimal(0),
    )
    assert included_sum == Decimal("250")
    overage_sum = sum(
        (a.overage_kwh for a in result.allocations.values() if a.overage_kwh is not None),
        Decimal(0),
    )
    assert overage_sum == Decimal("232.72")


def test_wallet_settlement_is_not_a_reimbursement() -> None:
    """The wallet settlement line is not part of the model (recorded prices stay 1692.30)."""
    fixture = load_november()
    settlement = fixture["wallet_settlement_example"]
    assert settlement["description"].startswith("Operatørtransaktion")
    result = calculate_month(
        "2026-11", november_sessions(), terms=[plan()], surcharges=surcharge("2026-11", "1.35")
    )
    # The model never subtracts the settlement and the invoiced amount stays unknown.
    assert result.recorded_price_dkk == Decimal("1692.30")
    assert result.total_estimate_dkk == Decimal("1650.87")
    assert result.invoiced_dkk is None
    assert result.invoice_confirmed is False


# ---------------------------------------------------------------------------
# Data quality
# ---------------------------------------------------------------------------


def test_zero_kwh_rows_are_kept_and_positive_energy_with_error_counts() -> None:
    """A stopReason with an error does not discard positive energy."""
    zero = parse_charge(
        make_charge(1, created_at=utc(2026, 5, 2, 9), started_at=utc(2026, 5, 2, 9),
                    stopped_at=utc(2026, 5, 2, 10), kwh="0", price="0", stop_reason="ERROR")
    )
    errored = parse_charge(
        make_charge(2, created_at=utc(2026, 5, 3, 9), started_at=utc(2026, 5, 3, 9),
                    stopped_at=utc(2026, 5, 3, 10), kwh="12.5", price="40.00",
                    stop_reason="CHARGER_ERROR")
    )
    assert errored.stop_reason == "CHARGER_ERROR"
    sessions = [zero.to_billing_session(), errored.to_billing_session()]
    result = calculate_month("2026-05", sessions, terms=[plan()], surcharges=surcharge("2026-05", "0"))
    assert result.session_count == 2
    assert result.zero_count == 1
    assert result.energy_kwh == Decimal("12.5")
    assert result.allocations[1].status == ALLOC_ZERO
    assert result.allocations[2].status == ALLOC_INCLUDED


def test_missing_energy_makes_results_unknown_not_zero() -> None:
    sessions = [
        _session(1, utc(2026, 5, 2, 10), "100", "300.00"),
        _session(2, utc(2026, 5, 3, 10), None, "50.00"),
        _session(3, utc(2026, 5, 4, 10), "200", "600.00"),
    ]
    result = calculate_month("2026-05", sessions, terms=[plan()], surcharges=surcharge("2026-05", "0"))
    assert result.energy_kwh is None
    assert result.energy_kwh_known == Decimal("300")
    assert ISSUE_UNKNOWN_ENERGY in result.issues
    # Known energy already exceeds the package: used is the full package...
    assert result.included_used_kwh == Decimal("250")
    # ...but the overage and its price are undetermined.
    assert result.overage_kwh is None
    assert result.allocations[2].status == ALLOC_UNDETERMINED
    assert result.allocations[3].status == ALLOC_UNDETERMINED
    assert result.overage_cost_dkk is None
    assert result.extra_cost_dkk is None
    assert result.total_estimate_dkk is None
    assert result.status == STATUS_UNDETERMINED


def test_unknown_energy_after_package_used_up_is_overage() -> None:
    sessions = [
        _session(1, utc(2026, 5, 2, 10), "250", "800.00"),
        _session(2, utc(2026, 5, 3, 10), None, "50.00"),
    ]
    result = calculate_month("2026-05", sessions, terms=[plan()], surcharges=surcharge("2026-05", "0"))
    assert result.allocations[2].status == ALLOC_OVERAGE
    assert result.overage_cost_dkk == Decimal("50.00")
    assert result.overage_kwh is None  # energy still unknown


def test_missing_price_and_currency_are_visible() -> None:
    sessions = [
        _session(1, utc(2026, 5, 2, 10), "10", None),
        _session(2, utc(2026, 5, 3, 10), "10", "30.00", currency=None),
        _session(3, utc(2026, 5, 4, 10), "10", "3.00", currency="EUR"),
    ]
    result = calculate_month("2026-05", sessions, terms=[plan()], surcharges=surcharge("2026-05", "0"))
    assert result.recorded_price_dkk is None
    assert {ISSUE_MISSING_PRICE, ISSUE_MISSING_CURRENCY, ISSUE_NON_DKK_CURRENCY} <= set(result.issues)
    assert result.energy_kwh == Decimal("30")


def test_missing_stop_time_is_flagged() -> None:
    sessions = [_session(1, None, "10", "30.00"), _session(2, utc(2026, 5, 3, 10), "5", "15.00")]
    result = calculate_month("2026-05", sessions, terms=[plan()], surcharges=surcharge("2026-05", "0"))
    assert ISSUE_MISSING_STOP_TIME in result.issues
    assert result.overage_cost_dkk is None
    assert result.status == STATUS_UNDETERMINED


def test_open_session_is_provisional() -> None:
    sessions = [_session(1, utc(2026, 5, 2, 10), "10", "30.00", state="charging")]
    result = calculate_month("2026-05", sessions, terms=[plan()], surcharges=surcharge("2026-05", "0"))
    assert ISSUE_SESSION_NOT_FINAL in result.issues
    assert result.status == STATUS_PROVISIONAL


def test_missing_surcharge_is_never_taken_from_previous_month() -> None:
    sessions = [_session(1, utc(2026, 12, 2, 10), "300", "1000.00")]
    result = calculate_month(
        "2026-12", sessions, terms=[plan()], surcharges=surcharge("2026-11", "1.35")
    )
    assert result.surcharge is None
    assert result.surcharge_dkk is None
    assert ISSUE_SURCHARGE_MISSING in result.issues
    assert result.extra_cost_dkk is None
    assert result.total_estimate_dkk is None
    assert result.status == STATUS_UNDETERMINED


def test_budget_surcharge_is_provisional() -> None:
    sessions = [_session(1, utc(2026, 12, 2, 10), "100", "300.00")]
    result = calculate_month(
        "2026-12", sessions, terms=[plan()], surcharges=surcharge("2026-12", "1.00", "budget")
    )
    assert result.surcharge_dkk == Decimal("100.00")
    assert ISSUE_SURCHARGE_BUDGET in result.issues
    assert result.status == STATUS_PROVISIONAL


def test_no_terms_and_unconfirmed_eligibility() -> None:
    sessions = [_session(1, utc(2026, 5, 2, 10), "10", "30.00")]
    result = calculate_month("2026-05", sessions, terms=[], surcharges=surcharge("2026-05", "0"))
    assert result.status == STATUS_NOT_CONFIGURED
    assert ISSUE_NO_TERMS in result.issues
    assert result.recorded_price_dkk == Decimal("30.00")
    result = calculate_month(
        "2026-05", sessions, terms=[plan(confirmed=False)], surcharges=surcharge("2026-05", "0")
    )
    assert result.status == STATUS_UNDETERMINED
    assert ISSUE_ELIGIBILITY_NOT_CONFIRMED in result.issues
    assert result.overage_kwh is None
    assert result.total_estimate_dkk is None


def test_not_covered_session_does_not_use_package() -> None:
    sessions = [
        _session(1, utc(2026, 5, 2, 10), "200", "600.00"),
        _session(2, utc(2026, 5, 3, 10), "100", "450.00", covered=False),
        _session(3, utc(2026, 5, 4, 10), "100", "300.00"),
    ]
    result = calculate_month("2026-05", sessions, terms=[plan()], surcharges=surcharge("2026-05", "0"))
    assert result.allocations[2].status == ALLOC_NOT_COVERED
    assert result.not_covered_cost_dkk == Decimal("450.00")
    assert result.included_used_kwh == Decimal("250")
    assert result.overage_kwh == Decimal("50")
    # Session 3: 50 kWh package, 50 kWh overage -> half of 300.
    assert result.overage_cost_dkk == Decimal("150.00")
    assert result.extra_cost_dkk == Decimal("600.00")


def test_fees_only_when_stated_and_invoice_is_separate() -> None:
    sessions = [_session(1, utc(2026, 5, 2, 10), "10", "30.00")]
    extras = {"2026-05": MonthExtras("2026-05", fees_dkk=Decimal("6.75"),
                                     invoiced_dkk=Decimal("505.75"), invoice_confirmed=True)}
    result = calculate_month(
        "2026-05", sessions, terms=[plan()], surcharges=surcharge("2026-05", "0"), extras=extras
    )
    assert result.fees_dkk == Decimal("6.75")
    assert result.extra_cost_dkk == Decimal("6.75")
    assert result.total_estimate_dkk == Decimal("505.75")
    assert result.invoiced_dkk == Decimal("505.75")
    assert result.invoice_confirmed is True


# ---------------------------------------------------------------------------
# Terms periods, months, DST
# ---------------------------------------------------------------------------


def test_terms_periods_do_not_rewrite_past_months() -> None:
    old = plan(valid_from="2026-01", valid_to="2026-10")
    new = plan("400", "699", valid_from="2026-11", name="Oplad Ude 25")
    assert terms_for_month([old, new], "2026-10") == old
    assert terms_for_month([old, new], "2026-11") == new
    assert terms_for_month([old, new], "2025-12") is None


def test_month_helpers() -> None:
    assert add_months("2026-12", 1) == "2027-01"
    assert add_months("2026-01", -1) == "2025-12"
    assert month_range("2026-11", "2027-02") == ["2026-11", "2026-12", "2027-01", "2027-02"]
    assert to_decimal("1,35") == Decimal("1.35")
    assert to_decimal("") is None
    assert to_decimal(None) is None
    assert to_decimal(0.1) == Decimal("0.1")


@pytest.mark.parametrize(
    ("month", "start", "end"),
    [
        # Winter time (UTC+1)
        ("2026-11", utc(2026, 10, 31, 23), utc(2026, 11, 30, 23)),
        # March: starts in winter time, ends in summer time (UTC+2)
        ("2026-03", utc(2026, 2, 28, 23), utc(2026, 3, 31, 22)),
        # October: starts in summer time, ends in winter time
        ("2026-10", utc(2026, 9, 30, 22), utc(2026, 10, 31, 23)),
    ],
)
def test_month_bounds_handle_dst(month: str, start: datetime, end: datetime) -> None:
    assert month_bounds_utc(month, CPH) == (start, end)


def test_sessions_are_grouped_by_local_stop_time() -> None:
    # 23:30 UTC on 31 October is 00:30 local on 1 November (winter time).
    assert month_of(utc(2026, 10, 31, 23, 30), CPH) == "2026-11"
    # 21:59 UTC on 31 March is 23:59 local (summer time) -> still March.
    assert month_of(utc(2026, 3, 31, 21, 59), CPH) == "2026-03"
    assert month_of(utc(2026, 3, 31, 22, 0), CPH) == "2026-04"
    # The DST change itself (29 March 2026, 01:00 UTC) stays in March.
    assert month_of(utc(2026, 3, 29, 1, 0) + timedelta(minutes=30), CPH) == "2026-03"


def test_decimal_precision_no_float_artifacts() -> None:
    sessions = [_session(i, utc(2026, 5, 1 + i, 10), "0.1", "0.35") for i in range(1, 11)]
    result = calculate_month("2026-05", sessions, terms=[plan()], surcharges=surcharge("2026-05", "0"))
    assert result.energy_kwh == Decimal("1.0")
    assert result.recorded_price_dkk == Decimal("3.50")


def test_unknown_state_is_not_final() -> None:
    sessions = [_session(1, utc(2026, 5, 2, 10), "10", "30.00", state=None)]
    result = calculate_month("2026-05", sessions, terms=[plan()], surcharges=surcharge("2026-05", "1"))
    assert ISSUE_SESSION_NOT_FINAL in result.issues
    assert result.not_final_count == 1
    assert result.status == STATUS_PROVISIONAL


def test_negative_price_is_never_used_as_an_amount() -> None:
    sessions = [
        _session(1, utc(2026, 5, 2, 10), "300", "1000.00"),
        _session(2, utc(2026, 5, 3, 10), "10", "-35.00"),
    ]
    result = calculate_month("2026-05", sessions, terms=[plan()], surcharges=surcharge("2026-05", "1"))
    assert ISSUE_NEGATIVE_VALUE in result.issues
    assert result.recorded_price_dkk is None
    # Session 2 is entirely overage with an invalid price: not a credit of 35 DKK.
    assert result.allocations[2].overage_cost is None
    assert result.overage_cost_dkk is None
    assert result.total_estimate_dkk is None
    assert result.status == STATUS_UNDETERMINED


def test_negative_price_inside_the_package_keeps_the_total_but_is_provisional() -> None:
    sessions = [_session(1, utc(2026, 5, 2, 10), "10", "-35.00")]
    result = calculate_month("2026-05", sessions, terms=[plan()], surcharges=surcharge("2026-05", "1"))
    assert result.total_estimate_dkk == Decimal("509.00")
    assert result.status == STATUS_PROVISIONAL


@pytest.mark.parametrize("currency", [None, "", "EUR"])
def test_zero_price_needs_no_currency(currency: str | None) -> None:
    sessions = [
        _session(1, utc(2026, 5, 2, 10), "100", "350.00"),
        _session(2, utc(2026, 5, 3, 10), "0", "0", currency=currency),
    ]
    result = calculate_month("2026-05", sessions, terms=[plan()], surcharges=surcharge("2026-05", "1"))
    assert result.recorded_price_dkk == Decimal("350.00")
    assert ISSUE_MISSING_CURRENCY not in result.issues
    assert result.total_estimate_dkk == Decimal("599.00")
    assert result.status == STATUS_OK


def test_month_without_package_use_needs_no_surcharge_rate() -> None:
    result = calculate_month("2026-05", [], terms=[plan()], surcharges={})
    assert result.surcharge_dkk == Decimal("0")
    assert ISSUE_SURCHARGE_MISSING not in result.issues
    assert result.total_estimate_dkk == Decimal("499.00")
    assert result.status == STATUS_OK
    # With usage the missing rate is never assumed to be 0.
    sessions = [_session(1, utc(2026, 5, 2, 10), "1", "3.50")]
    result = calculate_month("2026-05", sessions, terms=[plan()], surcharges={})
    assert result.surcharge_dkk is None
    assert result.total_estimate_dkk is None


def test_not_covered_figures_do_not_depend_on_terms() -> None:
    sessions = [
        _session(1, utc(2026, 5, 2, 10), "10", "30.00"),
        _session(2, utc(2026, 5, 3, 10), "20", "80.00", covered=False),
    ]
    for terms in ([], [plan(confirmed=False)]):
        result = calculate_month("2026-05", sessions, terms=terms, surcharges=surcharge("2026-05", "1"))
        assert result.not_covered_count == 1
        assert result.not_covered_kwh == Decimal("20")
        assert result.not_covered_cost_dkk == Decimal("80.00")
    sessions[1] = _session(2, utc(2026, 5, 3, 10), "20", None, covered=False)
    result = calculate_month("2026-05", sessions, terms=[], surcharges=surcharge("2026-05", "1"))
    assert result.not_covered_cost_dkk is None  # unknown, not 0


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        ("2026-11", True),
        ("2026-11\n", False),
        (" 2026-11", False),
        ("2026-13", False),
        ("0001-01", False),
        ("9999-12", False),
        ("2026-1", False),
        ("20\u0662\u0666-11", False),  # Arabic-Indic digits
        ("２０２６-11", False),  # full-width digits
    ],
)
def test_month_format_is_strict(value: str, valid: bool) -> None:
    assert is_valid_month(value) is valid


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("=1+1", "'=1+1"),
        ("bil;=HYPERLINK(1)", "bil;'=HYPERLINK(1)"),
        ("bil, +cmd", "bil, '+cmd"),
        ("linje\n@SUM(1)", "linje\n'@SUM(1)"),
        ("  -2", "'  -2"),
        ("Clever, betalt separat", "Clever, betalt separat"),
        (None, ""),
    ],
)
def test_csv_text_cannot_start_a_formula_in_any_dialect(text: str | None, expected: str) -> None:
    assert _safe_text(text) == expected


@pytest.mark.parametrize(
    ("sessions", "issue"),
    [
        # Energy unknown, but the package is used up by known energy.
        ([_session(1, utc(2026, 5, 2, 10), "250", "800.00"),
          _session(2, utc(2026, 5, 3, 10), None, "50.00")], ISSUE_UNKNOWN_ENERGY),
        ([_session(1, utc(2026, 5, 2, 10), "10", None)], ISSUE_MISSING_PRICE),
        ([_session(1, utc(2026, 5, 2, 10), "10", "30.00", currency=None)], ISSUE_MISSING_CURRENCY),
        ([_session(1, utc(2026, 5, 2, 10), "10", "3.00", currency="EUR")], ISSUE_NON_DKK_CURRENCY),
    ],
)
def test_data_quality_issues_make_a_known_total_provisional(
    sessions: list[BillingSession], issue: str
) -> None:
    result = calculate_month("2026-05", sessions, terms=[plan()], surcharges=surcharge("2026-05", "0"))
    assert issue in result.issues
    assert result.total_estimate_dkk is not None
    assert result.status == STATUS_PROVISIONAL


def test_unreadable_charges_make_a_known_total_provisional() -> None:
    sessions = [_session(1, utc(2026, 5, 2, 10), "10", "30.00")]
    result = calculate_month(
        "2026-05", sessions, terms=[plan()], surcharges=surcharge("2026-05", "0"),
        extra_issues=[ISSUE_UNREADABLE_ITEMS],
    )
    assert ISSUE_UNREADABLE_ITEMS in result.issues
    assert result.total_estimate_dkk is not None
    assert result.status == STATUS_PROVISIONAL


def test_last_month_a_user_can_enter_still_has_bounds() -> None:
    assert is_valid_month("2099-12")
    assert not is_valid_month("2100-01")
    assert add_months("2099-12", 1) == "2100-01"
    assert month_bounds_utc("2099-12", CPH) == (utc(2099, 11, 30, 23), utc(2099, 12, 31, 23))
    assert month_bounds_utc("2000-01", CPH)[0] == utc(1999, 12, 31, 23)
    assert add_months("2000-01", -1) == "1999-12"


@pytest.mark.parametrize(
    "value",
    [
        "0001-01-01T00:00:00+01:00",
        "9999-12-31T23:59:59-01:00",
        "9999-12-31T23:59:59Z",  # valid in UTC, but not in Danish time
        "0999-06-01T00:00:00Z",
        # Convertible, but outside every month that can be shown:
        "1970-01-01T00:00:00Z",
        "1999-12-31T23:59:59Z",
        "2000-01-01T23:59:59Z",
        "2099-12-31T00:00:00Z",
        "2999-01-01T00:00:00Z",
        "9998-06-01T00:00:00Z",
        "not a date",
        "",
    ],
)
def test_timestamps_outside_the_utc_range_are_unknown(value: str) -> None:
    assert parse_datetime(value) is None
    payload = make_charge(1, created_at=utc(2026, 11, 5, 8))
    payload["stoppedAt"] = value
    assert parse_charge(payload).stopped_at is None


@pytest.mark.parametrize(
    "value", ["2000-01-02T00:00:00Z", "2099-12-30T23:59:59Z", "2026-11-05T09:00:00+01:00"]
)
def test_timestamps_inside_the_shown_months_are_kept(value: str) -> None:
    parsed = parse_datetime(value)
    assert parsed is not None
    # In every time zone the time belongs to a month the panel can show.
    for zone in ("Pacific/Kiritimati", "Etc/GMT+12", "Europe/Copenhagen"):
        assert "2000-01" <= month_of(parsed, ZoneInfo(zone)) <= "2099-12"


@pytest.mark.parametrize(
    "value",
    ["²", "①", "١٢", "-5", "1" * 5000, 2**63, Decimal("1E+999999"), Decimal("NaN"),
     Decimal("sNaN"), Decimal("Infinity"), Decimal("1.5"), True],
)
def test_malformed_ids_are_unknown_and_never_raise(value: object) -> None:
    payload = make_charge(1, created_at=utc(2026, 11, 5, 8))
    payload["chargePointId"] = value
    assert parse_charge(payload).charge_point_id is None
    payload["id"] = value
    with pytest.raises(InvalidChargeError):
        parse_charge(payload)


@pytest.mark.parametrize(("value", "expected"), [(" 42 ", 42), (Decimal("7.0"), 7), (2**63 - 1, 2**63 - 1)])
def test_well_formed_ids_are_read(value: object, expected: int) -> None:
    payload = make_charge(1, created_at=utc(2026, 11, 5, 8))
    payload["id"] = value
    assert parse_charge(payload).charge_id == expected


def test_csv_local_time_never_overflows() -> None:
    from custom_components.norlys_public_charging.history import _local

    assert _local(datetime(9999, 12, 31, 23, 30, tzinfo=UTC), CPH) == ""
    assert _local(utc(2026, 11, 1, 12), CPH) == "2026-11-01T13:00:00+01:00"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ("not a charge", UNREADABLE_OPEN),
        ({"state": "charging", "createdAt": "2026-11-03T08:00:00Z"}, UNREADABLE_OPEN),
        (
            {"state": "charging", "stoppedAt": "2026-11-04T08:00:00Z"},
            "2026-11-04T08:00:00.000000+00:00",
        ),
        (
            {"state": "completed", "stoppedAt": "1970-01-01T00:00:00Z",
             "startedAt": "2026-11-03T09:00:00Z"},
            "2026-11-03T09:00:00.000000+00:00",
        ),
        (
            {"state": "completed", "createdAt": "2026-11-03T08:00:00Z"},
            "2026-11-03T08:00:00.000000+00:00",
        ),
        ({"state": "completed"}, None),
        ({"state": None, "stoppedAt": "garbage"}, UNREADABLE_OPEN),
        (
            {"state": " Completed ", "startedAt": "2026-10-05T08:00:00Z"},
            "2026-10-05T08:00:00.000000+00:00",
        ),
        ({"state": "COMPLETED", "createdAt": "2026-10-05T07:00:00Z"},
         "2026-10-05T07:00:00.000000+00:00"),
        ({"state": 5, "startedAt": "2026-10-05T08:00:00Z"}, UNREADABLE_OPEN),
    ],
)
def test_unreadable_until_is_the_latest_billing_time(payload: object, expected: str | None) -> None:
    assert unreadable_until(payload) == expected


def test_merge_unreadable_until_keeps_the_latest() -> None:
    early, late = "2026-11-03T08:00:00.000000+00:00", "2026-12-01T09:00:00.000000+00:00"
    assert merge_unreadable_until(early, late) == late
    assert merge_unreadable_until(late, early) == late
    assert merge_unreadable_until(None, early) == early
    assert merge_unreadable_until(early, None) == early
    assert merge_unreadable_until(None, None) is None
    assert merge_unreadable_until(late, UNREADABLE_OPEN) == UNREADABLE_OPEN
    assert merge_unreadable_until(UNREADABLE_OPEN, None) == UNREADABLE_OPEN


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ("not a charge", None),
        ({"state": "completed"}, None),
        (
            {"stoppedAt": "2026-10-31T21:00:00Z", "startedAt": "2026-10-31T19:00:00Z",
             "createdAt": "2026-10-31T23:30:00Z"},
            "2026-10-31T21:00:00.000000+00:00",
        ),
        (
            {"state": "charging", "startedAt": "2026-10-31T19:00:00Z",
             "createdAt": "2026-10-31T23:30:00Z"},
            "2026-10-31T19:00:00.000000+00:00",
        ),
        ({"createdAt": "2026-11-03T08:00:00Z", "stoppedAt": "1970-01-01T00:00:00Z"},
         "2026-11-03T08:00:00.000000+00:00"),
    ],
)
def test_unreadable_from_is_the_earliest_billing_time(payload: object, expected: str | None) -> None:
    assert unreadable_from(payload) == expected


def test_merge_unreadable_from_keeps_the_earliest() -> None:
    early, late = "2026-10-31T21:00:00.000000+00:00", "2026-12-01T09:00:00.000000+00:00"
    assert merge_unreadable_from(early, late) == early
    assert merge_unreadable_from(late, early) == early
    assert merge_unreadable_from(None, late) == late
    assert merge_unreadable_from(late, None) == late
    assert merge_unreadable_from(None, None) is None
