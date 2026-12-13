"""The user-facing text is English only."""

from __future__ import annotations

import json
from pathlib import Path
import re

BASE = Path(__file__).parent.parent / "custom_components" / "norlys_public_charging"
DANISH_LETTERS = re.compile("[æøåÆØÅ]")


def test_only_an_english_translation_is_shipped() -> None:
    assert sorted(path.name for path in (BASE / "translations").iterdir()) == ["en.json"]


def test_user_facing_files_contain_no_danish_letters() -> None:
    files = [
        BASE / "translations" / "en.json",
        BASE / "services.yaml",
        BASE / "manifest.json",
        BASE / "icons.json",
        BASE.parent.parent / "hacs.json",
        *sorted((BASE / "frontend").glob("*.js")),
    ]
    offending = [
        f"{path.name}:{number}"
        for path in files
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if DANISH_LETTERS.search(line)
    ]
    assert offending == []


def test_the_panel_has_no_language_switch() -> None:
    panel = (BASE / "frontend" / "norlys-public-charging-panel.js").read_text(encoding="utf-8")
    assert '"da"' not in panel and "da-DK" not in panel


def test_the_integration_is_called_norlys_charging() -> None:
    manifest = json.loads((BASE / "manifest.json").read_text(encoding="utf-8"))
    hacs = json.loads((BASE.parent.parent / "hacs.json").read_text(encoding="utf-8"))
    assert manifest["name"] == hacs["name"] == "Norlys Charging"
