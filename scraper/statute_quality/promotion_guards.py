"""Pre-promotion and rename guards for statute rows.

Checks, each of which *holds* or *flags* and never hides, quarantines or deletes:

* duplicate guard: normalized title + year + jurisdiction, at promotion and at rename;
* section-gap guard: a gap in the numbered sections blocks promotion;
* source-Act guard: the Act named by the source document's own short-title clause must
  match the stored short title and year;
* incomplete-Act guard: an Act that starts at a schedule, or has no section 1, or
  has no short title while a schedule is present, is held;
* duplicate section numbers are held by the same section-number guard as gaps.

A held staging row goes back to `pending` with the reason recorded in
`quarantine_reason` and `validation_errors`. It is not added to the review queue and
no `document_quarantine` row is written, so nothing is hidden.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional, Sequence

HOLD_PREFIX = "held:"

# --------------------------------------------------------------------------- titles


def normalize_statute_title(name: Optional[str]) -> str:
    """Lowercase, drop a leading article and every non-alphanumeric character.

    "{ the Azad Jammu and Kashmir Flood Plain Regulation Act, 2026" and
    "The Azad Jammu and Kashmir Flood Plain Regulation Act 2026" share one key.
    """
    text = (name or "").casefold()
    text = re.sub(r"^[^0-9a-z]+", "", text)
    text = re.sub(r"^the\s+", "", text)
    return re.sub(r"[^0-9a-z]", "", text)


def normalize_jurisdiction(value: Optional[str]) -> str:
    return re.sub(r"[^0-9a-z]", "", (value or "").casefold())


def duplicate_key(name: Optional[str], year: Optional[int], jurisdiction: Optional[str]) -> tuple[str, Optional[int], str]:
    return (normalize_statute_title(name), year, normalize_jurisdiction(jurisdiction))


_ACT_CITATION_PAREN_RE = re.compile(
    r"\(\s*(?:act|ord(?:inance)?\.?|w\.?\s*p\.?\s*ord(?:inance)?\.?|regulation|pres(?:ident'?s)?\s*ord(?:inance)?\.?)?"
    r"[^()]*\b(?:1[6-9]|20)\d{2}\b[^()]*\)",
    re.IGNORECASE,
)


def _title_for_compare(name: Optional[str], *, drop_trailing_year: bool = False) -> str:
    """Title key that ignores a trailing act-number citation such as (Act XVI of 1887).

    When the source short title itself carries no year ("the Pakistan Penal Code"),
    a year at the end of the stored name is not part of the comparison.
    """
    text = _ACT_CITATION_PAREN_RE.sub(" ", name or "")
    if drop_trailing_year:
        text = re.sub(r"[,\s]+(?:1[6-9]|20)\d{2}\s*\.?\s*$", "", text.strip())
    return normalize_statute_title(text)


def find_normalized_duplicates(
    name: Optional[str],
    year: Optional[int],
    jurisdiction: Optional[str],
    candidates: Iterable[tuple[Any, Optional[str], Optional[int], Optional[str]]],
    *,
    exclude_id: Any = None,
) -> list[Any]:
    """Ids of candidate rows (id, name, year, jurisdiction) with the same normalized key."""
    key = duplicate_key(name, year, jurisdiction)
    if not key[0]:
        return []
    hits: list[Any] = []
    for cid, cname, cyear, cjuris in candidates:
        if exclude_id is not None and cid == exclude_id:
            continue
        if duplicate_key(cname, cyear, cjuris) == key:
            hits.append(cid)
    return hits


# --------------------------------------------------------------------------- sections

_SECTION_NUM_RE = re.compile(r"^\s*(\d{1,4})\s*(?:-?\s*([A-Za-z]{1,3}))?\s*\.?\s*$")
_NON_SECTION_LABELS = {"preamble", "schedule", "the schedule", "annex", "annexure", "appendix", "long title"}


def _section_int(value: Any) -> Optional[int]:
    raw = str(value or "").strip()
    if not raw or raw.casefold() in _NON_SECTION_LABELS:
        return None
    m = _SECTION_NUM_RE.match(raw)
    if not m:
        return None
    n = int(m.group(1))
    if 1800 <= n <= 2100:  # a gazette year misread as a section number
        return None
    return n


def _section_label(s: Any) -> str:
    value = s.get("section_number") if isinstance(s, dict) else s
    return str(value or "").strip()


def _section_body(s: Any) -> str:
    if isinstance(s, dict):
        return str(s.get("section_text") or "")
    return ""


def section_number_duplicates(sections: Sequence[Any]) -> list[str]:
    """Section labels stored more than once (case and spacing ignored)."""
    seen: dict[str, int] = {}
    for s in sections or []:
        label = re.sub(r"\s+", "", _section_label(s)).casefold().rstrip(".")
        if not label:
            continue
        seen[label] = seen.get(label, 0) + 1
    return sorted(k for k, n in seen.items() if n > 1)


def _is_schedule_label(label: str) -> bool:
    return bool(re.match(r"^\s*(?:the\s+)?(?:schedule|annex|annexure|appendix)\b", label or "", re.IGNORECASE))


def _is_schedule_text(text: str) -> bool:
    return bool(re.match(r"^\s*(?:the\s+)?(?:schedule|annex|annexure|appendix)\b", text or "", re.IGNORECASE))


def incomplete_act_problems(sections: Sequence[Any], source_text: Optional[str]) -> list[str]:
    """An Act that starts at a schedule, or has no short title, or has no section 1.

    * starts at a schedule: the first stored section is a schedule (by label or text);
    * no section 1: no numbered section 1 (1A counts as section 1);
    * no short title: neither the source text nor the sections carry a short-title
      clause ("may be called" / "cited as") or the words "short title", and a
      schedule is present. A schedule-only extract (the Balochistan Prisons Act
      2026 stored as Schedule rows) has no short title; an ordinary Act whose
      sections simply do not repeat the clause is not held on this ground alone.
    """
    rows = [s for s in (sections or []) if _section_label(s) or _section_body(s).strip()]
    problems: list[str] = []
    if not rows:
        return ["incomplete_act: no sections"]
    first = rows[0]
    if _is_schedule_label(_section_label(first)) or _is_schedule_text(_section_body(first)):
        problems.append("incomplete_act: starts at a schedule")
    numbered = [n for n in (_section_int(_section_label(s)) for s in rows) if n is not None]
    schedule_rows = any(
        _is_schedule_label(_section_label(s)) or _is_schedule_text(_section_body(s)) for s in rows
    )
    # Only judged when the document uses numbered sections (Articles and Rules are
    # not numbered sections) or is made of schedules.
    if 1 not in numbered and (numbered or schedule_rows):
        problems.append("incomplete_act: no section 1")
    joined = "\n".join([source_text or ""] + [_section_body(s) for s in rows])
    has_short_title = bool(source_short_title(joined)) or bool(re.search(r"short\s+title", joined, re.IGNORECASE))
    has_schedule = any(
        _is_schedule_label(_section_label(s)) or _is_schedule_text(_section_body(s)) for s in rows
    ) or bool(re.search(r"(?m)^\s*SCHEDULE\b", joined))
    if not has_short_title and has_schedule:
        problems.append("incomplete_act: no short title")
    return problems


def section_number_gaps(sections: Sequence[Any]) -> list[int]:
    """Missing numbers strictly between the lowest and highest numbered section.

    `sections` may be dicts (`section_number`) or plain strings. Lettered inserts
    (5A, 5-A) belong to their base number. PREAMBLE and schedules are ignored.
    """
    nums: set[int] = set()
    for s in sections or []:
        value = s.get("section_number") if isinstance(s, dict) else s
        n = _section_int(value)
        if n is not None:
            nums.add(n)
    if len(nums) < 2:
        return []
    lo, hi = min(nums), max(nums)
    return [n for n in range(lo + 1, hi) if n not in nums]


# --------------------------------------------------------------------------- source Act

_CALLED_START_RE = re.compile(
    r"(?:may\s+be\s+called|shall\s+be\s+called|may\s+be\s+cited\s+as|shall\s+be\s+cited\s+as|cited\s+as)\b",
    re.IGNORECASE,
)
# Words that end a short title that carries no year.
_TITLE_STOP_RE = re.compile(
    r"(?:,?\s+and\s+(?:shall|it\s+shall|it\s+extends|extends|it\s+applies)\b|;|\n\s*\n)",
    re.IGNORECASE,
)


def _called_sentence(rest: str) -> str:
    """Text of the short title after the called-clause, up to its end."""
    rest = rest[:500]
    rest = re.sub(r"^\s*[:,]?\s*(?:as\s+)?", "", rest, count=1)
    ends = []
    for m in re.finditer(r"\.(?=\s|$)", rest):
        before = rest[: m.start()]
        if re.search(r"(?:\b(?:No|Ord|Sec|Art|Mr|Rs)|\b[A-Z])$", before):
            continue
        ends.append(m.start())
        break
    stop = _TITLE_STOP_RE.search(rest)
    if stop:
        ends.append(stop.start())
    nl = re.search(r"\n\s*(?:\(\s*2\s*\)|2\.)", rest)
    if nl:
        ends.append(nl.start())
    cut = min(ends) if ends else len(rest)
    return rest[:cut]


_YEAR_RE = re.compile(r"\b((?:1[6-9]|20)\d{2})\b")


def _clean_called_title(raw: str) -> str:
    text = re.sub(r"\s+", " ", raw or "").strip()
    # Amendment footnote brackets: 4[the Punjab] Arms Ordinance.
    text = re.sub(r"\b\d{1,2}\s*\[", "[", text)
    text = text.replace("[", "").replace("]", "")
    text = text.strip(" \t\r\n\"'\u201c\u201d\u2018\u2019,;:-")
    text = re.sub(r"^(?:as\s+)?the\s+", "The ", text, flags=re.IGNORECASE)
    return text.strip()


def source_short_title(text: Optional[str]) -> Optional[tuple[str, Optional[int]]]:
    """The Act's own short title and year, from its first "may be called" clause."""
    if not text:
        return None
    flat = re.sub(r"[ \t]+", " ", text)
    for m in _CALLED_START_RE.finditer(flat):
        title = _clean_called_title(_called_sentence(flat[m.end():]))
        if len(normalize_statute_title(title)) < 6:
            continue
        years = _YEAR_RE.findall(title)
        # Only a year that closes the short title counts (", 2026"); a later year in
        # the same sentence ("Substituted by Act II of 1997") does not.
        year = int(years[-1]) if years and re.search(r"\b" + years[-1] + r"\s*$", title) else None
        return title, year
    return None


@dataclass
class SourceMatch:
    status: str  # "match" | "mismatch" | "unverifiable"
    source_title: Optional[str] = None
    source_year: Optional[int] = None
    detail: str = ""


def check_source_act(
    stored_name: Optional[str],
    stored_year: Optional[int],
    source_text: Optional[str],
) -> SourceMatch:
    found = source_short_title(source_text)
    if not found:
        return SourceMatch("unverifiable", detail="no short-title clause in source text")
    src_title, src_year = found
    no_year = src_year is None
    a, b = (
        _title_for_compare(stored_name, drop_trailing_year=no_year),
        _title_for_compare(src_title, drop_trailing_year=no_year),
    )
    problems = []
    if a != b:
        problems.append(f"title stored={stored_name!r} source={src_title!r}")
    if src_year is not None and stored_year is not None and int(src_year) != int(stored_year):
        problems.append(f"year stored={stored_year} source={src_year}")
    if problems:
        return SourceMatch("mismatch", src_title, src_year, "; ".join(problems))
    return SourceMatch("match", src_title, src_year)



# --------------------------------------------------------------------------- generic titles and cut-off text


_GENERIC_TITLE_RE = re.compile(
    r"^\s*(?:"
    r"volume\b|vol\.?\s*[ivxlcdm\d]|"          # "VOLUME III: 1971-1973"
    r"part\s+[ivxlcdm\d]+\s*$|"
    r"contents?\s*$|table\s+of\s+contents|"
    r"index\s*$|cover\s*$|title\s+page|"
    r"(?:1[6-9]|20)\d{2}\s*[-–]\s*(?:1[6-9]|20)\d{2}\s*$"  # a bare year range
    r")",
    re.IGNORECASE,
)


def is_generic_title(name: Optional[str]) -> bool:
    """A volume header, contents page or bare year range used as the title."""
    text = (name or "").strip()
    if not text:
        return True
    if _GENERIC_TITLE_RE.search(text):
        return True
    # No word of four or more letters that names an instrument.
    return not re.search(r"[A-Za-z]{4,}", text)


_TERMINAL_RE = re.compile(r'[.!?:;”"\)\]’]\s*$')
_SIGNATURE_RE = re.compile(
    r"(sd/?-?|secretary|signature|deputy|section\s+officer|governor|president)\b[\n]*$",
    re.IGNORECASE,
)


def ends_mid_sentence(sections: Sequence[Any]) -> Optional[str]:
    """The tail of the last body section when it stops mid-sentence, else None.

    Trailing signature lines ("Sd/- ...", "Deputy Secretary (Law)") and schedules are
    ignored. A body that ends on a letter, digit or comma is treated as cut off.
    """
    rows = [s for s in (sections or []) if isinstance(s, dict) and not _is_schedule_label(_section_label(s))]
    if not rows:
        return None
    lines = []
    for s in rows:
        lines.extend(l.strip() for l in _section_body(s).splitlines() if l.strip())
    while lines and (_SIGNATURE_RE.search(lines[-1]) or re.fullmatch(r"[\d\s/]+", lines[-1])):
        lines.pop()
    if not lines:
        return None
    tail = lines[-1]
    if _TERMINAL_RE.search(tail):
        return None
    return tail[-80:]

# --------------------------------------------------------------------------- decision


@dataclass
class GuardDecision:
    hold: bool = False
    reasons: list[str] = field(default_factory=list)
    duplicate_ids: list[Any] = field(default_factory=list)
    gaps: list[int] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    incomplete: list[str] = field(default_factory=list)
    source: Optional[SourceMatch] = None

    @property
    def reason_text(self) -> str:
        return HOLD_PREFIX + " " + " | ".join(self.reasons)


def evaluate_promotion_guards(
    *,
    name: Optional[str],
    year: Optional[int],
    jurisdiction: Optional[str],
    sections: Sequence[Any],
    source_text: Optional[str],
    existing_rows: Iterable[tuple[Any, Optional[str], Optional[int], Optional[str]]],
    target_id: Any = None,
) -> GuardDecision:
    """Pure decision. `existing_rows` are visible corpus statutes."""
    d = GuardDecision()
    d.duplicate_ids = find_normalized_duplicates(
        name, year, jurisdiction, existing_rows, exclude_id=target_id
    )
    if d.duplicate_ids:
        d.reasons.append(
            "duplicate_normalized_title_year_jurisdiction: "
            + ",".join(str(x) for x in d.duplicate_ids[:5])
        )
    d.gaps = section_number_gaps(sections)
    if d.gaps:
        shown = ",".join(str(g) for g in d.gaps[:20])
        d.reasons.append(f"section_number_gap: missing {shown}")
    d.duplicates = section_number_duplicates(sections)
    if d.duplicates:
        d.reasons.append("section_number_duplicate: " + ",".join(d.duplicates[:20]))
    d.incomplete = incomplete_act_problems(sections, source_text)
    d.reasons.extend(d.incomplete)
    d.source = check_source_act(name, year, source_text)
    if d.source.status == "mismatch":
        d.reasons.append("source_act_mismatch: " + d.source.detail)
    if is_generic_title(name):
        joined = "\n".join([source_text or ""] + [_section_body(x) for x in (sections or [])])
        own = source_short_title(joined)
        hint = f"; own short title: {own[0]}" + (f", {own[1]}" if own and own[1] else "") if own else ""
        d.reasons.append(f"generic_or_volume_title: {name!r}{hint}")
    cut = ends_mid_sentence(sections)
    if cut:
        d.reasons.append(f"text_ends_mid_sentence: ...{cut!r}")
    # NB-11 completeness against the source text: sections the source has but the
    # stored text lacks, a truncated ending (already reported above when the text
    # ends mid-sentence), sections cut at an opening bracket or quote, and odd quotes.
    from scraper.statute_quality.source_completeness import completeness_problems

    for problem in completeness_problems(sections, source_text):
        if problem.startswith("truncated_ending:") and cut:
            continue
        d.reasons.append(problem)
    d.hold = bool(d.reasons)
    return d
