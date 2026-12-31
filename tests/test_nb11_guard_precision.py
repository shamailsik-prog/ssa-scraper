"""Precision of the missing-source-line, final-section and schedule guards."""

import copy
import json
from pathlib import Path

import pytest

from scraper.statute_quality.bundled_act_guard import (
    preceding_act_problems,
    schedule_as_sections_problems,
)
from scraper.statute_quality.final_section_guard import final_section_problems
from scraper.statute_quality.source_line_gap import missing_source_lines

FIX = Path(__file__).parent / "fixtures" / "nb11"


def statute(middle: str):
    before = (
        "The Government shall appoint an inspector to supervise the working of every\n"
    )
    dropped = "Every owner of a factory shall keep a register of all persons employed therein.\n"
    after = (
        "Such register shall be produced whenever the inspector requires it for examination.\n"
    )
    source = (
        "ARRANGEMENT OF SECTIONS\n"
        "1. Short title\n"
        "2. Inspection\n"
        "WHEREAS it is expedient to provide for the inspection of factories;\n"
        "It is hereby enacted as follows:-\n"
        "1. Short title.—This Act may be called the Factory Inspection Act, 2020.\n"
        "2. Inspection.—(1) " + before
        + middle
        + after
        + "(2) The inspector may enter any factory during reasonable working hours.\n"
        "3. Rules.—The Government may make rules for carrying out this Act.\n"
        "4. Repeal.—The previous Factory Order is hereby repealed by this enactment.\n"
    )
    good = source.replace(middle, dropped)
    clean = good
    stored = [
        {"section_number": "PREAMBLE", "section_title": "", "section_text":
         "WHEREAS it is expedient to provide for the inspection of factories;"},
        {"section_number": "1", "section_title": "Short title", "section_text":
         clean[clean.index("1. Short title.—"):clean.index("2. Inspection.—")]},
        {"section_number": "2", "section_title": "Inspection", "section_text":
         clean[clean.index("2. Inspection.—"):clean.index("3. Rules.")]},
        {"section_number": "3", "section_title": "Rules", "section_text":
         clean[clean.index("3. Rules."):clean.index("4. Repeal.")]},
        {"section_number": "4", "section_title": "Repeal", "section_text":
         clean[clean.index("4. Repeal."):]},
    ]
    return source, clean, dropped, stored


def test_substantive_missing_line_is_held():
    dropped = "Every owner of a factory shall keep a register of all persons employed therein.\n"
    source, _, _, stored = statute(dropped)
    assert missing_source_lines(stored, source) == []
    broken = copy.deepcopy(stored)
    broken[2]["section_text"] = broken[2]["section_text"].replace(dropped, "")
    assert any(dropped.strip() in x for x in missing_source_lines(broken, source))


@pytest.mark.parametrize(
    "furniture",
    [
        "1 Subs. by the Factory Inspection (Amendment) Act, 2021 (V of 2021), s. 2.\n",
        "1 In Sec. 2, existing cl. (a) and (b) are re-numbered as cl. (b) and (c)\n"
        "respectively and before those renumbered cl. a new cl. (a) has been added\n",
        "54 KHYBER PAKHTUNKHWA GOVERNMENT GAZETTE, EXTRAORDINARY, 5TH AUGUST, 2024.\n",
        "Printed and published by the Superintendent Government Printing Press Karachi.\n",
        "Page 2 of 4\n",
        "- 12 -\n",
        "S. Registration   Name of owner   Name of factory   Postal address   Number of workers\n"
        "No. certificate   manager of      employee of the    Nature of the   members of staff\n",
        "to provide for inspection\n",
        "ARRANGEMENT OF SECTIONS\n"
        "5. Power of inspectors to enter factories and examine all registers.\n"
        "6. Duties owed by owners to persons employed in their factories.\n",
        "It is hereby enacted by the Provincial Assembly of Sindh as follows:-\n",
    ],
)
def test_document_furniture_does_not_hold(furniture):
    source, _, _, stored = statute(furniture)
    assert missing_source_lines(stored, source) == []


def test_ocr_difference_does_not_hold():
    dropped = "Every owner of a factory shall keep a register of all persons employed therein.\n"
    source, _, _, stored = statute(dropped.replace("owner", "owncr").replace("employed", "emp1oyed"))
    assert missing_source_lines(stored, source) == []


def test_preamble_stored_in_first_section_does_not_hold():
    dropped = "Every owner of a factory shall keep a register of all persons employed therein.\n"
    source, _, _, stored = statute(dropped)
    preamble = stored.pop(0)
    stored[0]["section_text"] = preamble["section_text"] + "\n" + stored[0]["section_text"]
    assert missing_source_lines(stored, source) == []


def test_marginal_notes_do_not_hold():
    source_lines = [
        "Short title and       1. This Act may be called the Example Factory Inspection Act.",
        "commencement.",
        "Power to inspect      2. The Government shall appoint inspectors who shall inspect each factory",
        "factories and             and shall record all defects found during the inspection of those premises.",
        "records maintained        The inspector shall send a written report to the Government within one month.",
        "Powers of entry       3. An inspector may enter any factory during reasonable working hours",
        "and examination.          and may question any person employed in that factory about its working.",
        "Power to make         4. The Government may make rules for carrying out the purposes",
        "rules.                    of this Act by notification published in the official Gazette.",
    ]
    source = "\f" + "\n".join(source_lines) + "\n"
    plain = [
        "1. This Act may be called the Example Factory Inspection Act.",
        "2. The Government shall appoint inspectors who shall inspect each factory\n"
        "and shall record all defects found during the inspection of those premises.\n"
        "The inspector shall send a written report to the Government within one month.",
        "3. An inspector may enter any factory during reasonable working hours\n"
        "and may question any person employed in that factory about its working.",
        "4. The Government may make rules for carrying out the purposes\n"
        "of this Act by notification published in the official Gazette.",
    ]
    stored = [{"section_number": str(i + 1), "section_title": "", "section_text": t}
              for i, t in enumerate(plain)]
    assert missing_source_lines(stored, source) == []


CASES = json.loads((FIX / "final_sections_2017_2026.json").read_text())


@pytest.mark.parametrize("ending", ["SCHEDULE", 'ANNEXURE "A"', "FORM"])
def test_later_schedule_or_form_is_not_a_missing_final_section(ending):
    case = CASES["ajk_2017"]
    text = (
        "1. Short title.—This Act may be called the Example Act.\n"
        "2. Definitions.—In this Act the following expressions have the meanings given here.\n"
        "3. Powers.—The Government may appoint officers to carry out this Act.\n"
        + ending + "\n"
        "4. Declaration.—The applicant shall submit the following declaration to the officer.\n"
    )
    stored = [{"section_number": str(n), "section_text": "Text."} for n in (1, 2, 3)]
    assert final_section_problems(stored, text) == []
    assert final_section_problems(case["after"], case["source_text"]) == []


def test_next_act_is_not_a_missing_final_section():
    text = (
        "1. Short title.—This Act may be called the Example Act.\n"
        "2. Definitions.—In this Act the following expressions have the meanings given here.\n"
        "ACT NO. V OF 2021\n"
        "It is hereby enacted as follows:-\n"
        "1. Short title.—This Act may be called the Other Act.\n"
        "2. Powers.—The Government may appoint officers under the Other Act.\n"
        "3. Rules.—The Government may make rules for carrying out the Other Act.\n"
    )
    stored = [{"section_number": str(n), "section_text": "Text."} for n in (1, 2)]
    assert final_section_problems(stored, text) == []


def test_repealed_final_section_does_not_hold():
    text = (
        "1. Short title.—This Act may be called the Example Act.\n"
        "2. Definitions.—In this Act the following expressions have the meanings given here.\n"
        "3. Powers.—The Government may appoint officers to carry out this Act.\n"
        "4. [Repealed] Omitted by the Federal Laws (Revision and Declaration) Ordinance, 1981.\n"
        "THE SCHEDULE\n"
    )
    stored = [{"section_number": str(n), "section_text": "Text."} for n in (1, 2, 3)]
    assert final_section_problems(stored, text) == []


def test_stored_ending_after_detected_source_ending_does_not_hold():
    case = CASES["sindh_2026"]
    stored = copy.deepcopy(case["after"])
    stored.append({"section_number": "27", "section_title": "", "section_text": "Additional text."})
    assert final_section_problems(stored, case["source_text"]) == []


def test_wrapped_schedule_reference_is_not_a_schedule_heading():
    rows = [
        {"section_number": "1", "section_title": "Short title",
         "section_text": "1. This Act may be called the Example Act."},
        {"section_number": "2", "section_title": "Definitions",
         "section_text": "2. This applies to occupations mentioned in\nthe Schedule;\nand other occupations."},
    ] + [
        {"section_number": str(n), "section_title": "",
         "section_text": f"{n}. Power {n}.—The Government shall perform the duties under this section."}
        for n in range(3, 8)
    ]
    assert schedule_as_sections_problems(rows) == []


def test_ocr_error_in_first_section_is_not_a_preceding_act():
    rows = [
        {"section_number": "1", "section_title": "Title and extent",
         "section_text": "(1) This Act rimy be called the Ports Act, 1908."},
        {"section_number": "2", "section_title": "Savings", "section_text": "Nothing in this Act shall apply."},
        {"section_number": "3", "section_title": "Amendment",
         "section_text": "The following shall be inserted: An Act to provide for ports."},
    ]
    assert preceding_act_problems("Ports Act, 1908", rows) == []


def test_historical_text_reproduced_in_unpaged_footnote_does_not_hold():
    reproduced = (
        "3 Omitted by the Factory Inspection (Amendment) Act, 2021.\n"
        "Original is reproduced as under:\n"
        "“(3) Any party aggrieved by a declaration made by the inspector may\n"
        "prefer an appeal to the Government against such a declaration and the order on\n"
        "appeal shall be final and shall not be opened to question in any Court.”\n"
    )
    source, _, _, stored = statute(reproduced)
    assert missing_source_lines(stored, source) == []

    dropped = "Every owner of a factory shall keep a register of all persons employed therein.\n"
    source, _, _, stored = statute(reproduced + dropped)
    stored[2]["section_text"] = stored[2]["section_text"].replace(dropped, "")
    assert any(dropped.strip() in x for x in missing_source_lines(stored, source))



def _fixture(name):
    import gzip
    path = FIX / name
    if str(path).endswith(".gz"):
        data = json.loads(gzip.open(path, "rt", encoding="utf-8").read())
    else:
        data = json.loads(path.read_text(encoding="utf-8"))
    return data["sections"], data["source"]


@pytest.mark.parametrize(
    "name",
    [
        "finance_interleaved.json",
        "finance_columns.json",
        "cpc_appendix.json",
        "ppc_footnote.json",
        "vaccination_footnote.json",
    ],
)
def test_table_and_footnote_false_holds_stay_clear(name):
    sections, source = _fixture(name)
    assert missing_source_lines(sections, source) == []


def test_footnote_after_letter_marker_does_not_hold():
    note = (
        "l\n"
        "As to punishment for an offence under s. 354 enquired into by a Council of Elders "
        "in a Punjab Frontier District, in the N.W.F.P. or in Baluchistan see\n"
        "the Frontier Crime Regulation, 1901 (3 of 1901), s.12.\n"
        "\f\n"
        "Page 2 of 3\n"
    )
    source, _, _, stored = statute(note)
    assert missing_source_lines(stored, source) == []
