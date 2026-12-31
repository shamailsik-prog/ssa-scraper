"""Hold a statute whose final section differs from the final section of its source.

Removing the last section leaves no gap in the numbering. The AJK amendment Act 34 of 2017 lost its
final section 4, and the Sindh Private Security Act 2026 lost section 26. Compare the
last stored section with the last heading in the source body and, when present, with
the last entry of the arrangement-of-sections table.
"""

from __future__ import annotations

import re
from typing import Any, Optional, Sequence

_CONTENTS = re.compile(
    r"(?im)^[ \t]*(?:C[ \t]*O[ \t]*N[ \t]*T[ \t]*E[ \t]*N[ \t]*T[ \t]*S|"
    r"TABLE[ \t]+OF[ \t]+CONTENTS|ARRANGEMENT[ \t]+OF[ \t]+(?:SECTIONS|ARTICLES|CLAUSES)|"
    r"SECTIONS|INDEX)[ \t]*:?[ \t]*$"
)
_ENACT = re.compile(
    r"(?i)(?:hereby[ \t]+enacted|it[ \t]+is[ \t]+enacted|"
    r"pleased[ \t]+to[ \t]+make[ \t]+and[ \t]+promulgate|"
    r"is[ \t]+hereby[ \t]+promulgated|promulgate[sd]?[ \t]+the[ \t]+following)"
)
_HEAD = re.compile(
    r"^[ \t]*(?:\d{1,3}[ \t]*\[[ \t]*|[lI][ \t]*\[[ \t]*|\[[ \t]*)*"
    r"(?:(?:Section|Article|Sec\.)[ \t]+(?=\d))?"
    r"(\d{1,4})(?:[ \t]?[-–]?[ \t]?([A-Z]{1,2}))?[ \t]*"
    r"(?:\.|\.(?=\()|[-–](?=\s*[A-Z]))[ \t]*"
    r"(?=$|\d{1,3}\s*\[|[A-Z\[(“\"'‘*_])"
)
# A contents entry can omit the dot: "12 Repeal".
_TOC_HEAD = re.compile(
    r"^[ \t]*(?:\d{1,3}[ \t]*\[[ \t]*|\[[ \t]*)*"
    r"(\d{1,4})(?:[-–]?([A-Z]{1,2}))?[ \t]*(?:\.|[-–]|(?=[ \t]+[A-Z\[]))[ \t]*"
    r"(?=[A-Z\[(“\"])"
)
_SCHEDULE = re.compile(
    r"(?i)^[ \t]*(?:\[?[ \t]*\d{0,3}\[?[ \t]*)?(?:"
    r"(?:the[ \t]+)?(?:(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)[ \t]+)?"
    r"(?:schedule|schedules|annexure|annex|appendix|form)(?:[ \t]*[-–:]?[ \t]*(?:[IVX]+|\d+|[A-Z]))?"
    r")[ \t]*[.:\]]?[ \t]*$"
)
_END = re.compile(
    r"(?im)^[ \t]*(?:by[ \t]+order[ \t]+of\b|"
    r"(?:a[ \t]+)?cop(?:y|ies)[ \t]+(?:is[ \t]+|are[ \t]+)?forwarded\b|"
    r"statement[ \t]+of[ \t]+objects[ \t]+and[ \t]+reasons\b)"
)
_LABEL = re.compile(r"^\s*(\d{1,4})(?:\s*[-–]?\s*([A-Za-z]{1,2}))?\s*\.?\s*$")


_START = re.compile(r"^[ \t]*(?:[0-9\[lI]|Section[ \t]|Article[ \t]|Sec\.)")
_OMITTED_TOC = re.compile(r"^[ \t]*\*+[ \t]*(\d{1,4})(?:[-–]?([A-Z]{1,2}))?[ \t]*\.?[ \t]*$")


def _key(n: int, suffix: str = "") -> tuple[int, str]:
    return n, suffix.upper()


def _fmt(k: tuple[int, str]) -> str:
    return f"{k[0]}{k[1]}"


def _parse_label(label: Any) -> Optional[tuple[int, str]]:
    m = _LABEL.match(str(label or ""))
    if not m:
        return None
    n = int(m.group(1))
    if n <= 0 or 1800 <= n <= 2100:
        return None
    return _key(n, m.group(2) or "")


def _step(prev: Optional[tuple[int, str]], cur: tuple[int, str], label: str) -> bool:
    if prev is None:
        return cur[0] <= 2
    if cur[0] == prev[0]:
        return cur[1] > prev[1]
    if cur[0] < prev[0]:
        return False
    # Omitted source sections can leave a small jump. Do not jump into an amended
    # Act's quoted section numbers.
    return cur[0] - prev[0] <= 3


def _is_schedule(line: str) -> bool:
    if len(line) > 100:
        return False
    low = line.lower()
    return ("schedule" in low or "annex" in low or "appendix" in low or "form" in low) and bool(_SCHEDULE.match(line))


_LOWER_HEAD = re.compile(r"^(\d{1,4})(?:[-–]?([A-Z]{1,2}))?\.[ \t]*[a-z]")
_MARGIN = re.compile(
    r"^([A-Z][A-Za-z,'()/& .:_=-]{1,70}?)[ \t]+(\d{1,3})(?:[-–]([A-Z]{1,2}))?[ \t]*[.:][ \t]*(?=[A-Z(\"“])"
)


def _alternate_heading(line: str, last: Optional[tuple[int, str]]) -> Optional[tuple[int, str]]:
    """Recognise only the immediately following section in OCR or margin layouts."""
    if last is None:
        return None
    m = _LOWER_HEAD.match(line)
    if m:
        cur = _key(int(m.group(1)), m.group(2) or "")
        if cur[0] == last[0] + 1:
            return cur
    bare = re.match(r"^(\d{1,3})(?:[-–]([A-Z]{1,2}))? +([A-Z][a-z].*)$", line)
    if bare:
        cur = _key(int(bare.group(1)), bare.group(2) or "")
        rest = bare.group(3)
        if cur[0] == last[0] + 1 and not re.match(
            r"(?:Rs|Rupees|Years?|Months?|Days?|Percent|January|February|March|April|May|June|July|August|September|October|November|December|Page)\b", rest
        ):
            if re.search(r"(?:[.:+]\s*[-–—]|[.:]\s*$|\bshall\b|\bmay\b)", rest, re.I):
                return cur
    if line and not line[0].isdigit():
        cleaned = line.lstrip("|!.:_=- ")
        m2 = _MARGIN.match(cleaned)
        if m2:
            prefix = m2.group(1).strip(" .:_=-")
            if re.search(r"(?i)\b(?:sections?|sec|articles?|rules?|clauses?|acts?|ordinance|order|no|number|chapter|part|schedule|year|in|to|under|by)$", prefix):
                return None
            cur = _key(int(m2.group(2)), m2.group(3) or "")
            if cur[0] == last[0] + 1:
                return cur
    return None


def _last_heading(
    text: str,
    *,
    contents: bool = False,
    initial: Optional[tuple[int, str]] = None,
) -> Optional[tuple[int, str]]:
    last: Optional[tuple[int, str]] = initial
    lines = text.splitlines()
    contents_ended = False
    pattern = _TOC_HEAD if contents else _HEAD
    for index, line in enumerate(lines):
        line = " ".join(line.split())
        if not line:
            continue
        if contents:
            omitted = _OMITTED_TOC.match(line)
            if omitted:
                cur = _key(int(omitted.group(1)), omitted.group(2) or "")
                if cur[0] > 0 and not 1800 <= cur[0] <= 2100 and last is not None:
                    if cur > last:
                        last = cur
                continue
        if not contents and last is not None and _END.match(line):
            break
        if not contents and last is not None and _is_schedule(line):
            # A reference wrapped onto its own line ("the Schedule.") is not the
            # beginning of a schedule. Continue only if the next section follows.
            letters = "".join(ch for ch in line if ch.isalpha())
            if letters.isupper():
                break
            continues = False
            for following in lines[index + 1:index + 31]:
                following = " ".join(following.split())
                if not following:
                    continue
                h = _HEAD.match(following)
                alt = _alternate_heading(following, last)
                if alt is not None:
                    continues = True
                    break
                if h:
                    nxt = _key(int(h.group(1)), h.group(2) or "")
                    continues = nxt > last and nxt[0] - last[0] <= 2
                    break
            if not continues:
                break
        if contents and _is_schedule(line):
            continue
        m = pattern.match(line) if _START.match(line) else None
        alternate = None if contents else _alternate_heading(line, last)
        if alternate is not None:
            last = alternate
            continue
        if not m:
            continue
        n = int(m.group(1))
        if n == 0 or 1800 <= n <= 2100:
            continue
        cur = _key(n, m.group(2) or "")
        if last is None:
            if cur[0] == 1:
                last = cur
            continue
        if contents and cur == (1, "") and last[0] >= 3:
            for later in lines[index + 1:index + 16]:
                h = _TOC_HEAD.match(" ".join(later.split()))
                if h:
                    if int(h.group(1)) == 2:
                        contents_ended = True
                    break
            if contents_ended:
                break
        if not contents and cur == (1, "") and last[0] >= 2:
            # Another Act begins only if this is a new short-title section. Ignore
            # numbered lists that restart inside a section.
            if re.search(r"(?i)short[ \t]+title|this[ \t]+(?:act|ordinance)[ \t]+(?:may|shall)[ \t]+be[ \t]+called", line):
                break
            continue
        if _step(last, cur, line):
            last = cur
        elif cur[0] > last[0] + 3:
            # A long run of repealed sections may be absent. Accept a larger jump
            # only when the next heading confirms the new sequence.
            following: list[tuple[int, str]] = []
            for later in lines[index + 1:index + 121]:
                later = " ".join(later.split())
                if not contents and ((_is_schedule(later) and later.upper() == later) or _END.match(later)):
                    break
                h = pattern.match(later) if _START.match(later) else None
                if h:
                    following.append(_key(int(h.group(1)), h.group(2) or ""))
                    if len(following) >= 2:
                        break
            digits = m.group(1)
            prefixed = None
            for cut in (1, 2):
                if len(digits) > cut and int(digits[:cut]) > 0:
                    candidate = _key(int(digits[cut:]), cur[1])
                    if candidate[0] == last[0] + 1:
                        prefixed = candidate
                        break
            literal = bool(following and cur[0] < 1000 and following[0][0] in (cur[0], cur[0] + 1)
                           and following[0] > cur)
            if literal and not (prefixed and following and following[0][0] != cur[0] + 1):
                # The following heading confirms the literal numbering.
                last = cur
            elif prefixed:
                supported = False
                for f in following[:1]:
                    fs = str(f[0])
                    if f[0] == prefixed[0] + 1:
                        supported = True
                    for cut in (1, 2):
                        if len(fs) > cut and int(fs[cut:]) == prefixed[0] + 1:
                            supported = True
                if supported or cur[0] >= 1000:
                    last = prefixed

    # A leading portion of the source may have lost section 1. Recover a sequence
    # starting later only when three consecutive headings establish it.
    if last is None and not contents:
        heads = []
        for line in lines:
            if not _START.match(line):
                continue
            m = pattern.match(line)
            if not m:
                continue
            n = int(m.group(1))
            if n and not 1800 <= n <= 2100:
                heads.append((_key(n, m.group(2) or ""), line))
        for i in range(len(heads) - 2):
            a, b, c = heads[i][0], heads[i + 1][0], heads[i + 2][0]
            if b[0] == a[0] + 1 and c[0] == b[0] + 1:
                last = c
                for cur, _ in heads[i + 3:]:
                    if _step(last, cur, ""):
                        last = cur
                break
    return last


def _split_contents(text: str) -> tuple[str, str]:
    m = None
    for candidate in _CONTENTS.finditer(text[:20000]):
        m = candidate
        break
    enact = None
    if m:
        enact = _ENACT.search(text, m.end())
    else:
        enact = _ENACT.search(text)

    if m:
        after = text[m.end():]
        if enact and enact.start() - m.end() < 100000:
            return text[m.end():enact.start()], text[enact.end():]
        # No enactment formula: the body begins when section 1 repeats.
        seen = False
        pos = 0
        for line in after.splitlines(keepends=True):
            h = _TOC_HEAD.match(line)
            if h and int(h.group(1)) == 1 and not h.group(2):
                if seen:
                    return after[:pos], after[pos:]
                seen = True
            pos += len(line)
        return "", text

    if enact:
        prefix = text[:enact.start()]
        # Some documents print an arrangement table without a heading before the preamble.
        toc = []
        for line in prefix.splitlines():
            h = _TOC_HEAD.match(line)
            if h and not 1800 <= int(h.group(1)) <= 2100:
                toc.append(int(h.group(1)))
        if len(toc) >= 3 and toc[0] == 1 and toc[1:3] == [2, 3]:
            return prefix, text[enact.end():]
    return "", text


def source_final_sections(source_text: Optional[str]) -> dict[str, Optional[str]]:
    text = (source_text or "").replace("\f", "\n").replace("\u00ad", "")
    if not text.strip():
        return {"body": None, "contents": None}
    contents, body = _split_contents(text)
    b = _last_heading(body)
    c = _last_heading(contents, contents=True) if contents else None
    return {"body": _fmt(b) if b else None, "contents": _fmt(c) if c else None}


def stored_final_section(sections: Sequence[Any]) -> Optional[str]:
    from scraper.statute_quality.promotion_guards import _is_distribution_section, _is_schedule_label, _section_label

    last: Optional[tuple[int, str]] = None
    for s in sections or []:
        label = _section_label(s)
        if _is_schedule_label(label):
            if last is not None:
                break
            continue
        if _is_distribution_section(s):
            continue
        rng = re.match(r"^\s*(\d{1,3})\s*[-–]\s*(\d{1,3})\s*$", label)
        k = _parse_label(rng.group(2) if rng and int(rng.group(1)) < int(rng.group(2)) else label)
        if k is not None and (last is None or k > last):
            last = k
    return _fmt(last) if last is not None else None


def final_section_problems(sections: Sequence[Any], source_text: Optional[str]) -> list[str]:
    if not source_text or not sections:
        return []
    stored = stored_final_section(sections)
    if stored is None:
        return []
    src = source_final_sections(source_text)
    if all(v is None or v == stored for v in src.values()):
        return []

    # Later sections can remain inside an earlier row when the splitter missed
    # their headings. Read the preserved content with the same heading rules.
    from scraper.statute_quality.promotion_guards import _is_schedule_label, _section_body, _section_label

    stored_key = _parse_label(stored)
    parts: list[str] = []
    for section in sections:
        label = _section_label(section)
        if _is_schedule_label(label) and parts:
            break
        parts.append(_section_body(section))
    preserved: Optional[tuple[int, str]] = None
    if stored_key is not None:
        joined = "\n".join(parts)
        preserved = _last_heading(joined.replace("\f", "\n"))

    problems = []
    for kind, label in (("body", "source text"), ("contents", "arrangement of sections")):
        expected = src[kind]
        if expected is None or expected == stored:
            continue
        expected_key = _parse_label(expected)
        if (
            stored_key is not None
            and preserved is not None
            and expected_key is not None
            and stored_key < expected_key
            and (preserved == expected_key or (kind == "body" and preserved > expected_key))
        ):
            continue
        # Consolidated Acts can add sections after the original contents table.
        # When the source body itself ends at the stored section, that later
        # section is not missing.
        if (
            kind == "contents"
            and src["body"] == stored
            and stored_key is not None
            and expected_key is not None
            and expected_key < stored_key
        ):
            continue
        # The body reader can stop early on unusual OCR. If the arrangement table
        # and the stored data agree and the body reading is earlier, do not flag
        # that incomplete reading.
        if (
            kind == "body"
            and src["contents"] == stored
            and stored_key is not None
            and expected_key is not None
            and expected_key < stored_key
        ):
            continue
        problems.append(
            f"final_section_mismatch: last stored section {stored}; last section in {label} {expected}"
        )
    return problems
