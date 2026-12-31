"""Hold a statute whose final operative section is missing from storage.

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


def final_section_differences(sections: Sequence[Any], source_text: Optional[str]) -> list[str]:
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


_FINAL_BOUNDARY = re.compile(
    r"(?i)^\s*(?:\d{1,2}\s*\[\s*)?(?:"
    r"(?:the\s+)?(?:(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)\s+)?"
    r"(?:schedules?|annexures?|annex|appendix|appendices|forms?|table)"
    r"(?:\s*[-–:]?\s*(?:[\"“']?[A-Z0-9]{1,4}[\"”']?))?"
    r")\s*(?:$|[.:\]—–-]\s*$|[(\[])"
)
_NEXT_ACT = re.compile(
    r"(?i)\b(?:hereby\s+enacted|enacted\s+as\s+follows|pleased\s+to\s+make\s+and\s+promulgate)\b"
    r"|^\s*(?:act|ordinance)\s+no\.?\s+[ivxlcdm\d]+\s+of\s+\d{4}\s*$"
)
_INACTIVE = re.compile(
    r"(?i)^\s*(?:\d{0,3}\s*\[\s*)*(?:"
    r"[\[\]()*_\s.\-–—]*$"
    r"|(?:\[[^\]]{0,100}\]\s*)?(?:repealed|omitted|deleted|rep\.|omitted\s+by|repealed\s+by)\b"
    r")"
)


def _sequence_final_section_problems(sections: Sequence[Any], source_text: Optional[str]) -> list[str]:
    """Hold only for a clear operative final heading of this Act that is not stored."""
    if not source_text or not sections:
        return []
    from scraper.statute_quality.section_sequence import source_section_headings, _canonical

    stored = stored_final_section(sections)
    if stored is None:
        return []
    stored_key = _parse_label(stored)
    headings = source_section_headings(source_text)
    if stored_key is None or len(headings) < 2:
        return []
    first, previous, last = headings[0], headings[-2], headings[-1]
    if last.get("synthetic") or previous.get("synthetic"):
        return []
    # The sequence must begin with this Act's own short-title provision.
    if first["number"] != "1" or not re.search(
        r"(?i)\b(?:may|shall)\s+be\s+(?:called|cited)\b|\bshort\s+title\b", first["window"]
    ):
        return []
    expected = _parse_label(last["number"].replace("-", ""))
    prev_key = _parse_label(previous["number"].replace("-", ""))
    if expected is None or prev_key is None or expected <= stored_key:
        return []

    lines = source_text.replace("\f", "\n").replace("\r", "\n").replace("\xa0", " ").split("\n")
    index = last["line"]
    prev_index = previous["line"]
    if index >= len(lines) or lines[index].strip() != last["text"].strip():
        found = next(
            (i for i in range(max(0, index - 2), min(len(lines), index + 3))
             if lines[i].strip() == last["text"].strip()),
            None,
        )
        if found is None:
            return []
        index = found

    # Any intervening schedule, form, distribution block or new Act means the
    # later numbering is not a clear continuation of this Act.
    for raw in lines[prev_index + 1:index]:
        line = " ".join(raw.split())
        if not line:
            continue
        boundary = _FINAL_BOUNDARY.match(line)
        if boundary and len(line) <= 100 and line.lstrip("0123456789[ ")[:1].isupper():
            return []
        if _END.match(line) or _NEXT_ACT.search(line):
            return []

    text = " ".join(last["text"].split())
    if re.match(r"""^[\s]*[“”"'‘’]""", text):
        return []
    m = re.match(
        r"^(?:(?:\*|\d{1,2})\s*\[\s*[“\"]?(?=\d)|\[(?=\d))?"
        r"[1-9]\d{0,2}(?:[-–][A-Z]{1,2})?\s*[.,]\s*(.*)$",
        text,
    )
    if not m:
        from scraper.statute_quality.section_sequence import _normalize_lettered_lines
        normalized, changed_lines = _normalize_lettered_lines([text])
        if not expected[1] or not changed_lines:
            return []
        m = re.search(r"[0-9]-[A-Z]{1,2}[.,][ ]*(.*)$", normalized[0].strip())
        if not m:
            return []
    rest = m.group(1).strip()
    if _INACTIVE.match(rest):
        return []
    if re.match(r"[“\"‘]", rest) and re.match(r"[“\"‘]\s*\d", rest):
        return []
    collected = [rest]
    for raw in lines[index + 1:index + 8]:
        line = " ".join(raw.split())
        if not line:
            continue
        if _FINAL_BOUNDARY.match(line) or _END.match(line) or re.match(r"(?i)^sd\s*/-", line):
            break
        collected.append(line)
        if len(collected) >= 4:
            break
    content = " ".join(collected)
    content = re.sub(r"(?<=[A-Za-z])\d{1,3}(?=\W|$)", "", content)
    words = re.findall(r"[a-z]+", content.lower())
    if len(words) < 8:
        return []
    if not re.search(
        r"(?i)\b(?:shall|may|is\s+hereby|are\s+hereby|means|hereby\s+repealed|"
        r"shall\s+stand|the\s+following|is\s+substituted|are\s+substituted)\b",
        content,
    ):
        return []
    if re.search(
        r"(?i)\b(?:subs?|ins|rep)\.\s+by\b|\bibid\b|\bsee\s+gazette\b",
        rest,
    ):
        return []
    # A heading needs a title separated from its text, a first subsection, or an
    # operative opening. Bare numbered items are not sufficient.
    titled = bool(re.search(
        r"^(?:\(?1\)?\s*[).]?\s*)?[A-Z(“\"][^|]{0,180}?"
        r"(?:[.:]\s*[-–—]+|_{2,}|—|–|--|:\s*|\.\s*(?=(?:\d{0,2}\[)?\(?[A-Z1]))",
        content[:240],
    ))
    direct = bool(re.match(
        r"^(?:\(?1\)\s*)?(?:The|This|Notwithstanding|No|Every|Whoever|Any|In|"
        r"Government|If|All|Nothing|Where|When|Subject)\b",
        rest,
    )) or rest.startswith("(1)")
    if not (titled or direct):
        return []
    if "|" in text or re.search(r"\.{4,}\s*\d+\s*$", text):
        return []

    # Confirm that storage contains the preceding section of the same sequence,
    # either immediately or through omitted/repealed intervening sections.
    stored_numbers: set[str] = set()
    stored_parts: list[str] = []
    for s in sections:
        if not isinstance(s, dict):
            continue
        label = _canonical(s.get("section_number"))
        if label:
            stored_numbers.add(label.replace("-", ""))
        rng = re.fullmatch(r"(\d{1,3})\s*[-–]\s*(\d{1,3})", str(s.get("section_number") or ""))
        if rng and 0 < int(rng.group(2)) - int(rng.group(1)) < 100:
            stored_numbers.update(str(n) for n in range(int(rng.group(1)), int(rng.group(2)) + 1))
        stored_parts.append(
            str(s.get("section_title") or "") + "\n" + str(s.get("section_text") or "")
        )
    expected_label = _fmt(expected)
    if expected_label in stored_numbers:
        return []
    if _fmt(prev_key) not in stored_numbers and _fmt(prev_key) != stored:
        # The stored ending must still be part of the source sequence.
        if stored not in {h["number"].replace("-", "") for h in headings}:
            return []

    joined = " ".join(re.findall(r"[a-z]+", "\n".join(stored_parts).lower()))
    compact = joined.replace(" ", "")
    probe = words[: min(12, len(words))]
    # The final section may have been stored inside the preceding section or
    # under another label. Compare its content everywhere in storage.
    grams = [tuple(words[i:i + 4]) for i in range(max(1, len(words) - 3))]
    sw = joined.split()
    stored4 = {tuple(sw[i:i + 4]) for i in range(len(sw) - 3)}
    if grams and sum(g in stored4 for g in grams) / len(grams) >= 0.25:
        return []
    if "".join(probe) and "".join(probe) in compact:
        return []
    number_pattern = re.compile(
        r"(?m)^\s*" + str(expected[0])
        + (r"\s*[-–]?\s*" + re.escape(expected[1]) if expected[1] else "")
        + r"\s*[.,]\s+\S"
    )
    for s in sections:
        if isinstance(s, dict):
            body = str(s.get("section_text") or "")
            for hit in number_pattern.finditer(body):
                tail = re.findall(r"[a-z]+", body[hit.end():hit.end() + 200].lower())
                if tail[:2] == words[:2]:
                    return []
    return [
        f"final_section_mismatch: last stored section {stored}; "
        f"last section in source text {expected_label}"
    ]


_LOCAL_HEAD = re.compile(
    r"^\s*(?:(?:\d{1,2}|\*)\s*\[\s*(?=\d)|\[(?=\d))?"
    r"([1-9]\d{0,2})(?:[-–]([A-Z]{1,2}))?\s*[.,]\s*(?=[A-Z(\[])(.*)$"
)
_LOCAL_STOP = re.compile(
    r"(?im)^\s*(?:"
    r"\d{0,2}\s*\[\s*(?:THE\s+)?(?:(?:FIRST|SECOND|THIRD|FOURTH|FIFTH)\s+)?(?:SCHEDULE|ANNEXURE|ANNEX|APPENDIX)|"
    r"(?:THE\s+)?(?:(?:FIRST|SECOND|THIRD|FOURTH|FIFTH|SIXTH|SEVENTH|EIGHTH|NINTH|TENTH)\s+)?"
    r"(?:SCHEDULES?|ANNEXURES?|ANNEX|APPENDIX|FORM|TABLE)(?:\b.*)?$|"
    r"(?:Schedule|Annexure|Annex|Appendix|Form)(?:\s*[-–:]?\s*[A-Z0-9]{1,4})?\s*$|"
    r"Sd\s*/-|STATEMENT\s+OF\s+OBJECTS|"
    r"(?:The\s+)?System\s+Analyst\b"
    r")"
)


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z]+", (text or "").lower())


def _local_final_section_problems(sections: Sequence[Any], source_text: str) -> list[str]:
    """Continue from the source heading matching the last stored section.

    The full-document reader can stop early on older or scanned Acts. Anchor on
    the stored ending and accept only consecutive titled operative headings.
    """
    from scraper.statute_quality.section_sequence import _canonical, _region, _DIST, _footnote_line

    stored = stored_final_section(sections)
    stored_key = _parse_label(stored)
    if stored_key is None:
        return []
    dicts = [s for s in sections if isinstance(s, dict)]
    anchor_sections = [s for s in dicts if _parse_label(_canonical(s.get("section_number")).replace("-", "")) == stored_key]
    if not anchor_sections:
        return []
    anchor = anchor_sections[-1]
    anchor_words = set(_tokens(str(anchor.get("section_title") or "") + " " + str(anchor.get("section_text") or ""))[:80])
    all_words = _tokens("\n".join(
        str(s.get("section_title") or "") + "\n" + str(s.get("section_text") or "") for s in dicts
    ))
    all4 = {tuple(all_words[i:i + 4]) for i in range(len(all_words) - 3)}
    compact = "".join(all_words)
    _, body = _split_contents(source_text.replace("\f", "\n").replace("\r", "\n").replace("\xa0", " "))
    lines = body.split("\n")

    def parse(line: str):
        m = _LOCAL_HEAD.match(line)
        if not m:
            return None
        k = _parse_label(m.group(1) + (m.group(2) or ""))
        if k is None:
            return None
        rest = m.group(3)
        # Number followed by a comma and a thousands separator is an amount.
        if re.match(r"^\s*\d+,\d", line):
            return None
        return k, rest

    anchors: list[int] = []
    for i, line in enumerate(lines):
        h = parse(line)
        if not h or h[0] != stored_key:
            continue
        window = " ".join(" ".join(l.split()) for l in lines[i:i + 3] if l.strip())
        ws = _tokens(window)[:12]
        if len(ws) < 8:
            continue
        if sum(w in anchor_words for w in ws) / len(ws) >= 0.75:
            anchors.append(i)
    if not anchors:
        return []

    start = anchors[-1]
    current = stored_key
    candidates: list[tuple[tuple[int, str], str]] = []
    for i in range(start + 1, len(lines)):
        raw = lines[i]
        line = " ".join(raw.split())
        if not line:
            continue
        if _END.match(line) or _DIST.match(line) or _NEXT_ACT.search(line):
            break
        if _LOCAL_STOP.match(line):
            break
        region = _region(line)
        if region:
            break
        if re.match(r"(?i)^(?:\d+\s*)?(?:system\s+analyst|section\s+officer\s*\(legis)", line):
            break
        if re.search(r"(?i)\b(?:may|shall)\s+be\s+(?:called|cited)\b", line) and re.match(r"1\s*[.,]", line):
            break
        # An unclosed quotation may contain sections inserted into another Act.
        h = parse(line)
        if not h:
            continue
        key, rest = h
        if key == current:
            continue
        consecutive = (
            (key[0] == current[0] + 1 and key[1] in ("", "A"))
            or (key[0] == current[0] and key[1] > current[1])
        )
        if not consecutive:
            # A short-title restart or a different numbering sequence ends the Act.
            if re.search(r"(?i)\bshort\s+title\b|\b(?:may|shall)\s+be\s+called\b", rest):
                break
            continue
        if re.search(r"\S\s{8,}\S", raw.strip()) and re.search(r"(?i)\bRs\.?|\bS\.\s*No", raw):
            break
        if "|" in line or _footnote_line(rest):
            break
        if _INACTIVE.match(rest) or re.search(
            r"(?i)\b(?:omitted|repealed|rep\.)\s*by\b|^\s*\d*\s*\[\s*(?:omitted|repealed|\*)",
            rest,
        ):
            current = key
            continue
        following = [rest]
        for later in lines[i + 1:i + 6]:
            t = " ".join(later.split())
            if not t:
                continue
            if parse(t) or _LOCAL_STOP.match(t) or _region(t) or _END.match(t) or _DIST.match(t):
                break
            following.append(t)
            if len(following) >= 3:
                break
        content = " ".join(following)
        # Require a distinct section title followed by operative prose.
        title = re.match(
            r"^[A-Z][A-Za-z0-9 ,.'’()&/\[\]]{1,120}?"
            r"(?:[.,:]\s*[-–—―⸻_]+|[-–—―⸻]{1,3}|:\s*[-–—]*|\.\s*(?=\(1\)))",
            content[:180],
        )
        if not title:
            break
        if not re.search(
            r"(?i)\b(?:shall|may|is\s+hereby|are\s+hereby|hereby\s+repealed|means|"
            r"is\s+substituted|are\s+substituted|stands?\s+repealed)\b",
            content,
        ):
            break
        if re.search(r"(?i)\b(?:ibid|subs\.\s+by|ins\.\s+by|footnote)\b", content):
            break
        words = _tokens(content)
        if len(words) < 8:
            break
        current = key
        candidates.append((key, content))

    for key, content in reversed(candidates):
        words = _tokens(content)
        grams = [tuple(words[i:i + 4]) for i in range(len(words) - 3)]
        if grams and sum(g in all4 for g in grams) / len(grams) >= 0.25:
            continue
        if "".join(words[:8]) in compact:
            continue
        # The body after the title may be stored without the heading.
        body_start = min(len(words) - 1, 3)
        tail = words[body_start:]
        present_words = sum(w in set(all_words) for w in tail) / max(1, len(tail))
        if present_words >= 0.95:
            stored3 = {tuple(all_words[j:j + 3]) for j in range(len(all_words) - 2)}
            tri = [tuple(tail[j:j + 3]) for j in range(len(tail) - 2)]
            if tri and sum(g in stored3 for g in tri) / len(tri) >= 0.5:
                continue
        return [
            f"final_section_mismatch: last stored section {stored}; "
            f"last section in source text {_fmt(key)}"
        ]
    return []


def _final_lettered_label_problem(sections: Sequence[Any], source_text: str) -> list[str]:
    """Hold when a final lettered provision is merged under another label."""
    from scraper.statute_quality.section_sequence import source_section_headings, _canonical

    headings = source_section_headings(source_text)
    if len(headings) < 2 or headings[0]["number"] != "1":
        return []
    last = headings[-1]
    label = _canonical(last["number"])
    if "-" not in label or last.get("synthetic"):
        return []
    labels = {
        _canonical(s.get("section_number"))
        for s in sections if isinstance(s, dict)
    }
    if label in labels or _canonical(headings[-2]["number"]) not in labels:
        return []
    stored = stored_final_section(sections)
    if stored is None:
        return []
    n, suffix = label.split("-", 1)
    m = re.search(
        re.escape(n) + r"[ ]*[-–—]?[ ]*" + re.escape(suffix)
        + r"(?![A-Z])[ ]*[.,:]?[ ]*(.*)", last["window"]
    )
    rest = m.group(1).strip() if m else ""
    words = re.findall(r"[a-z]+", rest.lower())
    if len(words) < 6 or _INACTIVE.match(rest):
        return []
    if not re.search(r"(?i)\b(?:shall|may|is[ ]+hereby|are[ ]+hereby|means)\b", rest):
        return []
    probe = " ".join(words[:6])
    if not any(
        probe in " ".join(re.findall(r"[a-z]+", str(s.get("section_text") or "").lower()))
        for s in sections if isinstance(s, dict)
    ):
        return []
    return [
        f"final_section_mismatch: last stored section {stored}; "
        f"last section in source text {n}{suffix}"
    ]


def final_section_problems(sections: Sequence[Any], source_text: Optional[str]) -> list[str]:
    """Hold only for a clear operative final heading of this Act that is not stored."""
    if not source_text or not sections:
        return []
    found = _sequence_final_section_problems(sections, source_text)
    if found:
        return found
    from scraper.statute_quality.section_sequence import _normalize_lettered_lines

    nl = chr(10)
    normalized_text = source_text.replace(chr(12), nl).replace(chr(13), nl).replace(chr(160), " ")
    normalized_lines, changed = _normalize_lettered_lines(normalized_text.split(nl))
    local_source = nl.join(normalized_lines) if changed else source_text
    found = _local_final_section_problems(sections, local_source)
    if found:
        return found
    return _final_lettered_label_problem(sections, source_text)
