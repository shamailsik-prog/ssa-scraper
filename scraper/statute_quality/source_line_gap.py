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
import difflib
from collections import Counter
from typing import Any, Optional, Sequence

_WORD = re.compile(r"[A-Za-z]+")
_HEADING = re.compile(r"^\s*[\[\]\d]*\s*\d{1,3}\s*-?\s*[A-Z]{0,2}\s*\.\s+\S")
_FOOTNOTE = re.compile(
    r"^\s*\d{1,3}\s*(?:Subs|Ins|Omitted|Added|Rep|Renumbered|Re-numbered|The words|Certain|New|Proviso|Explanation|For|Vide|Section|Sections|Clause|Sub-section|Sub-sections|Now|See|Amended|Inserted|Substituted)\b"
    r"|^\s*\d{1,3}\s+(?:[A-Z][a-z]+\s+){0,3}(?:by|ibid)\b",
    re.IGNORECASE,
)
_NOTE_LEAD = re.compile(
    r"^\s*[|]?\s*\d{0,3}\s*(?:Substituted|Inserted|Added|Omitted|Repealed)\b"
    r"|reproduced as under"
    r"|^\s*['\"‘’“”|]?\s*(?:\d{1,2}\s*)?For the words\b"
    r"|\bdt\.\s*\d",
    re.IGNORECASE,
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


# A full printed line of statutory prose. Short fragments, labels and numbers are
# too ambiguous to support a hold.
MIN_WORDS = 7
MIN_LETTERS = 40

_EDITORIAL = re.compile(
    r"(?i)(?:"
    r"\b(?:subs?|ins|rep|added|omitted|substituted|inserted|repealed|deleted|amended|"
    r"renumbered|re-numbered|replaced|adapted|extended|applied)\.?\s*"
    r"(?:(?:and|,)\s*\w+\.?\s*){0,3}(?:by|ibid|vide)\b"
    r"|\b(?:subs|ins|rep)\.\s"
    r"|\bibid\b|\bw\.\s?e\.\s?f\b|\bwith\s+effect\s+from\b"
    r"|\bnotifi?ns?\b|\bnotfn\b|\bG\.\s?G\.\s?O\b"
    r"|\bfor\s+(?:statement\s+of\s+objects|report\s+of)\b"
    r"|\bsee\s+(?:now\b|gaz(?:ette)?\b|notification\b|ordinance\b|act\b|s\.|section\b|ministry\b)"
    r"|\b(?:original|earlier|previous)\s+(?:words?|sections?|sub-?sections?|text|provisions?|clauses?)\b"
    r"|\b(?:this|the)\s+(?:act|ordinance)\s+ha(?:s|ve)\s+been\s+(?:extended|applied|amended)\b"
    r"|\bA\.?\s?O\.?\s*,?\s*\d{4}"
    r"|\b(?:gaz(?:ette)?\.?)\s*(?:of\s+\w+\.?,?\s*)?\d{4}"
    r"|\bext(?:raordinary)?\.?\s*,?\s*(?:\([^)]*\),?\s*)?p(?:p|t)\."
    r"|\b(?:dt|dated)\.?\s+\d"
    r"|\bthe\s+words?\s+[“\"‘'].{0,120}[”\"’']"
    r"|\breproduced\s+as\s+(?:under|follows)"
    r"|\b(?:were|was|has\s+been|have\s+been)\s+(?:re-?numbered|deleted|substituted|inserted)\b.{0,100}\bby\b"
    r"|\bit\s+has\s+been\s+(?:applied|extended)\b"
    r"|\bdeclared\s+in\s+force\b"
    r"|\bomi+t+ed\s+vide\b"
    r"|\bomitted\s+by\s+ibid\b"
    r"|\bthis\s+(?:clause|section|sub-?section|proviso|explanation)\s+has\s+been\s+amended\b"
    r"|^\s*as\s+to\s+.{0,180}\bsee\b"
    r"|^\s*for\b.{0,100}\bsee\s+(?:different|the|local|notification|gaz)"
    r")"
)
_FURNITURE = re.compile(
    r"(?i)(?:"
    r"^\s*[-–—(\[]?\s*(?:page\s*)?(?:\d{1,4}|[ivxlcdm]{1,7})\s*(?:of\s*\d{1,4}|/\s*\d{1,4})?\s*[-–—)\].]?\s*$"
    r"|\bgovernment\s+gazette\b|\bgazette\s*,?\s*(?:extraordinary|extra-ordinary)\b"
    r"|\bextraordinary\s*,?\s*(?:published\s+by\s+authority)?\s*$"
    r"|\bpublished\s+by\s+authority\b"
    r"|\b(?:printed|published|printed\s+and\s+published)\s+by\b"
    r"|\bprinting\s+press\b|\bcontroller\s+of\s+(?:printing|publications)\b"
    r"|^\s*(?:registered\s+(?:no|number)|regd\.?\s*no|price\s*[:.]|updated?\s+on\b|updated\s+up\s*to)"
    r"|https?://|www\.|pakistancode"
    r"|^\s*(?:\d+\s+)?(?:part|chapter|volume|vol\.?)\s*[-–:]?\s*[ivxlcdm\d]+\b.{0,80}$"
    r"|^\s*(?:it\s+is\s+hereby|hereby)\s*,?\s*(?:enacted|promulgated)\b"
    r"|\b(?:enacted|promulgated)\s+as\s+follows\b"
    r"|\bhereinafter\s+appearing\b.{0,10}$"
    r"|^\s*(?:arrangement\s+of\s+(?:sections|articles|clauses)|table\s+of\s+contents|contents)\s*$"
    r")"
)
_FUNCTION = {
    "the", "a", "an", "of", "to", "in", "and", "or", "by", "for", "with", "from",
    "shall", "may", "be", "is", "are", "was", "were", "as", "at", "on", "that",
    "which", "any", "such", "this", "these", "it", "he", "his", "her", "its",
    "not", "if", "under", "been", "have", "has", "into", "upon", "who", "whom",
}
_CALLED = re.compile(
    r"(?i)\b(?:may|shall)\s+be\s+(?:called|cited)\b|\bthis\s+(?:act|ordinance)\s+may\b"
)
_FIRST = re.compile(
    r"^(?:\d{1,2}\s*\[\s*)?1(?![\dA-Z])\s*[.,:–-]?\s+"
)
_TOC = re.compile(
    r"(?i)^\s*(?:contents|table\s+of\s+contents|arrangement\s+of\s+(?:sections|articles|clauses)|"
    r"list\s+of\s+sections)\s*[:.]?\s*$"
)


def _segments(line: str) -> list[tuple[int, int, str]]:
    out = []
    for m in re.finditer(r"\S(?:.*?\S)?(?=\s{3,}|$)", line):
        out.append((m.start(), m.end(), m.group()))
    return out


def _remove_margins(page: list[str]) -> list[str]:
    """Remove left and right marginal-note columns identified by section lines."""
    left: list[int] = []
    right: list[int] = []
    split = [_segments(l) for l in page]
    numbered = re.compile(r"^(?:\d{1,2}\s*\[\s*)?\d{1,3}(?:[-–][A-Z]{1,2})?\s*[.,]\s*")
    for segs in split:
        if len(segs) >= 2:
            first = segs[0][2]
            second = segs[1][2]
            if (
                re.match(r"[A-Za-z]", first)
                and len(first) <= 40
                and segs[0][0] <= 15
                and numbered.match(second)
            ):
                left.append(segs[1][0])
        if len(segs) >= 2:
            tail = segs[-1]
            before = " ".join(s[2] for s in segs[:-1])
            if (
                tail[0] >= 45
                and len(tail[2]) <= 42
                and re.fullmatch(r"[A-Za-z][A-Za-z ,.'’()&/\-]*", tail[2])
                and len(_words(before)) >= 3
                and (numbered.match(before) or re.search(r"\b\d{1,3}\s*[.,]\s+", before[:45]))
            ):
                right.append(tail[0])

    def mode(values: list[int]) -> Optional[int]:
        if not values:
            return None
        best = max(values, key=lambda v: sum(abs(v - w) <= 3 for w in values))
        cluster = sorted(v for v in values if abs(v - best) <= 3)
        return cluster[len(cluster) // 2]

    lc, rc = mode(left), mode(right)
    if lc is not None and len(left) == 1 and lc < 12:
        lc = None
    out = []
    for line, segs in zip(page, split):
        if not segs:
            out.append(line)
            continue
        text = line
        if rc is not None and segs[-1][0] >= rc - 3:
            tail = segs[-1]
            if len(segs) == 1:
                text = ""
            else:
                text = text[:segs[-2][1]]
        elif lc is not None and segs[0][0] < lc - 3:
            # Footnotes and running headers can also begin at the left edge.
            following = [s for s in segs if s[0] >= lc - 3]
            first = segs[0]
            marginal = (
                len(first[2]) <= 40
                and not re.match(r"^\d", first[2])
                and not _EDITORIAL.search(first[2])
            )
            if following and marginal and first[1] <= lc:
                text = text[following[0][0]:]
            elif len(segs) == 1 and marginal and first[1] <= lc + 1 and segs[0][0] <= 12:
                # A margin-only continuation. Keep centred headings for other
                # filters; they are not body text either unless stored.
                if len(_words(first[2])) <= 6:
                    text = ""
        out.append(text)
    return out


def _layout(source_text: str) -> tuple[list[str], list[int], bool]:
    text = source_text.replace("\u00ad", "").replace("\xa0", " ").replace("\r", "").expandtabs(8)
    paged = "\f" in text
    if not paged:
        marked = re.sub(r"(?im)^([ \t]*page[ \t]+\d+[ \t]+of[ \t]+\d+[ \t]*)$", r"\1\f", text)
        if "\f" in marked:
            text = marked
            paged = True
    tables = _table_lines(source_text) | _two_column_table_lines(source_text) | _amount_table_lines(source_text)
    lines: list[str] = []
    pages: list[int] = []
    table_flags: list[bool] = []
    for p, page in enumerate(text.split("\f")):
        raw = page.split("\n")
        cleaned = _remove_margins(raw)
        for original, l in zip(raw, cleaned):
            is_table = _table_key(original) in tables or _table_key(l) in tables
            l = " ".join(l.split())
            if not l:
                continue
            if lines and pages[-1] == p and re.search(r"[A-Za-z]-$", lines[-1]) and re.match(r"[a-z]", l):
                lines[-1] = lines[-1][:-1] + l
                table_flags[-1] = table_flags[-1] or is_table
            else:
                lines.append(l)
                pages.append(p)
                table_flags.append(is_table)
    return lines, pages, paged, table_flags


def _operative_start(lines: list[str]) -> Optional[int]:
    """First actual section 1, after any arrangement of sections and preamble."""
    candidates = []
    for i, line in enumerate(lines):
        if not _FIRST.match(line):
            continue
        window = " ".join(lines[i:i + 4])
        if _CALLED.search(window) or re.search(
            r"(?i)^1\s*[.,]\s*(?:short\s+title|title)[^.]{0,100}[.:]\s*[-–—]", window
        ):
            candidates.append(i)
    for i in candidates:
        window = " ".join(lines[i:i + 4])
        if re.search(r"(?i)\b(?:may|shall)\s+be\s+(?:called|cited)\b", window):
            return i
    if candidates:
        return candidates[-1] if len(candidates) > 1 and candidates[0] < 200 else candidates[0]
    for i, line in enumerate(lines):
        if re.search(
            r"(?i)\b(?:hereby\s*,?\s*enacted|it\s+is\s+enacted|pleased\s+to\s+make\s+and\s+promulgate|"
            r"is\s+hereby\s+promulgated|enacted\s+as\s+follows)\b", line
        ):
            for j in range(i + 1, len(lines)):
                if _FIRST.match(lines[j]) or re.match(r"^(?:\d{1,3}\s*[.,]\s+)?[A-Z]", lines[j]) and re.match(r"^\d{1,3}\.\s", lines[j]):
                    return j
            break
    return None


def _table_key(line: str) -> str:
    return " ".join(line.replace("\u00ad", "").replace("\xa0", " ").split())


def _table_lines(source_text: str) -> set[str]:
    """Lines in multi-column tables, identified before whitespace is collapsed."""
    found: set[str] = set()
    for page in source_text.replace("\u00ad", "").replace("\xa0", " ").expandtabs(8).split("\f"):
        raw = [l for l in page.splitlines() if l.strip()]
        multi: list[int] = []
        for i, line in enumerate(raw):
            segs = _segments(line.rstrip())
            # A section number followed by its text is not a table.
            meaningful = [s for s in segs if not re.fullmatch(r"\(?\d{1,3}[A-Z]?[.,)]?|\([a-zivx]+\)", s[2], re.I)]
            if len(meaningful) >= 3:
                multi.append(i)
        for i in multi:
            neighbours = [j for j in multi if j != i and abs(j - i) <= 4]
            if not neighbours:
                continue
            for j in range(max(0, i - 1), min(len(raw), i + 4)):
                segs = _segments(raw[j].rstrip())
                if len(segs) >= 2:
                    found.add(_table_key(raw[j]))
                    cleaned = _remove_margins([raw[j]])[0]
                    found.add(_table_key(cleaned))
    found.discard("")
    return found




def _amount_table_lines(source_text: str) -> set[str]:
    """Rate tables whose columns were collapsed to single spaces under an Amount header."""
    found: set[str] = set()
    for page in source_text.replace("\u00ad", "").replace("\xa0", " ").expandtabs(8).split("\f"):
        raw = page.splitlines()
        i = 0
        while i < len(raw):
            if not re.fullmatch(r"\s*Amount\s*", raw[i]):
                i += 1
                continue
            found.add(_table_key(raw[i]))
            j = i + 1
            seen = 0
            while j < len(raw):
                line = raw[j]
                if re.match(r"(?i)\s*Provided\b", line):
                    break
                if re.match(r"\s*\(\d+\)\s+[A-Z]", line) and seen:
                    break
                if re.match(r"(?i)\s*(?:page\s+\d+\s+of\s+\d+|volume\b)", line):
                    j += 1
                    continue
                if line.strip():
                    found.add(_table_key(line))
                    found.add(_table_key(_remove_margins([line])[0]))
                    seen += 1
                j += 1
            i = j
    found.discard("")
    return found

def _two_column_table_lines(source_text: str) -> set[str]:
    """Aligned two-column rate tables, including continuation lines of one column."""
    found: set[str] = set()
    for page in source_text.replace("\u00ad", "").replace("\xa0", " ").expandtabs(8).split("\f"):
        raw = page.splitlines()
        nonempty = [(i, l) for i, l in enumerate(raw) if l.strip()]
        starts: list[tuple[int, int]] = []
        for pos, (i, line) in enumerate(nonempty):
            segs = _segments(line.rstrip())
            if len(segs) < 2:
                continue
            right = segs[-1]
            left = segs[-2]
            if right[0] - left[1] < 3 or right[0] < 28:
                continue
            if len(right[2]) > 48:
                continue
            starts.append((pos, right[0]))
        used = set()
        for pos, col in starts:
            if pos in used:
                continue
            cluster = [(p, c) for p, c in starts if abs(c - col) <= 3 and abs(p - pos) <= 18]
            if len(cluster) < 3:
                continue
            lo = min(p for p, _ in cluster)
            hi = max(p for p, _ in cluster)
            block = nonempty[lo:hi + 1]
            text = " ".join(l for _, l in block)
            if not re.search(r"(?i)\b(?:percent|per\s+cent|Rs\.?|rupees|nil|amount)\b", text):
                continue
            for p, _ in cluster:
                used.add(p)
            for _, line in block:
                segs = _segments(line.rstrip())
                if not segs:
                    continue
                if len(segs) == 1 and segs[0][0] < col - 8 and len(segs[0][2]) > 55:
                    continue
                found.add(_table_key(line))
                found.add(_table_key(_remove_margins([line])[0]))
    found.discard("")
    return found

def _norm_furniture(line: str) -> str:
    return re.sub(r"\d+", "#", " ".join(line.lower().split()))


def _editorial(line: str) -> bool:
    return bool(_EDITORIAL.search(line) or _FOOTNOTE.match(line) or _NOTE_LEAD.search(line))


def _ignored_lines(
    lines: list[str], pages: list[int], paged: bool, start: int
) -> set[int]:
    ignored: set[int] = set(range(start))
    by_page: dict[int, list[int]] = {}
    for i, p in enumerate(pages):
        by_page.setdefault(p, []).append(i)

    counts = Counter(_norm_furniture(l) for l in lines)
    page_edges: set[int] = set()
    for ids in by_page.values():
        page_edges.update(ids[:3])
        page_edges.update(ids[-3:])

    for i, line in enumerate(lines):
        if _FURNITURE.search(line):
            ignored.add(i)
        elif i in page_edges and paged and counts[_norm_furniture(line)] >= 2:
            ignored.add(i)
        letters = [c for c in line if c.isalpha()]
        if len(letters) >= 4 and sum(c.isupper() for c in letters) / len(letters) > 0.85:
            ignored.add(i)

    # Footnotes occupy the bottom of a page. Start at the numbered marker or
    # separator preceding the first editorial note and continue to the page end.
    for p, ids in by_page.items():
        notes = [i for i in ids if i >= start and _editorial(lines[i])]
        for i in notes:
            begin = i
            for j in range(i - 1, max(ids[0], i - 4) - 1, -1):
                prev = lines[j]
                if re.fullmatch(r"[*†‡\dlI]{1,3}", prev) or re.fullmatch(r"[_—–-]{4,}", prev):
                    begin = j
                    break
                if re.match(r"^(?:\d{1,3}\s+|[*†‡]\s*)(?:The|In|For|See|Vide|Between|Original|This|Section|Clause|Sub)\b", prev):
                    begin = j
                    break
            if paged:
                # An operative section can itself say that an earlier law was
                # amended or repealed. Ignore that editorial line only if it is
                # not followed by a clear body section on the same page.
                end = ids[-1]
                for j in range(i + 1, ids[-1] + 1):
                    if (
                        re.match(r"^\d{1,3}(?:[-–][A-Z])?\.\s+[A-Z][^.]{2,80}\.\s*[-–—]", lines[j])
                        and not _editorial(lines[j])
                        and re.search(r"(?i)\b(?:shall|may)\b", " ".join(lines[j:j + 2]))
                    ):
                        end = j - 1
                        break
                ignored.update(range(begin, end + 1))
            else:
                ignored.update(range(begin, min(len(lines), i + 3)))

    # A footnote number printed on its own line, following body text, starts the
    # notes for that page. Amended body text instead continues with an opening
    # bracket, such as "[(2) It extends...]".
    if paged:
        for ids in by_page.values():
            for pos, i in enumerate(ids[:-1]):
                if i < start or pos == 0:
                    continue
                line = lines[i]
                nxt = lines[ids[pos + 1]]
                if not re.fullmatch(r"(?:\d{1,3}|[lI]|[*†‡])", line):
                    continue
                if nxt.startswith(("[", "(", "]")):
                    continue
                tail = ids[pos + 1:]
                tail_text = " ".join(lines[j] for j in tail)
                editorial_tail = any(_editorial(lines[j]) for j in tail)
                note_start = bool(re.match(
                    r"(?i)(?:for\b|see\b|vide\b|the\s+(?:original|first|second|third|words?|provisos?)\b|"
                    r"this\s+act\b|it\s+has\s+been\b|omitted\b|omi+t+ed\b|subs\b|ins\b|"
                    r"in\s+sec|between\s+the\s+words)",
                    nxt,
                ))
                has_structure = bool(re.search(
                    r"(?i)\b(?:vide|see|amdt|gaz|notification)\b|\b(?:were|was|has\s+been)\s+"
                    r"(?:re-?numbered|omitted|substituted|inserted|applied|extended|deleted)\b",
                    tail_text,
                ))
                if (note_start and (editorial_tail or has_structure or re.match(r"(?i)for\b.{0,100}\bsee\b", nxt))) or (
                    has_structure and editorial_tail and pos >= len(ids) // 2
                ):
                    # Do not discard a later operative section that continues on
                    # the same page.
                    stop = ids[-1] + 1
                    for j in tail:
                        if re.match(r"^\d{1,3}(?:[-–][A-Z])?\.\s+[A-Z][^.]{2,80}\.\s*[-–—]", lines[j]) and not _editorial(lines[j]):
                            stop = j
                            break
                    ignored.update(range(i, stop))
                    break

    # Numbered amendment footnotes such as "1 In Sec. 2, existing cl. (a) ...".
    for i, line in enumerate(lines):
        if i < start:
            continue
        footnote = re.match(
            r"^\s*\d{1,3}\s+(?:In\s+Sec(?:tion|\.)?\b|After\s+(?:clause|section|sub)|"
            r"For\s+(?:the\s+)?(?:words?|figures?)\b|The\s+existing\b)",
            line, re.I,
        ) and re.search(
            r"(?i)\b(?:re-?numbered|added|substituted|omitted|inserted|deleted|amended)\b",
            " ".join(lines[i:i + 3]),
        )
        if footnote:
            j = i
            while j < len(lines) and pages[j] == pages[i] and (paged or j < i + 4):
                if j > i and re.match(r"^\d{1,3}\.\s+[A-Z]", lines[j]) and not _editorial(lines[j]):
                    break
                ignored.add(j)
                j += 1

    # Arrangement tables repeated later in a document, schedules and end matter.
    in_toc = False
    for i in range(start, len(lines)):
        line = lines[i]
        if _TOC.match(line):
            in_toc = True
        elif in_toc and (
            re.search(r"[.:]\s*[-–—]|—", line)
            or re.search(r"(?i)\b(?:is\s+hereby|shall\s+be\s+punished)\b", line)
        ):
            in_toc = False
        if in_toc:
            ignored.add(i)
        if re.match(r"(?i)^(?:\d{1,3}\s+[^\d].*|.*\s)(?:\.{4,}|…{2,})\s*\d*\s*$", line):
            ignored.add(i)
        if i > start and re.match(
            r"(?i)^(?:statement\s+of\s+objects\s+and\s+reasons|by\s+order\s+of\b|"
            r"(?:a\s+)?cop(?:y|ies)\s+(?:is\s+|are\s+)?forwarded\b)", line
        ):
            ignored.update(range(i, len(lines)))
            break
    # Editorial footnotes sometimes reproduce the original wording of a repealed
    # or substituted provision. That quoted historical text is not current body text.
    for i in range(start, len(lines)):
        match = re.search(
            r"(?i)\b(?:original(?:ly)?(?:\s+(?:text|section|provision))?\s+)?"
            r"(?:is\s+|was\s+)?reproduced\s+as\s+(?:under|follows)"
            r"|\boriginal(?:\s+text)?\s+(?:read|reads)\s+(?:as\s+follows)?\s*:",
            lines[i],
        )
        if not match:
            continue
        ignored.add(i)
        opened = False
        for j in range(i, min(len(lines), i + 61)):
            segment = lines[j][match.end():] if j == i else lines[j]
            if j > i:
                if re.fullmatch(r"(?:page\s*)?\d{1,4}(?:\s*of\s*\d{1,4})?", segment, re.I):
                    break
                if re.match(r"(?i)^volume\s+[ivxlcdm\d]+\b", segment):
                    break
                if j > i + 2 and not opened:
                    break
                ignored.add(j)
            for ch in segment:
                if ch in "“":
                    opened = True
                elif ch == '"':
                    if opened:
                        opened = False
                        ignored.add(j)
                        segment = ""
                        break
                    opened = True
                elif ch == "”" and opened:
                    opened = False
                    segment = ""
                    break
            if not segment or (j > i and not opened and any(q in lines[j] for q in "”\"")):
                break
    return ignored


def _letters(text: str) -> str:
    return "".join(_words(text))


def _chargrams(text: str, n: int = 5) -> set[str]:
    return {text[i:i + n] for i in range(len(text) - n + 1)}


def _ocr_present(line: str, stored_words: list[list[str]]) -> bool:
    """True when stored text contains the same passage with OCR or line-break differences."""
    words = _words(line)
    q = "".join(words)
    if len(q) < 10:
        return False
    qg = Counter(q[i:i + 3] for i in range(len(q) - 2))
    qn = sum(qg.values()) or 1
    n = max(4, len(words))
    for ws in stored_words:
        if not ws:
            continue
        candidates: list[tuple[float, int]] = []
        step = max(1, n // 3)
        for st in range(0, max(1, len(ws) - 2), step):
            seg = "".join(ws[st:st + n + 2])
            cg = Counter(seg[i:i + 3] for i in range(len(seg) - 2))
            overlap = sum((qg & cg).values()) / qn
            if overlap >= 0.45:
                candidates.append((overlap, st))
        for _, st in sorted(candidates, reverse=True)[:3]:
            lo = max(0, st - 3)
            seg = "".join(ws[lo:min(len(ws), st + n + 5)])
            matcher = difflib.SequenceMatcher(None, q, seg, autojunk=False)
            blocks = [b for b in matcher.get_matching_blocks() if b.size >= 2]
            if sum(b.size for b in blocks) / len(q) >= 0.78:
                return True
    return False


_TABLE_HEADER = re.compile(
    r"(?i)(?:\bname\s+of\b.{0,60}\bname\s+of\b|"
    r"^\s*s\.?\s*(?:no|registration|number)\b|"
    r"\bserial\s+(?:no|number)\b.{0,50}\b(?:name|description|particulars)\b)"
)


def missing_source_lines(sections: Sequence[Any], source_text: Optional[str]) -> list[str]:
    """Substantive statutory lines absent from every stored section."""
    if not source_text or not sections:
        return []
    dicts = [s for s in sections if isinstance(s, dict)]
    parts = [str(s.get("section_text") or "") for s in dicts]
    stored = "\n".join(parts)
    sw = _words(stored)
    if len(sw) < 20:
        return []
    all_stored = "\n".join(
        str(s.get("section_title") or "") + "\n" + str(s.get("section_text") or "")
        for s in dicts
    )
    aw = _words(all_stored)
    g3, g2 = _grams(sw, 3), _grams(sw, 2)
    all3, all2 = g3 | _grams(aw, 3), g2 | _grams(aw, 2)
    compact = "|".join(
        _letters(str(s.get("section_title") or "") + "\n" + str(s.get("section_text") or ""))
        for s in dicts
    )
    whole = _letters(stored)

    lines, pages, paged, table_flags = _layout(source_text)
    start = _operative_start(lines)
    if start is None:
        return []
    ignored = _ignored_lines(lines, pages, paged, start)
    for i in range(start, len(lines)):
        if table_flags[i]:
            ignored.add(i)

    titles = {
        _letters(str(s.get("section_title") or ""))
        for s in dicts if s.get("section_title")
    }
    preamble_stored = any(
        re.sub(r"[^a-z]", "", str(s.get("section_number") or "").lower()) == "preamble"
        for s in dicts
    )

    seq: list[tuple[int, str, float]] = []
    for i in range(start, len(lines)):
        if i in ignored:
            continue
        line = lines[i]
        words = _words(line)
        cov = _coverage(words, g3, g2)
        if cov is None:
            continue
        other = _coverage(words, all3, all2)
        seq.append((i, line, max(cov, other or 0.0)))
    if len(seq) < 5:
        return []
    present = [c >= 0.6 for _, _, c in seq]
    # A source that mostly does not match the stored text (a scan, another edition)
    # cannot show a single dropped line.
    if sum(present) / len(present) < 0.7:
        return []

    stored_word_lists = [
        _words(str(s.get("section_title") or "") + "\n" + str(s.get("section_text") or ""))
        for s in dicts
    ]
    stored_chars: Optional[set[str]] = None

    def substantive(line: str) -> bool:
        nonlocal stored_chars
        words = _words(line)
        letters = "".join(words)
        if len(words) < MIN_WORDS or len(letters) < MIN_LETTERS:
            return False
        if sum(w in _FUNCTION for w in words) < 2:
            return False
        if _HEADING.match(line) or re.match(r"^\d{1,3}(?:\s*[-.–]\s*[A-Z]{1,2})?\s*[.,]?\s+[A-Z]", line):
            return False
        if letters in titles or letters in compact or letters in whole:
            return False
        if (_coverage(words, all3, all2) or 0.0) >= 0.5:
            return False

        pairs = [tuple(words[k:k + 2]) for k in range(len(words) - 1)]
        if pairs and sum(p in all2 for p in pairs) / len(pairs) >= 0.85:
            return False
        if re.search(r"(?i)\b(?:preamble|whereas)\b", line):
            if preamble_stored or letters in _letters(
                "\n".join(str(s.get("section_text") or "") for s in dicts
                          if str(s.get("section_number") or "") == "1")
            ):
                return False
        # OCR and minor spelling differences preserve most character sequences.
        if stored_chars is None:
            stored_chars = _chargrams(whole)
        cg = [letters[k:k + 5] for k in range(len(letters) - 4)]
        if cg and sum(c in stored_chars for c in cg) / len(cg) >= 0.95:
            return False
        # Tables and signature blocks.
        if line.count("|") >= 2 or re.search(r"_{4,}|\.{5,}", line):
            return False
        nonspace = [c for c in line if not c.isspace()]
        if nonspace and sum(c.isalpha() for c in nonspace) / len(nonspace) < 0.75:
            return False
        if _TABLE_HEADER.search(line) or _editorial(line):
            return False
        # Mostly capitalized short phrases are table headers, not statutory prose.
        alpha = [w for w in re.findall(r"[A-Za-z]+", line) if len(w) > 2]
        if alpha and sum(w[0].isupper() for w in alpha) / len(alpha) >= 0.8:
            return False
        return not _ocr_present(line, stored_word_lists)

    joined_storage = [
        " " + " ".join(_words(str(s.get("section_title") or "") + "\n" + str(s.get("section_text") or ""))) + " "
        for s in dicts
    ] + [" " + " ".join(_words(str(s.get("section_text") or ""))) + " " for s in dicts]

    def adjacent_context(i: int, j: int) -> bool:
        """The words on both sides of the candidate meet directly in one stored section."""
        before = _words(seq[i - 1][1])[-3:]
        after = _words(seq[j][1])[:3]
        if len(before) < 2 or len(after) < 2:
            return False
        for left in range(2, len(before) + 1):
            for right in range(2, len(after) + 1):
                if left + right < 5:
                    continue
                phrase = " " + " ".join(before[-left:] + after[:right]) + " "
                if any(phrase in s for s in joined_storage):
                    return True
        return False

    holes: list[str] = []
    i = 0
    while i < len(seq):
        if seq[i][2] < 0.5:
            j = i
            while j < len(seq) and seq[j][2] < 0.5:
                j += 1
            junction = i > 0 and j < len(seq) and j - i <= 3 and adjacent_context(i, j)
            if i > 0 and j < len(seq) and j - i <= 3 and (
                junction or (present[i - 1] and present[j])
            ):
                remaining = []
                for k in range(i, j):
                    index, candidate, _ = seq[k]
                    following_note = any(
                        q < len(lines)
                        and pages[q] == pages[index]
                        and re.search(
                            r"(?i)\b(?:omitted|substituted|inserted|deleted|added)\s+by\b|"
                            r"\b(?:ins|subs|rep)\.?\s+(?:by\s+)?ibid\b",
                            lines[q],
                        )
                        for q in range(index + 1, min(len(lines), index + 3))
                    )
                    if following_note and re.search(
                        r'(?i)occurring\s+(?:before|after)|the\s+words?\b|[”"]',
                        candidate,
                    ):
                        continue
                    if substantive(candidate):
                        remaining.append(candidate)
                if remaining:
                    holes.append(" / ".join(remaining)[:300])
            i = j
        else:
            i += 1
    return holes
