"""NB-11 added scope: incomplete-Act hold, duplicate section numbers, tiny-text flag,
Pakistan Code PDF change detection."""

from __future__ import annotations

from scraper.statute_quality.promotion_guards import (
    evaluate_promotion_guards,
    incomplete_act_problems,
    section_number_duplicates,
)
from scraper.statute_quality.source_pdf_checks import (
    compare_pdf_fingerprint,
    fingerprint_pdf,
    tiny_against_source,
)

PRISONS_STORED = [
    {"section_number": "1", "section_text": "1. Inspector General Deputy Superintendent"},
    {"section_number": "2", "section_text": "2. Deputy Inspector General/ Assistant Superintendent"},
    {"section_number": "6", "section_text": "6. Prison Warder/Matron"},
    {"section_number": "SCHEDULE-II", "section_text": "SCHEDULE-II\nAPPROVED RESTRAINTS AND FIREARMS"},
]


def _eval(sections, name="The Example Act, 2020", source_text=None):
    return evaluate_promotion_guards(
        name=name, year=2020, jurisdiction="Federal", sections=sections,
        source_text=source_text, existing_rows=[],
    )


def test_schedule_only_extract_is_held_for_no_short_title():
    assert "incomplete_act: no short title" in incomplete_act_problems(PRISONS_STORED, None)
    d = _eval(PRISONS_STORED, name="The Balochistan Prisons Act, 2026")
    assert d.hold
    assert any("no short title" in r for r in d.reasons)


def test_act_starting_at_a_schedule_is_held():
    rows = [{"section_number": "SCHEDULE-I", "section_text": "SCHEDULE-I ranks"}] + [
        {"section_number": str(n), "section_text": f"{n}. Body {n}."} for n in range(1, 4)
    ]
    assert "incomplete_act: starts at a schedule" in incomplete_act_problems(rows, None)


def test_act_without_section_one_is_held():
    rows = [{"section_number": str(n), "section_text": f"{n}. This Act may be called x. Body."} for n in (2, 3, 4)]
    assert "incomplete_act: no section 1" in incomplete_act_problems(rows, None)
    assert _eval(rows).hold


def test_complete_act_with_schedules_at_the_end_passes():
    rows = [
        {"section_number": "1", "section_text": "1. Short title. This Act may be called the Example Act, 2020."},
        {"section_number": "2", "section_text": "2. Definitions."},
        {"section_number": "SCHEDULE", "section_text": "SCHEDULE\nForms"},
    ]
    assert incomplete_act_problems(rows, None) == []
    assert not _eval(rows).hold


def test_articles_are_not_judged_for_section_one():
    rows = [{"section_number": "Article 10-A", "section_text": "Article 10-A.- Right to fair trial."}]
    assert incomplete_act_problems(rows, None) == []


def test_duplicate_section_numbers_are_held():
    rows = [
        {"section_number": "1", "section_text": "1. Short title. This Act may be called the Example Act, 2020."},
        {"section_number": "2", "section_text": "2. Definitions."},
        {"section_number": "2.", "section_text": "2. Again."},
        {"section_number": "3", "section_text": "3. Body."},
    ]
    assert section_number_duplicates(rows) == ["2"]
    d = _eval(rows)
    assert d.hold and any(r.startswith("section_number_duplicate") for r in d.reasons)


def test_missing_section_numbers_share_the_gap_guard():
    # AJK CrPC (Amendment) Act 1995 as stored: 1, 2, 6 (fragment), 3, 5, 7, 8, 9; 4 missing.
    nums = ["1", "2", "6", "3", "5", "7", "8", "9"]
    rows = [{"section_number": n, "section_text": f"{n}. This Act may be called the Code of Criminal Procedure (Amendment) Act, 1995."} for n in nums]
    d = _eval(rows, name="The Code of Criminal Procedure (Amendment) Act, 1995")
    assert d.gaps == [4]
    assert d.hold


def test_tiny_text_flag():
    assert tiny_against_source(622, 90000)
    assert not tiny_against_source(60000, 90000)
    assert not tiny_against_source(10, 800)  # source too small to judge


def test_pdf_change_detection_by_hash_and_etag():
    old = fingerprint_pdf(b"%PDF-old", {"Last-Modified": "Fri, 28 Feb 2024 00:00:00 GMT"})
    new = fingerprint_pdf(b"%PDF-new", {"Last-Modified": "Thu, 17 Dec 2026 09:18:23 GMT"})
    assert compare_pdf_fingerprint(old.as_dict(), old).status == "unchanged"
    changed = compare_pdf_fingerprint(old.as_dict(), new)
    assert changed.status == "changed" and "sha256 differs" in changed.reasons
    assert compare_pdf_fingerprint(None, new).status == "new"
    assert compare_pdf_fingerprint(old.as_dict(), fingerprint_pdf(b"")).status == "unavailable"
    etag_old = {"etag": '"a"'}
    assert compare_pdf_fingerprint(etag_old, fingerprint_pdf(b"%PDF-x", {"ETag": '"b"'})).status == "changed"
