"""NB-11 regression: AJK Regularization of Nautors and Grant of Khalsa Land (Amendment) Act, 2011.

The stored copies (FS a03e9f22, MAIN 43833f83) held only sections 1, 2, 5 and 6.
Section 3 (proviso to section 7 of Ordinance VI of 1974) and section 4 (new section 8-A)
are printed on page 2 of the 2-page scan. The fixture is the page OCR.
"""

from __future__ import annotations

import json
from pathlib import Path

from scraper.statute_quality.promotion_guards import evaluate_promotion_guards, section_number_gaps
from scraper.statute_quality.source_completeness import missing_source_sections

FIX = Path(__file__).parent / "fixtures" / "nb11"


def _load():
    stored = json.loads((FIX / "nautors_2011_stored_before.json").read_text())
    source = (FIX / "nautors_2011_ocr.txt").read_text()
    return stored, source


def test_gap_guard_holds_nautors_2011_for_missing_3_and_4():
    stored, source = _load()
    assert [s["section_number"] for s in stored["sections"]] == ["1", "2", "5", "6"]
    assert section_number_gaps(stored["sections"]) == [3, 4]
    d = evaluate_promotion_guards(
        name=stored["name"],
        year=stored["year"],
        jurisdiction=stored["jurisdiction"],
        sections=stored["sections"],
        source_text=source,
        existing_rows=[],
    )
    assert d.hold
    assert any(r.startswith("section_number_gap: missing 3,4") for r in d.reasons), d.reasons


def test_source_completeness_detects_nautors_sections_3_and_4():
    stored, source = _load()
    assert missing_source_sections(stored["sections"], source) == [3, 4]


def test_repaired_nautors_2011_copy_passes():
    stored, source = _load()
    repaired = [dict(s) for s in stored["sections"]]
    repaired.append({"section_number": "3", "section_text": "3. Amendment of Section 7, Ordinance VI of 1974."})
    repaired.append({"section_number": "4", "section_text": "4. Addition of Section 8-A, Ordinance VI of 1974."})
    assert section_number_gaps(repaired) == []
    assert missing_source_sections(repaired, source) == []
    d = evaluate_promotion_guards(
        name=stored["name"],
        year=stored["year"],
        jurisdiction=stored["jurisdiction"],
        sections=repaired,
        source_text=source,
        existing_rows=[],
    )
    assert not any(r.startswith("section_number_gap") for r in d.reasons), d.reasons
    assert not any(r.startswith("source_sections_missing") for r in d.reasons), d.reasons
