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


_SCHEDULE_HEAD_RE = re.compile(
    r"^(?:the\s+)?(?:first|second|third|fourth|fifth|sixth)?\s*(?:schedule|appendix)\b",
    re.IGNORECASE,
)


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
    in_schedule = False
    for line in text.splitlines():
        if _SCHEDULE_HEAD_RE.match(line.strip()):
            in_schedule = True
            continue
        if in_schedule:
            continue
        # A table row ("5. | BS-14 to BS-15 | Rs. 8/-") is not a section heading.
        if "|" in line or re.search(r"\bRs\.?\s*\d", line):
            continue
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



_LETTERED_HEADING_RE = re.compile(
    r"(?:^|\s)(?:\d{1,2}\s*\[\s*)?(\d{1,3})\s*[-\u2013]\s*([A-Z])\s*\.",
)
_LETTERED_LABEL_RE = re.compile(r"^\s*(\d{1,3})\s*[-\u2013]?\s*([A-Za-z]{1,3})\s*\.?\s*$")


def _letter_key(number: str, letter: str) -> str:
    return f"{int(number)}-{letter.upper()}"


def source_lettered_sections(source_text: Optional[str]) -> list[str]:
    """Lettered inserted sections (5-A, 5-B) that head a line in the source."""
    found: list[str] = []
    text = _norm(source_text or "")
    end = _DISTRIBUTION_RE.search(text)
    if end:
        text = text[: end.start()]
    for line in text.splitlines():
        m = _LETTERED_HEADING_RE.search(line)
        if not m:
            continue
        before = line[: m.start(1)]
        if _NOT_HEADING_BEFORE.search(before) or _QUOTED_BEFORE.search(before):
            continue
        # A footnote line ("2 Sections 5-A to 5-D added ...") names sections, it is not a heading.
        if re.search(r"\bsections?\b", before, re.IGNORECASE):
            continue
        key = _letter_key(m.group(1), m.group(2))
        if key not in found:
            found.append(key)
    return found


def stored_lettered_sections(sections: Sequence[Any]) -> set[str]:
    found: set[str] = set()
    for s in sections or []:
        m = _LETTERED_LABEL_RE.match(_section_label(s))
        if m:
            found.add(_letter_key(m.group(1), m.group(2)))
    return found


def missing_lettered_sections(sections: Sequence[Any], source_text: Optional[str]) -> list[str]:
    """Lettered sections printed in the source but not stored as their own label.

    A row labelled with the base number does not count: the Cooperative Banks Act
    stored 5-C under the label "5", which hid the missing 5-A, 5-B and 5-D.
    """
    src = source_lettered_sections(source_text)
    if not src:
        return []
    have = stored_lettered_sections(sections)
    # An amendment Act stores an inserted lettered section inside the amending
    # section, so the heading in the stored text counts as present. A lettered
    # section whose heading is nowhere in the stored text is missing.
    body = "\n".join(_section_body(x) for x in (sections or []))
    in_text = set(source_lettered_sections(body))
    return [k for k in src if k not in have and k not in in_text]


def stored_section_numbers(sections: Sequence[Any]) -> set[int]:
    """Numbers stored as section labels. "N." written inside stored text is not counted,
    so a cross-reference cannot hide a genuinely missing section."""
    nums: set[int] = set()
    for s in sections or []:
        n = _section_int(_section_label(s))
        if n is not None:
            nums.add(n)
    return nums


def staged_list_is_partial(sections: Sequence[Any], source_text: Optional[str]) -> bool:
    """A staged list holding one numbered section while the source has several, and
    covering under half of the source text, is a partial payload, not a judged extract."""
    labels = stored_section_numbers(sections)
    src = source_section_numbers(source_text)
    if len(labels) > 1 or len(src) < 2:
        return False
    stored = sum(len(_section_body(s)) for s in (sections or []))
    return stored < 0.5 * len(source_text or "")


def _without_contents(text: str) -> str:
    """Drop a contents list. Its entries name sections; they are not the sections."""
    lines = (text or "").splitlines()
    out = []
    skipping = False
    for line in lines:
        if re.match(r"\s*contents\s*$", line, re.IGNORECASE):
            skipping = True
            continue
        if skipping:
            if re.search(r"hereby enacted|it is enacted", line, re.IGNORECASE):
                skipping = False
                out.append(line)
            continue
        out.append(line)
    return chr(10).join(out)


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
    if staged_list_is_partial(sections, source_text):
        return []
    have = stored_section_numbers(sections)
    # One stored section whose own text carries the later headings is an unsplit
    # but complete body (the splitter left sections 2..n inside section 1).
    # Labels stay the authority when there is more than one stored section, so a
    # cross-reference inside the text cannot hide a missing section.
    numbered_labels = [
        x for x in (sections or [])
        if _section_int(_section_label(x)) is not None
    ]
    if len(numbered_labels) == 1:
        inline = set(source_section_numbers(chr(10).join(_section_body(x) for x in (sections or []))))
        have = set(have) | inline
    # A source heading whose own heading line is inside the stored text is present,
    # even when the splitter left it inside another section or it is a numbered
    # item of an amended provision. A section the stored text does not contain at
    # all is still missing.
    stored_text = chr(10).join(_without_contents(_section_body(x)) for x in (sections or []))
    inline = set(source_section_numbers(stored_text))
    return [n for n in ordered if n not in have and n not in inline]


_QUOTE_MARK_RE = re.compile(r"(?<!\d)[\u201c\u201d\u201e\"\u00ab\u00bb]")


def unbalanced_quotes(sections: Sequence[Any]) -> Optional[str]:
    """Odd count of quote marks, straight and curly pooled. A mark right after a
    digit (inches, ordinals) is not a quote. Report-only: never a hold by itself."""
    text = "\n".join(_norm(_section_body(s)) for s in (sections or []))
    n = len(_QUOTE_MARK_RE.findall(text))
    if n % 2 == 1:
        return f"quote marks={n} (odd)"
    return None


def truncated_sections(sections: Sequence[Any]) -> list[str]:
    """Sections that stop on an opening quote. A bare "(" at the end is ignored when
    it is a split subsection marker, i.e. the next stored line or section starts with
    a digit or letter, or the text before it ends a sentence."""
    rows = [s for s in (sections or []) if isinstance(s, dict) and not _is_schedule_label(_section_label(s))]
    out = []
    for i, s in enumerate(rows):
        body = _norm(_section_body(s)).rstrip()
        if not body:
            continue
        if re.search(r"(?:\u201c|(?:^|\s)\")\s*$", body):
            # A straight quote after a sentence end, with the quotes in the section
            # balanced, closes inserted text; it does not open a quotation.
            before = body[:-1].rstrip()
            balanced = body.count('"') % 2 == 0 and body.count('\u201c') == body.count('\u201d')
            closing = before.endswith(('.', ';', ':', '?', '!')) and balanced
            if not closing:
                out.append(f"{_section_label(s)}: ...{body[-40:]!r}")
        if body.endswith(("(", "[")):
                before = body[:-1].rstrip()
                nxt = ""
                lines = [l.strip() for l in body.splitlines() if l.strip()]
                if len(lines) > 1 and lines[-1] in ("(", "["):
                    nxt = ""
                if i + 1 < len(rows):
                    nxt = _norm(_section_body(rows[i + 1])).strip()
                if before.endswith(("\u201c", "\u2018")) or before.endswith('"'):
                    out.append(f"{_section_label(s)}: ...{body[-40:]!r}")
                    continue
                if before.endswith((".", ":", ";", "\u201d", '"')):
                    continue
                if nxt[:1].isalnum():
                    continue
                out.append(f"{_section_label(s)}: ...{body[-40:]!r}")
    return out


def completeness_problems(sections: Sequence[Any], source_text: Optional[str]) -> list[str]:
    """Reasons to hold a row: source sections missing, truncated ending, unbalanced quotes."""
    problems: list[str] = []
    if source_text and len(source_text.strip()) >= 200:
        missing = missing_source_sections(sections, source_text)
        if missing:
            problems.append("source_sections_missing: " + ",".join(str(n) for n in missing[:30]))
        lettered = missing_lettered_sections(sections, source_text)
        if lettered:
            problems.append("source_lettered_sections_missing: " + ",".join(lettered[:30]))
    cut = ends_mid_sentence(sections)
    if cut:
        problems.append(f"truncated_ending: ...{cut!r}")
    trunc = truncated_sections(sections)
    if trunc:
        problems.append("truncated_section: " + " | ".join(trunc[:5]))
    return problems


def completeness_notes(sections: Sequence[Any], source_text: Optional[str]) -> list[str]:
    """Report-only observations recorded with the decision, never a hold by themselves."""
    notes: list[str] = []
    quotes = unbalanced_quotes(sections)
    if quotes:
        notes.append("unbalanced_quotes_report_only: " + quotes)
    if source_text and len(source_text.strip()) >= 200 and staged_list_is_partial(sections, source_text):
        notes.append("source_sections_not_judged: staged section list is partial")
    if not source_text or len(source_text.strip()) < 200:
        notes.append("source_unreadable: no usable source text; source checks not applied")
    return notes
