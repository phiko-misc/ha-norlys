"""The user-facing text is English only."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import re

from custom_components.norlys_public_charging.const import MANUFACTURER, NAME

BASE = Path(__file__).parent.parent / "custom_components" / "norlys_public_charging"
DANISH_LETTERS = re.compile("[æøåÆØÅ]")
# Common Danish words that are spelled without æ, ø or å.
DANISH_WORDS = re.compile(
    r"\b(uofficiel|offentlig|opladning|ladning|ladninger|maaned|ikke|afsluttet|forelobig"
    r"|beregnet|abonnement|pakke|overforbrug|ukendt|oversigt|fejl|registreret|oprettet"
    r"|gebyr|faktura|eller|og|af|til|med|fra|kr)\b",
    re.IGNORECASE,
)
UI_FILES = [
    BASE / "translations" / "en.json",
    BASE / "services.yaml",
    BASE / "manifest.json",
    BASE / "icons.json",
    BASE.parent.parent / "hacs.json",
    *sorted((BASE / "frontend").glob("*.js")),
]


def test_only_an_english_translation_is_shipped() -> None:
    assert sorted(path.name for path in (BASE / "translations").iterdir()) == ["en.json"]


def test_user_facing_files_contain_no_danish() -> None:
    offending = [
        f"{path.name}:{number}"
        for path in UI_FILES
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if DANISH_LETTERS.search(line) or DANISH_WORDS.search(line)
    ]
    assert offending == []


# Reads Norlys's Danish web page, so it has to match Danish text; nothing in
# it is shown to the user.
DANISH_PAGE_PARSER = "norlys_page.py"


def test_python_strings_contain_no_danish() -> None:
    """Device info, log messages, errors and CSV text live in Python strings."""
    offending = [
        f"{path.name}:{node.lineno}"
        for path in sorted(BASE.rglob("*.py"))
        if path.name != DANISH_PAGE_PARSER
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and (DANISH_LETTERS.search(node.value) or DANISH_WORDS.search(node.value))
    ]
    assert offending == []


def test_the_panel_has_no_language_switch() -> None:
    panel = (BASE / "frontend" / "norlys-public-charging-panel.js").read_text(encoding="utf-8")
    assert '"da"' not in panel and "da-DK" not in panel


def test_the_integration_is_called_norlys_charging() -> None:
    manifest = json.loads((BASE / "manifest.json").read_text(encoding="utf-8"))
    hacs = json.loads((BASE.parent.parent / "hacs.json").read_text(encoding="utf-8"))
    assert manifest["name"] == hacs["name"] == NAME == "Norlys Charging"
    assert MANUFACTURER == "Unofficial integration (Monta Public API)"
