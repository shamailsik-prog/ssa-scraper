"""A schedule stored under the number 1 must not pass as the opening section."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from scraper.statute_quality.promotion_guards import evaluate_promotion_guards, incomplete_act_problems

CASE = json.loads((Path(__file__).parent / "fixtures" / "nb11" / "national_university_2023.json").read_text())
REASON = "incomplete_act: section 1 contains schedule material or misplaced later text"


def evaluate(sections):
    return evaluate_promotion_guards(
        name=CASE["name"], year=CASE["year"], jurisdiction=CASE["jurisdiction"],
        sections=sections, source_text="\n".join(s["section_text"] for s in sections),
        existing_rows=[],
    )


def test_national_university_first_statutes_stored_as_section_one_is_held():
    d = evaluate(CASE["before"])
    assert d.hold
    assert REASON in d.reasons


def test_source_short_title_does_not_hide_a_schedule_stored_as_section_one():
    source = CASE["after"][0]["section_text"]
    assert REASON in incomplete_act_problems(copy.deepcopy(CASE["before"]), source)


def test_repaired_national_university_act_does_not_report_schedule_as_section_one():
    rows = CASE["after"]
    assert rows[0]["section_number"] == "1"
    assert rows[0]["section_title"] == "Short title and commencement"
    assert rows[-1]["section_number"] == "SCHEDULE"
    assert REASON not in incomplete_act_problems(rows, None)


@pytest.mark.parametrize("title,text", [
    ("SCHEDULE", "List of institutions covered by this law."),
    ("", "THE FIRST STATUTES\n\nThere shall be a faculty for each department."),
    ("", "ANNEXURE\n\nList of institutions."),
])
def test_explicit_schedule_heading_under_section_one_is_held(title, text):
    rows = [
        {"section_number": "1", "section_title": title, "section_text": text},
        {"section_number": "2", "section_title": "Definitions", "section_text": "The following words have the following meanings."},
    ]
    assert REASON in incomplete_act_problems(rows, CASE["after"][0]["section_text"])


@pytest.mark.parametrize("text", [
    "1. Short title and commencement.—(1) This Act may be called the Examples Act, 2020.",
    "1. (1) This Ordinance shall be cited as the Examples Ordinance, 2020.",
    "These rules may be called the Examples Rules, 2020.",
])
def test_genuine_section_one_out_of_order_is_not_treated_as_a_schedule(text):
    rows = [copy.deepcopy(s) for s in CASE["after"][1:6]]
    rows.append({"section_number": "1", "section_title": "", "section_text": text})
    assert REASON not in incomplete_act_problems(rows, None)


def test_normal_opening_section_may_refer_to_a_schedule():
    rows = copy.deepcopy(CASE["after"])
    rows[0]["section_text"] = "1. This provision extends to the areas listed in the Schedule."
    rows[0]["section_title"] = "Extent"
    assert REASON not in incomplete_act_problems(rows, None)
