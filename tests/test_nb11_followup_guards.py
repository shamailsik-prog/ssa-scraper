"""Follow-up to PR #442: auditor R2 findings, bundled Acts and near-duplicate titles."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from scraper.statute_quality import pakistancode_pdf_watch as watch
from scraper.statute_quality.bundled_act_guard import select_bundled_act, split_bundled_acts
from scraper.statute_quality.promotion_guards import (
    check_source_act,
    ends_mid_sentence,
    evaluate_promotion_guards,
    find_normalized_duplicates,
    section_number_gaps,
    source_url_mismatch,
)

FIX = Path(__file__).parent / "fixtures" / "nb11"
CASES = json.loads((FIX / "r2_hold_cases.json").read_text())
BUNDLE = json.loads((FIX / "service_tribunals_1995.json").read_text())


def _evaluate(c, *, sections=None, existing=(), source=None):
    ss = c["sections"] if sections is None else sections
    return evaluate_promotion_guards(
        name=c["name"], year=c["year"], jurisdiction=c["jurisdiction"], sections=ss,
        source_text="\n".join(s["section_text"] for s in ss) if source is None else source,
        existing_rows=list(existing), source_url=c.get("source_url"),
    )


def _codes(d):
    return {r.split(":")[0] for r in d.reasons}


# M1: a final body line is not removed as a signature.
@pytest.mark.parametrize("key", ["e91f8538", "dba8a5b5", "9216af1e"])
def test_final_line_completing_a_sentence_is_kept(key):
    d = _evaluate(CASES[key])
    assert "text_ends_mid_sentence" not in _codes(d), d.reasons
    assert not d.hold, d.reasons


@pytest.mark.parametrize("signature", [
    "Sd/-\n(Syed Shakir Shah)\nDeputy Secretary Law",
    "(Syed Shakir Shah)\nDeputy Secretary Law",
    "SAEED AHMAD MAITLA,\nActing Secretary.",
    "Secretary",
])
def test_truncated_text_before_a_real_signature_is_still_held(signature):
    rows = [{"section_number": "3", "section_text": "3. The Government may make rules and notify the\n" + signature}]
    assert ends_mid_sentence(rows)


def test_complete_repeal_ending_in_a_comma_before_signature_passes():
    d = _evaluate(CASES["235ed696"])
    assert not d.hold, d.reasons


def test_other_trailing_commas_before_a_signature_remain_held():
    rows = [{"section_number": "3", "section_text": "3. The Government may, by notification,\nSd/-\n(Syed Shakir Shah)\nDeputy Secretary Law"}]
    assert ends_mid_sentence(rows)
    rows = [{"section_number": "3", "section_text": "3. The earlier Ordinance is hereby repealed,"}]
    assert ends_mid_sentence(rows)


# Section headings stored inside the preceding section.
@pytest.mark.parametrize("key", ["c43f864e", "16fb4e82", "c21b1da5"])
def test_headings_without_dots_and_in_margin_layout_fill_gaps(key):
    d = _evaluate(CASES[key])
    assert not d.hold, d.reasons


@pytest.mark.parametrize("host,key", [
    ("26", "c43f864e"),
    ("7", "16fb4e82"),
    ("2", "c21b1da5"),
])
def test_removing_the_embedded_heading_holds_again(host, key):
    ss = copy.deepcopy(CASES[key]["sections"])
    for s in ss:
        if s["section_number"] == host:
            s["section_text"] = s["section_text"].splitlines()[0]
    assert section_number_gaps(ss)


def test_schedule_serials_do_not_fill_really_missing_sections():
    c = CASES["131c9070"]
    assert section_number_gaps(c["sections"]) == [9, 15, 42, 43, 44, 45, 61, 62]
    ss = [
        {"section_number": "1", "section_text": "1. Short title. This Act may be called the Sample Act.\nSCHEDULE\n2 Development of new markets shall be undertaken by the Council.\nAdministration of 2. The administration shall vest in the Board."},
        {"section_number": "3", "section_text": "3. Repeal. The earlier Act is repealed."},
    ]
    assert section_number_gaps(ss) == [2]


def test_cross_reference_after_a_margin_note_does_not_fill_a_gap():
    ss = [
        {"section_number": "1", "section_text": "1. The provisions apply.\nSubject to section 2. The Government may act."},
        {"section_number": "3", "section_text": "3. Repeal. The earlier Act is repealed."},
    ]
    assert section_number_gaps(ss) == [2]


# Title margin words and small wording differences.
@pytest.mark.parametrize("key", ["8063faab", "de557476", "09e3721f", "235ed696"])
def test_margin_words_and_small_title_variants_pass(key):
    d = _evaluate(CASES[key])
    assert d.source.status == "match", d.reasons
    assert not d.hold, d.reasons


@pytest.mark.parametrize("name,year,source", [
    ("The Antiquities Act, 1976", 1976, "This Act may be called the Defence of Pakistan (Amendment) Ordinance, 1976."),
    ("The Khyber Pakhtunkhwa Finance Act, 2024", 2024, "This Act may be called the Khyber Pakhtunkhwa Finance (Amendment) Act, 2024."),
    ("The Sindh Civil Courts (Amendment) Act, 2025", 2025, "This Act may be called the Sindh Civil Courts (Amendment) Act, 2024."),
    ("The Balochistan Education Act, 1994", 1994, "This Act may be called the Balochistan Education Foundation Act, 1994."),
])
def test_different_acts_and_years_remain_title_mismatches(name, year, source):
    assert check_source_act(name, year, source).status == "mismatch"


# Numbered source URLs.
def test_numbered_url_of_another_act_is_held():
    wrong = "https://www.punjablaws.gov.pk/lawspdf/4.pdf"
    right = "https://www.punjablaws.gov.pk/lawspdf/11.pdf"
    name = "The Punjab Tenancy Act, 1887 (Act XVI of 1887)"
    problem = source_url_mismatch(name, wrong)
    assert problem and "PUNJAB LAWS ACT" in problem
    assert source_url_mismatch(name, right) is None
    c = {"name": name, "year": 1887, "jurisdiction": "Punjab", "source_url": wrong,
         "sections": [{"section_number": "1", "section_text": "1. This Act may be called the Punjab Tenancy Act, 1887."}]}
    assert "source_url_mismatch" in _codes(_evaluate(c))


def test_unknown_numbered_url_uses_document_heading_or_parent_directory():
    name = "The Punjab Tenancy Act, 1887"
    url = "https://example.org/files/123.pdf"
    assert source_url_mismatch(name, url, "THE PUNJAB LAWS ACT, 1872\n(Act IV of 1872)\nCONTENTS")
    assert source_url_mismatch(name, url, "THE PUNJAB TENANCY ACT, 1887\nCONTENTS") is None
    assert source_url_mismatch(name, "https://example.org/Balochistan-Prisons-and-Detention-Act-2026/123.pdf")
    assert source_url_mismatch(name, url) is None


def test_named_url_with_numeric_prefix_is_checked():
    assert source_url_mismatch(
        "The Punjab Tenancy Act, 1887",
        "https://example.org/12345_Balochistan-Prisons-and-Detention-Act.pdf",
    )
    assert source_url_mismatch(
        "The Punjab Tenancy Act, 1887",
        "https://example.org/12345_pakistancode-good-section.pdf",
    ) is None


# A second Act bundled into one statute: Service Tribunals 1995.
def test_service_tribunals_1995_with_second_act_is_held():
    d = _evaluate(BUNDLE["before"])
    assert d.hold
    reason = next(r for r in d.reasons if r.startswith("bundled_act"))
    assert "XXIX OF 1995" in reason


def test_repaired_service_tribunals_1995_passes():
    d = _evaluate(BUNDLE["after"])
    assert not d.hold, d.reasons


def test_another_acts_short_title_without_a_header_is_held():
    before = BUNDLE["before"]
    ss = [copy.deepcopy(before["sections"][0])]
    ss.append({"section_number": "2", "section_text": (
        "2. Repeal. The earlier Ordinance is repealed.\n"
        "1. Short title and commencement.- (1) This Act may be called the Azad Jammu and Kashmir "
        "Electoral Rolls (Amendment) Act, 1995.\n(2) It shall come into force at once."
    )})
    assert "bundled_act" in _codes(_evaluate(before, sections=ss))


def test_bundled_source_is_held_even_if_extracted_sections_look_clean():
    source = (FIX / "service_tribunals_1995_ocr.txt").read_text()
    assert "bundled_act" in _codes(_evaluate(BUNDLE["after"], source=source))


@pytest.mark.parametrize("extra", [
    "\nReferences are made to the Electoral Rolls Ordinance, 1970 (Ordinance I of 1970).",
    "\n(ACT XXVIII OF 1995)\nAN ACT\nto amend the Service Tribunals Act.",
    '\nFor sub-section (1), the following shall be substituted, namely:-\n“This Act may be called the Service Tribunals (Revised Name) Act, 1996.”',
    "\nNo order under this Act shall be called in question in any court under this Act.",
    "\nSCHEDULE\n(1) The old law.\nThe following Rules may be called the Service Tribunals Rules, 1996.",
])
def test_citations_repeated_headers_and_substituted_wording_are_not_second_acts(extra):
    c = copy.deepcopy(BUNDLE["after"])
    c["sections"][-1]["section_text"] += extra
    assert "bundled_act" not in _codes(_evaluate(c))


@pytest.mark.parametrize("which", ["first", "second"])
def test_extraction_splits_service_tribunals_bundle(which):
    from scraper.extractors.deterministic import extract_statute_deterministic

    source = (FIX / "service_tribunals_1995_ocr.txt").read_text()
    assert len(split_bundled_acts(source)) == 2
    base = BUNDLE["before"]["source_url"].split("|")[0]
    if which == "first":
        name, suffix = BUNDLE["before"]["name"], "XXVIII"
        own, foreign = "Service Tribunals", "Electoral Rolls"
    else:
        name, suffix = "The Azad Jammu and Kashmir Electoral Rolls (Amendment) Act, 1995 (ACT XXIX OF 1995)", "XXIX"
        own, foreign = "Electoral Rolls", "Service Tribunals"
    url = base + "|" + suffix
    selected, count = select_bundled_act(source, target_name=name, source_url=url)
    assert count == 2 and selected and own in selected and foreign not in selected
    data = extract_statute_deterministic(
        html=None, text=source,
        source_meta={"url": url, "source_name": "AJKAssembly", "statute_name": name},
    )
    text = "\n".join(s["section_text"] for s in data["sections"])
    assert own in text and foreign not in text
    assert [str(s["section_number"]) for s in data["sections"] if str(s["section_number"]).isdigit()] == ["1", "2", "3"]


def test_unidentified_bundle_is_not_arbitrarily_split():
    source = (FIX / "service_tribunals_1995_ocr.txt").read_text()
    selected, count = select_bundled_act(source)
    assert count == 2 and selected is None


# PDF watch uses the section_number column.
def _watch(monkeypatch, sections, pdf_text):
    from scraper.parsers import pdf_extractor

    monkeypatch.setattr(pdf_extractor, "_pdfplumber_extract", lambda b: (pdf_text, 3, False))
    return watch.compare_stored_text_to_pdf(
        "\n".join(s["section_text"] for s in sections), b"%PDF-test", sections=sections
    )


def test_pdf_watch_reports_actual_archival_amendments():
    from unittest.mock import patch
    from scraper.parsers import pdf_extractor

    sections = json.loads((FIX / "archival_1975_stored_before.json").read_text())
    pdf = (FIX / "archival_1975_current_pdf.txt").read_text()
    with patch.object(pdf_extractor, "_pdfplumber_extract", lambda b: (pdf, 3, False)):
        old = watch.compare_stored_text_to_pdf("\n".join(s["section_text"] for s in sections), b"%PDF")
    assert old["pdf_sections_absent_from_stored_text"] == list(range(1, 11))
    with patch.object(pdf_extractor, "_pdfplumber_extract", lambda b: (pdf, 3, False)):
        res = watch.compare_stored_text_to_pdf(
            "\n".join(s["section_text"] for s in sections), b"%PDF", sections=sections
        )
    assert res["status"] == "differs"
    assert res["pdf_sections_absent_from_stored_text"] == []
    assert any(
        d["section_number"] == "3" and d["stored"] == "federal government"
        and d["pdf"] == "secretary of the division concerned"
        for d in res["differing_passages"]
    ), res
    assert any("division concerned means" in d["pdf"] for d in res["differing_passages"])


def _simple_pdf_sections():
    pdf = (
        "1. Short title.- This Act may be called the Example Act, 2020.\n"
        "2. Definitions.- In this Act the prescribed authority means the authority notified by the Government.\n"
        "3. Rules.- The Government may by notification make rules for carrying out the purposes of this Act."
    )
    sections = [
        {"section_number": "1", "section_title": "Short title", "section_text": "This Act may be called the Example Act, 2020."},
        {"section_number": "2", "section_title": "Definitions", "section_text": "In this Act the prescribed authority means the authority notified by the Government."},
        {"section_number": "3", "section_title": "Rules", "section_text": "The Government may by notification make rules for carrying out the purposes of this Act."},
    ]
    return sections, pdf


def test_pdf_watch_matches_stored_sections_without_leading_numbers(monkeypatch):
    sections, pdf = _simple_pdf_sections()
    res = _watch(monkeypatch, sections, pdf)
    assert res["status"] == "same", res
    assert res["pdf_sections_absent_from_stored_text"] == []
    assert res["differing_passages"] == []


def test_pdf_watch_detects_absent_section_number(monkeypatch):
    sections, pdf = _simple_pdf_sections()
    res = _watch(monkeypatch, [sections[0], sections[2]], pdf)
    assert res["status"] == "differs"
    assert res["pdf_sections_absent_from_stored_text"] == [2]


# Near-identical titles with the same Act number and year.
@pytest.mark.parametrize("incomplete,complete", [("cc9c5485", "a1a4fa29"), ("ee3c642f", "4cfb1e44")])
def test_rawlakot_near_duplicate_is_held_in_both_directions(incomplete, complete):
    a, b = CASES[incomplete], CASES[complete]

    def row(key, c):
        return (key, c["name"], c["year"], c["jurisdiction"])

    assert find_normalized_duplicates(a["name"], a["year"], a["jurisdiction"], [row(complete, b)]) == [complete]
    assert find_normalized_duplicates(b["name"], b["year"], b["jurisdiction"], [row(incomplete, a)]) == [incomplete]
    d = _evaluate(a, existing=[row(complete, b)])
    assert d.duplicate_ids == [complete]
    assert "section_number_gap: missing 12" in d.reasons
    # Even if the missing section were restored, the duplicate would still hold the row.
    restored = copy.deepcopy(b["sections"])
    d2 = _evaluate(a, sections=restored, existing=[row(complete, b)])
    assert "duplicate_normalized_title_year_jurisdiction" in _codes(d2)


@pytest.mark.parametrize("change", ["act_number", "year", "jurisdiction", "title", "no_act_number"])
def test_near_duplicate_requires_same_act_number_year_and_jurisdiction(change):
    a = CASES["a1a4fa29"]
    name = CASES["cc9c5485"]["name"]
    year, jurisdiction = a["year"], a["jurisdiction"]
    if change == "act_number":
        name = name.replace("XVI", "XVII")
    elif change == "year":
        year = 1986
    elif change == "jurisdiction":
        jurisdiction = "Punjab"
    elif change == "title":
        name = "The Azad Kashmir Transport Companies Act, 1985 (ACT XVI OF 1985)"
    elif change == "no_act_number":
        name = "The Housing Schemes at Rawlakot and Kotli Act, 1985"
    assert find_normalized_duplicates(name, year, jurisdiction, [("x", a["name"], a["year"], a["jurisdiction"])]) == []


def test_national_accountability_2026_missing_section_1_is_held():
    c = CASES["90324f4a"]
    d = _evaluate(c)
    assert d.hold and "incomplete_act: no section 1" in d.reasons
    restored = [{
        "section_number": "1",
        "section_title": "Short title and commencement",
        "section_text": (
            "1. Short title and commencement.—(1) This Act shall be called the National Accountability (Amendment) Act, 2026.\n"
            "(2) It shall come into force at once and shall be deemed to have taken effect on and from the commencement of the National Accountability Ordinance, 1999 (XVIII of 1999)."
        ),
    }] + c["sections"]
    d2 = _evaluate(c, sections=restored)
    assert not d2.hold, d2.reasons


def test_contents_list_before_the_acts_own_header_is_not_a_second_act():
    from scraper.statute_quality.bundled_act_guard import bundled_act_problems

    pdf = (FIX / "archival_1975_current_pdf.txt").read_text()
    sections = json.loads((FIX / "archival_1975_stored_before.json").read_text())
    assert "CONTENTS" in pdf
    assert bundled_act_problems("THE ARCHIVAL MATERIAL (PRESERVATION AND EXPORT CONTROL) ACT, 1975", sections, pdf) == []
