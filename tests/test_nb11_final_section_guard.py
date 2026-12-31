"""The final stored section must agree with the source body and its contents table."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from scraper.statute_quality.final_section_guard import final_section_problems
from scraper.statute_quality.promotion_guards import evaluate_promotion_guards

CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "nb11" / "final_sections_2017_2026.json").read_text()
)


def evaluate(case, sections):
    return evaluate_promotion_guards(
        name=case["name"],
        year=case["year"],
        jurisdiction=case["jurisdiction"],
        sections=sections,
        source_text=case["source_text"],
        existing_rows=[],
        source_url=case["source_url"],
    )


@pytest.mark.parametrize(
    "key,stored,expected",
    [("ajk_2017", "3", "4"), ("sindh_2026", "25", "26")],
)
def test_missing_final_section_is_held(key, stored, expected):
    case = CASES[key]
    decision = evaluate(case, case["before"])
    assert decision.hold
    assert (
        f"final_section_mismatch: last stored section {stored}; "
        f"last section in source text {expected}"
    ) in decision.reasons
    assert not any(r.startswith("section_number_gap:") for r in decision.reasons)


@pytest.mark.parametrize("key", ["ajk_2017", "sindh_2026"])
def test_restored_final_section_passes(key):
    case = CASES[key]
    assert final_section_problems(case["after"], case["source_text"]) == []
    assert not any(
        r.startswith("final_section_mismatch:")
        for r in evaluate(case, case["after"]).reasons
    )


def test_contents_table_alone_does_not_hold():
    case = copy.deepcopy(CASES["ajk_2017"])
    body = case["source_text"]
    # Keep the arrangement table complete while removing the final body section.
    pos = body.find("4. Amendment of Section 12-C")
    assert pos >= 0
    source = (
        "ARRANGEMENT OF SECTIONS\n"
        "1. Short title and Commencement\n"
        "2. Amendment of Section 7-B\n"
        "3. Amendment of Section 11-A\n"
        "4. Amendment of Section 12-C\n"
        "It is hereby enacted as follows:-\n"
        + body[body.find("1. Short title"):pos]
    )
    problems = final_section_problems(case["before"], source)
    assert problems == []
    # The difference remains available as a diagnostic.
    from scraper.statute_quality.final_section_guard import final_section_differences

    assert final_section_differences(case["before"], source) == [
        "final_section_mismatch: last stored section 3; "
        "last section in arrangement of sections 4"
    ]


def test_schedule_numbering_is_not_a_final_section():
    text = (
        "1. Short title. This Act may be called the Example Act.\n"
        "2. Definitions. In this Act these definitions apply.\n"
        "3. 4[Repealed]\n"
        "SCHEDULE\n"
        "4. Item in the schedule.\n"
        "5. Another item in the schedule.\n"
    )
    sections = [
        {"section_number": str(n), "section_text": "Text."} for n in (1, 2, 3)
    ] + [{"section_number": "SCHEDULE", "section_text": "Items."}]
    assert final_section_problems(sections, text) == []


def test_repeated_opening_brackets_do_not_hide_the_final_section():
    case = CASES["ajk_2017"]
    source = case["source_text"] + "\n" + "[ " * 500 + "unnumbered text"
    assert final_section_problems(case["after"], source) == []
    assert final_section_problems(case["before"], source)


def test_amended_bracketed_final_section_is_recognised():
    source = (
        "1. Short title. This Act may be called the Example Act.\n"
        "2. Definitions. In this Act these definitions apply.\n"
        "3[4[3. Repealed]]"
    )
    from scraper.statute_quality.final_section_guard import source_final_sections

    assert source_final_sections(source)["body"] == "3"
