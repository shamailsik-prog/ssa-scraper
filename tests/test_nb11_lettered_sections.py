"""Lettered sections of the AJK Courts and Laws Code (Amendment) Act, 1975."""

import copy
import json
from pathlib import Path

import pytest

from scraper.parsers.statute_parser import split_into_sections
from scraper.statute_quality.final_section_guard import final_section_problems
from scraper.statute_quality.promotion_guards import evaluate_promotion_guards
from scraper.statute_quality.section_sequence import lettered_section_gaps

FIX = Path(__file__).parent / "fixtures" / "nb11" / "ajk_courts_1975_lettered.json"
NL = chr(10)


def fixture():
    return json.loads(FIX.read_text(encoding="utf-8"))


def evaluate(sections, source, prior=None):
    f = fixture()
    return evaluate_promotion_guards(
        name=f["name"],
        year=1975,
        jurisdiction="Azad Jammu and Kashmir",
        sections=sections,
        source_text=source,
        existing_rows=[],
        source_url=f["source_url"],
        **({"prior_sections": prior} if prior is not None else {}),
    )


def labels(sections):
    return [s["section_number"].replace("-", "").upper() for s in sections]


def without(sections, label):
    return [copy.deepcopy(s) for s in sections if s["section_number"].replace("-", "").upper() != label]


def gaps(decision):
    return [r for r in decision.reasons if r.startswith("section_number_gap")]


def test_ajk_1975_parser_keeps_5a_as_separate_section():
    f = fixture()
    parsed = split_into_sections(f["source"], f["name"])
    assert [s["section_number"] for s in parsed if s["section_number"] != "PREAMBLE"] == [
        "1", "2", "3", "4", "5", "5-A", "6"
    ]
    by = {s["section_number"]: s for s in parsed}
    assert "All pending cases form existing courts shall stand transferred to the Court having proper pecuniary jurisdiction." in " ".join(by["5-A"]["section_text"].split())
    assert "All pending cases" not in by["5"]["section_text"]
    assert "All pending cases" not in by["6"]["section_text"]
    assert "Repeal" not in by["5-A"]["section_text"]
    assert not gaps(evaluate(parsed, f["source"]))
    assert not final_section_problems(parsed, f["source"])


@pytest.mark.parametrize("heading", [
    "5-A ", "5-A. ", "5A ", "5A. ", "5-A: ", "5A: ", "5–A.— ", "5-A.- ",
    "5-A" + NL + "             ",
])
def test_lettered_heading_formats(heading):
    f = fixture()
    source = f["source"].replace("5-A     ", heading)
    parsed = split_into_sections(source, f["name"])
    assert [x for x in labels(parsed) if x != "PREAMBLE"] == ["1", "2", "3", "4", "5", "5A", "6"]
    body = next(s["section_text"] for s in parsed if s["section_number"].replace("-", "") == "5A")
    assert "All pending cases form existing courts" in body
    assert lettered_section_gaps(parsed, source) == []
    missing = without(parsed, "5A")
    decision = evaluate(missing, source)
    assert decision.hold
    assert any("5-A" in r for r in gaps(decision))


def series():
    lines = [
        "It is hereby enacted as follows:-",
        "1. Short title.—This Act may be called the Hospital Administration Act, 2020.",
    ]
    for n in range(2, 13):
        lines.append(f"{n}. The Government shall appoint officer number {n} to supervise the hospital.")
    lines.extend([
        "12-A Appeals.—The Government shall hear appeals against orders of the hospital board.",
        "12-B. Review of decisions.—The board may review its earlier decision within thirty days.",
        "12-C Final accounts.—The board shall publish the annual accounts of every hospital.",
    ])
    return NL.join(lines) + NL


def test_successive_lettered_sections_and_final_lettered_section():
    source = series()
    parsed = split_into_sections(source, "Hospital Administration Act, 2020")
    assert [x for x in labels(parsed) if x != "PREAMBLE"] == [
        *[str(n) for n in range(1, 13)], "12A", "12B", "12C"
    ]
    assert lettered_section_gaps(parsed, source) == []
    assert final_section_problems(parsed, source) == []

    middle = without(parsed, "12B")
    decision = evaluate(middle, source)
    assert decision.hold
    assert any("12-B" in r for r in gaps(decision))

    final = without(parsed, "12C")
    decision = evaluate(final, source)
    assert decision.hold
    assert any("12-C" in r for r in gaps(decision))
    assert any("12" in r and "C" in r for r in final_section_problems(final, source))


def test_merged_final_lettered_section_is_held():
    source = series()
    parsed = split_into_sections(source, "Hospital Administration Act, 2020")
    merged = copy.deepcopy(parsed)
    last = merged.pop()
    merged[-1]["section_text"] += NL + last["section_text"]
    assert lettered_section_gaps(merged, source) == ["12-C"]
    assert final_section_problems(merged, source)


def test_equivalent_label_and_different_letter():
    f = fixture()
    parsed = split_into_sections(f["source"], f["name"])
    equivalent = copy.deepcopy(parsed)
    for s in equivalent:
        if s["section_number"] == "5-A":
            s["section_number"] = "5A"
    assert lettered_section_gaps(equivalent, f["source"]) == []
    wrong = copy.deepcopy(parsed)
    for s in wrong:
        if s["section_number"] == "5-A":
            s["section_number"] = "5-B"
    assert lettered_section_gaps(wrong, f["source"]) == ["5-A"]


def test_stored_ajk_row_reports_missing_5a():
    f = fixture()
    decision = evaluate(f["stored_before"], f["source"])
    assert decision.hold
    assert any("5-A" in r for r in gaps(decision))


@pytest.mark.parametrize("extra", [
    "SCHEDULE" + NL + "3-A The applicant shall submit a copy of the hospital register.",
    "“3-A The quoted provision shall apply to every hospital in the province.”",
])
def test_schedule_and_quoted_lettered_entries_are_not_sections(extra):
    source = NL.join([
        "It is hereby enacted as follows:-",
        "1. Short title.—This Act may be called the Hospital Administration Act, 2020.",
        "2. Definitions.—In this Act, hospital means a public hospital.",
        "3. Appointment.—The Government shall appoint an officer.",
        extra,
    ]) + NL
    parsed = split_into_sections(source, "Hospital Administration Act, 2020")
    assert "3A" not in labels(parsed)
    assert lettered_section_gaps(parsed, source) == []
    assert lettered_section_gaps([], source) == []
