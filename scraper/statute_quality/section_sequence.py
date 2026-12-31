
"""Find the Act's own section headings, printed with a period or with a comma.

AJK gazettes often print ``4,`` for ``4.``. Numbered schedule, annexure, table,
distribution-list and footnote entries, and sections quoted from a parent Act,
are not sections of the Act itself.
"""

from __future__ import annotations

import re
from typing import Any, Optional, Sequence

_ENACT = re.compile(
    r"(?i)(?:hereby[ \t]+enacted|it[ \t]+is[ \t]+enacted|"
    r"pleased[ \t]+to[ \t]+make[ \t]+and[ \t]+promulgate|"
    r"is[ \t]+hereby[ \t]+promulgated)"
)
_HEAD = re.compile(
    r"^[ \t]*(?:(?:\*|\d{1,2})[ \t]*\[[ \t]*[“\"]?(?=\d)|\[(?=\d))?"
    r"([1-9]\d{0,2})(?:[-–]([A-Z]{1,2}))?[ \t]*([.,])[ \t]*(.*)$"
)
_QUOTED = re.compile(r"""^[ \t]*[“”"'‘’][ \t]*\d{1,3}(?:[-–][A-Z]{1,2})?[ \t]*[.,]""")
_SHORT = re.compile(
    r"(?i)\bshort[ \t]+t[itl1]{2,}e\b|\bthis[ \t]+(?:act|ordinance|code|order|regulation)"
    r"[ \t,]+(?:may|shall)[ \t]+be[ \t]+(?:called|cited)\b"
)
_OWN = re.compile(
    r"(?i)^(?:amendments?\b|am[ ]?ndm[ ]?nt\b|substitutions?[ \t]+of\b|insertions?[ \t]+of\b|"
    r"additions?[ \t]+of\b|omissions?[ \t]+of\b|deletions?[ \t]+of\b|repeals?\b|savings?\b|"
    r"repeal[ \t]+and[ \t]+saving|short[ \t]+title\b|validations?\b|"
    r"in[ \t]+the[ \t]+(?:said|principal)[ \t]+(?:act|ordinance|order|code|regulation)\b)"
)
_DELIMITER = re.compile(r"(?:[.\u2014\u2013][ \t]*[-–—]|[:,][ \t]*[-–—]|—|–|--)[ \t]*")
_OPERATIVE = re.compile(
    r"(?i)\b(?:shall|may|is[ \t]+hereby|are[ \t]+hereby|means|includes|hereinafter)\b"
)
_FOOTNOTE = re.compile(
    r"(?i)^(?:(?:the[ \t]+)?(?:sections?|sub-?sections?|clauses?|words?|provisos?|articles?|"
    r"schedule|act)\b.{0,100}?)?\b(?:substituted|inserted|added|omitted|deleted|repealed|"
    r"amended|renumbered|re-numbered)[ \t]+by\b"
)
_FOOTNOTE_LEAD = re.compile(
    r"(?i)^[ \t]*\d{1,2}[ \t]*[. ,]?[ \t]*(?:original[ \t]+)?(?:sections?|articles?|sub-?sections?)\b"
)
_REPRODUCED = re.compile(
    r"(?i)\b(?:original(?:ly)?\b.{0,80}\breproduced|reproduced[ \t]+as[ \t]+(?:under|follows)|"
    r"original[ \t]+(?:sections?|text|provisions?)[ \t]+(?:read|are|were))"
)
_DIST = re.compile(
    r"(?i)^[ \t]*(?:(?:a[ \t]+)?cop(?:y|ies)[ \t]+(?:is[ \t]+|are[ \t]+)?forwarded\b|"
    r"copy[ \t]+for[ \t]+information\b|distribution(?:[ \t]+list)?[ \t]*[:.-]?[ \t]*$|"
    r"endst\b|endorsement[ \t]*[:.-]|statement[ \t]+of[ \t]+objects[ \t]+and[ \t]+reasons\b|"
    r"by[ \t]+order[ \t]+of\b)"
)
_ADDRESSEE = re.compile(
    r"(?i)^(?:the[ \t]+)?(?:"
    r"(?:(?:principal|chief|special|additional|deputy|joint|private|senior)[ \t]+)*"
    r"secretary\b.{0,120}(?:president|prime[ \t]+minister|governor|government|govt|assembly)|"
    r"master[ \t]+file\b|"
    r"(?:registrar|director|librarian|incharge|in-charge)\b.{0,120}"
    r"(?:supreme[ \t]+court|govt|government|department|for[ \t]+publication))"
)
_REGION = re.compile(
    r"(?i)^(?:the[ \t]+)?"
    r"(?:(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth|"
    r"thirteenth|fourteenth|fifteenth|sixteenth|seventeenth|eighteenth|nineteenth|twentieth)"
    r"[ \t]+|-?)"
    r"(?P<kind>schedules?|annexures?|annex|appendix|appendices|table|form|notification)"
    r"(?:[ \t]*[:–-]?[ \t]*(?:[IVXL]+|[A-Z]|\d{1,2}|[\"“'][A-Z0-9]{1,3}[\"”']))?"
    r"[ \t]*[.:]?$"
)
_TABLE_COLUMNS = re.compile(
    r"(?i)^(?:s(?:r|erial)?\.?[ \t]*no\.?|serial(?:[ \t]+number)?|s\.?[ \t]*#)(?:[ \t.:|)].{0,100})?$"
)
_TABLE_ROW = re.compile(
    r"(?i)\||\.{2,}|\bRs\.?[ \t]*\d|\bBS[ \t]*-[ \t]*\d|\d[ \t]*%|"
    r"\b(?:imprisonment|fine[ \t]+of)\b.{0,80}\d{3,}"
)


def _region(line: str) -> Optional[str]:
    if len(line) > 110:
        return None
    t = " ".join(line.split()).strip("“”\"'‘’[]")
    if not t:
        return None
    low = t.lower()
    if _TABLE_COLUMNS.match(t):
        return "table"
    if not any(w in low for w in ("schedule", "annex", "append", "table", "form", "notification")):
        return None
    m = _REGION.match(t)
    if not m:
        original = " ".join(line.split()).strip("[]")
        if original[:1] in "“\"'" and original[-1:] in "”\"'":
            original = original[1:-1].strip()
        m = _REGION.match(original)
    if not m:
        return None
    kind = m.group("kind").lower()
    # A wrapped cross-reference such as "Schedule." is usually lowercase or
    # mixed case. Accept heading case only.
    letters = "".join(c for c in t if c.isascii() and c.isalpha())
    kind_word = m.group("kind")
    if not (letters.isupper() or kind_word[0].isupper()):
        return None
    if t.endswith(".") and not letters.isupper():
        return None
    return kind


def _window(lines: list[str], i: int, count: int = 3) -> str:
    out: list[str] = []
    for j in range(i, min(len(lines), i + count + 2)):
        s = lines[j].strip()
        if j > i and s:
            if _HEAD.match(s) or _QUOTED.match(s) or _region(s):
                break
        if s:
            out.append(" ".join(s.split()))
        if len(out) >= count:
            break
    return " ".join(out)


def _starts_like_section(rest: str) -> bool:
    if not rest:
        return False
    if rest[0].isupper():
        return True
    return bool(re.match(r"\((?:1|i|a)\)[ \t]*[A-Z]", rest))


def _footnote_line(rest: str) -> bool:
    head = rest[:180]
    m = _FOOTNOTE.search(head)
    if m and m.start() == 0:
        return True
    return bool(re.match(r"(?i)(?:see|vide|cf\.|ibid)\b|footnote\b", head))


def _comma_is_section(line: str, rest: str, window: str) -> bool:
    if not _starts_like_section(rest):
        return False
    if _footnote_line(rest) or _ADDRESSEE.search(rest):
        return False
    if _TABLE_ROW.search(rest):
        # An amendment can refer to an amount or a rate. Keep clear amendment
        # headings unless the line itself is a pipe-separated table row.
        if "|" in rest or not _OWN.match(rest):
            return False
    if re.search(r"\S[ \t]{3,}\S", rest.strip()) and not _OWN.match(rest):
        return False
    if _OWN.match(rest) or re.match(r"\((?:1|i|a)\)", rest):
        return True
    first = rest[:200]
    if _DELIMITER.search(window[:260]):
        return True
    # A titled section whose dash is missing: "4. Definitions. In this Act".
    if _OPERATIVE.search(window) and not first.rstrip().endswith((";", ",")):
        return True
    return False


def _strong(rest: str, window: str) -> bool:
    if _OWN.match(rest):
        return True
    if _TABLE_ROW.search(rest):
        return False
    # A numbered section with its own title and first subsection.
    return bool(re.search(r"(?:[.:][ \t]*[-–—]+|—|--|:)[ \t]*\(1\)", window[:220]))


def _body_start(lines: list[str]) -> int:
    for i, line in enumerate(lines):
        if _ENACT.search(line) or re.search(r"(?i)\benacted[ \t]+as[ \t]+follows?\b", line):
            # OCR can garble the first enactment formula in a bundle. Do not
            # skip an earlier Act that already began with its own short title.
            for j in range(i):
                if re.search(
                    r"(?i)^[ \t]*(?:[1lI][.,][ \t]+).{0,100}\bthis[ \t]+act[ \t]+may[ \t]+be[ \t]+call",
                    lines[j],
                ) or (
                    re.match(r"^[ \t]*[1lI][.,][ \t]+", lines[j])
                    and re.search(r"(?i)\bthis[ \t]+act[ \t]+may[ \t]+be[ \t]+call", _window(lines, j, 2))
                ):
                    return j
            return i + 1
    # Without an enactment formula, the body begins at the short-title section.
    # This skips a distribution list printed before the Act and a contents table.
    for i, line in enumerate(lines):
        m = _HEAD.match(line.rstrip())
        if m and m.group(1) == "1" and not m.group(2):
            if _SHORT.search(_window(lines, i, 3)):
                # A contents entry names "Short title" too; prefer the entry that
                # actually names the Act when a later one exists.
                if re.search(r"(?i)\b(?:may|shall)[ \t]+be[ \t]+(?:called|cited)\b", _window(lines, i, 4)):
                    return i
    return 0


def _resumes_sequence(lines: list[str], i: int, n: int, rest: str) -> bool:
    window = _window(lines, i, 3)
    titled = bool(re.search(r"[.:][ \t]*[-–—]+|:[ \t]*\(1\)|\.[ \t]*\(1\)", window[:220]))
    if not titled or _footnote_line(rest):
        return False
    if re.match(r"(?i)^repeal\b", rest):
        return True
    for later in lines[i + 1:i + 160]:
        t = later.strip()
        if _region(t) or _DIST.match(t):
            break
        h = _HEAD.match(later.rstrip())
        if not h:
            continue
        k = int(h.group(1))
        if k == n + 1:
            following = h.group(4).strip()
            return _starts_like_section(following) and bool(
                _DELIMITER.search(_window([later.strip(), ""], 0)) 
                or re.search(r"[.:][ \t]*[-–—]|^\s*[A-Z][^.]{1,70}\.[ \t]*\(", following)
                or _OPERATIVE.search(following)
            )
        if k == 1:
            return False
    return False



_LETTERED_SOURCE_HEAD = re.compile(
    r"^(?P<prefix>[ \t]*(?:(?:\*|\d{1,2})[ \t]*\[[ \t]*[“\"]?(?=\d)|\[(?=\d))?)"
    r"(?P<number>[1-9]\d{0,2})"
    r"(?:(?:[ \t]*[-–—][ \t]*|(?=O?[A-Z]))(?P<suffix>[A-Z]{1,2}))"
    r"(?P<punct>[ \t]*(?:[.,:]|[ \t]*[)])|[ \t]*[—–:-])?"
    r"(?P<space>[ \t]*)"
    r"(?P<rest>.*)$"
)


def lettered_source_heading(line: str) -> Optional[dict[str, str]]:
    """A lettered heading such as 5-A, 5A., 12–B: or a label on its own line."""
    m = _LETTERED_SOURCE_HEAD.match(line.rstrip())
    if not m:
        return None
    # The optional dash may consume the separator. Preserve the original label.
    n, suffix = m.group("number"), m.group("suffix")
    after = line.rstrip()[m.end("suffix"):]
    punct_m = re.match(r"[ \t]*([.,:)\-–—]{1,3})", after)
    if punct_m:
        punct = punct_m.group(1)
        rest = after[punct_m.end():].strip()
        if punct in (".", ",") and after[:len(after)-len(after.lstrip())] == "" and m.group(0) and _HEAD.match(line.rstrip()):
            return None
    else:
        if after and not after[0].isspace():
            return None
        punct = ""
        rest = after.strip()
    if rest and not _starts_like_section(rest):
        return None
    return {
        "prefix": m.group("prefix"),
        "number": n,
        "suffix": suffix,
        "punct": punct,
        "rest": rest,
    }


def _normalize_lettered_lines(lines: list[str]) -> tuple[list[str], dict[int, str]]:
    changed: dict[int, str] = {}
    out = lines
    for i, line in enumerate(lines):
        if not re.search(r"\d", line):
            continue
        h = lettered_source_heading(line)
        if not h:
            continue
        rest = h["rest"]
        if not rest:
            # Label printed alone; the provision starts on the next nonempty line.
            nxt = next((lines[j].strip() for j in range(i + 1, min(len(lines), i + 3)) if lines[j].strip()), "")
            if not _starts_like_section(nxt) or _HEAD.match(nxt):
                continue
            rest = nxt
        window = rest + " " + " ".join(
            lines[j].strip() for j in range(i + 1, min(len(lines), i + 4)) if lines[j].strip()
        )
        if not h["punct"]:
            # Unpunctuated labels need operative text or a separated title.
            if "|" in rest or re.search(r"\S[ \t]{3,}\S", rest):
                continue
            if not (
                _OPERATIVE.search(window)
                or _strong(rest, window)
                or re.match(r"^[A-Z][^.\n]{1,100}(?:[.:]\s*[-–—]|[:—])", rest)
            ):
                continue
            if re.match(
                r"(?i)(?:to|and|of|or|substituted|inserted|added|omitted|repealed)\b", rest
            ):
                continue
        if out is lines:
            out = list(lines)
        punct = "," if h["punct"] == "," else "."
        out[i] = f'{h["prefix"]}{h["number"]}-{h["suffix"]}{punct} {rest}'
        changed[i] = line.strip()
    return out, changed

def source_section_headings(
    source_text: Optional[str], _excluded: Optional[set[int]] = None
) -> list[dict[str, Any]]:
    """The sequential headings that belong to the Act itself."""
    if not source_text:
        return []
    text = source_text.replace("\f", "\n").replace("\r", "\n").replace("\xa0", " ")
    lines = text.split("\n")
    start = _body_start(lines)
    # Some extracted documents put the first heading on the enactment line.
    if start:
        prev = lines[start - 1]
        m_en = _ENACT.search(prev)
        tail = prev[m_en.end():] if m_en else ""
        inline = re.search(r"\b1[.,][ \t]+[A-Z(].*", tail)
        if inline:
            lines = list(lines)
            lines.insert(start, inline.group(0))
            # Mark by keeping the original indices unavailable only for this rare
            # layout; offsets are recomputed by the splitter from line numbers.
            inserted = start
        else:
            inserted = -1
    else:
        inserted = -1

    lines, lettered_originals = _normalize_lettered_lines(lines)

    found: list[dict[str, Any]] = []
    last: Optional[int] = None
    last_suffix = ""
    blocked: Optional[str] = None
    inner: Optional[int] = None
    quoted = False
    quote_end = ""
    reproduced_until: Optional[int] = None

    def close_quotes(line: str, begin: int = 0) -> None:
        nonlocal quoted
        rest = line[begin:]
        if not quoted:
            return
        if quote_end == "”":
            if "”" in rest:
                # Nested quoted definitions can close and reopen. The block ends
                # when the line finishes with a closing quote.
                if re.search(r"”[\])]?[.;,:\-–—]*[ \t]*$", rest) or re.search(r"[.;:][ \t]*”[ \t]*$", rest):
                    quoted = False
        elif re.search(r"\"[\])]?[.;,:\-–—]*[ \t]*$", rest):
            quoted = False

    for i in range(start, len(lines)):
        before_count = len(found)
        before_blocked = blocked
        before_quoted = quoted
        ended_here = False
        try:
            raw = lines[i]
            line = raw.strip()
            if not line:
                continue

            if last is not None and _DIST.match(line):
                if _excluded is not None:
                    for tail_index in range(i, len(lines)):
                        _excluded.add(
                            tail_index if inserted < 0 or tail_index < inserted else tail_index - 1
                        )
                break

            if _REPRODUCED.search(line):
                blocked = "footnote"
                inner = None
                reproduced_until = last

            region = _region(line)
            if region and last is not None:
                # Do not treat a wrapped sentence ending "... under the\nSchedule"
                # as a new region.
                previous = ""
                for j in range(i - 1, max(-1, i - 3), -1):
                    if lines[j].strip():
                        previous = lines[j].strip()
                        break
                wrapped = (
                    line.upper() != line
                    and bool(re.search(r"(?i)\b(?:the|this|said|in|to|of|under|a|an)$", previous))
                )
                if not wrapped:
                    blocked = region
                    inner = None
                continue

            if _QUOTED.match(line):
                quoted = True
                quote_end = "”" if line.startswith("“") else '"'
                close_quotes(line, 1)
                qm = re.match(r"""^[“”"'‘’][ \t]*(\d{1,3})""", line)
                if qm and blocked == "footnote":
                    reproduced_until = max(reproduced_until or 0, int(qm.group(1)))
                continue

            m = _HEAD.match(raw.rstrip())
            was_quoted = quoted
            if quoted:
                close_quotes(line)
            if not m:
                continue

            n = int(m.group(1))
            suffix = (m.group(2) or "").upper()
            punct = m.group(3)
            rest = m.group(4).strip()
            if not rest:
                continue

            # A new Act or the body after an arrangement of sections begins at 1.
            if n == 1 and not suffix and last is not None and last >= 1:
                window = _window(lines, i, 4)
                has_name = bool(re.search(r"(?i)\bthis[ \t]+\w+[ \t,]+(?:may|shall)[ \t]+be[ \t]+(?:called|cited)\b", window))
                if has_name and not was_quoted:
                    previous_is_body = any(
                        re.search(r"(?i)\b(?:may|shall)[ \t]+be[ \t]+(?:called|cited)\b", h["window"])
                        for h in found[:1]
                    )
                    if not previous_is_body and blocked in (None, "footnote"):
                        found = []
                        last = None
                        last_suffix = ""
                        blocked = None
                        inner = None
                    elif previous_is_body:
                        break

            if last is None:
                if n != 1 or suffix:
                    # Recover extracts whose first pages are absent only when three
                    # consecutive headings establish the sequence.
                    if punct == "." and n > 1 and not suffix and _starts_like_section(rest):
                        recovered: list[int] = [n]
                        for later in lines[i + 1:i + 100]:
                            h = _HEAD.match(later.rstrip())
                            if h and h.group(3) in (".", ",") and not h.group(2):
                                k = int(h.group(1))
                                if k == recovered[-1] + 1:
                                    recovered.append(k)
                                    if len(recovered) == 3:
                                        break
                                elif k <= recovered[-1]:
                                    break
                        if len(recovered) < 3:
                            continue
                    else:
                        continue
            else:
                sequential = (n == last + 1 and not suffix) or (
                    bool(suffix) and n == last and suffix > last_suffix and (
                        (not last_suffix and suffix == "A") or
                        (bool(last_suffix) and len(suffix) == len(last_suffix)
                         and ord(suffix[-1]) == ord(last_suffix[-1]) + 1)
                    )
                )
                if (
                    not sequential
                    and not suffix
                    and 1 < n - last <= 3
                    and blocked in (None, "footnote")
                    and not was_quoted
                    and _starts_like_section(rest)
                    and not _TABLE_ROW.search(rest)
                    and _resumes_sequence(lines, i, n, rest)
                ):
                    sequential = True
                if not sequential:
                    after_footnote = (
                        blocked == "footnote"
                        and not suffix
                        and reproduced_until is not None
                        and n == reproduced_until + 1
                        and n > last + 1
                    )
                    if after_footnote and not was_quoted:
                        pass
                    else:
                        # A restarted numbered list inside a section is a table or
                        # list. Its later numbers must not become Act sections.
                        if not suffix and n <= last and n == 1:
                            if blocked is None:
                                blocked = "list"
                                inner = 1
                                continue
                        if blocked is not None and not suffix:
                            if inner is None or n == inner + 1:
                                inner = n
                        continue
            if last is not None and blocked is not None and inner is not None and n == inner + 1:
                ambiguous_inner = True
            else:
                ambiguous_inner = False

            window = _window(lines, i, 3)
            if not _starts_like_section(rest):
                # Period headings are sometimes OCR'd in lowercase. Keep them only
                # when they clearly form a section.
                if punct == "," or not rest or not rest[0].isalpha() or not _OPERATIVE.search(window):
                    continue

            if _footnote_line(rest):
                continue
            if _ADDRESSEE.search(rest) and not _DELIMITER.search(window[:160]):
                continue
            if punct == "," and not _comma_is_section(raw, rest, window):
                continue
            if punct == "." and _TABLE_ROW.search(rest) and not _OWN.match(rest):
                # Keep ordinary legal provisions that mention money.
                if "|" in rest or not _strong(rest, window) and not (
                    _DELIMITER.search(window[:160]) and _OPERATIVE.search(window)
                ):
                    continue

            strong = _strong(rest, window)
            if was_quoted:
                # OCR sometimes leaves a quoted amendment unclosed. Only a heading
                # written as the amending Act's own clause can leave that block.
                if not (_OWN.match(rest) and n == (last or 0) + 1):
                    continue

            if blocked is not None and last is not None:
                schedule_block = blocked in {
                    "schedule", "schedules", "annexure", "annexures", "annex",
                    "appendix", "appendices", "form", "notification",
                }
                resume = strong
                if schedule_block and ambiguous_inner:
                    # Schedule clauses often look exactly like sections, including
                    # titles, subsections and a final repeal. Only an amendment
                    # clause of the outer Act resumes after an inserted schedule.
                    resume = bool(re.match(
                        r"(?i)^(?:amendments?|substitutions?|insertions?|additions?|omissions?|deletions?)\b",
                        rest,
                    ) and re.search(r"(?i)\b(?:said|principal)[ \t]+(?:act|ordinance|code|regulation)\b|\b(?:act|ordinance)[ \t]+[IVXL0-9]+", window))
                if not resume and not ambiguous_inner and blocked == "list":
                    resume = bool(_DELIMITER.search(window[:200]) and _OPERATIVE.search(window))
                if not resume and blocked == "footnote" and reproduced_until is not None:
                    resume = n == reproduced_until + 1
                if not resume and blocked == "footnote" and not was_quoted and n == last + 1:
                    resume = bool(
                        re.search(r"[.:][ \t]*[-–—]|\.[ \t]*\(1\)", window[:200])
                        or (_OWN.match(rest))
                    )
                if not resume and not ambiguous_inner and inner is not None and blocked != "footnote":
                    # The inner numbering has diverged; a clearly titled section can resume.
                    resume = bool(
                        re.search(r"[.:][ \t]*[-–—]", window[:200])
                        and _OPERATIVE.search(window)
                        and not _TABLE_ROW.search(rest)
                    )
                if not resume:
                    if not suffix:
                        inner = n if (inner is None or n == inner + 1) else inner
                    continue

            comma_pos = -1
            if punct == ",":
                prefix_end = raw.find(",")
                comma_pos = prefix_end
            found.append({
                "number": str(n) + (f"-{suffix}" if suffix else ""),
                "line": i if inserted < 0 or i < inserted else i - 1,
                "synthetic": i == inserted,
                "punct": punct,
                "text": lettered_originals.get(i, line),
                "window": window,
                "comma": comma_pos,
            })
            last = n
            last_suffix = suffix
            blocked = None
            inner = None
            quoted = False
        finally:
            if _excluded is not None:
                current = lines[i].strip()
                original_index = i if inserted < 0 or i < inserted else i - 1
                is_comma = bool(re.match(
                    r"""^[“”"'‘’]?[ \t]*[1-9]\d{0,2}(?:[-–][A-Z]{1,2})?[ \t]*,""", current
                ))
                if is_comma and len(found) == before_count and i != inserted:
                    cm = re.match(r"""^[“”"'‘’]?[ \t]*[1-9]\d{0,2}(?:[-–][A-Z]{1,2})?[ \t]*,[ \t]*(.*)$""", current)
                    rest_text = cm.group(1) if cm else ""
                    if (
                        before_blocked
                        or before_quoted
                        or _QUOTED.match(current)
                        or _footnote_line(rest_text)
                        or _ADDRESSEE.search(rest_text)
                        or "|" in rest_text
                    ):
                        _excluded.add(original_index)

    return found


def comma_heading_lines(text: Optional[str]) -> set[int]:
    return {
        h["line"]
        for h in source_section_headings(text)
        if h["punct"] == "," and not h["synthetic"]
    }


def rewrite_comma_headings(text: str) -> tuple[str, list[str]]:
    """Return text with accepted comma headings written as period headings."""
    if not text or "," not in text:
        return text, []
    chosen = comma_heading_lines(text)
    if not chosen:
        return text, []
    normalized = text.replace("\f", "\n").replace("\r", "\n").replace("\xa0", " ")
    lines = normalized.split("\n")
    changed: list[str] = []
    for idx in sorted(chosen):
        line = lines[idx]
        m = _HEAD.match(line.rstrip())
        if not m:
            continue
        # The number is the first comma-bearing section token after any bracket.
        pos = line.find(",")
        if pos < 0:
            continue
        lines[idx] = line[:pos] + "." + line[pos + 1:]
        if not line[pos + 1:pos + 2].isspace():
            lines[idx] = line[:pos] + ". " + line[pos + 1:]
        changed.append(str(m.group(1)) + (f"-{m.group(2)}" if m.group(2) else ""))
    return "\n".join(lines), changed


def _canonical(label: Any) -> str:
    s = str(label or "").strip()
    s = re.sub(r"(?i)^(?:section|sec\.?|article|art\.)[ \t]*", "", s)
    m = re.fullmatch(r"(\d{1,4})(?:[ \t]*[-–]?[ \t]*([A-Za-z]{1,3}))?[.]?", s)
    if not m:
        return ""
    return str(int(m.group(1))) + (f"-{m.group(2).upper()}" if m.group(2) else "")


def _words(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", (text or "").lower()))


def separate_section_problems(sections: Sequence[Any], source_text: Optional[str]) -> list[str]:
    """Hold when a source heading is absent or stored inside another section."""
    if not source_text or not sections:
        return []
    headings = source_section_headings(source_text)
    if not headings:
        return []

    stored: set[str] = set()
    bodies: list[tuple[str, str]] = []
    for s in sections:
        label = str((s.get("section_number") if isinstance(s, dict) else s) or "").strip()
        body = str((s.get("section_text") if isinstance(s, dict) else "") or "")
        key = _canonical(label)
        if key:
            stored.add(key)
        rng = re.fullmatch(r"(\d{1,3})[ \t]*[-–][ \t]*(\d{1,3})", label)
        if rng and int(rng.group(1)) < int(rng.group(2)) and int(rng.group(2)) - int(rng.group(1)) < 100:
            stored.update(str(k) for k in range(int(rng.group(1)), int(rng.group(2)) + 1))
        bodies.append((label, _words(body)))

    problems: list[str] = []
    for h in headings:
        number = h["number"]
        if number in stored:
            continue
        # The first words after the heading identify the same text inside a
        # neighbouring stored section, regardless of spaces and line breaks.
        content = re.sub(r"^.*?[1-9]\d{0,2}(?:[-–][A-Z]{1,2})?\s*[.,]\s*", "", h["window"], count=1)
        words = _words(content).split()
        container = ""
        if words:
            probe = " ".join(words[:6])
            for label, body in bodies:
                if probe and f" {probe} " in f" {body} ":
                    container = label
                    break
        if container:
            problems.append(f"{number} (inside section {container})")
        else:
            problems.append(f"{number} (missing)")

    if not problems:
        return []
    shown = ", ".join(problems[:30])
    if len(problems) > 30:
        shown += f", and {len(problems) - 30} more"
    return [f"source_section_not_separate: {shown}"]


def lettered_section_gaps(
    sections: Sequence[Any],
    source_text: Optional[str],
    prior_sections: Optional[Sequence[Any]] = None,
) -> list[str]:
    """Lettered sections absent as their own full label.

    5-A and 5A are equivalent. A stored section 5, or 5-B, does not account for
    5-A. Only lettered headings identified as this Act's own sections are used.
    """
    have: set[str] = set()
    for s in sections or []:
        value = s.get("section_number") if isinstance(s, dict) else s
        label = _canonical(value)
        if label:
            have.add(label)

    required: list[str] = []
    for h in source_section_headings(source_text) if source_text else []:
        label = _canonical(h["number"])
        if "-" in label and label not in required:
            m = _HEAD.match(
                re.sub(r"^[ ]*", "", h["text"])
            )
            rest = h["text"]
            # Do not hold on an inserted section that the source itself marks
            # only as omitted or repealed.
            if re.search(
                r"(?i)^.*?[0-9][ ]*[-–—]?[ ]*[A-Z]{1,2}[ ]*[.,:)]?[ ]*"
                r"[\[ ]*(?:omitted|repealed|deleted|\*+)",
                rest,
            ):
                continue
            required.append(label)

    for s in prior_sections or []:
        from scraper.statute_quality.promotion_guards import _is_distribution_section
        if _is_distribution_section(s):
            continue
        value = s.get("section_number") if isinstance(s, dict) else s
        label = _canonical(value)
        if "-" in label and label not in required:
            required.append(label)

    return [label for label in required if label not in have]


def excluded_comma_lines(text: str) -> set[int]:
    """Comma entries in schedules, tables, quotes, footnotes or distribution lists.

    Uses the same document scan as the new splitter and the promotion guard.
    Lines whose sequence could not be established retain the older splitter's
    treatment.
    """
    excluded: set[int] = set()
    if not text:
        return excluded
    headings = source_section_headings(text, excluded)
    lines = text.replace("\f", "\n").replace("\r", "\n").replace("\xa0", " ").split("\n")
    start = _body_start(lines)
    for i in range(start):
        m = _HEAD.match(lines[i].rstrip())
        if m and m.group(3) == "," and _ADDRESSEE.search(m.group(4).strip()):
            excluded.add(i)
    # Preserve the older splitter's treatment when a clearly titled heading
    # continues the two immediately preceding headings and no schedule, table,
    # footnote or distribution block explains it. A long consolidated Act can
    # lose the new reader's sequence without entering such a block.
    explicit = None
    ended = False
    previous: list[int] = []
    for i in range(start, len(lines)):
        line = lines[i].strip()
        kind = _region(line)
        if kind:
            explicit = kind
        if _REPRODUCED.search(line):
            explicit = "footnote"
        if _DIST.match(line):
            ended = True
        if _QUOTED.match(line):
            previous = []
            continue
        h = _HEAD.match(lines[i].rstrip())
        if not h or h.group(2):
            continue
        n = int(h.group(1))
        rest = h.group(4).strip()
        if (
            i in excluded
            and h.group(3) == ","
            and not explicit
            and not ended
            and previous[-2:] == [n - 2, n - 1]
            and _starts_like_section(rest)
            and re.match(r"[^.:]{2,100}[.:][ \t]*[-–—]", rest)
            and not _footnote_line(rest)
            and not _ADDRESSEE.search(rest)
            and "|" not in rest
        ):
            excluded.remove(i)
        if explicit == "footnote" and not _footnote_line(rest) and previous and n == previous[-1] + 1 and _DELIMITER.search(rest[:120]):
            explicit = None
        previous.append(n)

    excluded.difference_update(h["line"] for h in headings if not h["synthetic"])
    return excluded
