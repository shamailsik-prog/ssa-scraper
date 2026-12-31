"""NB-11: completeness of stored statute text against its source PDF.

Read-only decision helpers. A promotion that fails is held, never hidden.
"""
from __future__ import annotations

import re
from typing import Any, Optional, Sequence

from scraper.statute_quality.promotion_guards import (
    _is_schedule_label,
    _section_body,
    _section_int,
    _section_label,
    ends_mid_sentence,
)

# A section heading: "2. In", "1.(1)", "4." alone on its line, or the same after a
# left-column margin note ("Amendment of         2. In the ...").
_HEADING_RE = re.compile(
    r"(?:^|(?<=\S)\s{2,}|\s{3,}|(?<=[:;]))(\d{1,3})\s*\.(?=\s|$|\(|[A-Z\u201c\"])",
)
_NOT_HEADING_BEFORE = re.compile(
    r"(?:sections?|sec\.|articles?|rules?|clauses?|sub-?\s*sections?|acts?|no\.|order|chapter|part|of|dated)\s*$",
    re.IGNORECASE,
)
_DISTRIBUTION_RE = re.compile(r"(?im)^\s*(?:a\s+)?cop(?:y|ies)\s+(?:is\s+|are\s+)?forwarded\b")
_QUOTED_BEFORE = re.compile(r"[\u201c\u201d\"']\s*$")


def _norm(text: str) -> str:
    return (text or "").replace("\u00a0", " ").replace("\f", "\n")


def source_section_numbers(source_text: Optional[str]) -> list[int]:
    """Section numbers that head a line in the source text, in order of appearance.

    A number that follows the words "Section", "Act", "No." and the like is a
    reference, not a heading. A quoted inserted section ("14. ...) is kept: if the
    stored text holds that quotation, the number is in the stored text too.
    """
    found: list[int] = []
    text = _norm(source_text or "")
    # The numbered distribution list printed after the Act ("A copy is forwarded ...")
    # is not part of the Act.
    end = _DISTRIBUTION_RE.search(text)
    if end:
        text = text[: end.start()]
    for line in text.splitlines():
        for m in _HEADING_RE.finditer(line):
            before = line[: m.start(1)]
            # A margin note in the left column ("Amendment of      2.") is separated
            # by a wide gap; only words right next to the number are references.
            adjacent = before if not re.search(r"\s{2,}$", before) or not before.strip() else ""
            if _NOT_HEADING_BEFORE.search(adjacent) or _QUOTED_BEFORE.search(before):
                continue
            n = int(m.group(1))
            if n == 0 or 1800 <= n <= 2100:
                continue
            if n not in found:
                found.append(n)
    return found


def stored_section_numbers(sections: Sequence[Any]) -> set[int]:
    """Numbers stored as section labels, plus "N." numbers written in stored text."""
    nums: set[int] = set()
    for s in sections or []:
        n = _section_int(_section_label(s))
        if n is not None:
            nums.add(n)
        for m in re.finditer(r"(?<![\w\-])(\d{1,3})\s*\.", _norm(_section_body(s))):
            nums.add(int(m.group(1)))
    return nums


def missing_source_sections(sections: Sequence[Any], source_text: Optional[str]) -> list[int]:
    src = source_section_numbers(source_text)
    if 1 not in src or len(src) < 2:
        return []
    ordered = sorted(src)
    span = ordered[-1] - ordered[0] + 1
    # A source whose headings are mostly not consecutive is not a reliable
    # section list (contents pages, numbered tables), so it is not judged.
    if len(ordered) / span < 0.6:
        return []
    have = stored_section_numbers(sections)
    return [n for n in ordered if n not in have]


def unbalanced_quotes(sections: Sequence[Any]) -> Optional[str]:
    """Odd quote counts. Some Balochistan PDFs print the closing mark as the
    opening one, so curly quotes are counted together and judged by parity."""
    text = "\n".join(_norm(_section_body(s)) for s in (sections or []))
    curly = text.count("\u201c") + text.count("\u201d")
    straight = text.count('"')
    problems = []
    if curly % 2 == 1:
        problems.append(f"curly quotes={curly} (odd)")
    if straight % 2 == 1:
        problems.append(f"straight quotes={straight} (odd)")
    return "; ".join(problems) if problems else None


_CUT_TAIL_RE = re.compile(r"(?:[\(\[]|[\u201c]|(?:^|\s)\")\s*$")


def truncated_sections(sections: Sequence[Any]) -> list[str]:
    """Sections whose text stops on an opening bracket or an opening quote."""
    out = []
    for s in sections or []:
        if _is_schedule_label(_section_label(s)):
            continue
        body = _norm(_section_body(s)).rstrip()
        if body and _CUT_TAIL_RE.search(body):
            out.append(f"{_section_label(s)}: ...{body[-40:]!r}")
    return out


def completeness_problems(sections: Sequence[Any], source_text: Optional[str]) -> list[str]:
    """Reasons to hold a row: source sections missing, truncated ending, unbalanced quotes."""
    problems: list[str] = []
    if source_text and len(source_text.strip()) >= 200:
        missing = missing_source_sections(sections, source_text)
        if missing:
            problems.append("source_sections_missing: " + ",".join(str(n) for n in missing[:30]))
    cut = ends_mid_sentence(sections)
    if cut:
        problems.append(f"truncated_ending: ...{cut!r}")
    trunc = truncated_sections(sections)
    if trunc:
        problems.append("truncated_section: " + " | ".join(trunc[:5]))
    quotes = unbalanced_quotes(sections)
    if quotes:
        problems.append("unbalanced_quotes: " + quotes)
    return problems
