"""Guard coverage for an Act preceded by another Act, and for schedule items stored as sections."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from scraper.statute_quality.bundled_act_guard import (
    bundled_act_problems,
    preceding_act_problems,
    schedule_as_sections_problems,
)
from scraper.statute_quality.promotion_guards import evaluate_promotion_guards

FIX = Path(__file__).parent / "fixtures" / "nb11"
ARCHIVAL = json.loads((FIX / "archival_1975_preceding_act.json").read_text())
CHILDREN = json.loads((FIX / "balochistan_children_2021_schedule.json").read_text())


def evaluate(case, sections):
    return evaluate_promotion_guards(
        name=case["name"], year=case["year"], jurisdiction=case["jurisdiction"],
        sections=sections, source_text="\n".join(s["section_text"] for s in sections),
        existing_rows=[], source_url=case["source_url"],
    )


def archival_with_section_four():
    """Split Archival section 4 out, leaving all preceding Decorations text in place."""
    rows = copy.deepcopy(ARCHIVAL["before"])
    i = next(i for i, s in enumerate(rows) if s["section_number"] == "3")
    text = rows[i]["section_text"]
    k = text.index("a. Mrro")
    rows[i]["section_text"] = text[:k].strip()
    rows.insert(i + 1, {
        "section_number": "4",
        "section_title": "Purchase, gifts, etc., of archival material",
        "section_text": "4." + text[k + 1:].strip(),
    })
    return rows


def test_archival_with_preceding_decorations_act_is_held_for_missing_section():
    d = evaluate(ARCHIVAL, ARCHIVAL["before"])
    assert d.hold
    assert "section_number_gap: missing 4" in d.reasons
    assert any(r.startswith("preceding_act:") for r in d.reasons), d.reasons
    assert bundled_act_problems(ARCHIVAL["name"], ARCHIVAL["before"]) == []


def test_archival_preceding_act_is_detected_as_preceding_act():
    assert preceding_act_problems(ARCHIVAL["name"], archival_with_section_four())


def test_archival_original_rows_are_held_as_preceding_act():
    assert preceding_act_problems(ARCHIVAL["name"], ARCHIVAL["before"])
    d = evaluate(ARCHIVAL, ARCHIVAL["before"])
    assert d.hold
    assert any(r.startswith("preceding_act:") for r in d.reasons), d.reasons


def test_archival_preceding_act_is_held_when_numbering_has_no_gap():
    d = evaluate(ARCHIVAL, archival_with_section_four())
    assert d.hold, d.reasons
    assert any(r.startswith("preceding_act:") for r in d.reasons), d.reasons


def test_children_schedule_items_stored_as_sections_are_held():
    d = evaluate(CHILDREN, CHILDREN["before"])
    assert d.hold
    assert "section_number_gap: missing 7,15,17,21,23,25,26,30,31,35" in d.reasons
    assert "incomplete_act: no section 1" in d.reasons
    # The schedule items themselves are now identified.
    assert any(r.startswith("schedule_as_sections:") for r in d.reasons), d.reasons
    assert schedule_as_sections_problems(CHILDREN["before"])


def test_repaired_archival_act_passes():
    rows = ARCHIVAL["after"]
    assert [s["section_number"] for s in rows] == ["PREAMBLE"] + [str(i) for i in range(1, 11)]
    assert "academic distinction" not in " ".join(s["section_text"].lower() for s in rows)
    d = evaluate(ARCHIVAL, rows)
    assert not d.hold, d.reasons
    assert not preceding_act_problems(ARCHIVAL["name"], rows)


def test_repaired_children_act_passes():
    rows = CHILDREN["after"]
    assert [s["section_number"] for s in rows] == ["PREAMBLE"] + [str(i) for i in range(1, 25)] + ["SCHEDULE"]
    assert rows[-1]["section_text"].startswith("THE SCHEDULE")
    d = evaluate(CHILDREN, rows)
    assert not d.hold, d.reasons
    assert not schedule_as_sections_problems(rows)
