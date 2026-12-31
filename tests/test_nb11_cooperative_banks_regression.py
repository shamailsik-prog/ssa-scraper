"""NB-11 regression: Cooperative Banks (Repayment and Recovery of Loans) Act, 1987.

The stored copies (FS 4a70549e, MAIN 50f3ff96) lacked section 2, section 5 as its own
section, 5-A, 5-B and 5-D, section 11, and section 14(3). The row labelled "5" was
really 5-C. The source is a 9-page scan; the fixture is its OCR text.
"""

from __future__ import annotations

import json
from pathlib import Path

from scraper.statute_quality.promotion_guards import evaluate_promotion_guards, section_number_gaps
from scraper.statute_quality.source_completeness import (
    missing_lettered_sections,
    missing_source_sections,
)

FIX = Path(__file__).parent / "fixtures" / "nb11"


def _load():
    stored = json.loads((FIX / "cooperative_banks_1987_stored_before.json").read_text())
    source = (FIX / "cooperative_banks_1987_ocr.txt").read_text()
    return stored, source


def test_gap_guard_holds_cooperative_banks_for_missing_2_and_11():
    stored, source = _load()
    assert section_number_gaps(stored["sections"]) == [2, 11]
    d = evaluate_promotion_guards(
        name=stored["name"],
        year=stored["year"],
        jurisdiction=stored["jurisdiction"],
        sections=stored["sections"],
        source_text=source,
        existing_rows=[],
    )
    assert d.hold
    assert any(r.startswith("section_number_gap: missing 2,11") for r in d.reasons), d.reasons
    assert missing_source_sections(stored["sections"], source) == [2, 11]


def test_source_completeness_detects_missing_lettered_sections():
    stored, source = _load()
    # 5-C is stored under the label "5", but its heading is in that row's text.
    assert missing_lettered_sections(stored["sections"], source) == ["5-A", "5-B", "5-D"]
    d = evaluate_promotion_guards(
        name=stored["name"],
        year=stored["year"],
        jurisdiction=stored["jurisdiction"],
        sections=stored["sections"],
        source_text=source,
        existing_rows=[],
    )
    assert any(r.startswith("source_lettered_sections_missing: 5-A,5-B,5-D") for r in d.reasons), d.reasons


def test_repaired_cooperative_banks_copy_passes():
    stored, source = _load()
    # Actual repaired text saved after re-extracting the source scan (MAIN 50f3ff96).
    repaired = json.loads((FIX / "cooperative_banks_1987_repaired.json").read_text())["sections"]
    assert {"2", "5", "5-A", "5-B", "5-C", "5-D", "11"} <= {s["section_number"] for s in repaired}
    assert section_number_gaps(repaired) == []
    assert missing_lettered_sections(repaired, source) == []
    assert missing_source_sections(repaired, source) == []
    d = evaluate_promotion_guards(
        name=stored["name"], year=stored["year"], jurisdiction=stored["jurisdiction"],
        sections=repaired, source_text=source, existing_rows=[],
    )
    assert not d.hold, d.reasons
