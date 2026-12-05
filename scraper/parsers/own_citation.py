"""A PakistanLawSite judgment's own citation, and the year that citation names.

The citation printed in the header (or on PLS's result row) is the judgment.
A citation in the body, including one marked rel./ref., is a case it cites.
The stored ``year`` is that citation's reporter year.

A case id such as 1997K39 carries the judgment's year. When the citation year
is more than one year away, the row is flagged and the citation is not stored.
Five-digit ids with an extra 0 (20009S102 for PLD 2009 SC 102) are PLS typos:
the collapsed year is 2009, so those rows are not treated as mismatches.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import List, Optional, Sequence

from scraper.parsers.citation_extractor import extract_citations, normalise_citation
from scraper.pls_search_harvest_core import CASE_NAME_CODE_PATTERN

MISMATCH_REASON = "citation_year_case_id_mismatch"
_YEAR_TOLERANCE = 1
# Harvest CaseName codes are a 4-digit year, 1–8 court/journal letters (SC, HCAJK,
# SCAJK, SCMR), then a serial. The extra leading 0 in 20009S102 is not in that
# grammar; the 5-digit year is only so that typo still resolves to 2009.
_COURT_LETTERS = r"[A-Za-z]{1,8}"
if _COURT_LETTERS not in CASE_NAME_CODE_PATTERN:
    raise RuntimeError("PLS CaseName court-code length changed; update own_citation")
_CASE_ID_RE = re.compile(
    rf"(?:CaseName=)?(?P<digits>\d{{4,5}})(?P<court>{_COURT_LETTERS})(?P<serial>\d{{1,6}})(?![0-9A-Za-z])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class OwnCitationDecision:
    citation: Optional[str]
    review_reason: Optional[str] = None
    year: Optional[int] = None


def citation_reporter_year(citation: Optional[str]) -> Optional[int]:
    """Reporter year of a citation string. None when the string is not a citation."""
    if not citation:
        return None
    hits = extract_citations(str(citation))
    if not hits:
        return None
    year = hits[0].get("year")
    if year is None:
        return None
    return int(year)


def case_id_year_candidates(token: Optional[str]) -> List[int]:
    """Years a PLS case id can mean.

    1997K39 is 1997. 20009S102 is the site's extra-zero typo for 2009, not 2000.
    """
    if not token:
        return []
    match = _CASE_ID_RE.search(str(token))
    if not match:
        return []
    digits = match.group("digits")
    if len(digits) == 4:
        year = int(digits)
        return [year] if 1800 <= year <= 2100 else []
    years: List[int] = []
    for index, char in enumerate(digits):
        if char != "0":
            continue
        collapsed = int(digits[:index] + digits[index + 1 :])
        if 1947 <= collapsed <= 2100 and collapsed not in years:
            years.append(collapsed)
    return years


def case_id_from_source(case_id: Optional[str], source_url: Optional[str] = None) -> Optional[str]:
    """Case id from an explicit value or a ReferenceCaseLawSearch URL."""
    for token in (case_id, source_url):
        if not token:
            continue
        match = _CASE_ID_RE.search(str(token))
        if match:
            return f"{match.group('digits')}{match.group('court').upper()}{match.group('serial')}"
    return None


def citation_agrees_with_case_id(citation: Optional[str], case_id: Optional[str]) -> Optional[bool]:
    """True/False when both years are known. None when there is nothing to compare.

    A difference of one year still agrees (a report issued the year after decision).
    """
    years = case_id_year_candidates(case_id)
    if not years or not citation:
        return None
    cit_year = citation_reporter_year(citation)
    if cit_year is None:
        return None
    return any(abs(cit_year - year) <= _YEAR_TOLERANCE for year in years)


def _normalised(citation: Optional[str]) -> Optional[str]:
    if not citation:
        return None
    hits = extract_citations(str(citation))
    if not hits:
        return None
    return hits[0].get("normalized") or normalise_citation(hits[0]["raw"])


def header_citation_strings(page_text: Optional[str]) -> List[str]:
    """Citations in the header / first-page caption only. Body cites are excluded."""
    from scraper.extractors.deterministic import citation_referred_in_text
    from scraper.parsers.case_metadata import judgment_caption_slice

    raw = page_text or ""
    if not raw:
        return []
    caption_end = len(judgment_caption_slice(raw))
    found: List[str] = []
    for hit in extract_citations(raw):
        if hit["span"][0] >= caption_end:
            continue
        if citation_referred_in_text(raw, hit["span"][0], hit["span"][1]):
            continue
        norm = hit.get("normalized") or normalise_citation(hit["raw"])
        if norm and norm not in found:
            found.append(norm)
    return found


def choose_own_citation(
    *,
    metadata: Optional[str],
    header: Sequence[str],
    case_id: Optional[str],
    fallback: Optional[str] = None,
) -> OwnCitationDecision:
    """Pick the judgment's own citation.

    Prefer PLS metadata / the result-list citation when its year agrees with the
    case id. Otherwise take the first header citation that agrees. A citation
    whose year is more than one year from every case-id year is not stored.
    """
    meta = _normalised(metadata)
    fb = _normalised(fallback)
    heads: List[str] = []
    for item in header:
        norm = _normalised(item) or (item if citation_reporter_year(item) else None)
        if norm and norm not in heads:
            heads.append(norm)
    ordered: List[str] = []
    for item in (meta, fb, *heads):
        if item and item not in ordered:
            ordered.append(item)
    years = case_id_year_candidates(case_id)
    if not years:
        chosen = meta or fb or (heads[0] if heads else None)
        return OwnCitationDecision(chosen, None, citation_reporter_year(chosen) if chosen else None)
    agreeing = [item for item in ordered if citation_agrees_with_case_id(item, case_id)]
    if meta and meta in agreeing:
        chosen = meta
    elif fb and fb in agreeing:
        chosen = fb
    elif agreeing:
        chosen = agreeing[0]
    elif ordered:
        return OwnCitationDecision(None, MISMATCH_REASON, None)
    else:
        return OwnCitationDecision(None, None, None)
    return OwnCitationDecision(chosen, None, citation_reporter_year(chosen))


def judgment_year(
    citation: Optional[str],
    data_year: Optional[int] = None,
    decision_date: Optional[date] = None,
) -> Optional[int]:
    """Reporter year of the judgment's own citation.

    A year taken from a cited case or from the decision date is not used once
    the citation itself names a year. 1993 CLC 1580 stays 1993 even when the
    text was decided in 1949.
    """
    cit_year = citation_reporter_year(citation)
    if cit_year is not None:
        return cit_year
    if data_year is not None and data_year != "":
        try:
            return int(data_year)
        except (TypeError, ValueError):
            pass
    if decision_date is not None:
        return decision_date.year
    return None


def citation_year_issues(
    *,
    canonical_citation: Optional[str],
    stored_year: Optional[int],
    case_id: Optional[str],
) -> List[str]:
    """Issue codes for one stored row. Empty when the row should be left alone.

    ``20009S`` plus PLD 2009 is not ``citation_year_case_id_mismatch``.
    """
    issues: List[str] = []
    cit_year = citation_reporter_year(canonical_citation)
    agrees = citation_agrees_with_case_id(canonical_citation, case_id)
    if agrees is False:
        issues.append("citation_year_case_id_mismatch")
    if cit_year is not None and stored_year is not None and int(stored_year) != cit_year:
        issues.append("year_not_citation_year")
    return issues
