"""Scanned 1974 gazette: Act IX on page 1, followed by Act X within stored section 3."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from scraper.extractors.deterministic import extract_statute_deterministic
from scraper.statute_quality.bundled_act_guard import bundled_act_problems, select_bundled_act
from scraper.statute_quality.promotion_guards import evaluate_promotion_guards

FIX = Path(__file__).parent / "fixtures" / "nb11"
CASE = json.loads((FIX / "presidential_election_1974.json").read_text())
OCR = (FIX / "presidential_election_1974_ocr.txt").read_text()


def _join(sections):
    return "\n".join(s["section_text"] for s in sections)


def _evaluate(sections, source=None):
    return evaluate_promotion_guards(
        name=CASE["name"], year=CASE["year"], jurisdiction=CASE["jurisdiction"],
        sections=sections, source_text=_join(sections) if source is None else source,
        existing_rows=[], source_url=CASE["source_url"],
    )


def test_scanned_presidential_election_act_with_privileges_act_is_held():
    d = _evaluate(CASE["before"], OCR)
    assert d.hold
    reason = next(r for r in d.reasons if r.startswith("bundled_act:"))
    assert "(ACT X OF 1974)" in reason
    assert "Legislative Assembly Privileges Act" in reason


@pytest.mark.parametrize("layout", ["stored", "flattened", "square_brackets", "unbracketed"])
def test_next_act_header_appended_inside_section_is_held_without_other_sections(layout):
    sections = copy.deepcopy(CASE["before"][:3])
    text = sections[2]["section_text"]
    # Remove the second Act's short-title clause so only its header can trigger the guard.
    text = text[:text.index("1, Short title")]
    assert "may be called" not in text
    if layout == "flattened":
        text = " ".join(text.split())
    elif layout == "square_brackets":
        text = " ".join(text.replace("(ACT X OF 1974)", "[ACT X OF 1974]").split())
    elif layout == "unbracketed":
        text = " ".join(text.replace("(ACT X OF 1974)", "ACT X OF 1974").split())
    sections[2]["section_text"] = text
    problems = bundled_act_problems(CASE["name"], sections)
    assert problems and "second Act header" in problems[0] and "ACT X OF 1974" in problems[0]
    d = _evaluate(sections)
    assert d.hold and any(r.startswith("bundled_act:") for r in d.reasons)


def test_scanned_source_holds_even_when_extracted_sections_are_clean():
    d = _evaluate(CASE["after"], OCR)
    assert d.hold and any(r.startswith("bundled_act:") for r in d.reasons)


def test_repaired_presidential_election_act_passes():
    sections = CASE["after"]
    assert [s["section_number"] for s in sections] == ["1", "2", "3"]
    assert sections[2]["section_text"].endswith("Muzaffarabad.")
    page1 = OCR.split("\f")[0]
    d = _evaluate(sections, page1)
    assert not d.hold, d.reasons


@pytest.mark.parametrize("page", ["first", "second"])
def test_extraction_splits_scanned_presidential_election_gazette(page):
    base = CASE["source_url"].split("|")[0]
    if page == "first":
        name, number = CASE["name"], "IX"
        own, other = "Election of President", "ACT X OF 1974"
    else:
        name = "The Azad Jammu and Kashmir Legislative Assembly Privileges Act, 1974 (ACT X OF 1974)"
        number = "X"
        own, other = "Legislative Assembly Privileges Act", "ACT IX OF 1974"
    url = base + "|" + number
    selected, count = select_bundled_act(OCR, target_name=name, source_url=url)
    assert count == 2 and selected
    assert own in selected and other not in selected
    data = extract_statute_deterministic(
        html=None, text=OCR,
        source_meta={"url": url, "source_name": "AJKAssembly", "statute_name": name},
    )
    text = _join(data["sections"])
    assert own in text and other not in text


@pytest.mark.parametrize("citation", [
    "\nThe privileges are those given by (ACT X OF 1974), as amended.",
    "\nThis Act is read with ACT X OF 1974 and the rules made under it.",
    "\n(ACT IX OF 1974) AN ACT to provide for the election of the President.",
])
def test_citations_and_repeated_own_header_do_not_hold_repaired_act(citation):
    sections = copy.deepcopy(CASE["after"])
    sections[-1]["section_text"] += citation
    assert bundled_act_problems(CASE["name"], sections) == []
