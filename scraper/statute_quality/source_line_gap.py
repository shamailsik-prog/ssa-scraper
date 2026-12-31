"""Detect a source line that is missing from the stored sections.

On 30 December 2026 an offline rebuild dropped body lines printed near the top of a
Pakistan Code page when the line contained "Gazette" or "volume" (it treated them as
running headers), and dropped superscript footnote markers glued to a word. The
Imports and Exports (Control) Act 1950 lost the line "may, by order2 published in the
official Gazette and subject to such conditions and exceptions as may" from section 3.

When the source text is available, a source line whose words are absent from the
stored sections, while the source lines just before and just after it are present, is
a hole in the stored text. Section headings are ignored, because many rows store the
heading as the section title rather than in the section text.
"""

from __future__ import annotations

import re
from typing import Any, Optional, Sequence

_WORD = re.compile(r"[A-Za-z]+")
_HEADING = re.compile(r"^\s*[\[\]\d]*\s*\d{1,3}\s*-?\s*[A-Z]{0,2}\s*\.\s+\S")
_FOOTNOTE = re.compile(
    r"^\s*\d{1,3}\s*(?:Subs|Ins|Omitted|Added|Rep|Renumbered|Re-numbered|The words|Certain|New|Proviso|Explanation|For|Vide|Section|Sections|Clause|Sub-section|Sub-sections|Now|See|Amended|Inserted|Substituted)\b"
    r"|^\s*\d{1,3}\s+(?:[A-Z][a-z]+\s+){0,3}(?:by|ibid)\b",
    re.IGNORECASE,
)
_NOTE_CONT = re.compile(
    r"\b(?:ibid|Subs\.?|substituted by|inserted by|omitted by|added by|Gazette of Pakistan|Gaz\.\s*of|S\.R\.O\.|w\.e\.f)",
    re.IGNORECASE,
)
_PAGE = re.compile(r"^\s*page\s+\d+\s+of\s+\d+\s*$", re.IGNORECASE)
_RUNNING = re.compile(
    r"^\s*volume\s+[ivxlcdm0-9]+\b"
    r"|^\s*\d{1,4}\s*$",
    re.IGNORECASE,
)
_NOTE_LEAD = re.compile(
    r"^\s*[|]?\s*\d{0,3}\s*(?:Substituted|Inserted|Added|Omitted|Repealed)\b"
    r"|reproduced as under"
    r"|^\s*['\"‘’“”|]?\s*(?:\d{1,2}\s*)?For the words\b"
    r"|\bdt\.\s*\d",
    re.IGNORECASE,
)
_CONTENTS = re.compile(r"(?im)^\s*(?:contents|table of contents|arrangement of sections)\s*$")
_BODY_START = re.compile(r"(?i)\b(?:it is expedient|whereas|enacted as follows|promulgated)\b")


_DOCUMENT_FURNITURE = re.compile(
    r"(?i)^\s*(?:"
    r"(?:chapter|part)\s*[-–:]?\s*(?:[ivxlcdm]+|\d+)\s*[.:-]?\s*$"
    r"|(?:it\s+is\s+hereby\s+)?enacted\s+as\s+follows\b.*"
    r"|it\s+is\s+hereby\s+enacted\b.*"
    r"|.*\bprinted\s+by\s+the\b.*"
    r"|(?:.*\b)?revised\s+volume\s*$"
    r"|\d{0,3}\s*(?:ins|sub|subs|rep|added|omitted)\.?\s+by\b.*"
    r"|(?:sindh|punjab|balochistan)\s+act\s+no\.?\s+.*"
    r")\s*$"
)


def _words(text: str) -> list[str]:
    text = (text or "").replace("\u00ad", "")
    text = re.sub(r"([A-Za-z])-\s*\n\s*([a-z])", r"\1\2", text)
    return [w.lower() for w in _WORD.findall(text)]


def _grams(words: list[str], n: int) -> set[tuple[str, ...]]:
    return {tuple(words[i:i + n]) for i in range(len(words) - n + 1)}


def _coverage(line_words: list[str], g3: set, g2: set) -> Optional[float]:
    if len(line_words) >= 3:
        grams = [tuple(line_words[i:i + 3]) for i in range(len(line_words) - 2)]
        return sum(1 for g in grams if g in g3) / len(grams)
    if len(line_words) == 2:
        return 1.0 if tuple(line_words) in g2 else 0.0
    return None


def missing_source_lines(sections: Sequence[Any], source_text: Optional[str]) -> list[str]:
    """Source lines missing between two source lines that the stored sections keep."""
    if not source_text or not sections:
        return []
    stored = "\n".join(
        str(s.get("section_text") or "") for s in sections if isinstance(s, dict)
    )
    sw = _words(stored)
    if len(sw) < 20:
        return []
    g3, g2 = _grams(sw, 3), _grams(sw, 2)
    lines = [l.strip() for l in source_text.splitlines()]
    # Rejoin words broken across a line end ("ex-" / "pressions") so the line is
    # compared in the same form as the stored text, which joins them.
    joined: list[str] = []
    k = 0
    while k < len(lines):
        line = lines[k]
        while re.search(r"[A-Za-z]-$", line) and k + 1 < len(lines) and re.match(r"[a-z]", lines[k + 1]):
            k += 1
            line = line[:-1] + lines[k]
        joined.append(line)
        k += 1
    lines = joined
    start = 0
    for i, line in enumerate(lines):
        if _BODY_START.search(line):
            start = i
            break
    header: set[str] = set()
    if not any(_BODY_START.search(line) for line in lines):
        for i, line in enumerate(lines):
            if re.match(r"^\s*\[?\s*1\s*\.\s+\S", line):
                header = {h for h in lines[:i] if h and h not in lines[i:]}
                break
    seq: list[tuple[str, float]] = []
    in_notes = False
    for line in lines[start:]:
        if not line:
            continue
        if _PAGE.match(line) or _RUNNING.match(line):
            in_notes = False
            continue
        if _NOTE_LEAD.search(line):
            in_notes = True
            continue
        if _FOOTNOTE.match(line):
            # Footnote text runs from its numbered note to the end of the page.
            in_notes = True
            continue
        if in_notes or _NOTE_CONT.search(line):
            continue
        cov = _coverage(_words(line), g3, g2)
        if cov is None:
            continue
        seq.append((line, cov))
    if len(seq) < 5:
        return []
    present = [c >= 0.6 for _, c in seq]
    # A source that mostly does not match the stored text (a scan, another edition)
    # cannot show a single dropped line.
    # Footnote blocks and application notes are long runs of absent lines; a dropped
    # body line is a short run. Require that most source lines are present so a scan
    # or another edition does not produce holes.
    if sum(present) / len(present) < 0.6:
        return []
    titles = {
        " ".join(_words(str(s.get("section_title") or "")))
        for s in sections if isinstance(s, dict) and s.get("section_title")
    }
    holes: list[str] = []
    i = 0
    while i < len(seq):
        if seq[i][1] < 0.5:
            j = i
            while j < len(seq) and seq[j][1] < 0.5:
                j += 1
            if i > 0 and present[i - 1] and j < len(seq) and present[j] and j - i <= 3:
                missing = [seq[k][0] for k in range(i, j)]
                remaining = [
                    m for m in missing
                    if not _HEADING.match(m)
                    and not _DOCUMENT_FURNITURE.match(m)
                    and " ".join(_words(m)) not in titles
                ]
                remaining = [m for m in remaining if m not in header]
                if remaining:
                    holes.append(" / ".join(missing)[:200])
            i = j
        else:
            i += 1
    return holes
