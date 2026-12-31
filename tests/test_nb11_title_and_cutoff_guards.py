"""NB-11: hold generic or volume-header titles, and text that ends mid-sentence."""

from __future__ import annotations

from scraper.statute_quality.promotion_guards import (
    ends_mid_sentence,
    evaluate_promotion_guards,
    is_generic_title,
)

CONDUCT_S1 = (
    "1. Short title and commencement:- (1) These rules may be called the Azad "
    "Government of the State of Jammu and Kashmir Government Servants (Conduct) Rules, 1972. "
    "(2) They shall come into force at once."
)


def _eval(name, sections, year=1972):
    return evaluate_promotion_guards(
        name=name, year=year, jurisdiction="Azad Jammu and Kashmir", sections=sections,
        source_text=None, existing_rows=[],
    )


def test_volume_header_titles_are_generic():
    assert is_generic_title("VOLUME III: 1971-1973")
    assert is_generic_title("Vol. II")
    assert is_generic_title("CONTENTS")
    assert is_generic_title("1971-1973")
    assert not is_generic_title("The Azad Government Servants (Conduct) Rules, 1972")
    assert not is_generic_title("Pakistan Penal Code, 1860")


def test_volume_title_is_held_and_names_the_own_short_title():
    rows = [
        {"section_number": "1", "section_text": CONDUCT_S1},
        {"section_number": "2", "section_text": "2. Extent of application:- These rules apply to all persons."},
    ]
    d = _eval("VOLUME III: 1971-1973", rows)
    assert d.hold
    reason = next(r for r in d.reasons if r.startswith("generic_or_volume_title"))
    assert "Government Servants (Conduct) Rules, 1972" in reason


def test_real_title_is_not_held_as_generic():
    rows = [
        {"section_number": "1", "section_text": CONDUCT_S1},
        {"section_number": "2", "section_text": "2. Extent of application:- These rules apply to all persons."},
    ]
    d = _eval("The Azad Government of the State of Jammu and Kashmir Government Servants (Conduct) Rules, 1972", rows)
    assert not any(r.startswith("generic_or_volume_title") for r in d.reasons)


def test_text_ending_mid_sentence_is_detected():
    rows = [
        {"section_number": "1", "section_text": CONDUCT_S1},
        {"section_number": "2", "section_text": "2. Extent of application:- These rules apply."},
        {"section_number": "3", "section_text": "3. Definition:- (1) In these rules, unless there is anything repugnant in the subject\n48 7"},
    ]
    assert ends_mid_sentence(rows)
    d = _eval("The Azad Government Servants (Conduct) Rules, 1972", rows)
    assert d.hold and any(r.startswith("text_ends_mid_sentence") for r in d.reasons)


def test_complete_text_with_signature_is_not_mid_sentence():
    rows = [
        {"section_number": "1", "section_text": CONDUCT_S1},
        {"section_number": "2", "section_text": "2. Repeal:- The Ordinance is hereby repealed.\n\nSd/- (SYED SHAKIR SHAH)\nDEPUTY SECRETARY (LAW)"},
    ]
    assert ends_mid_sentence(rows) is None
    d = _eval("The Azad Government Servants (Conduct) Rules, 1972", rows)
    assert not any(r.startswith("text_ends_mid_sentence") for r in d.reasons)
