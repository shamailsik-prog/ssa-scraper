"""Comma-printed section headings and the guard requiring separate stored sections."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scraper.parsers.statute_parser import split_into_sections
from scraper.statute_quality.promotion_guards import evaluate_promotion_guards
from scraper.statute_quality.section_sequence import (
    excluded_comma_lines,
    rewrite_comma_headings,
    separate_section_problems,
    source_section_headings,
)

CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "nb11" / "comma_sections_ajk.json").read_text()
)
FIXED = [k for k, v in CASES.items() if v["status"] == "fixed"]
EXCLUDED = [k for k, v in CASES.items() if v["status"] == "false_positive"]


def guard_reasons(case, sections):
    decision = evaluate_promotion_guards(
        name=case["name"],
        year=case["year"],
        jurisdiction=case["jurisdiction"],
        sections=sections,
        source_text=case["source_text"],
        existing_rows=[],
    )
    return decision, [r for r in decision.reasons if r.startswith("source_section_not_separate:")]


@pytest.mark.parametrize(
    "key,expected",
    [
        ("469938cb", ["1", "2", "3", "4"]),
        ("9181ffbc", ["1", "2", "3", "4", "5", "6"]),
        ("5729cdfb", [str(n) for n in range(1, 12)]),
        ("a3d52f9a", [str(n) for n in range(1, 8)]),
        ("16281965", [str(n) for n in range(1, 8)]),
    ],
)
def test_comma_headings_from_repaired_acts_are_split(key, expected):
    case = CASES[key]
    sections = split_into_sections(case["source_text"], case["name"])
    numbers = [str(s["section_number"]) for s in sections]
    assert [n for n in numbers if n.isdigit()] == expected

    rewritten, changed = rewrite_comma_headings(case["source_text"])
    assert changed
    by_number = {str(s["section_number"]): s["section_text"] for s in sections}
    for n in changed:
        assert n in by_number
        assert by_number[n].lstrip().startswith(f"{n},")


@pytest.mark.parametrize("key", FIXED)
def test_repaired_rows_are_held_before_repair_and_pass_after(key):
    case = CASES[key]
    decision, reasons = guard_reasons(case, case["before"])
    assert decision.hold
    assert reasons
    _, repaired_reasons = guard_reasons(case, case["after"])
    assert repaired_reasons == []


def test_guard_distinguishes_embedded_and_missing_sections():
    embedded = CASES["469938cb"]
    assert separate_section_problems(embedded["before"], embedded["source_text"]) == [
        "source_section_not_separate: 4 (inside section 3)"
    ]
    missing = CASES["62547451"]
    assert separate_section_problems(missing["before"], missing["source_text"]) == [
        "source_section_not_separate: 2 (missing)"
    ]


@pytest.mark.parametrize("key", EXCLUDED)
def test_classified_non_sections_do_not_hold(key):
    case = CASES[key]
    _, reasons = guard_reasons(case, case["after"])
    assert reasons == []


BASE = (
    "It is hereby enacted as follows:-\n"
    "1. Short title.- This Act may be called the Example Act.\n"
    "2. Definitions.- In this Act the following expressions apply.\n"
)


@pytest.mark.parametrize(
    "heading",
    ["SCHEDULE", "THE FIRST SCHEDULE", 'ANNEXURE "A"', "APPENDIX", "TABLE", "S. No. Particulars"],
)
def test_comma_entries_in_schedules_annexures_and_tables_are_not_split(heading):
    text = BASE + (
        f"{heading}\n"
        "3, Definitions.- The following expression shall apply.\n"
        "4, Repeal.- The previous order shall stand repealed.\n"
    )
    assert rewrite_comma_headings(text)[1] == []


@pytest.mark.parametrize(
    "tail",
    [
        "Distribution:\n3, Secretary to the President.- Copies shall be supplied.\n"
        "4, Master File.- Copies shall be retained.\n",
        "1 Sections 3 and 4 deleted by the amending Act. Original sections are reproduced as under:\n"
        "“3, Definitions.- In this Act this expression shall apply.\n"
        "4, Interpretation.- The following meaning shall apply.”\n",
        "3, Substituted by Act V of 1990.- The previous words shall be read accordingly.\n",
        '"3. Definitions.- In this Act the expression shall apply.\n'
        "4, Interpretation.- The following expression shall apply.\"\n",
    ],
)
def test_distribution_footnotes_and_quoted_sections_are_not_comma_headings(tail):
    assert rewrite_comma_headings(BASE + tail)[1] == []


def test_initial_distribution_list_and_numeric_continuations_are_ignored():
    case = CASES["c93a5adf"]
    text = case["source_text"]
    converted = []
    for line in text.splitlines():
        if line[:1].isdigit() and line[1:3] == ". ":
            converted.append(line[0] + ", " + line[3:])
        else:
            converted.append(line)
    changed = rewrite_comma_headings("\n".join(converted))[1]
    numbers = [h["number"] for h in source_section_headings(text)]
    assert numbers == ["1", "2", "3", "4"]
    assert changed == ["1", "2", "3", "4"]

    text = BASE + "3, 4 and 5 of the principal Act remain unchanged.\n3,000 rupees shall be paid.\n"
    assert rewrite_comma_headings(text)[1] == []


def test_real_comma_schedule_entries_remain_unchanged():
    case = CASES["28505d5c"]
    lines = case["source_text"].splitlines()
    changed_lines = []
    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith(("4. BS-11", "5. BS-14", "6. BS-16")):
            n, rest = stripped.split(".", 1)
            line = n + "," + rest
        changed_lines.append(line)
    text = "\n".join(changed_lines)
    rewritten, changed = rewrite_comma_headings(text)
    assert changed == []
    assert rewritten == text

    # A dashed table row would match the older comma repair as well.
    text = BASE + "TABLE\n3, Penalties.— The fine shall be paid.\n"
    lines = text.split("\n")
    assert 4 in excluded_comma_lines(text)
    sections = split_into_sections(text, "Example Act")
    assert "3" not in [str(s["section_number"]) for s in sections]

def test_existing_split_is_preserved_when_consolidated_ocr_loses_sequence():
    text = BASE + (
        "9. Registration.- The first registration shall be recorded.\n"
        "10. Listing.- The securities may be listed.\n"
        "11, Definitions.- The following expressions shall apply.\n"
    )
    sections = split_into_sections(text, "Example Act")
    assert "11" in [str(s["section_number"]) for s in sections]
