"""Detect a second Act bundled into one statute, and split extracted text before it.

A second Act starts at a standalone Act-number header ("(ACT XXIX OF 1995)",
"ACT NO. V OF 2010") that follows the body of the first Act and is followed by the
opening of an instrument, or at another instrument's own short-title clause.
Citations inside sentences, footnotes, repeated headers of the same Act and the
rules made under an Act are not a second Act.
"""

from __future__ import annotations

import re
from typing import Any, Optional, Sequence

_NUM = r"(?:[IVXLCDM]+|[0-9]{1,3})"
_HEADER_RE = re.compile(
    r"(?m)^[ \t]*[([]?\s*"
    r"(?:(?:PUNJAB|SINDH|SIND|BALOCHISTAN|KHYBER\s+PAKHTUNKHWA|KP|NWFP|WEST\s+PAKISTAN)\s+)?"
    r"(ACT|ORDINANCE|ORD\.?|REGULATION)\s*,?\s*(?:NO\.?\s*)?"
    r"(" + _NUM + r")\s*(?:OF|,)\s*((?:18|19|20)\d{2})"
    r"\s*[)\]]?[ \t.:_-]*(?:AN\s+ACT\b[^\n]*)?$",
    re.IGNORECASE,
)
# Some extractions flatten lines or append the next gazette within a section.
# A header followed by the next instrument's opening is still a boundary.
_INLINE_HEADER_RE = re.compile(
    r"(?:\b|(?<=[(\[]))"
    r"(ACT|ORDINANCE|ORD\.?|REGULATION)\s*,?\s*(?:NO\.?\s*)?(" + _NUM + r")\s+OF\s+((?:18|19|20)\d{2})"
    r"(?:\s*[)\]]\s*(?=(?:AN\s+ACT|AN\s+ORDINANCE|A\s+BILL|WHEREAS|PREAMBLE)\b)"
    r"|\s+(?=(?:AN\s+ACT|AN\s+ORDINANCE|A\s+BILL)\b))",
    re.IGNORECASE,
)
_OPENING_RE = re.compile(
    r"\bAN\s+(?:ACT|ORDINANCE)\b|\bA\s+BILL\b|\bWHEREAS\b|\bhereby\s+enacted\b|"
    r"\bit\s+is\s+enacted\b|\bshort\s+title\b|"
    r"\b(?:this\s+(?:act|ordinance|regulation)|these\s+(?:rules|regulations))\s+"
    r"(?:may|shall)\s+be\s+(?:called|cited)",
    re.IGNORECASE,
)
_CALLED_RE = re.compile(
    r"\bthis\s+(act|ordinance|regulation)\s+(?:may|shall)\s+be\s+(?:called|cited\s+as)\s+",
    re.IGNORECASE,
)
_BODY_RE = re.compile(
    r"\b(?:may|shall)\s+be\s+(?:called|cited\s+as)\b|\bhereby\s+enacted\b|"
    r"\bit\s+is\s+enacted\b|(?m:^\s*1\s*[.)]\s+\S)",
    re.IGNORECASE,
)
_CONTENTS_RE = re.compile(r"(?im)^\s*(?:contents|table of contents|arrangement of sections)\s*$")
_ACTUAL_BODY_RE = re.compile(
    r"(?:may|shall)\s+be\s+(?:called|cited)|hereby\s+enacted|it\s+is\s+enacted",
    re.IGNORECASE,
)
_SCHEDULE_RE = re.compile(
    r"(?im)^[ \t]*(?:the\s+)?(?:(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)\s+)?"
    r"(?:schedule|annex(?:ure)?|appendix)\b[^\n]{0,60}$"
)
_SUBSTITUTED_RE = re.compile(
    r"(?:substitut\w*|insert\w*|added|namely|as\s+follows|shall\s+read|reads?\s+as)[\s:\-\u2014\u2013\u201c\"'\[,.]*$",
    re.IGNORECASE,
)
_PUBLICATION_START_RE = re.compile(
    r"(?im)^[ \t]*(?:AZAD\s+GOVERNMENT\s+OF\s+THE\s+STATE\s+OF\s+JAMMU|"
    r"(?:the\s+)?following\s+(?:act|ordinance|bill)\s+of\b|"
    r"GOVERNMENT\s+OF\s+(?:THE\s+)?(?:PUNJAB|SINDH|BALOCHISTAN|KHYBER|PAKISTAN)\b)"
)


def _key(m: re.Match) -> tuple[str, str, str]:
    kind = m.group(1).upper()
    if kind.startswith("ORD"):
        kind = "ORDINANCE"
    return kind, m.group(2).upper(), m.group(3)


def _first_header_in_name(name: Optional[str]) -> Optional[tuple[str, str, str]]:
    if not name:
        return None
    ms = list(re.finditer(
        r"\b(ACT|ORDINANCE|ORD\.?|REGULATION)\s*,?\s*(?:NO\.?\s*)?(" + _NUM + r")\s+OF\s+((?:18|19|20)\d{2})",
        name, re.IGNORECASE,
    ))
    return _key(ms[-1]) if ms else None


def _quoted_or_substituted(text: str, pos: int) -> bool:
    before = text[max(0, pos - 220):pos]
    if _SUBSTITUTED_RE.search(before.strip()):
        return True
    # An unclosed quotation that was introduced as amended text.
    opened = before.rfind("\u201c")
    if opened >= 0 and "\u201d" not in before[opened:]:
        intro = before[max(0, opened - 120):opened]
        if re.search(r"substitut|insert|added|namely|follows", intro, re.I):
            return True
    return False


def _short_title(rest: str) -> tuple[str, Optional[int]]:
    rest = re.sub(r"\s+", " ", rest[:320]).strip()
    if re.match(r"(?:in|into|upon)\b", rest, re.I):
        return "", None
    m = re.match(
        r"[\"'\u201c\u2018\[]*(.{2,200}?\b(?:act|ordinance|regulation|code)\b)"
        r"\s*,?\s*((?:1[6-9]|20)\d{2})?",
        rest, re.IGNORECASE,
    )
    if not m:
        return "", None
    title = m.group(1).strip(" ,:;-")
    year = int(m.group(2)) if m.group(2) else None
    return (title + (f", {year}" if year else "")), year


def _norm_for_bundle(title: str) -> str:
    from scraper.statute_quality.promotion_guards import _title_for_compare
    return _title_for_compare(title, drop_trailing_year=True)


def _same_title(a: str, ay: Optional[int], b: str, by: Optional[int]) -> bool:
    from scraper.statute_quality.promotion_guards import titles_match
    ka, kb = _norm_for_bundle(a), _norm_for_bundle(b)
    if titles_match(ka, kb):
        if ay is not None and by is not None and ay != by:
            return False
        return True
    return False


def bundled_boundaries(text: Optional[str], name: Optional[str] = None) -> list[dict[str, Any]]:
    """Positions where another Act begins after the first Act has started."""
    if not text:
        return []
    out: list[dict[str, Any]] = []

    headers = sorted(
        list(_HEADER_RE.finditer(text)) + list(_INLINE_HEADER_RE.finditer(text)),
        key=lambda m: m.start(),
    )
    # A header is the current Act's own when it repeats the first header.
    first: Optional[tuple[str, str, str]] = None
    seen: set[int] = set()
    for m in headers:
        if m.start() in seen:
            continue
        seen.add(m.start())
        key = _key(m)
        before = text[:m.start()]
        after = text[m.end():m.end() + 700]
        started = bool(_BODY_RE.search(before))
        # Pakistan Code PDFs print a numbered contents list before the Act's own
        # header. That list is not a preceding Act.
        if started and first is None and _CONTENTS_RE.search(before) and not _ACTUAL_BODY_RE.search(before):
            started = False
        if first is None:
            named = _first_header_in_name(name)
            if not started:
                first = key
                continue
            # Stored sections often omit the first page header. The stored name
            # may carry the Act number; otherwise any later header is foreign.
            first = named
            if first is None:
                if _OPENING_RE.search(after) and not _quoted_or_substituted(text, m.start()):
                    # A schedule can list repealed Acts one per line; do not treat a
                    # bare list entry as a new Act unless it opens an instrument.
                    if _is_strong_opening(after) or not _in_schedule(text, m.start()):
                        out.append({"pos": m.start(), "kind": "header", "detail": " ".join(m.group(0).split())})
                        first = key
                continue
        if key == first:
            continue
        if not started:
            continue
        if _quoted_or_substituted(text, m.start()):
            continue
        if not _OPENING_RE.search(after):
            continue
        if _in_schedule(text, m.start()) and not _is_strong_opening(after):
            continue
        out.append({"pos": m.start(), "kind": "header", "detail": " ".join(m.group(0).split())})
        first = key

    calls = []
    for m in _CALLED_RE.finditer(text):
        title, year = _short_title(text[m.end():])
        if title:
            calls.append((m, title, year))
    if calls:
        own_m, own_title, own_year = calls[0]
        for m, title, year in calls[1:]:
            if _same_title(own_title, own_year, title, year):
                continue
            if name:
                from scraper.statute_quality.promotion_guards import titles_match
                ny = re.findall(r"\b(?:1[6-9]|20)\d{2}\b", name)
                name_year = int(ny[-1]) if ny else None
                if titles_match(_norm_for_bundle(name), _norm_for_bundle(title)) and (
                    year is None or name_year is None or year == name_year
                ):
                    continue
            # The clause must introduce a section 1 of another instrument, or follow
            # an enactment formula. Amended laws quote replacement short titles.
            line_start = text.rfind("\n", 0, m.start())
            context = text[max(0, m.start() - 300):m.start()]
            local = text[max(0, m.start() - 120):m.start()]
            if _quoted_or_substituted(text, m.start()):
                continue
            if re.search(r"(?:substitut\w*|insert\w*)[^\n]{0,100}$", local, re.I):
                continue
            if re.search(r"[\"\u201c]\s*(?:\(?1\)?\s*)?$", local):
                continue
            starts_section = bool(re.search(
                r"(?:^|[\n\s])\(?(?:1\s*[.)\-:]|1\)|\(1\))[^\n]{0,100}$", context
            ))
            enacted = bool(re.search(r"enacted|promulgat", context, re.I))
            if not (starts_section or enacted):
                continue
            # Rules and schedules often reproduce another instrument; a schedule
            # copy counts only with its own enactment.
            if _in_schedule(text, m.start()) and not enacted:
                continue
            del line_start
            out.append({"pos": m.start(), "kind": "short_title", "detail": title})
            own_title, own_year = title, year

    out.sort(key=lambda x: x["pos"])
    return out


def _is_strong_opening(after: str) -> bool:
    return bool(re.match(
        r"\s*(?:AN\s+(?:ACT|ORDINANCE)\b|A\s+BILL\b|WHEREAS\b|"
        r"[^\n]{0,160}\n\s*(?:AN\s+(?:ACT|ORDINANCE)\b|WHEREAS\b))",
        after, re.IGNORECASE,
    ))


def _in_schedule(text: str, pos: int) -> bool:
    # Find the last schedule heading before pos.
    last = None
    for m in _SCHEDULE_RE.finditer(text, 0, pos):
        last = m
    return last is not None


def bundled_act_problems(
    name: Optional[str],
    sections: Sequence[Any],
    source_text: Optional[str] = None,
) -> list[str]:
    from scraper.statute_quality.promotion_guards import _section_body, _section_label

    found: list[dict[str, Any]] = []
    stored = "\n".join(
        _section_body(s) for s in (sections or []) if isinstance(s, dict) and (_section_body(s) or _section_label(s))
    )
    found = bundled_boundaries(stored, name)
    if not found and source_text and source_text != stored:
        found = bundled_boundaries(source_text, name)
    if not found:
        return []
    details = []
    for f in found:
        label = "second Act header" if f["kind"] == "header" else "another Act's short title"
        item = f"{label} {f['detail']!r}"
        if item not in details:
            details.append(item)
    return ["bundled_act: " + "; ".join(details[:3])]


def _cut_position(text: str, pos: int) -> int:
    """Move a cut back to the publication notice that introduces the next Act."""
    window_start = max(0, pos - 700)
    before = text[window_start:pos]
    starts = list(_PUBLICATION_START_RE.finditer(before))
    if not starts:
        return pos
    # Use the first publication line only when the notice introduces this header.
    first = starts[0]
    notice = before[first.start():]
    if re.search(r"(?im)^\s*\d{1,3}\s*[.)]\s+\S", notice):
        return pos
    if re.search(r"(?i)published|assent|following\s+(?:act|ordinance)", notice):
        return window_start + first.start()
    return pos


def split_bundled_acts(text: Optional[str], name: Optional[str] = None) -> list[str]:
    """Split extracted text into successive Acts; one element when there is no second Act."""
    raw = text or ""
    cuts: list[int] = []
    for b in bundled_boundaries(raw, name):
        pos = _cut_position(raw, b["pos"]) if b["kind"] == "header" else b["pos"]
        if b["kind"] == "short_title":
            # Start the next part at the beginning of the line carrying section 1.
            line = raw.rfind("\n", 0, pos)
            pos = line + 1
        if pos <= 0:
            continue
        if cuts and pos - cuts[-1] < 1200:
            # Header and short-title clause of the same next Act.
            segment = raw[cuts[-1]:pos + 1]
            if b["kind"] == "short_title" and len(_CALLED_RE.findall(segment)) == 0:
                continue
        if b["kind"] == "short_title":
            # Without a header, look back for the enactment/preamble of that Act.
            prev = cuts[-1] if cuts else 0
            window = raw[max(prev, pos - 900):pos]
            openings = list(re.finditer(r"(?im)^\s*(?:AN\s+(?:ACT|ORDINANCE)\b|WHEREAS\b)", window))
            base = max(prev, pos - 900)
            if openings:
                pos = base + openings[0].start()
        if cuts and pos <= cuts[-1]:
            continue
        cuts.append(pos)
    if not cuts:
        return [raw]
    parts = []
    prev = 0
    for c in cuts + [len(raw)]:
        part = raw[prev:c].strip()
        if part:
            parts.append(part)
        prev = c
    return parts


_ROMAN_VALUES = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}


def _number(value: str) -> Optional[int]:
    value = (value or "").strip().upper()
    if value.isdigit():
        return int(value)
    if not value or any(c not in _ROMAN_VALUES for c in value):
        return None
    total = 0
    for i, c in enumerate(value):
        v = _ROMAN_VALUES[c]
        if i + 1 < len(value) and _ROMAN_VALUES[value[i + 1]] > v:
            total -= v
        else:
            total += v
    return total


def select_bundled_act(
    text: Optional[str],
    *,
    target_name: str = "",
    source_url: str = "",
) -> tuple[Optional[str], int]:
    """The one Act of a bundled text that the target names.

    Returns (text, 1) when the text is not bundled, (selected text, n) when exactly
    one part matches, and (None, n) when the target cannot be identified.
    """
    raw = text or ""
    parts = split_bundled_acts(raw, target_name)
    if len(parts) < 2:
        return raw, 1
    from scraper.statute_quality.promotion_guards import titles_match

    label = (source_url or "").split("|", 1)[1].strip() if "|" in (source_url or "") else ""
    wanted = _number(label) if label else None
    named = _first_header_in_name(target_name)

    by_number = []
    if wanted is not None or named is not None:
        for i, p in enumerate(parts):
            h = _HEADER_RE.search(p[:1500]) or _INLINE_HEADER_RE.search(p[:1500])
            if not h:
                continue
            num = _number(h.group(2))
            if wanted is not None:
                if num == wanted:
                    by_number.append(i)
            elif named is not None and _key(h) == named:
                by_number.append(i)

    by_title = []
    if target_name:
        for i, p in enumerate(parts):
            m = _CALLED_RE.search(p)
            if not m:
                continue
            title, _year = _short_title(p[m.end():])
            if title and titles_match(_norm_for_bundle(target_name), _norm_for_bundle(title)):
                by_title.append(i)

    if len(by_number) == 1:
        if len(by_title) == 1 and by_title[0] != by_number[0]:
            return None, len(parts)
        return parts[by_number[0]], len(parts)
    if not by_number and len(by_title) == 1:
        return parts[by_title[0]], len(parts)
    return None, len(parts)


# L4: an Act whose stored sections begin with the tail of the Act printed before it
# in the same gazette. The target Act's own opening ("An Act to ...", the preamble or
# the enacting formula) then appears inside a later stored section, after sections that
# belong to the preceding Act. Archival Material Act 1975 was stored this way.
_TARGET_OPENING_RE = re.compile(
    r"\bAn\s+Act\s+(?:to|for|further)\b|\bWHEREAS\b|\bhereby\s+enacted\b|\bIt\s+is\s+enacted\b",
    re.IGNORECASE,
)
_SHORT_TITLE_CLAUSE_RE = re.compile(
    r"\b(?:may|shall)\s+be\s+(?:called|cited\s+as)\b",
    re.IGNORECASE,
)


def preceding_act_problems(name: Optional[str], sections: Sequence[Any]) -> list[str]:
    """Hold when the target Act opens only after earlier sections of another Act."""
    from scraper.statute_quality.promotion_guards import _section_body, _section_label

    rows = [s for s in (sections or []) if isinstance(s, dict)]
    if len(rows) < 3:
        return []
    # The stored Act already begins at its own section 1. OCR errors in the
    # short-title clause must not turn a later amendment or quotation into the
    # opening of another Act.
    first = rows[0]
    if _section_label(first).strip() in {"1", "1."}:
        opening = _section_body(first)
        opening_title = str(first.get("section_title") or "")
        if re.search(
            r"(?i)\bshort\s*t[il1][tl]?\w*|\b(?:title|title\s+and\s+extent|commencement)\b|"
            r"\bthis\s+(?:act|ordinance|order|regulation|code)\b.{0,30}\b(?:called|catled|cited)\b",
            opening[:500] + "\n" + opening_title,
        ):
            return []
    # The target Act's own opening is at the start: a preamble row, or section 1 with
    # its short-title clause, before any other numbered section.
    for i, s in enumerate(rows):
        label = _section_label(s).strip().casefold()
        body = _section_body(s)
        if label in {"preamble", "long title"}:
            return []
        if _TARGET_OPENING_RE.search(body) or _SHORT_TITLE_CLAUSE_RE.search(body):
            if i == 0:
                return []
            before = rows[:i]
            numbered_before = [b for b in before if re.match(r"^\d", _section_label(b))]
            if len(numbered_before) >= 2:
                return [
                    "preceding_act: this Act's opening appears in stored section "
                    f"{_section_label(s)!r} after {len(numbered_before)} earlier sections of another Act"
                ]
            return []
        # A section numbered 1 here belongs to the preceding Act: the target Act's own
        # section 1 carries its short-title clause and would have matched above.
    return []


# L4: schedule items stored as their own sections. A section that is not itself the
# schedule carries the schedule heading, and the rows stored after it are the
# schedule's numbered items. Balochistan Employment of Children Act 2021 was stored
# this way.
_SCHEDULE_HEADING_LINE_RE = re.compile(
    r"(?m)^[ \t]*(?:THE[ \t]+)?(?:(?:FIRST|SECOND|THIRD|FOURTH|FIFTH|SIXTH|SEVENTH|EIGHTH|NINTH|TENTH)[ \t]+)?"
    r"SCHEDULES?(?:[ \t]*[-–:]?[ \t]*(?:[IVX]+|[A-Z]|\d{1,2}))?[ \t]*[.:]?[ \t]*$"
)


def schedule_as_sections_problems(sections: Sequence[Any]) -> list[str]:
    """A standalone schedule heading followed by numbered items, not continuing sections."""
    from scraper.statute_quality.promotion_guards import (
        _is_schedule_label,
        _section_body,
        _section_label,
    )

    rows = [s for s in (sections or []) if isinstance(s, dict)]
    for i, s in enumerate(rows):
        label = _section_label(s)
        if _is_schedule_label(label):
            continue
        if not _SCHEDULE_HEADING_LINE_RE.search(_section_body(s)):
            continue
        later = []
        for r in rows[i + 1:]:
            if _is_schedule_label(_section_label(r)):
                break
            later.append(r)
        items = [
            r for r in later
            if re.fullmatch(r"\d{1,3}\s*[A-Z]?", _section_label(r).strip(), re.IGNORECASE)
        ]
        if len(items) < 3:
            continue
        first = re.match(r"\d+", _section_label(items[0]).strip())
        current = re.match(r"\d+", label.strip())
        restarted = bool(first and current and int(first.group()) <= int(current.group()))
        sample = items[:8]
        item_like = 0
        for r in sample:
            body = " ".join(_section_body(r).split())
            statutory = bool(re.search(
                r"^(?:\d{1,3}[A-Z]?\s*[.,]\s*)?[A-Z][A-Za-z ,'()-]{2,90}[.:]\s*[-–—]+",
                body[:180],
            ))
            if not statutory and (
                body.rstrip().endswith((";", "; and", "and", ",", ".")) or len(body) < 300
            ):
                item_like += 1
        if restarted or item_like >= max(3, int(len(sample) * 0.75)):
            return [
                f"schedule_as_sections: section {label!r} contains the schedule heading and "
                f"{len(items)} schedule items are stored after it as sections"
            ]
    return []
