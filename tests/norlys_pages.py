"""Test copies of the norlys.dk energy surcharge page, built like the real one.

The real page (checked on 2026-12-13) renders the rates as a two-row HTML
table under the heading "Energitillæg for tidligere måneder", with the unit
"Tallene er i kr./kWh inkl. moms" above it, and repeats the latest month in
a card whose content sits in a ``data-properties`` JSON attribute.
"""

from __future__ import annotations

import html
import json

# Rates as Norlys published them for 2026 (DKK per kWh incl. VAT).
RATES_2026: list[tuple[str, str]] = [
    ("Nov. 2026", "1,35 kr."),
    ("Okt. 2026", "0,62 kr."),
    ("Sept. 2026", "0,44 kr."),
    ("Aug. 2026&nbsp;", "0,29 kr."),
    ("Juli 2026", "0,07 kr."),
    ("Juni 2026", "0,13 kr."),
    ("Maj 2026", "0,04 kr."),
    ("April 2026", "0,0 kr."),
    ("Marts 2026", "0,02 kr."),
    ("Feb. 2026", "0,09 kr."),
    ("Jan. 2026", "0,12 kr."),
]
EXPECTED_2026: dict[str, str] = {
    "2026-11": "1.35",
    "2026-10": "0.62",
    "2026-09": "0.44",
    "2026-08": "0.29",
    "2026-07": "0.07",
    "2026-06": "0.13",
    "2026-05": "0.04",
    "2026-04": "0.0",
    "2026-03": "0.02",
    "2026-02": "0.09",
    "2026-01": "0.12",
}


def _card(month: str, value: str) -> str:
    properties = {
        "contentTypeAlias": "cardContainer",
        "properties": {
            "containerName": "Sidste måneds energitillæg",
            "heading": "Seneste energitillæg",
            "headingTag": "h2",
            "content": [
                {
                    "content": {
                        "contentTypeAlias": "infoCardReact",
                        "properties": {
                            "heading": month,
                            "text": f'<h3 class="u-serif40">{value}</h3>',
                        },
                    },
                    "settings": None,
                }
            ],
        },
    }
    data = html.escape(json.dumps(properties, ensure_ascii=True), quote=True)
    return (
        f'<section data-properties="{data}" data-appname="cardContainer" '
        'class="react-app js-react-app js-react-app-cardContainer"></section>'
    )


def page(
    rates: list[tuple[str, str]] | None = None,
    *,
    latest: tuple[str, str] | None = ("November 2026", "1,35 kr./kWh"),
    heading: str = "Energitillæg for tidligere måneder",
    unit: str = "Tallene er i kr./kWh inkl. moms",
    vertical: bool = False,
    before_table: str = "",
    table: bool = True,
    after: str = "",
) -> str:
    """The page with the given (label, value) cells, newest first like Norlys."""
    rates = RATES_2026 if rates is None else rates
    if vertical:
        rows = "".join(
            f"<tr><td><strong>{label}</strong></td><td>{value}</td></tr>"
            for label, value in rates
        )
    else:
        labels = "".join(
            f'<td style="width: 3.2%; text-align: left;"><strong>{label}</strong></td>'
            for label, _ in rates
        )
        values = "".join(f'<td style="width: 3.2%;">{value}</td>' for _, value in rates)
        rows = (
            f'<tr style="background-color: rgb(244, 242, 236);">\n{labels}\n</tr>\n'
            f'<tr style="background-color: rgb(244, 242, 236);">\n{values}\n</tr>'
        )
    card = _card(*latest) if latest is not None else ""
    table_html = (
        "<div class='rte-table'><div class='rte-table-inner'><table border=\"1\">\n"
        f"<tbody>\n{rows}\n</tbody>\n</table></div></div>"
        if table
        else '<section data-appname="surcharge-table"></section>'
    )
    return f"""<!DOCTYPE html>
<html lang="da"><head><title>Energitillæg</title>
<script>var table = "<table><tr><td>Nov. 2030</td></tr></table>";</script>
<style>.rte-table {{ overflow: auto; }}</style></head>
<body>
<nav><h2>Mere om opladning</h2></nav>
<h2 class="header-h2">Derfor kan din regning være højere</h2>
<p>Din faste månedlige abonnementspris er uændret.</p>
{card}
<div class="rte-content-block">
<h2 class="u-textCenter header-h2">{heading}</h2>
<div class="Copy norlys-rte rte-wrapper">
<p style="text-align: center;"><strong>{unit}</strong></p>
{before_table}{table_html}
</div></div>
<p>Eksempel for november 2026: 200 kWh × 1,35 kr./kWh = 270 kr.</p>
{after}</body></html>
"""
