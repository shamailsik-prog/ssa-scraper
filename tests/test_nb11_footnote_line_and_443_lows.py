"""Pakistan Code footnote-line loss, and the Auditor's #443 LOW items L1, L2 and L3."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from scraper.parsers.statute_contents import read_statute
from scraper.statute_quality.numbered_source_catalog import PUNJAB_NUMBERED_PDF_TITLES
from scraper.statute_quality.promotion_guards import evaluate_promotion_guards
from scraper.statute_quality.source_line_gap import missing_source_lines
from scraper.tasks.promotion import _selected_act_source_text

FIX = Path(__file__).parent / "fixtures" / "nb11"
IMPORTS_TEXT = FIX / "imports_1950" / "imports_and_exports_control_1950.txt"
DROPPED = (
    "may, by order2 published in the official Gazette and subject to such conditions "
    "and exceptions as may"
)


def _imports_text() -> str:
    return IMPORTS_TEXT.read_text()


def _imports_sections():
    parsed = read_statute(_imports_text(), "Imports and Exports (Control) Act, 1950")
    return [
        {
            "section_number": s["section_number"],
            "section_title": s.get("section_title"),
            "section_text": s["section_text"],
        }
        for s in parsed["sections"]
    ]


def test_pakistan_code_reader_keeps_section_3_line_and_footnote_markers():
    sections = _imports_sections()
    s3 = next(s for s in sections if s["section_number"] == "3")["section_text"]
    assert "may, by order2 published in the official Gazette" in s3
    assert "subject to such conditions and exceptions as may" in s3
    assert "prohibit3" in s3
    assert "by order7" in s3


def test_dropped_gazette_line_is_held_and_restored_text_is_not():
    source = _imports_text()
    good = _imports_sections()
    assert missing_source_lines(good, source) == []

    broken = []
    for s in good:
        s = dict(s)
        if s["section_number"] == "3":
            lines = s["section_text"].splitlines()
            kept = [l for l in lines if DROPPED not in l]
            assert len(kept) == len(lines) - 1
            s["section_text"] = "\n".join(kept)
        broken.append(s)
    holes = missing_source_lines(broken, source)
    assert any("may, by order2 published in the official Gazette" in h for h in holes)

    decision = evaluate_promotion_guards(
        name="Imports and Exports (Control) Act, 1950",
        year=1950,
        jurisdiction="Federal",
        sections=broken,
        source_text=source,
        existing_rows=[],
        source_url="https://pakistancode.gov.pk/english/UY2FqaJw1-apaUY2Fqa-apaUY2Npa5lo-sg-jjjjjjjjjjjjj",
    )
    assert decision.hold
    assert any(r.startswith("missing_source_line:") for r in decision.reasons)

    ok = evaluate_promotion_guards(
        name="Imports and Exports (Control) Act, 1950",
        year=1950,
        jurisdiction="Federal",
        sections=good,
        source_text=source,
        existing_rows=[],
        source_url="https://pakistancode.gov.pk/english/UY2FqaJw1-apaUY2Fqa-apaUY2Npa5lo-sg-jjjjjjjjjjjjj",
    )
    assert not any(r.startswith("missing_source_line:") for r in ok.reasons)


def test_publication_header_without_enactment_formula_is_not_a_missing_line():
    source = (Path(__file__).parent / "fixtures" / "pas_sindh_act_no_xxxvi_2026.txt").read_text()
    parsed = read_statute(source, "The Fatimiyah International University (FIU) at Karachi Act, 2026")
    sections = [
        {
            "section_number": s["section_number"],
            "section_title": s.get("section_title"),
            "section_text": s["section_text"],
        }
        for s in parsed["sections"]
    ]
    assert missing_source_lines(sections, source) == []


def test_selected_act_text_is_used_for_a_bundled_source():
    source = (FIX / "service_tribunals_1995_ocr.txt").read_text()
    bundle = json.loads((FIX / "service_tribunals_1995.json").read_text())
    case = bundle["before"] if "before" in bundle else bundle
    name = case["name"]
    url = case["source_url"]
    selected = _selected_act_source_text(source, name, url)
    assert selected != source
    assert "Service Tribunals" in selected
    assert "Electoral Rolls" not in selected


def test_single_act_source_is_not_cut():
    source = _imports_text()
    assert _selected_act_source_text(source, "Imports and Exports (Control) Act, 1950", "") == source


class _Result:
    def __init__(self, item):
        self._item = item

    def scalars(self):
        return self

    def first(self):
        return self._item


class _DB:
    def __init__(self, item):
        self.item = item

    async def execute(self, _stmt):
        return _Result(self.item)


def test_corrected_fields_on_statute_hold_return_422():
    from scraper.routers.review import Resolution, resolve

    item = SimpleNamespace(kind="statute_hold", reviewed=False)
    body = Resolution(resolution="promoted", reviewer="auditor", corrected={"name": "x"})
    with pytest.raises(HTTPException) as err:
        asyncio.run(resolve("00000000-0000-0000-0000-000000000001", body, _DB(item)))
    assert err.value.status_code == 422
    assert "statute_hold" in str(err.value.detail)


def test_punjab_numbered_pdf_titles_match_the_pdf_openings():
    fixture = json.loads((FIX / "punjab_numbered_pdf_titles.json").read_text())
    files = fixture["files"]
    assert set(PUNJAB_NUMBERED_PDF_TITLES) == set(files)
    for fname, expected in PUNJAB_NUMBERED_PDF_TITLES.items():
        opening = " ".join(files[fname]["opening_lines"])
        assert files[fname]["title"] == expected, fname
        assert expected.split()[0] in opening
        # The catalog title is the title printed at the start of that numbered PDF.
        compact = lambda s: "".join(ch for ch in s.upper() if ch.isalnum())
        assert compact(expected) in compact(opening), fname
