"""Read the published energy surcharge rates from Norlys's public web page.

Norlys offers no API for the energy surcharge. Its customer service page
lists the rate of each past month in a table, in DKK per kWh including VAT.
This module only reads that public page; nothing about the user or the Monta
account is sent.

The parser is strict on purpose. If the page does not look as expected (the
heading, the unit, the table layout, every month label and every value), it
raises :class:`NorlysPageError` and nothing is imported, so a change of the
page can never turn into wrong rates. The page's "latest surcharge" card,
when it can be read, must agree with the table.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from html.parser import HTMLParser
import json
import re
from typing import Any

SOURCE_URL = "https://norlys.dk/kundeservice/opladning/energitillaeg/"
SOURCE_HOSTS = frozenset({"norlys.dk", "www.norlys.dk"})
MAX_PAGE_BYTES = 5 * 1024 * 1024
# Far above any rate seen so far; a larger value means the page was misread.
MAX_RATE = Decimal(20)

_HEADING = "energitillæg for tidligere måneder"
_UNIT = "kr./kwh inkl. moms"
_UNIT_SENTENCE = re.compile(r"(?:tallene er )?(?:i )?kr\./kwh inkl\. moms\.?")
_LATEST_HEADING = "seneste energitillæg"

_MONTHS: Mapping[str, int] = {
    "jan": 1, "januar": 1,
    "feb": 2, "februar": 2,
    "mar": 3, "marts": 3,
    "apr": 4, "april": 4,
    "maj": 5,
    "jun": 6, "juni": 6,
    "jul": 7, "juli": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "okt": 10, "oktober": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}  # fmt: skip
_MONTH_LABEL = re.compile(r"^([a-zæøå]+)\.?\s+(\d{4})$")
# Danish notation only: a decimal comma. A point would be a thousands
# separator in Danish, so it is rejected rather than guessed.
_RATE_VALUE = re.compile(r"^(\d{1,2})(?:,(\d{1,4}))?\s*(?:kr\.?)?(?:\s*/\s*kwh)?$")


class NorlysPageError(Exception):
    """The page could not be read safely. ``reason`` is a short code."""

    def __init__(self, reason: str, detail: str = "") -> None:
        """Initialize with a reason code and an optional detail."""
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True, slots=True)
class PublishedRates:
    """Rates read from the page, by month (YYYY-MM)."""

    rates: dict[str, Decimal]
    latest_month: str | None = None


def _normalize(text: str) -> str:
    return " ".join(text.replace("\xa0", " ").split()).casefold()


class _PageParser(HTMLParser):
    """Collect text and tables in document order, and the page's data cards."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[tuple[str, Any]] = []
        self.cards: list[Any] = []
        self._skip = 0
        self._rows: list[list[str]] | None = None
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style"):
            self._skip += 1
            return
        for name, value in attrs:
            if name == "data-properties" and value and "nergitill" in value:
                try:
                    self.cards.append(json.loads(value))
                except (ValueError, RecursionError):
                    continue
        if tag == "table":
            if self._rows is not None:
                raise NorlysPageError("table_layout", "nested table")
            self._rows = []
        elif tag == "tr" and self._rows is not None:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
            return
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(_normalize("".join(self._cell)))
            self._cell = None
        elif tag == "tr" and self._row is not None and self._rows is not None:
            self._rows.append(self._row)
            self._row = None
        elif tag == "table" and self._rows is not None:
            self.items.append(("table", self._rows))
            self._rows = None
            self._row = None
            self._cell = None

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._cell is not None:
            self._cell.append(data)
        elif self._rows is None and data.strip():
            self.items.append(("text", _normalize(data)))


def parse_month_label(label: str) -> str:
    """Return YYYY-MM for a Danish month label such as "Sept. 2026"."""
    match = _MONTH_LABEL.match(_normalize(label))
    if match is None or match.group(1) not in _MONTHS:
        raise NorlysPageError("month_label", label)
    year = int(match.group(2))
    if not 2000 <= year <= 2099:
        raise NorlysPageError("month_label", label)
    return f"{year:04d}-{_MONTHS[match.group(1)]:02d}"


def parse_rate(value: str) -> Decimal:
    """Return the rate of a cell such as "0,62 kr."."""
    match = _RATE_VALUE.match(_normalize(value))
    if match is None:
        raise NorlysPageError("rate_value", value)
    rate = Decimal(f"{match.group(1)}.{match.group(2) or '0'}")
    if rate > MAX_RATE:
        raise NorlysPageError("rate_out_of_range", value)
    return rate


def _pairs(rows: list[list[str]]) -> list[tuple[str, str]]:
    """Month/value pairs of the table, laid out in two rows or two columns."""
    rows = [row for row in rows if any(row)]
    if len(rows) == 2 and len(rows[0]) == len(rows[1]) and rows[0]:
        return list(zip(rows[0], rows[1], strict=True))
    if rows and all(len(row) == 2 for row in rows):
        return [(row[0], row[1]) for row in rows]
    raise NorlysPageError("table_layout", f"{len(rows)} rows")


def _latest(cards: list[Any]) -> tuple[str, Decimal] | None:
    """The month and rate of the "latest surcharge" card, if the page has one.

    Other cards are ignored. Once the card is found, it must be readable: a
    card that has changed shape rejects the page instead of skipping the check.
    """
    for card in cards:
        try:
            properties = card["properties"]
            heading = properties["heading"]
        except (KeyError, TypeError):
            continue
        if _normalize(str(heading)) != _LATEST_HEADING:
            continue
        try:
            inner = properties["content"][0]["content"]["properties"]
            month = parse_month_label(str(inner["heading"]))
            text = re.sub(r"<[^>]+>", " ", str(inner["text"]))
            return month, parse_rate(text)
        except (KeyError, IndexError, TypeError, NorlysPageError) as err:
            raise NorlysPageError("latest_unreadable") from err
    return None


def parse_page(html: str, *, current_month: str) -> PublishedRates:
    """Read the published rates; raise NorlysPageError if anything is unclear."""
    parser = _PageParser()
    parser.feed(html)
    parser.close()
    items = parser.items
    start = next(
        (i for i, (kind, value) in enumerate(items) if kind == "text" and value == _HEADING),
        None,
    )
    if start is None:
        raise NorlysPageError("heading_missing")
    table_at = next(
        (i for i in range(start + 1, len(items)) if items[i][0] == "table"), None
    )
    if table_at is None:
        raise NorlysPageError("table_missing")
    between = [value for kind, value in items[start + 1 : table_at] if kind == "text"]
    if not any(_UNIT in value for value in between):
        raise NorlysPageError("unit_missing")
    if len(between) != 1 or not _UNIT_SENTENCE.fullmatch(between[0]):
        # Only the unit sentence may stand between the heading and its table;
        # anything else (another heading, another unit, another section) could
        # mean the table belongs to something else.
        raise NorlysPageError("table_layout", "unexpected text between heading and table")

    rates: dict[str, Decimal] = {}
    order: list[str] = []
    for label, value in _pairs(items[table_at][1]):
        month = parse_month_label(label)
        if month in rates:
            raise NorlysPageError("duplicate_month", month)
        if month > current_month:
            raise NorlysPageError("future_month", month)
        rates[month] = parse_rate(value)
        order.append(month)
    if not rates:
        raise NorlysPageError("table_layout", "empty table")
    if order not in (sorted(order), sorted(order, reverse=True)):
        # Labels out of order suggest that labels and values do not line up.
        raise NorlysPageError("month_order")

    latest = _latest(parser.cards)
    if latest is not None and latest[0] in rates and rates[latest[0]] != latest[1]:
        raise NorlysPageError("latest_mismatch", latest[0])
    return PublishedRates(rates=rates, latest_month=max(rates))
