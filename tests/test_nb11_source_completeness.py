"""NB-11: completeness against the source PDF (missing source sections, truncated
ending, unbalanced quotes)."""

from __future__ import annotations

from scraper.statute_quality.promotion_guards import evaluate_promotion_guards
from scraper.statute_quality.source_completeness import (
    completeness_problems,
    missing_source_sections,
    source_section_numbers,
    unbalanced_quotes,
)

SOURCE = """       Short title and      1.(1) This Act may be called the Balochistan Chief Minister and
                                  Provincial Ministers' (Salaries, Allowances and Privileges)
                                  (Amendment) Act, 2014.
       Amendment of         2. In the Balochistan Chief Minister and Provincial Ministers
       III of 1975.       to as the said Act, in Section 3 for the words "thirty" the words "ninety" shall be substituted.
       Amendment of         3. In the said Act, in Section 6.-
       Amendment of       4.     In the said Act, for Section 7-A, the following shall be substituted:-
Amendment of       5.    In the said Act in Section 8 :-
Amendment of       6. In the said Act in Section 8-A for the words "thirty thousand" the words "fifty thousand" shall be substituted.
Amendment of       7.    In the said Act in Section 9.-
"""

FULL = [
    {"section_number": "1", "section_text": "1.(1) This Act may be called the Balochistan Chief Minister and Provincial Ministers' (Salaries, Allowances and Privileges) (Amendment) Act, 2014.\n(1) It shall come into force at once."},
    {"section_number": "2", "section_text": '2. In the said Act, in Section 3 for the words "thirty" the words "ninety" shall be substituted.'},
    {"section_number": "3", "section_text": "3. In the said Act, in Section 6.- (a) in sub section (1) the words shall be substituted."},
    {"section_number": "4", "section_text": "4. In the said Act, for Section 7-A, the following shall be substituted:-"},
    {"section_number": "5", "section_text": "5. In the said Act in Section 8 :- (c) sub section (5) and sub section(6) shall be omitted."},
    {"section_number": "6", "section_text": '6. In the said Act in Section 8-A the words "fifty thousand" shall be substituted.'},
    {"section_number": "7", "section_text": "7. In the said Act in Section 9.- (b) the words shall be substituted."},
]


def _eval(sections, source):
    return evaluate_promotion_guards(
        name="The Balochistan Chief Minister and Provincial Ministers (Salaries, Allowances and Privileges) (Amendment) Act, 2014",
        year=2014, jurisdiction="Balochistan", sections=sections, source_text=source, existing_rows=[],
    )


def test_source_section_numbers_read_margin_note_layout():
    assert source_section_numbers(SOURCE) == [1, 2, 3, 4, 5, 6, 7]
    raw = "It is hereby enacted as follows:1.(1) This Act may be called the X Act, 2014.\n2. In the said Act.\n4.\n"
    assert source_section_numbers(raw) == [1, 2, 4]


def test_section_present_in_pdf_but_missing_from_stored_text_is_held():
    stored = [s for s in FULL if s["section_number"] not in ("4", "7")]
    assert missing_source_sections(stored, SOURCE) == [4, 7]
    d = _eval(stored, SOURCE)
    assert d.hold
    assert any(r.startswith("source_sections_missing: 4,7") for r in d.reasons)


def test_complete_sections_pass_the_source_check():
    assert missing_source_sections(FULL, SOURCE) == []
    d = _eval(FULL, SOURCE)
    assert not any(r.startswith("source_sections_missing") for r in d.reasons), d.reasons


def test_section_cut_at_opening_quote_is_held():
    stored = [dict(s) for s in FULL]
    stored[4]["section_text"] = "5. In the said Act in Section 8 :-\n(a) for the sub section (2) the following shall be substituted:-\n\u201c("
    problems = completeness_problems(stored, SOURCE)
    assert any(p.startswith("truncated_section: 5") for p in problems)
    assert _eval(stored, SOURCE).hold


def test_text_ending_mid_sentence_is_reported_once():
    stored = [dict(s) for s in FULL]
    stored[-1]["section_text"] = "7. In the said Act in Section 9 the words"
    d = _eval(stored, SOURCE)
    assert d.hold
    assert sum(1 for r in d.reasons if "mid_sentence" in r or r.startswith("truncated_ending")) == 1


def test_unbalanced_quotes_are_reported_not_held():
    # Audit item 4: an odd quote count is report-only unless other evidence holds the row.
    stored = [dict(s) for s in FULL]
    stored[1]["section_text"] = '2. In the said Act, for the words "thirty the words "ninety" shall be substituted.'
    assert unbalanced_quotes(stored)
    d = _eval(stored, SOURCE)
    assert not any(r.startswith("unbalanced_quotes") for r in d.reasons)
    assert any(n.startswith("unbalanced_quotes_report_only") for n in d.notes)


def test_balanced_curly_quotes_pass():
    rows = [{"section_number": "1", "section_text": "1. For the words \u201ca\u201d the words \u201db\u201d shall be substituted."}]
    assert unbalanced_quotes(rows) is None
