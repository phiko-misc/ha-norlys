"""Fuzz the parser of Norlys's public energy surcharge page.

The page is the only input the integration reads from a website it does not
control, so the parser must hold for any content: it either returns plausible
rates or raises NorlysPageError. Everything else is a finding.

    pip install --require-hashes -r requirements_fuzz.lock
    python fuzz/fuzz_norlys_page.py -max_total_time=60
"""

from __future__ import annotations

from decimal import Decimal
import html
import importlib.util
import json
from pathlib import Path
import re
import sys

import atheris

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, path: Path):
    """Load one file by path; importing the package would need Home Assistant."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


with atheris.instrument_imports(include=["norlys_page", "html.parser", "_markupbase"]):
    norlys_page = _load(
        "norlys_page", ROOT / "custom_components/norlys_public_charging/norlys_page.py"
    )
pages = _load("norlys_pages", ROOT / "tests/norlys_pages.py")

CURRENT_MONTH = "2026-12"
MONTH = re.compile(r"20\d\d-(0[1-9]|1[0-2])", re.ASCII)
LABELS = [label for label, _ in pages.RATES_2026] + ["Dec. 2025", "Dec. 2026", "Jan. 2027"]
VALUES = [value for _, value in pages.RATES_2026] + ["20,0 kr.", "20,01 kr.", "1.35 kr.", "-1 kr."]
FRAGMENTS = [
    "<table>", "</table>", "<tr>", "</tr>", "<td>", "</td>", "<script>", "</script>",
    "<style>", "<!--", "-->", "<![CDATA[", "<!DOCTYPE", "<?", "&nbsp;", "&#x0;", "\x00",
    "<h2>Energitillæg for tidligere måneder</h2>", "<p>Tallene er i kr./kWh inkl. moms</p>",
]  # fmt: skip


def _text(data: atheris.FuzzedDataProvider, usual: list[str]) -> str:
    """Mostly one of the usual texts, sometimes anything."""
    if data.ConsumeIntInRange(0, 7):
        return data.PickValueInList(usual)
    return data.ConsumeUnicodeNoSurrogates(20)


def _json(data: atheris.FuzzedDataProvider, depth: int = 0):
    """A JSON value that resembles the page's data card, or is just wrong."""
    kind = data.ConsumeIntInRange(0, 6 if depth < 6 else 3)
    if kind == 0:
        return None
    if kind == 1:
        return data.ConsumeInt(4)
    if kind in (2, 3):
        return _text(data, ["Seneste energitillæg", "November 2026", "<h3>1,35 kr.</h3>"])
    if kind == 4:
        return [_json(data, depth + 1) for _ in range(data.ConsumeIntInRange(0, 3))]
    keys = ["properties", "heading", "content", "text"]
    return {key: _json(data, depth + 1) for key in keys if data.ConsumeBool()}


def _card(data: atheris.FuzzedDataProvider) -> str:
    kind = data.ConsumeIntInRange(0, 15)
    if kind == 0:
        value = '{"energitillæg":' + "[" * data.ConsumeIntInRange(1, 200_000)
    elif kind < 8:
        value = json.dumps({"energitillæg": 1, "properties": _json(data)}, ensure_ascii=False)
    else:
        value = "energitillæg" + data.ConsumeUnicodeNoSurrogates(60)
    return f'<section data-properties="{html.escape(value)}"></section>'


def _page(data: atheris.FuzzedDataProvider) -> str:
    """The real page's layout with changed cells, card and surroundings."""
    rates = [
        (_text(data, LABELS), _text(data, VALUES)) for _ in range(data.ConsumeIntInRange(0, 6))
    ]
    text = pages.page(
        rates if data.ConsumeBool() else None,
        latest=(_text(data, LABELS), _text(data, VALUES)) if data.ConsumeBool() else None,
        vertical=data.ConsumeBool(),
        before_table=_text(data, ["", "", "", *FRAGMENTS]),
        after=_card(data) if data.ConsumeBool() else "",
    )
    for _ in range(data.ConsumeIntInRange(0, 3)):
        at = data.ConsumeIntInRange(0, len(text))
        cut = data.ConsumeIntInRange(0, 40)
        text = text[:at] + _text(data, ["", *FRAGMENTS]) + text[at + cut :]
    return text


def test_one_input(raw: bytes) -> None:
    """Parse one page and check what the rest of the integration relies on."""
    data = atheris.FuzzedDataProvider(raw)
    if data.ConsumeIntInRange(0, 3):
        text = _page(data)
    else:
        text = data.ConsumeUnicodeNoSurrogates(sys.maxsize)
    try:
        result = norlys_page.parse_page(text, current_month=CURRENT_MONTH)
    except norlys_page.NorlysPageError:
        return
    assert result.rates, "accepted a page without rates"
    assert result.latest_month == max(result.rates)
    for month, rate in result.rates.items():
        assert MONTH.fullmatch(month), f"month {month!r}"
        assert month <= CURRENT_MONTH, f"future month {month}"
        assert isinstance(rate, Decimal) and rate.is_finite(), f"rate {rate!r}"
        assert 0 <= rate <= norlys_page.MAX_RATE, f"rate {rate}"


if __name__ == "__main__":
    # The unchanged test page must be accepted; otherwise the fuzzer would only
    # ever see rejected pages and prove nothing.
    norlys_page.parse_page(pages.page(), current_month=CURRENT_MONTH)
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()
