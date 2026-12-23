"""Reading the published energy surcharge from the norlys.dk page."""

from __future__ import annotations

from decimal import Decimal

import pytest

from custom_components.norlys_public_charging.norlys_page import (
    NorlysPageError,
    parse_month_label,
    parse_page,
    parse_rate,
)

from .norlys_pages import EXPECTED_2026, RATES_2026, page

CURRENT = "2026-12"


def _expected() -> dict[str, Decimal]:
    return {month: Decimal(rate) for month, rate in EXPECTED_2026.items()}


@pytest.mark.parametrize("vertical", [False, True])
def test_reads_every_published_month(vertical: bool) -> None:
    result = parse_page(page(vertical=vertical), current_month=CURRENT)
    assert result.rates == _expected()
    assert result.latest_month == "2026-11"
    # The current month is not on the page and is not filled in.
    assert CURRENT not in result.rates


def test_card_is_optional() -> None:
    assert parse_page(page(latest=None), current_month=CURRENT).rates == _expected()


@pytest.mark.parametrize(
    ("label", "month"),
    [
        ("Jan. 2026", "2026-01"),
        ("Januar 2026", "2026-01"),
        ("Marts 2025", "2025-03"),
        ("Mar. 2025", "2025-03"),
        ("Maj 2024", "2024-05"),
        ("Sept. 2026", "2026-09"),
        ("Sep. 2026", "2026-09"),
        ("September 2026", "2026-09"),
        ("Okt.\xa02026", "2026-10"),
        ("  Dec.   2024 ", "2024-12"),
        ("NOVEMBER 2026", "2026-11"),
    ],
)
def test_month_labels(label: str, month: str) -> None:
    assert parse_month_label(label) == month


@pytest.mark.parametrize(
    "label", ["Nov 26", "Movember 2026", "2026-11", "Nov. 1999", "Nov. 2100", "Nov. 2026 x", ""]
)
def test_unknown_month_labels(label: str) -> None:
    with pytest.raises(NorlysPageError) as err:
        parse_month_label(label)
    assert err.value.reason == "month_label"


@pytest.mark.parametrize(
    ("value", "rate"),
    [
        ("1,35 kr.", "1.35"),
        ("0,0 kr.", "0.0"),
        ("0,62", "0.62"),
        ("2 kr.", "2.0"),
        ("1,35 kr./kWh", "1.35"),
        ("12,5 kr", "12.5"),
    ],
)
def test_rate_values(value: str, rate: str) -> None:
    assert parse_rate(value) == Decimal(rate)


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("1.35 kr.", "rate_value"),  # a point is a thousands separator in Danish
        ("1.350 kr.", "rate_value"),
        ("-0,10 kr.", "rate_value"),
        ("", "rate_value"),
        ("ca. 1,35 kr.", "rate_value"),
        ("1,35 øre", "rate_value"),
        ("135 kr.", "rate_value"),
        ("25,00 kr.", "rate_out_of_range"),
    ],
)
def test_unclear_rate_values(value: str, reason: str) -> None:
    with pytest.raises(NorlysPageError) as err:
        parse_rate(value)
    assert err.value.reason == reason


@pytest.mark.parametrize(
    ("html", "reason"),
    [
        (page(heading="Energitillæg"), "heading_missing"),
        (page(unit="Tallene er i kr./kWh ekskl. moms"), "unit_missing"),
        (page(unit="Tallene er i øre/kWh inkl. moms"), "unit_missing"),
        (page(RATES_2026[:1] + [("Okt. 2026", "")]), "rate_value"),
        (page([("Nov. 2026", "1,35 kr."), ("Nov. 2026", "1,35 kr.")]), "duplicate_month"),
        (page([("Jan. 2027", "1,00 kr."), *RATES_2026]), "future_month"),
        (
            page([("Nov. 2026", "1,35 kr."), ("Sept. 2026", "0,44 kr."), ("Okt. 2026", "0,62 kr.")]),
            "month_order",
        ),
        (page([]), "table_layout"),
        (page(latest=("November 2026", "1,53 kr./kWh")), "latest_mismatch"),
        ("<html><body><p>Siden findes ikke</p></body></html>", "heading_missing"),
    ],
)
def test_unclear_pages_are_rejected(html: str, reason: str) -> None:
    with pytest.raises(NorlysPageError) as err:
        parse_page(html, current_month=CURRENT)
    assert err.value.reason == reason


def test_misaligned_rows_are_rejected() -> None:
    html = page().replace('<td style="width: 3.2%;">0,62 kr.</td>', "", 1)
    with pytest.raises(NorlysPageError) as err:
        parse_page(html, current_month=CURRENT)
    assert err.value.reason == "table_layout"


def test_heading_without_table_is_rejected() -> None:
    html = page().replace("<table", "<div").replace("</table>", "</div>")
    with pytest.raises(NorlysPageError) as err:
        parse_page(html, current_month=CURRENT)
    assert err.value.reason == "table_missing"


def test_tables_in_scripts_are_ignored() -> None:
    # The test page has a script with a table for a future month in it.
    assert "Nov. 2030" in page()
    assert parse_page(page(), current_month=CURRENT).rates == _expected()


def test_card_for_a_month_not_in_the_table_is_ignored() -> None:
    html = page(latest=("December 2026", "2,00 kr./kWh"))
    assert parse_page(html, current_month=CURRENT).rates == _expected()


def test_a_published_current_month_is_accepted() -> None:
    result = parse_page(
        page([("Dec. 2026", "0,80 kr."), *RATES_2026]), current_month=CURRENT
    )
    assert result.rates["2026-12"] == Decimal("0.80")
    assert result.latest_month == "2026-12"


_OTHER_TABLE = (
    "<table><tr><td>Okt. 2026</td><td>Sept. 2026</td></tr>"
    "<tr><td>0,50 kr.</td><td>0,35 kr.</td></tr></table>"
)


@pytest.mark.parametrize(
    "html",
    [
        # A sub-section with its own table before the real one.
        page(before_table=f"<h3>Erhverv</h3><p>Tallene er ekskl. moms</p>{_OTHER_TABLE}"),
        # The real table is no longer a table; a later section has one.
        page(
            table=False,
            after=f"<h2>Gennemsnitlig spotpris</h2><p>Kr./kWh ekskl. moms</p>{_OTHER_TABLE}",
        ),
        # Extra text between the unit and the table.
        page(before_table="<p>Satserne for erhverv står nedenfor</p>"),
    ],
)
def test_a_table_that_may_belong_to_something_else_is_rejected(html: str) -> None:
    with pytest.raises(NorlysPageError) as err:
        parse_page(html, current_month="2026-12")
    assert err.value.reason == "table_layout"


@pytest.mark.parametrize(
    "latest",
    [
        ("Novembr 2026", "1,35 kr./kWh"),  # month no longer readable
        ("November 2026", "1.35 kr./kWh"),  # decimal point instead of comma
        ("November 2026", "ca. 1,35 kr./kWh"),  # extra words
    ],
)
def test_an_unreadable_latest_surcharge_card_rejects_the_page(latest: tuple[str, str]) -> None:
    with pytest.raises(NorlysPageError) as err:
        parse_page(page(latest=latest), current_month="2026-12")
    assert err.value.reason == "latest_unreadable"


def test_an_unrelated_card_is_ignored() -> None:
    other = (
        "<section data-properties='{\"properties\": {\"heading\": \"Andet\", \"content\": []}}'>"
        "</section>"
    )
    html = page().replace("<body>", "<body>" + other, 1)
    assert parse_page(html, current_month="2026-12").rates == _expected()


def test_extremely_nested_card_data_is_ignored() -> None:
    # Found by fuzzing: the JSON decoder gives up with RecursionError, not ValueError.
    data = '{"energitillæg":' + "[" * 200_000
    html = page(after=f"<section data-properties='{data}'></section>")
    assert parse_page(html, current_month="2026-12").rates == _expected()
