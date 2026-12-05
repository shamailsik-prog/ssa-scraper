"""A judgment's own citation is the one PLS printed for it, not a case it cites.

Audit 2026-12-05:
- Stored citation PLD 1959 Lahore 566 is Mst. Bilqis Fatima, a case cited in the body.
  The judgment header is OCR 'P L 0 1997 Karachi 306' and the PLS case id is 1997K39.
- 1993 CLC 1580 was stored with year 1949, so it lands in the wrong year folder.
- Case ids '20009S...' on PLD 2009 SC 102/107/178 are PLS typos, not wrong citations.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from scraper.extractors.deterministic import extract_judgment_deterministic
from scraper.extractors.validation import reconcile_judgment
from scraper.parsers.citation_extractor import extract_citations, normalise_citation
from scraper.tasks.promotion import pls_own_citation
from scraper.parsers.own_citation import (
    MISMATCH_REASON,
    case_id_from_source,
    case_id_year_candidates,
    choose_own_citation,
    citation_reporter_year,
    citation_year_issues,
    judgment_year,
)
from scraper.pls_search_harvest_core import case_name_from_url

BILQIS = (
    "P L 0 1997 Karachi 306\n"
    "[Karachi]\n"
    "Before X, J\n"
    "A PETITIONER---Petitioner\n"
    "versus\n"
    "B RESPONDENT---Respondent\n"
    "Constitutional Petition No. 1 of 1997, decided on 1st May, 1997.\n"
    "Mst. Bilqis Fatima v. Najmul Ikram Qureshi PLD 1959 Lah 566 ref.\n"
    + "Text of the judgment. " * 40
)
CASE_1997 = "https://www.pakistanlawsite.com/Login/ReferenceCaseLawSearch?CaseName=1997K39&court=&Row=0"

CLC_REPORTER_FIRST = (
    "C.L.C. 1993 1580\n"
    "[Karachi]\n"
    "Before X, J\n"
    "A PLAINTIFF---Plaintiff\n"
    "versus\n"
    "B DEFENDANT---Defendant\n"
    "Suit No. 12 of 1949, decided on 2nd March, 1949.\n"
    "PLD 1949 Lahore 10 rel.\n"
    + "The judgment reasons follow. " * 40
)


def test_ocr_pld_zero_is_normalised_as_pld():
    assert normalise_citation("P L 0 1997 Karachi 306") == "PLD 1997 Karachi 306"
    assert normalise_citation("P L D 1997 Karachi 306") == "PLD 1997 Karachi 306"
    hits = extract_citations("P L 0 1997 Karachi 306")
    assert hits[0]["normalized"] == "PLD 1997 Karachi 306"
    assert hits[0]["year"] == 1997


def test_header_citation_is_kept_and_bilqis_is_only_a_cited_case():
    out = extract_judgment_deterministic(
        html=None,
        text=BILQIS,
        source_meta={"citation": "PLD 1959 Lahore 566", "url": CASE_1997},
    )
    assert out["citations"][0] == "PLD 1997 Karachi 306"
    assert "PLD 1959 Lahore 566" not in out["citations"]
    assert "PLD 1959 Lahore 566" in out["citations_cited"]
    assert out["year"] == 1997
    assert out.get("field_evidence", {}).get("citation_review") in (None, "")


def test_year_does_not_come_from_the_cited_case_when_the_header_is_unread():
    """Before the header parses, the cited PLD 1959 must not become the year."""
    body = (
        "Unreadable header line\n"
        "A versus B\n"
        "Mst. Bilqis Fatima v. Najmul Ikram Qureshi PLD 1959 Lah 566 ref.\n"
        "Decided on 1st May, 1997.\n"
        + "Text of the judgment. " * 40
    )
    out = extract_judgment_deterministic(html=None, text=body, source_meta={"url": CASE_1997})
    assert "PLD 1959 Lahore 566" not in out["citations"]
    assert out["year"] != 1959


def test_mismatch_with_case_id_is_flagged_and_not_stored():
    decision = choose_own_citation(
        metadata="PLD 1959 Lahore 566",
        header=[],
        case_id="1997K39",
    )
    assert decision.citation is None
    assert decision.review_reason == MISMATCH_REASON
    assert decision.year is None


def test_case_id_within_one_year_is_not_a_mismatch():
    decision = choose_own_citation(
        metadata="PLD 1998 Karachi 306",
        header=[],
        case_id="1997K39",
    )
    assert decision.citation == "PLD 1998 Karachi 306"
    assert decision.review_reason is None
    assert decision.year == 1998


@pytest.mark.parametrize(
    "citation, case_id",
    [
        ("PLD 2009 SC 102", "20009S102"),
        ("PLD 2009 SC 107", "20009S107"),
        ("PLD 2009 SC 178", "20009S178"),
    ],
)
def test_pls_extra_zero_case_id_is_not_corrected(citation, case_id):
    assert 2009 in case_id_year_candidates(case_id)
    assert 2000 not in case_id_year_candidates(case_id)
    decision = choose_own_citation(metadata=citation, header=[], case_id=case_id)
    assert decision.citation == citation
    assert decision.review_reason is None
    assert decision.year == 2009
    assert citation_year_issues(canonical_citation=citation, stored_year=2009, case_id=case_id) == []


@pytest.mark.parametrize(
    "url",
    [
        "https://x/?CaseName=2023HCAJK1&Row=3",
        "https://x/?CaseName=2023SCAJK1&Row=0",
        "https://x/Login/ReferenceCaseLawSearch?CaseName=1991SCMR312",
        "https://x/Login/ReferenceCaseLawSearch?CaseName=2022S472&Row=0",
        "https://x/?CaseName=2025L8&bookName=undefined",
    ],
)
def test_long_court_codes_use_the_harvester_case_name(url):
    code = case_name_from_url(url)
    assert code
    assert case_id_from_source(None, url) == code
    assert case_id_year_candidates(code) == [int(code[:4])]


def test_long_court_code_still_flags_a_citation_decades_away():
    assert citation_year_issues(
        canonical_citation="PLD 1959 Lahore 566",
        stored_year=1959,
        case_id="1991SCMR312",
    ) == ["citation_year_case_id_mismatch"]
    decision = choose_own_citation(
        metadata="PLD 1959 Lahore 566",
        header=[],
        case_id="2023HCAJK1",
    )
    assert decision.citation is None
    assert decision.review_reason == MISMATCH_REASON
    assert decision.year is None


def test_promotion_uses_the_header_when_the_grid_citation_is_the_cited_case():
    kept = pls_own_citation(
        "PLD 1959 Lahore 566",
        ["PLD 1959 Lahore 566"],
        page_text=BILQIS,
        case_id="1997K39",
    )
    assert kept.citation == "PLD 1997 Karachi 306"
    assert kept.quarantine_reason is None
    flagged = pls_own_citation(
        "PLD 1959 Lahore 566",
        ["PLD 1959 Lahore 566"],
        page_text="Mst. Bilqis Fatima v. Najmul Ikram Qureshi PLD 1959 Lah 566 ref.\n" + "Text of the judgment. " * 20,
        case_id="1997K39",
    )
    assert flagged.citation is None
    assert flagged.quarantine_reason == MISMATCH_REASON


def test_year_first_clc_with_a_year_like_page_is_not_reread():
    assert normalise_citation("1993 CLC 2010") == "1993 CLC 2010"
    hits = extract_citations("Also 1993 CLC 2010 and C.L.C. 1993 1580.")
    by_norm = {hit["normalized"]: hit for hit in hits}
    assert by_norm["1993 CLC 2010"]["year"] == 1993
    assert by_norm["1993 CLC 2010"]["page"] == "2010"
    assert by_norm["1993 CLC 1580"]["year"] == 1993


def test_pls_typo_case_id_keeps_the_2009_citation_at_promotion():
    for citation, case_id in (
        ("PLD 2009 SC 102", "20009S102"),
        ("PLD 2009 SC 107", "20009S107"),
        ("PLD 2009 SC 178", "20009S178"),
    ):
        result = pls_own_citation(citation, [citation], page_text=f"{citation}\nversus\nRespondent\n", case_id=case_id)
        assert result.citation == citation
        assert result.quarantine_reason is None


def test_reporter_first_clc_uses_its_own_year_not_1949():
    assert normalise_citation("C.L.C. 1993 1580") == "1993 CLC 1580"
    assert citation_reporter_year("1993 CLC 1580") == 1993
    out = extract_judgment_deterministic(html=None, text=CLC_REPORTER_FIRST)
    assert out["citations"][0] == "1993 CLC 1580"
    assert "PLD 1949 Lahore 10" not in out["citations"]
    assert out["year"] == 1993
    assert out["decision_date"] == "1949-03-02"


def test_stored_year_follows_the_clc_citation_not_a_cited_year_or_decision_date():
    assert judgment_year("1993 CLC 1580", data_year=1949, decision_date=date(1949, 3, 2)) == 1993
    reconciled = reconcile_judgment(
        deterministic={
            "citations": ["1993 CLC 1580", "PLD 1949 Lahore 10"],
            "court": "Sindh High Court",
            "year": 1949,
            "full_text_candidate": CLC_REPORTER_FIRST,
            "citations_cited": [],
            "judge_names": ["X"],
            "field_evidence": {},
            "extractor_confidence": 0.9,
        },
        ai=None,
        raw_text=CLC_REPORTER_FIRST,
        court_directory={"sindh high court": "Sindh High Court"},
        min_confidence=0.2,
        source_name="PakistanLawSite",
    )
    assert reconciled.data["year"] == 1993


def test_report_lists_mismatch_and_wrong_year_but_not_the_pls_typo():
    cited = citation_year_issues(
        canonical_citation="PLD 1959 Lahore 566",
        stored_year=1959,
        case_id="1997K39",
    )
    assert cited == ["citation_year_case_id_mismatch"]
    clc = citation_year_issues(
        canonical_citation="1993 CLC 1580",
        stored_year=1949,
        case_id="1993K12",
    )
    assert clc == ["year_not_citation_year"]
    assert citation_year_issues(
        canonical_citation="PLD 2009 SC 102",
        stored_year=2009,
        case_id="20009S102",
    ) == []


def test_report_script_is_read_only():
    text = (Path(__file__).resolve().parents[1] / "scripts" / "report_citation_year_mismatches.py").read_text(encoding="utf-8")
    upper = text.upper()
    for forbidden in ("INSERT ", "UPDATE ", "DELETE ", "COMMIT", "MERGE "):
        assert forbidden not in upper
    assert "SET TRANSACTION READ ONLY" in upper
