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
# Unparenthesised act-number suffixes: "Act No. XI of 2014", ",Act No V of 1985",
# "Act X, 2018", "(ACT XVIII OF 2001" (unclosed), "No. XXI of 2021".
_ROMAN = r"(?:[IVXLCDM]+|\d{1,3})"
_ACT_CITATION_TAIL_RE = re.compile(
    r"[\s,.\-]*\(?\s*(?:"
    r"(?:act|ordinance|regulation)\s*,?\s*(?:no\.?\s*)?" + _ROMAN + r"\s*(?:of|,)?\s*"
    r"|no\.?\s*" + _ROMAN + r"\s*(?:of|,)?\s*"
    r")((?:1[6-9]|20)\d{2})\s*\)?\s*\.?\s*$",
    re.IGNORECASE,
)
# Footnote markers left in extracted text: "Public Debt 5* * * Act, 1944".
_FOOTNOTE_RE = re.compile(r"\d{0,3}\s*\*(?:\s*\*)*|\[[^\]]{0,3}\]")
# Margin-note words that PDF layout folds into the short title.
_MARGIN_WORDS_RE = re.compile(
    r"\b(?:short\s+title(?:,?\s*extent)?(?:\s+and\s+commencement)?|commence?me?n?t?|extent)\b\.?",
    re.IGNORECASE,
)


def _strip_act_citation(text: str) -> str:
    text = _ACT_CITATION_PAREN_RE.sub(" ", text)
    prev = None
    while prev != text:
        prev = text
        # Keep the year of the citation: "Act No. XI of 2014" -> " 2014".
        def _keep(m):
            head = text[: m.start()]
            already_yeared = re.search(r"\b" + m.group(1) + r"\W*$", head)
            word = " Act " if re.match(r"[\s,.\-]*\(?\s*(?:act|ordinance|regulation)", m.group(0), re.I) and not already_yeared and not re.search(r"\b(?:act|ordinance|regulation)\W*$", head, re.I) else " "
            year = "" if already_yeared else " " + m.group(1)
            return word + year
        text = _ACT_CITATION_TAIL_RE.sub(_keep, text.strip())
    return text


def _title_for_compare(name: Optional[str], *, drop_trailing_year: bool = False) -> str:
    """Title key that ignores act-number citations, parenthesised or not.

    When the source short title itself carries no year ("the Pakistan Penal Code"),
    a year at the end of the stored name is not part of the comparison.
    """
    text = _FOOTNOTE_RE.sub(" ", name or "")
    # OCR split a year: "201 6" -> "2016".
    text = re.sub(r"\b((?:1[6-9]|20)\d)\s+(\d)\b", r"", text)
    text = _MARGIN_WORDS_RE.sub(" ", text)
    text = text.replace("&", " and ")
    text = re.sub(r"\bbaluchistan\b", "balochistan", text, flags=re.IGNORECASE)
    text = re.sub(r"\(?\s*(?:passed\s+)?(?:under\s+)?cabinet\s+(?:resolution|order)\b[^)]*\)?", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\((?:passed\s+)?(?:under\s+)?cabinet\s+resolution.*$", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\(\s*official\s+clean\s+base\s+text[^)]*\)", " ", text, flags=re.IGNORECASE)
    text = _strip_act_citation(text)
    text = re.sub(r"\b(act|ordinance|regulation|order|rules)\s+of\s+(?:the\s+year\s+)?((?:1[6-9]|20)\d{2})\b", r"\1 \2", text, flags=re.IGNORECASE)
    text = re.sub(r"\bazad\s+kashmir\b", "azad jammu and kashmir", text, flags=re.IGNORECASE)
    text = re.sub(r"\bazad\s+jammu\s+kashmir\b", "azad jammu and kashmir", text, flags=re.IGNORECASE)
    # A parenthetical abbreviation, "(PEC)", "(NITB)", is not part of the title.
    text = re.sub(r"\(\s*[A-Z]{2,8}\s*\)", " ", text)
    # A Bill that became the Act keeps the same name.
    text = re.sub(r"\bbill\b", "act", text, flags=re.IGNORECASE)
    text = re.sub(r"\bbill\s+no\.?\s*[ivxlcdm\d]+\s+of\s+\d{4}\b", " ", text, flags=re.IGNORECASE)
    # Footnote markers glued by OCR: "The 3* Trusts Act", "The 2* Oaths Act".
    text = re.sub(r"\b\d{1,2}\s*[*x]\s*", " ", text)
    # "(VII of 1959)" is an act-number citation, not part of the title.
    text = re.sub(r"\(\s*[ivxlcdm]+\s+of\s+(?:1[6-9]|20)\d{2}\s*\)", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\bcm\b", "chief minister", text, flags=re.IGNORECASE)
    text = re.sub(r"\bkashmir\s+kashmir\b", "kashmir", text, flags=re.IGNORECASE)
    text = re.sub(r"\b\d{3,4}\b", " ", text)  # a page number OCR'd into the title
    text = re.sub(r"\bgovernment\b", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\bassembly\b", " ", text, flags=re.IGNORECASE)
    if drop_trailing_year:
        text = re.sub(r"[,\s]+(?:1[6-9]|20)\d{2}\s*\.?\s*$", "", text.strip())
    return normalize_statute_title(text)


def _edit_distance(a: str, b: str, cap: int = 3) -> int:
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _plural_only(a: str, b: str) -> bool:
    short, long_ = sorted((a, b), key=len)
    if len(long_) != len(short) + 1:
        return False
    for i, ch in enumerate(long_):
        if ch == "s" and long_[:i] + long_[i + 1:] == short:
            return True
    return False


def titles_match(a: str, b: str) -> bool:
    """Equal keys, or one/two character spelling differences on a long title, or
    one title wholly contained in the other when the shorter is long enough to be
    specific (a stored title that lost its leading words)."""
    if a == b:
        return True
    if not a or not b:
        return False
    short, long_ = sorted((a, b), key=len)
    if len(short) >= 14 and _edit_distance(a, b, 2) <= 2:
        return True
    # Spacing and plural differences: "masstransit"/"mass transit", "trust"/"trusts".
    ca, cb = a.replace(" ", ""), b.replace(" ", "")
    if ca == cb:
        return True
    if len(min(ca, cb, key=len)) >= 14 and _edit_distance(ca, cb, 2) <= 2:
        return True
    # A short title that differs only by a plural: "Trust Act" / "Trusts Act".
    if len(min(ca, cb, key=len)) >= 6 and _plural_only(ca, cb):
        return True
    # The source short title may omit the jurisdiction that the stored title carries,
    # or the reverse: "Official Misdemeanour Act 1948" vs "Azad Jammu and Kashmir ...".
    juris = (
        "azad jammu and kashmir", "azad kashmir", "balochistan", "sindh", "punjab",
        "khyber pakhtunkhwa", "gilgit baltistan", "islamabad capital territory",
        "federal", "pakistan", "west pakistan",
    )
    def _drop_juris(t):
        # Keys may already have lost their spaces ("khyberpakhtunkhwa").
        t = t.replace(" ", "")
        for j in juris:
            t = t.replace(j.replace(" ", ""), "")
        return t
    da, db = _drop_juris(a), _drop_juris(b)
    if da and db and (da == db or (len(min(da, db, key=len)) >= 14 and _edit_distance(da, db, 2) <= 2)):
        return True
    # Small connecting words and "&"/"of" do not make a different Act:
    # "Members, Election Commission" / "Members of the Election Commission",
    # "Regulation & Employment" / "Regulation of Employment".
    def _drop_small(t):
        t = t.replace("&", " ")
        t = re.sub(r"\b(?:of|the|and)\b", " ", t, flags=re.IGNORECASE)
        return re.sub(r"\s+", "", t)
    sa, sb = _drop_small(a), _drop_small(b)
    if sa and sb and sa == sb:
        return True
    # Several one-letter OCR errors in a long title are still the same title.
    if len(min(ca, cb, key=len)) >= 30 and _edit_distance(ca, cb, 6) <= 6:
        return True
    return False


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


def _is_distribution_section(s: Any) -> bool:
    if not isinstance(s, dict):
        return False
    from scraper.statute_quality.distribution_list import is_distribution_addressee_section

    return is_distribution_addressee_section(_section_body(s))



def _headings_inside_stored_text(sections: Sequence[Any]) -> set[int]:
    """Section headings that sit inside another numbered section because the split missed them.

    A line-start heading counts only when it continues the host section's own numbering
    (host 9 then 10, or the next heading after one already found). Schedule serials,
    footnote numbers and substituted text of another law do not continue that sequence,
    so they do not fill a gap.
    """
    found: set[int] = set()
    for s in sections or []:
        if _is_distribution_section(s):
            continue
        label = _section_label(s)
        if _is_schedule_label(label) or _is_schedule_text(_section_body(s)):
            continue
        host = _section_int(label)
        if host is None:
            continue
        expected = host + 1
        lines = _section_body(s).splitlines()
        for i, line in enumerate(lines):
            m = re.match(r"^\s*(\d{1,3})\s*[\.\-]\s+\S", line)
            if not m:
                continue
            n = int(m.group(1))
            if n != expected:
                continue
            if ".." in line:
                continue
            if re.search(r"\b(?:rep\.|repealed|omitted|subs\.|substituted by)\b", line, re.IGNORECASE):
                continue
            prev = next((x.strip() for x in reversed(lines[:i]) if x.strip()), "")
            if re.search(r"(?:substituted|inserted|added)\b.{0,30}(?:namely|follows|:)|following\s+(?:shall|new)", prev, re.IGNORECASE):
                continue
            if re.match(r"^\s*\d{1,3}\s*[\.\-]\s*\(", line):
                continue
            found.add(n)
            expected = n + 1
    return found


def section_number_gaps(
    sections: Sequence[Any],
    prior_sections: Optional[Sequence[Any]] = None,
) -> list[int]:
    """Missing numbers strictly between the lowest and highest numbered section.

    sections may be dicts (section_number) or plain strings. Lettered inserts
    (5A, 5-A) belong to their base number. PREAMBLE and schedules are ignored.
    Distribution-list lines stored as sections are not real sections: they are
    dropped from the incoming list, and a missing number that the prior stored
    body held only as a distribution-list line is not a gap. That lets a stable
    footer-strip repair (for example 9 stored rows down to 7 real sections) apply.
    """
    nums: set[int] = set()
    for s in sections or []:
        if _is_distribution_section(s):
            continue
        value = s.get("section_number") if isinstance(s, dict) else s
        # A combined label such as "30-31" covers both numbers.
        rng = re.match(r"^\s*(\d{1,3})\s*[-–]\s*(\d{1,3})\s*$", str(value or ""))
        if rng and int(rng.group(1)) < int(rng.group(2)) <= int(rng.group(1)) + 20:
            nums.update(range(int(rng.group(1)), int(rng.group(2)) + 1))
            continue
        n = _section_int(value)
        if n is not None:
            nums.add(n)
    if len(nums) < 2:
        return []
    lo, hi = min(nums), max(nums)
    gaps = [n for n in range(lo + 1, hi) if n not in nums]
    if gaps:
        gaps = [n for n in gaps if n not in _headings_inside_stored_text(sections)]
    if gaps and prior_sections:
        furniture: set[int] = set()
        real_prior: set[int] = set()
        for s in prior_sections:
            value = s.get("section_number") if isinstance(s, dict) else s
            n = _section_int(value)
            if n is None:
                continue
            if _is_distribution_section(s):
                furniture.add(n)
            else:
                real_prior.add(n)
        gaps = [n for n in gaps if not (n in furniture and n not in real_prior)]
    return gaps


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
    if not re.search(r"\b(?:act|ordinance|rules|regulations?|code|constitution)\b|\border\b\s*,?\s*(?:no\.?\s*)?(?:[ivxlcdm]+\s+of\s+)?(?:1[6-9]|20)\d{2}", src_title or "", re.IGNORECASE):
        return SourceMatch("unverifiable", src_title, src_year, detail="extracted source title is not an instrument title")
    # A margin note ("commencement") left as the whole extracted title is not a title.
    if re.fullmatch(r"(?:the\s+)?(?:\w+\s+){0,4}(?:commencement|extent|short title)", (src_title or "").strip(), re.IGNORECASE) or re.search(r"\bcommencement\s*$", src_title or "", re.IGNORECASE):
        return SourceMatch("unverifiable", src_title, src_year, detail="extracted source title is a margin note")
    no_year = src_year is None
    a, b = (
        _title_for_compare(stored_name, drop_trailing_year=no_year),
        _title_for_compare(src_title, drop_trailing_year=no_year),
    )
    problems = []
    # A source title cut short by the margin layout ("The Balochistan Essential")
    # is a prefix of the stored title. That is an extraction limit, not a different Act.
    source_cut_short = bool(b) and len(b) >= 12 and a.startswith(b) and len(a) > len(b)
    if not titles_match(a, b) and not source_cut_short:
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


_TERMINAL_RE = re.compile(r'[.!?:\u037e;\u201d"\)\]\u2019\u2014\u2013\-]\s*$')

# Lines that follow the end of an Act: signature blocks, government and printer
# lines, underscore rules, page numbers, "RGN ..." stamps and vertical footer letters.
_TAIL_LINE_RES = [
    re.compile(r"^[\W_]*$"),                                   # "______________", "* * *", "."
    re.compile(r"^[\d\s/.,\-]+$"),                             # page numbers "70", "2/2"
    re.compile(r"^\W*page\s+\d+\s*(?:of\s+\d+)?\W*$", re.I),
    re.compile(r"^\W*rgn\b", re.I),
    re.compile(r"^(?:sd/?-?|-sd-|s/d|sd/|signed)\b", re.I),
    re.compile(r"^\(?[A-Z][\w.'\-]*(?:\s+[A-Z][\w.'\-]*){0,5}\)?\.?$"),  # a name line "(Raja Muhammad Abbas Khan)"
    re.compile(
        r"\b(?:secretary|secretar[yl]|secy|deputy|additional|joint|section\s+officer|officer|"
        r"draftsman|draftsman|registrar|governor|president|chairman|speaker|controller|"
        r"printer|manager|under\s+secretary)\b",
        re.I,
    ),
    re.compile(r"\b(?:printed|published|p\s*r\s*i\s*n\s*t|government\s+print|printing\s+(?:corporation|press)|stationery)\b", re.I),
    re.compile(
        r"^(?:the\s+)?(?:azad\s+(?:govt\.?|government)|azad\s+jammu|government\s+of|govt\.?\s+of|"
        r"balochistan\s+provincial\s+assembly|provincial\s+assembly|national\s+assembly|"
        r"senate\s+secretariat|muzaffarabad|islamabad|quetta|lahore|karachi|peshawar)\b",
        re.I,
    ),
    re.compile(r"^(?:no\.?\s*)?pab/legis|^dated\s+\w+|^no\.\s*[A-Z]", re.I),
    re.compile(r"^[A-Za-z]$"),                                  # vertical footer letters
    re.compile(r"^(?:price|rs)\b", re.I),
    re.compile(r"camscanner", re.I),
]
_CUT_END_RE = re.compile(
    r"(?:,|\b(?:and|or|the|of|to|in|for|by|with|under|shall|be|a|an|any|such|which|that|as|from|on|at|"
    r"is|are|was|were|may|not|its|his|their|this|these|those|subject|words|following|namely)\b|[\(\[\u201c\"])\s*$",
    re.IGNORECASE,
)


_BODY_END_RE = re.compile(
    r"^(?:this\s+|the\s+said\s+|said\s+)?(?:act|ordinance|rules|regulations?|order|code)\b|^published\s+in\b|^azad\s+(?:kashmir|jammu)\s+territor",
    re.IGNORECASE,
)


def _is_tail_line(line: str) -> bool:
    text = line.strip()
    if not text:
        return True
    if len(text) > 140:
        return False
    # A closing body line ("Act.", "Ordinance.", "published in the official Gazette.")
    # is not signature or footer furniture.
    if _BODY_END_RE.search(text):
        return False
    if re.search(r"parliamentary\s+affairs|law\s*&\s*parliamentary|law\s+and\s+parliamentary", text, re.IGNORECASE):
        return True
    return any(rx.search(text) for rx in _TAIL_LINE_RES)


def ends_mid_sentence(sections: Sequence[Any]) -> Optional[str]:
    """The tail of the last body section when it stops mid-sentence, else None.

    Signature blocks, government and printer lines, underscore rules, page numbers,
    "RGN ..." stamps and vertical footer letters are stripped first. A complete
    sentence that merely lacks a final full stop is not treated as cut off: the
    remaining tail must end on a comma, a joining word, or an opening bracket or quote.
    """
    rows = [s for s in (sections or []) if isinstance(s, dict) and not _is_schedule_label(_section_label(s))]
    if not rows:
        return None
    lines = []
    for s in rows:
        lines.extend(l.strip() for l in _section_body(s).splitlines() if l.strip())
    while lines and _is_tail_line(lines[-1]):
        lines.pop()
    if not lines:
        return None
    tail = lines[-1]
    if _TERMINAL_RE.search(tail):
        return None
    if _CUT_END_RE.search(tail):
        return tail[-80:]
    return None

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
    notes: list[str] = field(default_factory=list)

    @property
    def reason_text(self) -> str:
        return HOLD_PREFIX + " " + " | ".join(self.reasons)



_URL_STOP = {
    "the", "of", "and", "act", "ordinance", "pdf", "www", "law", "laws", "uploads",
    "wp", "content", "sites", "default", "files", "download", "doc", "docs",
}


def _url_words(source_url: Optional[str]) -> list[str]:
    if not source_url:
        return []
    path = source_url.split("|", 1)[0].split("?", 1)[0]
    fname = path.rstrip("/").rsplit("/", 1)[-1]
    fname = re.sub(r"\.pdf$", "", fname, flags=re.IGNORECASE)
    words = [w for w in re.split(r"[^A-Za-z]+", fname) if len(w) >= 4 and w.casefold() not in _URL_STOP]
    # Pakistan Code page ids such as "UY2FqaJw1-apaUY2Fqa-apaUY2Npaptn-sg-jjjjjjjjjjjjj"
    # are opaque codes, not file names. A word with an inner capital letter marks one.
    if any(re.search(r"[a-z][A-Z]", w) or re.search(r"[A-Z]{2,}[a-z]", w) for w in words):
        return []
    if re.search(r"[0-9]", fname) and not re.search(r"(19|20)[0-9]{2}", fname):
        return []
    return words


def source_url_mismatch(name: Optional[str], source_url: Optional[str]) -> Optional[str]:
    """Hold when the source URL file name names a different instrument.

    Only a file name with at least three meaningful words is judged. A numbered file
    such as lawspdf/4.pdf carries no name, so it is not judged here.
    """
    words = _url_words(source_url)
    if len(words) < 3:
        return None
    # A file name is judged only when it names an instrument. Generic names such as
    # "pakistancode-good-section" are not a different Act.
    fname = (source_url or "").split("|", 1)[0].split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    if not re.search(r"(?:^|[^A-Za-z])(?:act|ordinance|rules?|regulations?|code|constitution)(?:[^A-Za-z]|$)", fname, re.IGNORECASE):
        return None
    title = normalize_statute_title(name or "")
    hits = sum(1 for w in words if w.casefold() in title)
    if hits == 0:
        return "source_url_mismatch: file name " + "-".join(words[:6]) + " shares no word with the stored title"
    return None


def source_url_note(name: Optional[str], source_url: Optional[str]) -> Optional[str]:
    if not source_url:
        return "source_url_absent: no source URL recorded"
    if len(_url_words(source_url)) < 3:
        return "source_url_not_named: file name has no instrument words; URL not judged"
    return None


def evaluate_promotion_guards(
    *,
    name: Optional[str],
    year: Optional[int],
    jurisdiction: Optional[str],
    sections: Sequence[Any],
    source_text: Optional[str],
    existing_rows: Iterable[tuple[Any, Optional[str], Optional[int], Optional[str]]],
    target_id: Any = None,
    prior_sections: Optional[Sequence[Any]] = None,
    source_url: Optional[str] = None,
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
    d.gaps = section_number_gaps(sections, prior_sections)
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
    from scraper.statute_quality.source_completeness import completeness_notes

    d.notes = completeness_notes(sections, source_text)
    # Decision (audit item 10): an unreadable or scanned source, or a source with no
    # short-title clause, does not hold the row by itself. Scans are common, and holding
    # every one would hold good rows. The row does not pass silently: the reason the
    # source checks were not applied is recorded in notes, which promotion stores on the
    # staging row. Structural checks on the stored sections still apply.
    if d.source is not None and d.source.status == "unverifiable":
        d.notes.append("source_title_unverifiable: " + (d.source.detail or "no short title"))
    url_note = source_url_note(name, source_url)
    if url_note:
        d.notes.append(url_note)
    url_problem = source_url_mismatch(name, source_url)
    if url_problem:
        d.reasons.append(url_problem)
    d.hold = bool(d.reasons)
    return d
